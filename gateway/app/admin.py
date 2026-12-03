"""Admin UI blueprint — lightweight operator dashboard."""

import copy
import json
import uuid
import logging
from datetime import datetime, timezone, date

import httpx
from flask import (
    Blueprint, render_template, request, abort, make_response,
    session, redirect, url_for, current_app, flash, g,
)
from sqlalchemy import text, func, or_
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash

from app.models.base import db
from app.models.patient_index import PatientIndex, PatientClinicAssignment
from app.services import personnummer as pnr
from app.services import (euips_batch, euips_eu_additions,
                          euips_header, euips_optional, euips_recommended,
                          euips_required, euips_sections)
from app.models.fhir_resource import FhirResource
from app.models.ips_card import IpsCard
from app.models.ips_snapshot import IpsSnapshot
from app.models.push_destination import PushDestination
from app.models.push_job import PushJob
from app.models.audit_log import AuditLog
from app.models.clinic import Clinic
from app.services.ips_generator import generate_ips_bundle
from app.services.fhir_service import create_resource, read_resource, update_resource
from app.services.audit_service import log_event
from app.services import admin_access_policy

logger = logging.getLogger(__name__)

bp = Blueprint(
    "admin",
    __name__,
    url_prefix="/admin",
    template_folder="templates",
)


@bp.before_request
def _require_admin():
    """The single gate on all 23 admin routes — #902.

    Was a session check and nothing else: no ``user_type``, no
    ``is_su_admin``, no phase, no scoping. Measured 2026-11-02, sso does
    not gate this upstream either (``/api/auth/me/service`` authenticates
    the user and the service and checks nothing about whether that user
    may use that service), so any authenticated platform user — a patient
    included — reached all 23 routes, ten of which write and one of which
    deletes patients.

    The decision now lives in ``admin_access_policy``, in one place. See
    that module for why the analysis-phase half ships shadow-logged
    rather than enforced.

    Two response shapes, and the difference matters: a MISSING session
    redirects to SSO login, because logging in is the remedy. A REFUSAL
    returns 403, because sending a refused user to the login page would
    loop them through SSO and refuse them again.
    """
    if current_app.config.get("AUTH_DISABLED"):
        g.admin_user = session.get("sso_user") or None
        return None

    # An explicit set, not a substring match on the endpoint name (#804).
    if request.endpoint in admin_access_policy.PUBLIC_ADMIN_ENDPOINTS:
        return None

    sso_user = session.get("sso_user")
    if not sso_user:
        session["sso_next"] = request.url
        return redirect(url_for("sso.login"))

    enforce = bool(current_app.config.get(admin_access_policy.PHASE_FLAG))
    allowed, reason, shadow = admin_access_policy.admin_access_decision(
        sso_user, enforce_phase=enforce,
    )

    if shadow:
        admin_access_policy.log_shadow_denial(
            sso_user, request.endpoint, shadow)

    if not allowed:
        logger.warning(
            "ips admin refused (%s): endpoint=%s user_guid=%s user_type=%s",
            reason, request.endpoint, sso_user.get("user_guid"),
            sso_user.get("user_type"),
        )
        abort(403, "This surface is reserved for care professionals")

    # #902 step 3: load an identity on this surface, so a scope rule has
    # something to read. Previously nothing was loaded at all — no
    # g.current_user, no resolved blob — which is why #896's export had
    # to be moved to the API blueprint to find a user to filter on.
    g.admin_user = sso_user
    return None


# ── Dashboard ────────────────────────────────────────────────

@bp.route("/")
def dashboard():
    """Admin dashboard — service status and resource counts."""
    try:
        db.session.execute(text("SELECT 1"))
        db_status = "connected"
    except Exception:
        db_status = "disconnected"

    counts = {}
    try:
        counts = {
            "patients": db.session.query(PatientIndex).count(),
            "resources": db.session.query(FhirResource).filter_by(status="active").count(),
            "cards": db.session.query(IpsCard).filter_by(status="active").count(),
            "snapshots": db.session.query(IpsSnapshot).count(),
            "push_jobs": db.session.query(PushJob).count(),
            "audit_events": db.session.query(AuditLog).count(),
        }
    except Exception:
        pass

    recent_audit = []
    try:
        recent_audit = db.session.query(AuditLog).order_by(
            AuditLog.created_at.desc()
        ).limit(20).all()
    except Exception:
        pass

    # Sync organisations from SSO into local Clinic table
    orgs = _sync_sso_organisations()

    return render_template(
        "dashboard.html",
        db_status=db_status,
        counts=counts,
        recent_audit=recent_audit,
        orgs=orgs,
    )


# ── Patient Browser ──────────────────────────────────────────

#: #811: the columns the patient list can be ordered by, mapped to the model
#: attribute that actually sorts them.
#:
#: An ALLOWLIST, not `getattr(PatientIndex, request.args["sort"])` -- that
#: would let a query string reach any attribute on the model, and
#: `order_by` on the wrong one is at best a 500.
#:
#: `organisation` and `cards`/`resources` are deliberately absent: those three
#: columns are computed per row AFTER the query (a sub-count and a lookup into
#: the FHIR Patient resource), so there is nothing to ORDER BY. Offering a
#: header that sorted only the 100 fetched rows would be a worse answer than
#: not offering it -- see the note on LIST_LIMIT below.
PATIENT_SORTS = {
    "name": (PatientIndex.family_name, PatientIndex.given_name),
    "identifier": (PatientIndex.identifier_value,),
    "birth_date": (PatientIndex.birth_date,),
    "gender": (PatientIndex.gender,),
    "created": (PatientIndex.created_at,),
}

#: Unchanged from before #811. Stated as a constant because the sort is now
#: server-side BECAUSE of it: sorting in the browser would reorder the 100 rows
#: that happened to be fetched and present them as "the patients sorted by X",
#: which is wrong whenever more than 100 exist.
LIST_LIMIT = 100


@bp.route("/patients")
def patients():
    """Patient browser — search and list patients."""
    q = request.args.get("q", "").strip()

    # #811: default to newest first. Was family_name, which buries a cohort
    # that was just generated somewhere in the middle of the alphabet.
    sort = request.args.get("sort", "created")
    if sort not in PATIENT_SORTS:
        sort = "created"
    direction = "asc" if request.args.get("dir") == "asc" else "desc"

    # #811: archived patients are hidden from the list but NOT from search.
    # "Do not delete, retain searchability etc but do not list it" -- so a
    # name or identifier search still finds them (the template marks them),
    # and `?archived=1` shows the archived set on its own.
    show_archived = request.args.get("archived") == "1"

    query = db.session.query(PatientIndex)

    if show_archived:
        query = query.filter(PatientIndex.archived_at.isnot(None))
    elif not q:
        query = query.filter(PatientIndex.archived_at.is_(None))

    # #811: inspect one generation batch. This is what makes a batch more than
    # a row of counts -- before this there was no way to see WHICH patients a
    # batch created without reading the database by hand.
    batch = request.args.get("batch", "").strip()
    batch_invalid = False
    if batch:
        try:
            query = query.filter(
                PatientIndex.generation_batch_guid == uuid.UUID(batch))
        except (ValueError, TypeError):
            # A malformed guid must not 500 and must not silently return the
            # unfiltered list as though the filter had applied.
            batch_invalid = True
            query = query.filter(db.false())

    if q:
        like_q = f"%{q}%"
        query = query.filter(
            or_(
                PatientIndex.family_name.ilike(like_q),
                PatientIndex.given_name.ilike(like_q),
                PatientIndex.identifier_value.ilike(like_q),
            )
        )

    cols = PATIENT_SORTS[sort]
    query = query.order_by(*[
        c.desc().nullslast() if direction == "desc" else c.asc().nullslast()
        for c in cols
    ])

    total = query.count()
    patients_list = query.limit(LIST_LIMIT).all()

    for p in patients_list:
        p.card_count = db.session.query(IpsCard).filter_by(patient_guid=p.guid).count()
        p.resource_count = db.session.query(FhirResource).filter_by(
            patient_guid=p.guid, status="active"
        ).count()
        # Extract organisation from FHIR Patient resource
        pat_res = db.session.query(FhirResource).filter_by(
            resource_id=p.resource_id, resource_type="Patient", status="active"
        ).first()
        org = (pat_res.resource_json or {}).get("managingOrganization", {}) if pat_res else {}
        p.organisation = org.get("display", "—")

    # #790: the mock-patient generator moved here from the dashboard, and its
    # organisation select is labelled "synced from SSO". That sync ran in the
    # dashboard view, so simply moving the markup would have quietly dropped it
    # and a newly created SSO organisation would not appear until somebody
    # visited the dashboard.
    #
    # `_sync_sso_organisations()` ends with exactly the query this line used to
    # run — active clinics by name — so `orgs` and `clinics` are the same list;
    # the sync only refreshes it first, and it degrades gracefully (logs a
    # warning, returns the local rows) when SSO is unreachable. Both names are
    # passed because the Create form and the generator each use their own.
    orgs = _sync_sso_organisations()
    clinics = orgs
    return render_template("patients.html", patients=patients_list, q=q,
                           clinics=clinics, orgs=orgs,
                           # #797: so a batch can be seen and undone.
                           batches=euips_batch.list_batches(),
                           # #811: sort state, archive view, batch filter.
                           sort=sort, dir=direction,
                           show_archived=show_archived,
                           batch=batch, batch_invalid=batch_invalid,
                           total=total, limit=LIST_LIMIT,
                           archived_total=(
                               db.session.query(PatientIndex)
                               .filter(PatientIndex.archived_at.isnot(None))
                               .count()))


@bp.route("/patients/create", methods=["POST"])
def create_patient():
    """Create a patient from the admin UI."""
    family = request.form.get("family_name", "").strip()
    given = request.form.get("given_name", "").strip()
    birth = request.form.get("birth_date", "").strip()
    gender = request.form.get("gender", "").strip()
    identifier = request.form.get("identifier", "").strip()

    if not family or not given:
        flash("Family name and given name are required.", "error")
        return redirect(url_for("admin.patients"))

    clinic_guid = request.form.get("clinic_guid", "").strip()
    clinic = db.session.query(Clinic).filter_by(guid=clinic_guid).first() if clinic_guid else None

    resource_id = str(uuid.uuid4())
    patient_fhir = {
        "resourceType": "Patient",
        "id": resource_id,
        "name": [{"family": family, "given": [given], "use": "official"}],
        "gender": gender or "unknown",
    }
    if birth:
        patient_fhir["birthDate"] = birth
    if identifier:
        # #789: this form stores whatever is typed under the Swedish
        # personnummer OID, so a malformed value becomes a false claim about
        # the identifier's system. Normalise the short form an operator
        # naturally types (YYMMDD-NNNN) and WARN rather than reject: an
        # operator may be recording a real patient whose details are
        # imperfect, and refusing the save would lose the rest of the record.
        normalised = pnr.normalise(identifier) or identifier
        # #990: judged against the PLATFORM POLICY (synthetic only), so a
        # synthetic number is accepted silently and a real-format one is the
        # warning — the opposite of #789's check, which warned on synthetic.
        problem = pnr.policy_problem(normalised, birth=birth or None)
        if problem:
            flash(f"Patient saved, but the personnummer looks wrong: {problem}",
                  "warning")
            current_app.logger.warning(
                "patient create: questionable personnummer (%s)", problem)
        patient_fhir["identifier"] = [{
            "system": pnr.PERSONNUMMER_SYSTEM,
            "value": normalised,
        }]
    if clinic:
        patient_fhir["managingOrganization"] = {
            "reference": f"Organization/{clinic.organisation_guid}" if clinic.organisation_guid else None,
            "display": clinic.name,
        }

    create_resource("Patient", patient_fhir)

    # Link to clinic via PatientClinicAssignment so the patient shows
    # up in GET /api/v1/clinics/<guid>/patients (cross-service consumers
    # like sim.pdhc Cohort Builder query through that endpoint).
    # `managingOrganization` on the FHIR resource alone is not enough.
    if clinic:
        pi = db.session.query(PatientIndex).filter_by(resource_id=resource_id).first()
        if pi:
            db.session.add(PatientClinicAssignment(
                patient_guid=pi.guid,
                clinic_guid=clinic.guid,
            ))
            # #901a: the assignment is a state fact, so the projection is
            # re-derived here too. `_sync_patient_index` covers Patient
            # writes; it does not see an assignment added afterwards.
            from app.services.patient_state import rebuild_for_patient
            rebuild_for_patient(pi.guid)

    db.session.commit()
    flash(f"Patient {family}, {given} created.", "success")
    return redirect(url_for("admin.patients"))


# ── Patient Detail ───────────────────────────────────────────

#: Audit events that WRITE a patient or its resources — the only ones the
#: patient card's provenance reads. Reads (summary, export) are not origin.
_PK_WRITE_EVENTS = ("fhir_create", "fhir_update", "clinic_patient_create", "patient.identity_changed",
                    "patient_self_registered", "patient_registered_at_unit",
                    "patient.assigned", "patient.assignment_ended")


def _pk_audit(a):
    return {"event_type": a.event_type, "at": a.created_at,
            "actor_type": a.actor_type, "actor_label": a.actor_label,
            "resource_guid": str(a.resource_guid) if a.resource_guid else None,
            "detail": a.detail or {}}


def _pk_version(r):
    return {"guid": str(r.guid), "version_id": r.version_id, "status": r.status,
            "created_at": r.created_at, "resource_json": r.resource_json}


def _patientkort(patient, *, block_detail_visible=None, corrections_visible=False):
    """eps's half of the patient card: models -> the plain input that
    `patientkort_view.build` documents. A port to dashboard/record writes its
    own version of THIS function and copies the rest unchanged.

    The ONE builder for both readers of the card: this admin page (SU only)
    and `GET /api/v1/patients/<guid>/patientkort`, which dashboard.pdhc and
    record.pdhc render. `block_detail_visible(block) -> bool` is the API's
    spärr redaction, the same rule `GET .../blocks` applies (plan §5.2): a
    block the reader may not see in detail still counts toward the banner,
    but WHO set it is withheld. None = no redaction (an SU)."""
    from app.models.patient_block import PatientBlock
    from app.models.patient_consent import PatientConsent
    from app.services import euips_summary, patientkort_view

    guid = patient.guid
    rows = (db.session.query(FhirResource)
            .filter(FhirResource.patient_guid == guid).all())
    patient_rows = (db.session.query(FhirResource)
                    .filter(FhirResource.resource_type == "Patient",
                            FhirResource.resource_id == patient.resource_id).all())
    version_guids = [r.guid for r in rows] + [r.guid for r in patient_rows]

    audit_q = db.session.query(AuditLog).filter(
        AuditLog.event_type.in_(_PK_WRITE_EVENTS),
        or_(AuditLog.patient_guid == guid,
            AuditLog.resource_guid.in_(version_guids + [guid])))
    audits = [_pk_audit(a) for a in audit_q.order_by(AuditLog.created_at).all()]

    resources = {}
    for r in rows:
        rec = resources.setdefault(f"{r.resource_type}/{r.resource_id}",
                                   {"versions": [], "audits": []})
        rec["versions"].append(_pk_version(r))
        rec["audits"].extend(a for a in audits if a["resource_guid"] == str(r.guid))

    p_guids = {str(r.guid) for r in patient_rows} | {str(guid)}
    # The Patient's own versions, plus registrations, which are audited by
    # patient_guid only (no resource_guid).
    patient_audits = [a for a in audits
                      if a["resource_guid"] in p_guids
                      or a["event_type"] in ("patient_self_registered",
                                             "patient_registered_at_unit")]

    all_assign = (db.session.query(PatientClinicAssignment, Clinic)
                  .join(Clinic, Clinic.guid == PatientClinicAssignment.clinic_guid)
                  .filter(PatientClinicAssignment.patient_guid == guid)
                  .order_by(PatientClinicAssignment.assigned_at).all())
    caregivers = {c.organisation_guid: c.name for c in db.session.query(Clinic).filter(
        Clinic.organisation_guid.in_([c.care_organisation_guid for _, c in all_assign
                                      if c.care_organisation_guid]))}
    units = [{
        "guid": str(a.guid), "name": c.name, "since": a.assigned_at,
        "caregiver_name": (c.name if c.is_own_caregiver()
                           else caregivers.get(c.care_organisation_guid)),
        "is_own_caregiver": c.is_own_caregiver(),
        "clinic_guid": str(c.guid), "unit_org_guid": c.organisation_guid,
        "caregiver_org_guid": c.care_organisation_guid, "origin": a.origin,
    } for a, c in all_assign if a.ended_at is None]

    now = datetime.now(timezone.utc)
    blocks = [{
        "guid": str(b.guid), "active": b.is_active(now),
        "scope_type": b.source_scope_type, "created_at": b.created_at,
        "created_by": (str(b.created_by_user_guid)
                       if b.created_by_user_guid and (block_detail_visible is None
                                                      or block_detail_visible(b))
                       else None),
        "expires_at": b.expires_at, "lifted_at": b.lifted_at,
        "lift_kind": b.lift_kind, "lift_expires_at": b.lift_expires_at,
    } for b in db.session.query(PatientBlock).filter_by(patient_guid=guid).all()]
    consents = [{
        "guid": str(c.guid), "active": c.is_active(now),
        "granted_at": c.granted_at, "granted_via": c.granted_via,
        "granted_by": str(c.granted_by_user_guid) if c.granted_by_user_guid else None,
        "expires_at": c.expires_at, "revoked_at": c.revoked_at,
    } for c in db.session.query(PatientConsent).filter_by(patient_guid=guid).all()]

    # The summary is optional for the card: a failure is reported BY NAME as
    # "could not be read", never as an empty summary.
    try:
        sections = euips_summary.compose([r for r in rows if r.status == "active"])
    except Exception:  # noqa: BLE001
        logger.exception("patientkort: euips summary failed for a patient")
        sections = None

    pk = patientkort_view.build(
        {"guid": str(guid), "fhir_id": patient.resource_id,
         "family_name": patient.family_name, "given_name": patient.given_name,
         "birth_date": patient.birth_date, "gender": patient.gender,
         "identifier_value": patient.identifier_value,
         "is_active": patient.is_active,
         "archived": patient.archived_at is not None,
         "created_at": patient.created_at,
         "batch_guid": (str(patient.generation_batch_guid)
                        if patient.generation_batch_guid else None)},
        units=units, sections=sections, blocks=blocks, consents=consents,
        records={"service": "eps.pdhc",
                 "patient": {"versions": [_pk_version(r) for r in patient_rows],
                             "audits": patient_audits},
                 "resources": resources,
                 "assignments": [{"guid": str(a.guid), "clinic_name": c.name,
                                  "clinic_guid": str(c.guid),
                                  "assigned_at": a.assigned_at,
                                  "ended_at": a.ended_at, "origin": a.origin}
                                 for a, c in all_assign],
                 "assignment_audits": [a for a in audits if a["event_type"] in
                                       ("patient.assigned", "patient.assignment_ended")]})
    # Operator 2026-12-03: the patient's OPEN correction requests are shown on
    # the card to an SU only — the caller decides (`corrections_visible`), so a
    # non-SU reader's card never carries them at all, not merely hides them.
    pk["corrections"] = _open_corrections(guid) if corrections_visible else None
    return pk


def _open_corrections(guid):
    from app.models.identity_correction_request import (
        CORRECTION_FIELDS, IdentityCorrectionRequest)
    rows = (db.session.query(IdentityCorrectionRequest)
            .filter(IdentityCorrectionRequest.patient_guid == guid,
                    IdentityCorrectionRequest.status == "open").all())
    if not rows:
        return None
    asked = {f for r in rows for f in (r.fields or [])}
    return {"open": len(rows),
            "fields": [CORRECTION_FIELD_LABELS[f] for f in CORRECTION_FIELDS if f in asked]}


@bp.route("/patients/<uuid:guid>")
def patient_detail(guid):
    """Patient detail — resources, cards, and snapshots."""
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)

    resources = db.session.query(FhirResource).filter_by(
        patient_guid=guid, status="active"
    ).order_by(FhirResource.resource_type, FhirResource.last_updated.desc()).all()

    cards = db.session.query(IpsCard).filter_by(
        patient_guid=guid
    ).order_by(IpsCard.created_at.desc()).all()

    snapshots = db.session.query(IpsSnapshot).join(IpsCard).filter(
        IpsCard.patient_guid == guid
    ).order_by(IpsSnapshot.created_at.desc()).all()

    # Active destinations for push form
    destinations = db.session.query(PushDestination).filter_by(
        is_active=True
    ).order_by(PushDestination.name).all()

    from app.models.clinic import Clinic
    open_assignments = (PatientClinicAssignment.active_only(
        db.session.query(PatientClinicAssignment, Clinic)
        .join(Clinic, Clinic.guid == PatientClinicAssignment.clinic_guid)
        .filter(PatientClinicAssignment.patient_guid == guid))
        .order_by(PatientClinicAssignment.assigned_at).all())
    all_clinics = (db.session.query(Clinic).filter(Clinic.is_active.is_(True))
                   .order_by(Clinic.name).all())

    return render_template(
        "patient_detail.html",
        pk=_patientkort(patient, corrections_visible=bool((g.admin_user or {}).get("is_su_admin"))),
        open_assignments=open_assignments,
        all_clinics=all_clinics,
        patient=patient,
        may_edit_identity=bool((g.admin_user or {}).get("is_su_admin")),
        edit_identity_url=("#pd-identity-edit" if (g.admin_user or {}).get("is_su_admin") else None),
        corrections=(_corrections_for(guid) if (g.admin_user or {}).get("is_su_admin") else []),
        correction_labels=CORRECTION_FIELD_LABELS,
        correction_status_labels=CORRECTION_STATUS_LABELS,
        ret=safe_return_url(request.args.get("return")),
        genders=GENDERS,
        csrf=_summary_csrf(),
        resources=resources,
        cards=cards,
        snapshots=snapshots,
        snapshot_count=len(snapshots),
        destinations=destinations,
    )


# ── Ändra personuppgifter — SU only (operator 2026-12-03) ───
#
# The patient card's identity half (name, then personnummer, birth date and
# sex) had no edit at all. Only an SU admin may change it: it is identity,
# not care data, and a wrong edit makes the patient findable under the wrong
# name or number on every list. The change is a NEW version of the Patient
# resource (update_resource is append-only, #934), which re-syncs
# patient_index and the state facts, so every list and the card follow at
# once. The audit row names who did it and WHICH fields changed (never from
# what to what, like the card's history).
#
# Stricter than create, on purpose: create WARNS about a questionable
# personnummer so the rest of a new record is not lost; an edit has nothing
# else to lose, so it REFUSES — malformed, a real-format number (synthetic
# only, #405/#990), a date that contradicts the birth date, or a number
# another patient already holds (archived ones included). An existing
# personnummer cannot be blanked here.

NAME_MAX = 100
GENDERS = {"female": "Kvinna", "male": "Man", "other": "Annat", "unknown": "Okänt"}


def identity_problems(form, *, current_pnr, patient_guid):
    """(clean values, list of Swedish refusals). Pure apart from the
    duplicate lookup, so the rules are tested on their own."""
    from datetime import date as _date
    out, bad = {}, []
    out["given"] = " ".join((form.get("given") or "").split())
    out["family"] = " ".join((form.get("family") or "").split())
    if not out["given"] or not out["family"]:
        bad.append("Både förnamn och efternamn krävs.")
    if len(out["given"]) > NAME_MAX or len(out["family"]) > NAME_MAX:
        bad.append(f"Namnet får vara högst {NAME_MAX} tecken.")
    g_ = (form.get("gender") or "").strip().lower()
    if g_ not in GENDERS:
        bad.append("Välj kön i listan.")
    out["gender"] = g_
    bd = (form.get("birth_date") or "").strip()
    birth = None
    if bd:
        try:
            birth = _date.fromisoformat(bd)
        except ValueError:
            bad.append("Födelsedatum ska skrivas ÅÅÅÅ-MM-DD.")
        else:
            if birth > _date.today():
                bad.append("Födelsedatum kan inte ligga i framtiden.")
    raw = (form.get("personnummer") or "").strip()
    out["personnummer"] = None
    if not raw:
        if current_pnr:
            bad.append("Ett personnummer kan inte tas bort här.")
    else:
        n = pnr.normalise(raw)
        problem = pnr.policy_problem(n or raw, birth=birth)
        if problem:
            bad.append(f"Personnumret godtogs inte: {problem}")
        else:
            out["personnummer"] = n
            if birth is None:      # derive it: the number carries the date
                birth = _date(int(n[:4]), int(n[4:6]), int(n[6:8]))
            taken = (db.session.query(PatientIndex)
                     .filter(PatientIndex.identifier_value == n,
                             PatientIndex.guid != patient_guid).first())
            if taken is not None:
                bad.append("Personnumret används redan av en annan patient i eps"
                           " (arkiverade räknas med).")
    out["birth_date"] = birth.isoformat() if birth else None
    return out, bad


@bp.route("/patients/<uuid:guid>/identity", methods=["POST"])
def edit_patient_identity(guid):
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)
    user = g.admin_user or {}
    if not user.get("is_su_admin"):
        log_event("patient.identity_change_refused", patient_guid=guid,
                  detail={"reason": "not_su_admin"})
        db.session.commit()
        abort(403)
    if not _summary_csrf_ok():
        abort(400)
    ret = safe_return_url(request.form.get("return"))
    back = redirect(url_for("admin.patient_detail", guid=guid, **({"return": ret} if ret else {}))
                    + "#pd-identity-edit")
    cur = read_resource("Patient", patient.resource_id)
    if cur is None:
        flash("Patientposten saknas i eps. Inget sparades.", "error")
        return back
    rj = copy.deepcopy(cur.resource_json or {})
    ids = list(rj.get("identifier") or [])
    cur_pnr = next((i.get("value") for i in ids
                    if i.get("system") == pnr.PERSONNUMMER_SYSTEM), None)
    v, bad = identity_problems(request.form, current_pnr=cur_pnr, patient_guid=guid)
    if bad:
        flash("Inget sparades. " + " ".join(bad), "error")
        return back
    names = list(rj.get("name") or [])
    old = names[0] if names else {}
    before = {"given": " ".join(old.get("given") or []), "family": old.get("family") or "",
              "identifier": cur_pnr, "birthDate": rj.get("birthDate"),
              "gender": rj.get("gender") or "unknown"}
    after = {"given": v["given"], "family": v["family"],
             "identifier": v["personnummer"] or cur_pnr,
             "birthDate": v["birth_date"], "gender": v["gender"]}
    fields = [k for k in before if (before[k] or None) != (after[k] or None)]
    if not fields:
        flash("Inget är ändrat. Inget sparades.", "info")
        return back
    new = {k: x for k, x in old.items() if k != "text"}
    new.update({"use": old.get("use") or "official", "family": v["family"],
                "given": v["given"].split(" ")})
    rj["name"] = [new] + names[1:]
    rj["gender"] = v["gender"]
    if v["birth_date"]:
        rj["birthDate"] = v["birth_date"]
    else:
        rj.pop("birthDate", None)
    if "identifier" in fields:
        # The personnummer goes FIRST: patient_index reads identifier[0].
        rest = [i for i in ids if i.get("system") != pnr.PERSONNUMMER_SYSTEM]
        rj["identifier"] = [{"system": pnr.PERSONNUMMER_SYSTEM,
                             "value": v["personnummer"]}] + rest
    version = update_resource("Patient", patient.resource_id, rj)
    row = log_event("patient.identity_changed", patient_guid=guid, resource_type="Patient",
                    resource_guid=version.guid,
                    detail={"fields": fields, "version": version.version_id})
    row.actor_type = "user"
    row.actor_guid = _uuid_or_none(user.get("user_guid"))
    row.actor_label = user.get("display_name") or user.get("email") or "SU-admin"
    db.session.commit()
    flash("Personuppgifterna är ändrade. Ändringen är loggad och syns på alla listor och kortet.",
          "success")
    return redirect(ret) if ret else back


def _uuid_or_none(v):
    try:
        return uuid.UUID(str(v))
    except (TypeError, ValueError):
        return None


# ── Begärda rättelser — SU only (operator 2026-12-03) ──────
#
# A logged-in patient asks in patientapp for her name, personnummer, birth
# date or sex to be corrected (api/patient_identity_corrections_routes.py).
# Nothing is changed by the request: the SU reads it here, corrects through
# the identity edit above if it is right, and marks it "Klar" or "Avslå",
# optionally with a note the patient sees. Handling is audited with the SU's
# identity, like the edit; the patient's free text never goes into audit.

CORRECTION_FIELD_LABELS = {"name": "Namn", "personnummer": "Personnummer",
                           "birth_date": "Födelsedatum", "gender": "Kön"}
CORRECTION_STATUS_LABELS = {"open": "Öppen", "done": "Klar", "rejected": "Avslagen"}
#: Handled requests shown on the patient page, newest first.
RECENT_HANDLED = 5


def _is_su():
    return bool((getattr(g, "admin_user", None) or {}).get("is_su_admin"))


def _corrections_for(patient_guid):
    from app.models.identity_correction_request import IdentityCorrectionRequest as ICR
    rows = (db.session.query(ICR).filter_by(patient_guid=patient_guid)
            .order_by(ICR.created_at.desc()).all())
    return ([r for r in rows if r.status == "open"]
            + [r for r in rows if r.status != "open"][:RECENT_HANDLED])


def open_correction_count():
    from app.models.identity_correction_request import IdentityCorrectionRequest as ICR
    return db.session.query(ICR).filter_by(status="open").count()


@bp.app_context_processor
def _correction_nav():
    """The nav's "Rättelser (n)" for an SU on an admin page; nothing otherwise.
    Never raises into a page render."""
    try:
        if (request.blueprint == "admin" and _is_su()):
            return {"su_open_corrections": open_correction_count()}
    except Exception:  # noqa: BLE001
        db.session.rollback()
    return {"su_open_corrections": None}


def _refuse_correction(event, patient_guid=None, detail=None):
    log_event(event, patient_guid=patient_guid,
              resource_type="IdentityCorrectionRequest",
              detail={"reason": "not_su_admin", **(detail or {})})
    db.session.commit()
    abort(403)


@bp.route("/identity-corrections")
def identity_corrections():
    """All OPEN requests, oldest first (first come, first handled)."""
    if not _is_su():
        _refuse_correction("patient.identity_correction_list_refused")
    from app.models.identity_correction_request import IdentityCorrectionRequest as ICR
    rows = (db.session.query(ICR, PatientIndex)
            .outerjoin(PatientIndex, PatientIndex.guid == ICR.patient_guid)
            .filter(ICR.status == "open").order_by(ICR.created_at).all())
    return render_template("identity_corrections.html", rows=rows,
                           labels=CORRECTION_FIELD_LABELS)


@bp.route("/identity-corrections/<uuid:req_guid>/handle", methods=["POST"])
def handle_identity_correction(req_guid):
    from app.models.identity_correction_request import (
        IdentityCorrectionRequest as ICR, NOTE_MAX, STATUS_DONE, STATUS_REJECTED)
    row = db.session.get(ICR, req_guid)
    if row is None:
        abort(404)
    user = g.admin_user or {}
    if not user.get("is_su_admin"):
        _refuse_correction("patient.identity_correction_handle_refused",
                           patient_guid=row.patient_guid,
                           detail={"request_guid": str(row.guid)})
    if not _summary_csrf_ok():
        abort(400)
    back = redirect(url_for("admin.patient_detail", guid=row.patient_guid)
                    + "#pd-corrections")
    action = request.form.get("action")
    status = {"done": STATUS_DONE, "rejected": STATUS_REJECTED}.get(action)
    if status is None:
        flash("Välj Klar eller Avslå. Inget sparades.", "error")
        return back
    note = (request.form.get("note") or "").strip()
    if len(note) > NOTE_MAX:
        flash(f"Anteckningen får vara högst {NOTE_MAX} tecken. Inget sparades.", "error")
        return back
    if row.status != "open":
        flash("Begäran är redan behandlad. Inget sparades.", "info")
        return back
    row.status = status
    row.handled_at = datetime.now(timezone.utc)
    row.handled_by_guid = _uuid_or_none(user.get("user_guid"))
    row.handled_by_name = (user.get("display_name") or user.get("email") or "SU-admin")[:255]
    row.handled_note = note or None
    entry = log_event("patient.identity_correction_handled",
                      patient_guid=row.patient_guid,
                      resource_type="IdentityCorrectionRequest", resource_guid=row.guid,
                      detail={"status": status, "fields": list(row.fields or []),
                              "note": bool(note)})
    entry.actor_type = "user"
    entry.actor_guid = row.handled_by_guid
    entry.actor_label = row.handled_by_name
    db.session.commit()
    flash("Begäran är markerad som klar." if status == STATUS_DONE
          else "Begäran är avslagen.", "success")
    return back


# ── Archive / unarchive (#811) ───────────────────────────────
#
# "Do not delete, retain searchability etc but do not list it."
#
# So this sets a timestamp and nothing else. It does NOT touch `is_active`
# (FHIR Patient.active, and already filtered by the cross-service roster
# endpoint sim.pdhc reads), does NOT delete anything, and does NOT change a
# single API response. An archived patient is still returned by
# GET /api/v1/patients/<guid>, still appears in its clinic's roster, still
# carries its blocks and consents. The only thing that changes is whether the
# default admin list shows the row.
#
# That restraint is the point: archiving is a VIEW decision taken by an
# operator tidying a table, and a view decision must not quietly become a
# clinical or an access-control one. Purge is the destructive action and is
# separate, deliberate, and shows its counts first.


def _set_patient_archived(guid, archived: bool):
    """Shared body for archive and unarchive. Returns the patient or aborts."""
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)
    patient.archived_at = datetime.now(timezone.utc) if archived else None
    # Rule 24: full operation log. Hiding a row from a list is still an
    # operator action on a patient record, and "where did that patient go"
    # has to be answerable from the audit log rather than from guesswork.
    #
    # log_event() BEFORE the commit, and ONE commit for both. `log_event` does
    # `add` + `flush` and deliberately does not commit -- it leaves that to the
    # caller, which is how all 32 call sites in this service work. Committing
    # the patient change first and logging after looks equivalent and is not:
    # the audit row is then flushed into a transaction nobody commits and is
    # discarded when the request ends. Found in production, where the archive
    # landed and the audit entry did not, after the SQLite test suite passed --
    # the test fixture's session keeps a flushed-but-uncommitted row visible to
    # the next query, so the assertion succeeded against a row that would never
    # exist. One commit also makes the state change and its audit record
    # atomic, which is the behaviour Rule 24 actually wants.
    log_event(
        "patient_archive" if archived else "patient_unarchive",
        patient_guid=patient.guid,
        resource_type="Patient",
        resource_guid=patient.guid,
        detail={"archived_at": (patient.archived_at.isoformat()
                                if patient.archived_at else None)},
    )
    db.session.commit()
    return patient


def _back_to_patients():
    """Return to the list the operator was looking at, not to its default.

    Archiving from a filtered or sorted view and landing back on page one of
    the default order loses the operator's place, which makes archiving a
    handful of rows needlessly tedious.
    """
    args = {k: v for k, v in request.form.items()
            if k in ("q", "sort", "dir", "archived", "batch") and v}
    return redirect(url_for("admin.patients", **args))


@bp.route("/patients/<uuid:guid>/archive", methods=["POST"])
def archive_patient(guid):
    """Hide a patient from the default admin list. Not a delete."""
    patient = _set_patient_archived(guid, True)
    flash(f"Archived {patient.family_name or ''}, {patient.given_name or ''} "
          f"— still searchable and still returned by the API.", "success")
    return _back_to_patients()


@bp.route("/patients/<uuid:guid>/unarchive", methods=["POST"])
def unarchive_patient(guid):
    """Put a patient back in the default list."""
    patient = _set_patient_archived(guid, False)
    flash(f"Restored {patient.family_name or ''}, "
          f"{patient.given_name or ''} to the list.", "success")
    return _back_to_patients()


# ── Byt klinik (2026-11-19) ─────────────────────────────────
#
# One button that ENDS the patient's open assignment to one clinic and OPENS
# one to another, in a single transaction. Both halves go through
# patient_assignment (end/assign), so the audit rows, the may_change rule and
# the patient_state rebuild are the same as the #900 API's. A refusal of
# either half rolls back both: a patient is never left with no clinic, or
# with two, because the second step failed.

@bp.route("/patients/<uuid:guid>/move-clinic", methods=["POST"])
def move_patient_clinic(guid):
    """Move a patient from one clinic to another (ends old, opens new)."""
    from app.models.clinic import Clinic
    from app.services import patient_assignment as pa
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)
    back = redirect(url_for("admin.patient_detail", guid=guid))
    try:
        frm = uuid.UUID(request.form.get("from_clinic_guid", ""))
        to = uuid.UUID(request.form.get("to_clinic_guid", ""))
    except ValueError:
        flash("Välj både nuvarande och ny klinik.", "error")
        return back
    if frm == to:
        flash("Patienten är redan kopplad till den kliniken.", "error")
        return back
    target = db.session.get(Clinic, to)
    if target is None or not target.is_active:
        flash("Den nya kliniken finns inte eller är inaktiv.", "error")
        return back
    try:
        pa.end(guid, frm)
        pa.assign(guid, to)
    except (pa.NotPermitted, pa.AlreadyAssigned, pa.NotAssigned,
            pa.ImpossibleInterval) as e:
        db.session.rollback()
        flash(f"Kliniken byttes inte: {e}", "error")
        return back
    db.session.commit()
    flash(f"Patienten är flyttad till {target.name}. Personal på den tidigare "
          f"kliniken har inte längre spärr-, samtyckes- eller vårdåtkomst.",
          "success")
    return back


@bp.route("/patients/<uuid:guid>/create-card", methods=["POST"])
def create_card(guid):
    """Create an IPS card for a patient."""
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)

    title = request.form.get("title", "").strip() or "International Patient Summary"
    mode = request.form.get("mode", "full")

    card = IpsCard(
        patient_guid=patient.guid,
        title=title,
        mode=mode,
    )
    db.session.add(card)
    db.session.commit()
    flash(f"IPS Card created: {title} ({mode})", "success")
    return redirect(url_for("admin.patient_detail", guid=guid))


@bp.route("/patients/<uuid:guid>/create-snapshot/<uuid:card_guid>", methods=["POST"])
def create_snapshot(guid, card_guid):
    """Generate a snapshot for an IPS card."""
    patient = db.session.get(PatientIndex, guid)
    card = db.session.query(IpsCard).filter_by(guid=card_guid).first()
    if not patient or not card:
        abort(404)

    now = datetime.now(timezone.utc)
    bundle = generate_ips_bundle(patient, mode=card.mode, composition_date=now)

    snapshot = IpsSnapshot(
        card_guid=card.guid,
        bundle_json=bundle,
        composition_date=now,
        mode=card.mode,
        resource_count=len(bundle.get("entry", [])),
    )
    db.session.add(snapshot)
    db.session.commit()
    flash(f"Snapshot generated with {snapshot.resource_count} entries.", "success")
    return redirect(url_for("admin.patient_detail", guid=guid))


@bp.route("/patients/<uuid:guid>/push-snapshot", methods=["POST"])
def push_snapshot(guid):
    """Create a push job for a snapshot."""
    snapshot_guid = request.form.get("snapshot_guid", "")
    destination_guid = request.form.get("destination_guid", "")

    snapshot = db.session.query(IpsSnapshot).filter_by(guid=snapshot_guid).first()
    dest = db.session.query(PushDestination).filter_by(guid=destination_guid, is_active=True).first()

    if not snapshot or not dest:
        flash("Snapshot or destination not found.", "error")
        return redirect(url_for("admin.patient_detail", guid=guid))

    job = PushJob(
        snapshot_guid=snapshot.guid,
        destination_guid=dest.guid,
    )
    db.session.add(job)
    db.session.commit()
    flash(f"Push job queued to {dest.name}.", "success")
    return redirect(url_for("admin.patient_detail", guid=guid))


# ── Push Monitor ─────────────────────────────────────────────

@bp.route("/push")
def push_monitor():
    """Push monitor — destinations, jobs, statuses."""
    status_filter = request.args.get("status", "").strip()

    destinations = db.session.query(PushDestination).order_by(
        PushDestination.name
    ).all()
    for d in destinations:
        d.job_count = db.session.query(PushJob).filter_by(
            destination_guid=d.guid
        ).count()

    job_query = db.session.query(PushJob).order_by(PushJob.created_at.desc())
    if status_filter:
        job_query = job_query.filter_by(status=status_filter)
    jobs = job_query.limit(100).all()

    stats = {
        "queued": db.session.query(PushJob).filter_by(status="queued").count(),
        "in_progress": db.session.query(PushJob).filter_by(status="in_progress").count(),
        "completed": db.session.query(PushJob).filter_by(status="completed").count(),
        "failed": db.session.query(PushJob).filter_by(status="failed").count(),
    }

    return render_template(
        "push_monitor.html",
        destinations=destinations,
        jobs=jobs,
        stats=stats,
        status_filter=status_filter,
    )


@bp.route("/push/create-destination", methods=["POST"])
def create_destination():
    """Create a push destination from admin UI."""
    name = request.form.get("name", "").strip()
    dest_type = request.form.get("destination_type", "fhir").strip()
    endpoint = request.form.get("endpoint_url", "").strip()

    if not name or not endpoint:
        flash("Name and endpoint URL are required.", "error")
        return redirect(url_for("admin.push_monitor"))

    dest = PushDestination(
        name=name,
        destination_type=dest_type,
        endpoint_url=endpoint,
        auth_method=request.form.get("auth_method", "").strip() or None,
    )
    db.session.add(dest)
    db.session.commit()
    flash(f"Destination created: {name}", "success")
    return redirect(url_for("admin.push_monitor"))


# ── SSO Organisation Sync ─────────────────────────────────────

def _sync_sso_organisations():
    """Fetch organisations from SSO and upsert into local Clinic table.
    Returns list of local Clinic objects."""
    sso_orgs = []
    try:
        base_url = current_app.config.get("OAUTH_BASE_URL", "https://sso.pdhc.se")
        resp = httpx.get(f"{base_url}/api/public/organisations", timeout=10.0)
        if resp.status_code == 200:
            sso_orgs = resp.json()
    except httpx.RequestError:
        logger.warning("Could not reach SSO for organisations")

    # Upsert into local Clinic table
    for org in sso_orgs:
        org_guid = org.get("organisation_guid") or org.get("guid", "")
        name = org.get("name", "Unknown")
        if not org_guid:
            continue

        clinic = db.session.query(Clinic).filter_by(organisation_guid=org_guid).first()
        if clinic:
            if clinic.name != name:
                clinic.name = name
        else:
            clinic = Clinic(
                organisation_guid=org_guid,
                name=name,
                identifier=org_guid,
                is_active=True,
            )
            db.session.add(clinic)

    if sso_orgs:
        db.session.commit()

    # Return all active clinics (includes any that were added manually)
    return db.session.query(Clinic).filter_by(is_active=True).order_by(Clinic.name).all()


# ── Mock Data Generator ──────────────────────────────────────

# Combinatorial Swedish name pool — 40 family × (30 male + 30 female)
# = 2400 unique (family, given) combinations. The mock-data endpoint
# samples without replacement up to its cap (150) so every generated
# patient has a unique name within a single batch.





# #793: _CONDITIONS, _MEDICATIONS and _ALLERGIES were removed from here. The
# three euIPS REQUIRED sections are generated by
# app/services/euips_required.py, which owns those vocabularies now — the
# lists here had no remaining reader.
#
# Keeping two copies was not harmless. They DISAGREED: this file labelled
# SNOMED 91936005 as "Peanuts", while the surviving list labels it "Allergy to
# penicillin". One of those is wrong, and nothing would have caught it. The
# codes across this reform are flagged CODES_VERIFIED = False in
# euips_sections.py for exactly this reason, and this discrepancy is recorded
# as a specific item to settle when the terminology is verified against the
# IPS implementation guide — the codes belong to plan.pdhc and termbank.pdhc,
# not here.

# #794: _IMMUNIZATIONS, _PROCEDURES and _DIAGNOSTIC_REPORTS were removed from
# here. Those three recommended sections are generated by
# app/services/euips_recommended.py now, which owns the vocabularies, and the
# lists here had no remaining reader.
#
# Unlike the #793 removal, these did NOT contradict the surviving lists --
# every shared code carried a compatible display. One redundancy was dropped:
# this file listed BOTH LOINC 58410-2 "Complete blood count" and 11502-2 "Full
# blood count", two codes for the same concept, which would have made a cohort
# look as though it contained two different tests.
#
# _OBSERVATIONS stays: vital signs are an OPTIONAL section and #795 owns them.

# #795: `_mock_patient_resources` and `_OBSERVATIONS` are gone. Every euIPS
# section is now generated by a dedicated service module, in obligation order:
#
#   euips_required.py     the three REQUIRED sections    (#793)
#   euips_recommended.py  the four RECOMMENDED sections  (#794)
#   euips_optional.py     the seven OPTIONAL sections    (#795)
#
# Vital signs were the last thing left in the old helper. They moved because
# seven euIPS sections map to `Observation` and are told apart by `category` --
# the old helper emitted no category at all, so its observations were
# attributable to no section. See euips_sections.section_matches.


@bp.route("/mock-data/purge", methods=["POST"])
def purge_mock_batch():
    """#797 — delete a whole generation batch.

    Destructive, so the batch guid must be given explicitly: there is no
    "purge the last one" or "purge all", because either would make a mistake
    cheap to commit and expensive to notice. The patients page shows each
    batch's counts first, which is the same compare-then-write shape the
    deploy scripts use.
    """
    batch_guid = (request.form.get("batch_guid") or "").strip()
    removed = euips_batch.purge_batch(batch_guid)
    if removed is None:
        flash(f"No generation batch {batch_guid!r} — nothing was deleted.",
              "error")
    else:
        flash(
            f"Purged batch {removed['batch_guid']}: "
            f"{removed['patients']} patients, "
            f"{removed['clinical_resources']} clinical resources, "
            f"{removed['patient_resources']} Patient resources, "
            f"{removed['clinic_assignments']} clinic assignments.",
            "success")
    return redirect(url_for("admin.patients"))


@bp.route("/mock-data", methods=["POST"])
def generate_mock_data():
    """Generate mock patients for a chosen organisation.

    Two modes:
    - Default: full IPS — Patient + clinical resources + IPS card + snapshot.
    - `skip_clinical=on`: just Patient + PatientClinicAssignment. Used
      when sim.pdhc (or another generator) will provide the clinical
      data downstream — avoids polluting cdr_6 with two sources of
      truth for the same patient's observations.

    Cap is 150 to match sim.pdhc's typical cohort smoke runs.
    """
    # #793 et al: the generation logic now lives in
    # app/services/mock_generator.py. It was inline here, reading
    # `request.form` and reporting through `flash()`, which made a browser
    # with an SSO session the ONLY way to generate patients — unusable from a
    # CLI or a verification script, which is exactly what rebuilding the
    # cohort needed. This route is now one caller of two; the web flow is
    # unchanged.
    from app.services import mock_generator

    clinic_guid = request.form.get("clinic_guid", "")
    count = int(request.form.get("count", "4"))
    skip_clinical = request.form.get("skip_clinical", "").lower() in {
        "on", "1", "true"}

    # #812: an AGE range, not birth years. Blank means the default span.
    try:
        r = mock_generator.generate(
            clinic_guid, count=count, skip_clinical=skip_clinical,
            age_min=request.form.get("age_min") or None,
            age_max=request.form.get("age_max") or None)
    except mock_generator.AgeRangeError as exc:
        # Surfaced, not clamped. A cohort generated for the wrong ages looks
        # exactly like one generated for the right ages, so there is no later
        # symptom to catch it.
        flash(f"Age range rejected: {exc}. No patients were created.", "error")
        return redirect(url_for("admin.patients"))

    detail = ("required sections only (skip_clinical)" if r["skip_clinical"]
              else "full euIPS section set")
    flash(
        f"Generated {r['created']} patients for {r['clinic_name']}, "
        f"ages {r['age_min']}\u2013{r['age_max']} — {detail}. "
        f"{r['conformant']}/{r['created']} carry all three euIPS required "
        f"sections (allergies, problems, medications) either as content or as "
        f"an explicit 'none known' statement. "
        f"{r['resources']} clinical resources. "
        f"Batch {r['batch_guid']} — inspectable and purgeable below.",
        "success" if r["conformant"] == r["created"] else "warning",
    )
    # #812: back to the patient list, where the batch can be Inspected —
    # the dashboard shows counts, not the cohort that was just created.
    return redirect(url_for("admin.patients"))


# ── Documentation Routes ─────────────────────────────────────


def _now_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _get_capability_statement():
    """Get the current CapabilityStatement (from DB or default)."""
    from app.models.capability_statement import CapabilityStatement
    cs = db.session.query(CapabilityStatement).filter_by(is_current=True).first()
    if cs:
        return cs.resource_json
    from app.fhir.fhir_routes import _default_capability_statement
    return _default_capability_statement()


def _downloadable(html_content, filename):
    """Wrap rendered HTML in a download response."""
    response = make_response(html_content)
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@bp.route("/docs")
def docs_index():
    """Documentation index page."""
    return render_template("docs_index.html")


@bp.route("/docs/api")
def docs_api():
    """API endpoint reference."""
    return render_template("docs_api.html", generated=_now_str())


@bp.route("/docs/api/download")
def docs_api_download():
    """Download API reference as standalone HTML."""
    html = render_template("docs_api.html", generated=_now_str())
    return _downloadable(html, "ips_api_reference.html")


@bp.route("/docs/capability")
def docs_capability():
    """FHIR CapabilityStatement viewer."""
    cs = _get_capability_statement()
    cs_json = json.dumps(cs, indent=2)
    return render_template("docs_capability.html", cs=cs, cs_json=cs_json)


@bp.route("/docs/capability/download")
def docs_capability_download():
    """Download Capability Statement as standalone HTML."""
    cs = _get_capability_statement()
    cs_json = json.dumps(cs, indent=2)
    html = render_template("docs_capability.html", cs=cs, cs_json=cs_json)
    return _downloadable(html, "ips_capability_statement.html")


@bp.route("/docs/manual")
def docs_manual():
    """Operator manual."""
    return render_template("docs_manual.html", generated=_now_str())


@bp.route("/docs/manual/download")
def docs_manual_download():
    """Download operator manual as standalone HTML."""
    html = render_template("docs_manual.html", generated=_now_str())
    return _downloadable(html, "ips_operator_manual.html")


@bp.route("/docs/technical")
def docs_technical():
    """Technical documentation."""
    return render_template("docs_technical.html", generated=_now_str())


@bp.route("/docs/technical/download")
def docs_technical_download():
    """Download technical docs as standalone HTML."""
    html = render_template("docs_technical.html", generated=_now_str())
    return _downloadable(html, "ips_technical_documentation.html")


# ── "Ändra patientsammanfattning" (operator 2026-12-02) ──────────────────
#
# "Lägg in en knapp på Patientsammanfattning (ändra) som tar en till eps för
#  ändring av olika poster i sammanfattningen. Och tillbaka."
#
# Each kind of entry is changed where it LIVES, so the summary stays a
# representation of one source:
#   * every non-measurement section of the card -- Varningar (Flag),
#     Allergier (AllergyIntolerance), Läkemedel (MedicationStatement),
#     Vaccinationer (Immunization), Åtgärder (Procedure), Implantat och
#     hjälpmedel (DeviceUsage) -> written here, into the CDR
#     (cdr_alert_write), every change a logged version naming its author by
#     name AND guid; eps re-derives (operator 2026-12-02, second request);
#   * diagnoses -> icd11.pdhc (it codes them into the CDR); a link;
#   * Resultat and Vitalparametrar are measurements that arrive via care
#     orders: shown read-only.
# "Tillbaka" returns to the page that sent you (dashboard), but only to an
# origin in SUMMARY_RETURN_ORIGINS -- never an open redirect.

SUMMARY_RETURN_ORIGINS = ("https://dashboard.pdhc.se", "https://record.pdhc.se")
EDIT_ROLES = frozenset({"doctor", "nurse"})
_SUMMARY_TYPES = ("Flag", "AllergyIntolerance", "MedicationStatement", "Immunization",
                  "Procedure", "DeviceUsage")
#: (resource type, card section title, name label, name placeholder, code label,
#:  date label) per editable section, in the card's order.
_SUMMARY_SECTIONS = (
    ("Flag", "Varningar", "Text", "t.ex. Bärare av MRSA", "SNOMED CT-kod", "Från"),
    ("AllergyIntolerance", "Allergier och intoleranser", "Ämne", "t.ex. Penicillin",
     "SNOMED CT-kod", "Debut"),
    ("MedicationStatement", "Läkemedel", "Läkemedel", "t.ex. Waran 2,5 mg", "ATC-kod", "Insatt"),
    ("Immunization", "Vaccinationer", "Vaccin", "t.ex. Stelkramp", "ATC-kod", "Datum"),
    ("Procedure", "Åtgärder", "Åtgärd", "t.ex. Pacemakerinläggning", "SNOMED CT-kod", "Datum"),
    ("DeviceUsage", "Implantat och hjälpmedel", "Implantat/hjälpmedel", "t.ex. Pacemaker",
     "SNOMED CT-kod", "Från"),
)
_SV_ALERT_CAT = {"food": "föda", "medication": "läkemedel", "environment": "miljö",
                 "biologic": "biologiskt"}
_SV_CRIT = {"low": "låg", "high": "hög", "unable-to-assess": "kan ej bedömas"}
_SV_FLAG_CAT = {"clinical": "klinisk", "safety": "säkerhet", "behavioral": "beteende",
                "contact": "kontakt", "drug": "läkemedel", "diet": "kost"}


def safe_return_url(value):
    """`value` if it is an https URL on an allowed origin, else None."""
    from urllib.parse import urlsplit
    v = (value or "").strip()
    try:
        u = urlsplit(v)
    except ValueError:
        return None
    if u.scheme != "https" or not u.netloc or "\\" in v or u.username or u.password:
        return None
    allowed = current_app.config.get("SUMMARY_RETURN_ORIGINS") or SUMMARY_RETURN_ORIGINS
    return v if f"{u.scheme}://{u.netloc}".lower() in {o.lower() for o in allowed} else None


def patient_care_unit(guid):
    """The patient's care unit (active assignment's clinic organisation), or None."""
    row = (PatientClinicAssignment.active_only(
               db.session.query(Clinic.organisation_guid)
               .join(PatientClinicAssignment, PatientClinicAssignment.clinic_guid == Clinic.guid)
               .filter(PatientClinicAssignment.patient_guid == guid))
           .order_by(PatientClinicAssignment.assigned_at.desc()).first())
    return (str(row[0]).strip().lower() if row and row[0] else None)


def summary_edit_decision(sso_user, unit):
    """(may_write, role, reason). SU anywhere; else a doctor/nurse affiliated
    to the patient's care unit (Rule 24). Pure, so it is tested on its own."""
    sso_user = sso_user or {}
    if sso_user.get("is_su_admin"):
        return True, "admin", None
    if not unit:
        return False, None, "Patienten har ingen vårdenhet i eps."
    if "affiliations" not in sso_user:
        return False, None, "Logga ut och in igen, så att dina vårdenheter följer med."
    for a in sso_user.get("affiliations") or []:
        if (str(a.get("care_unit_guid") or "").lower() == unit
                and str(a.get("role") or "").lower() in EDIT_ROLES):
            return True, str(a.get("role")).lower(), None
    return False, None, "Du är inte läkare eller sjuksköterska vid patientens vårdenhet."


def _summary_csrf():
    import secrets
    tok = session.get("summary_csrf")
    if not tok:
        tok = session["summary_csrf"] = secrets.token_urlsafe(24)
    return tok


def _summary_csrf_ok():
    import hmac
    a, b = session.get("summary_csrf") or "", request.form.get("csrf") or ""
    return bool(a) and hmac.compare_digest(a, b)


def _period_text(start, end):
    a, b = (start or "")[:10], (end or "")[:10]
    return f"{a}–{b}" if b else (f"från {a}" if a else "")


def _summary_detail(rtype, rj):
    """One short Swedish line describing the entry beyond its name."""
    if rtype == "AllergyIntolerance":
        return ", ".join(x for x in (
            ", ".join(_SV_ALERT_CAT.get(c, c) for c in rj.get("category") or []),
            ("kritikalitet " + _SV_CRIT.get(rj.get("criticality"), rj.get("criticality")))
            if rj.get("criticality") else "") if x)
    if rtype == "Flag":
        cats = [c.get("code") for cc in rj.get("category") or [] for c in cc.get("coding") or []]
        return ", ".join(_SV_FLAG_CAT.get(c, c) for c in cats if c)
    if rtype == "MedicationStatement":
        p = rj.get("effectivePeriod") or {}
        dose = "; ".join(d.get("text") for d in rj.get("dosage") or [] if d.get("text"))
        return ", ".join(x for x in (dose, _period_text(p.get("start") or rj.get("effectiveDateTime"),
                                                        p.get("end"))) if x)
    if rtype == "DeviceUsage":
        p = rj.get("timingPeriod") or {}
        return _period_text(p.get("start") or rj.get("timingDateTime"), p.get("end"))
    return (rj.get("occurrenceDateTime") or "")[:10]


def _alert_rows(guid):
    """EPS rows of the editable types split into (from the CDR, editable) and
    (not backed by a CDR row)."""
    from app.services import cdr_alert_sync as sync
    from app.services import cdr_alert_write as w
    from app.services.euips_summary import entry
    backed, other = [], []
    rows = db.session.query(FhirResource).filter(
        FhirResource.patient_guid == guid, FhirResource.status == "active",
        FhirResource.resource_type.in_(_SUMMARY_TYPES)).all()
    for r in rows:
        rj = r.resource_json or {}
        ident = next((i for i in rj.get("identifier") or []
                      if i.get("system") == sync.cdr_system(r.resource_type)), None)
        e = entry(r)
        e["display"] = e["display"] or (rj.get("code") or {}).get("text") or "—"
        e["cdr_guid"] = ident.get("value") if ident else None
        e["detail"] = _summary_detail(r.resource_type, rj)
        e["open"] = w.is_open(r.resource_type, rj)
        e["error"] = (e.get("status") or "") == "entered-in-error"
        (backed if e["cdr_guid"] else other).append(e)
    key = lambda e: (not e["open"], e["display"].lower())  # noqa: E731
    return sorted(backed, key=key), sorted(other, key=key)


def _measurement_sections(guid):
    """Resultat and Vitalparametrar, read-only: measurements arrive via care
    orders, not this page. Classified by the summary's own section rules."""
    from app.services.euips_summary import compose
    rows = db.session.query(FhirResource).filter(
        FhirResource.patient_guid == guid, FhirResource.status == "active",
        FhirResource.resource_type.in_(("Observation", "DiagnosticReport"))).all()
    by_key = {s["key"]: s for s in compose(rows)}
    out = []
    for key, title in (("diagnostic_results", "Resultat"), ("vital_signs", "Vitalparametrar")):
        items = [e for e in (by_key.get(key) or {}).get("entries") or []
                 if (e.get("status") or "") != "entered-in-error"]
        out.append((title, sorted(items, key=lambda e: e.get("date") or "", reverse=True)[:20]))
    return out


@bp.route("/patients/<uuid:guid>/sammanfattning")
def summary_edit(guid):
    from app.services import cdr_alert_write as w
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)
    ret = safe_return_url(request.args.get("return"))
    unit = patient_care_unit(guid)
    may, _role, why = summary_edit_decision(g.admin_user, unit)
    backed, other = _alert_rows(guid)
    icd11 = (current_app.config.get("ICD11_PUBLIC_URL") or "https://icd11.pdhc.se").rstrip("/")
    log_event("summary_edit.viewed", patient_guid=guid,
              detail={"may_write": may, "configured": w.is_configured()})
    db.session.commit()
    return render_template(
        "summary_edit.html", patient=patient, ret=ret, may=may, why=why,
        configured=w.is_configured(), backed=backed, other=other,
        sections=_measurement_sections(guid), edit_sections=_SUMMARY_SECTIONS,
        end_kind=w.END_KIND, csrf=_summary_csrf(),
        icd11_url=f"{icd11}/patient?patient={patient.guid}",
        alert_cats=_SV_ALERT_CAT, crits=_SV_CRIT, flag_cats=_SV_FLAG_CAT)


@bp.route("/patients/<uuid:guid>/sammanfattning/uppmarksamhet", methods=["POST"])
def summary_edit_alert(guid):
    from app.services import cdr_alert_write as w
    patient = db.session.get(PatientIndex, guid)
    if not patient:
        abort(404)
    ret = safe_return_url(request.form.get("return"))
    back = redirect(url_for("admin.summary_edit", guid=guid, **({"return": ret} if ret else {})))
    if not _summary_csrf_ok():
        abort(400, "Formuläret har gått ut. Ladda om sidan.")
    unit = patient_care_unit(guid)
    may, role, why = summary_edit_decision(g.admin_user, unit)
    if not may:
        log_event("summary_edit.refused", patient_guid=guid, detail={"reason": why})
        db.session.commit()
        abort(403, why)
    if not unit:
        flash("Patienten har ingen vårdenhet i eps; inget sparades.", "error")
        return back
    user = g.admin_user or {}
    rtype = request.form.get("resource_type")
    action = request.form.get("action")
    if rtype not in _SUMMARY_TYPES or action not in ("create", "end"):
        abort(400)
    pg = str(patient.guid)
    f = request.form
    try:
        if action == "create":
            # Operator 2026-12-02: every entry names its author, name AND guid.
            who = w.author_of(user)
            text, code, day = f.get("text", ""), f.get("code", ""), f.get("date", "")
            if rtype == "AllergyIntolerance":
                body = w.allergy_body(pg, text=text, category=f.get("category", ""),
                                      criticality=f.get("criticality", ""), recorder=who,
                                      code=code, onset=day or None)
            elif rtype == "Flag":
                body = w.flag_body(pg, text=text, category=f.get("category", ""), author=who,
                                   code=code, start=day or None)
            elif rtype == "MedicationStatement":
                body = w.medication_body(pg, text=text, author=who, code=code, start=day,
                                         dosage=f.get("dosage", ""))
            elif rtype == "Immunization":
                body = w.immunization_body(pg, text=text, author=who, code=code, when=day)
            elif rtype == "Procedure":
                body = w.procedure_body(pg, text=text, author=who, code=code, when=day)
            else:
                body = w.device_body(pg, text=text, author=who, code=code, start=day)
            cdr_guid = etag = None
        else:
            cdr_guid = request.form.get("cdr_guid") or ""
            uuid.UUID(cdr_guid)
            cur, etag = w.current_version(rtype, cdr_guid)
            if (cur.get("subject") or cur.get("patient") or {}).get("reference") not in (
                    f"Patient/{pg}",):
                abort(400)
            # Operator 2026-12-02: the version that ends it names WHO ended it.
            body = w.ended(rtype, cur, by=w.author_of(user))
        counts = w.write(rtype, body, patient_guid=pg, operator_guid=user.get("user_guid") or "",
                         role=role, patient_unit=unit, cdr_guid=cdr_guid, etag=etag)
    except HTTPException:
        raise
    except ValueError as exc:
        flash(f"Inget sparades: {exc}.", "error")
        return back
    except w.NotConfigured:
        flash("Skrivning till CDR är inte konfigurerad i eps; inget sparades.", "error")
        return back
    except w.Refused as exc:
        flash(f"CDR nekade ändringen ({exc.status}): {exc}", "error")
        return back
    except (w.Unavailable, Exception) as exc:  # noqa: BLE001
        logger.warning("summary edit failed: %s", exc)
        flash("CDR kunde inte nås; inget sparades.", "error")
        return back
    log_event("summary_edit.saved", patient_guid=guid, resource_type=rtype,
              detail={"action": action, "cdr_guid": cdr_guid, "sync": counts})
    db.session.commit()
    flash("Sparat i CDR. Sammanfattningen och patientkortet är uppdaterade."
          if action == "create" else
          ("Markerad som felregistrerad i CDR. Sammanfattningen är uppdaterad."
           if w.END_KIND.get(rtype) == "error"
           else "Avslutad i CDR. Sammanfattningen är uppdaterad."), "success")
    return back
