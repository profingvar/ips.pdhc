"""Patient-managed next-of-kin grants — EPS C3 (#889).

The patient's own surface for granting, listing and revoking a proxy
privilege, plus the one narrow route a proxy may use on itself.

WHO MAY DO WHAT, ratified by the operator in EPS A3 (#879) and enforced
through ``care_access_policy.proxy_mutation_allowed`` rather than by
ad-hoc checks here:

    both parties may REDUCE access; only the patient may INCREASE it

So ``POST ""`` (create) and the patient's revoke sit behind
``require_patient``. The proxy's own revoke sits behind
``require_proxy_self``, a deliberately narrow decorator that admits a
relative for exactly this one act and gives no access to the patient
surface. That is EPS A3's fourth clause: somebody who no longer wishes
to hold access to another person's record must be able to put it down
without asking the patient to act.

Why this is not simply an exception in ``require_patient_or_proxy``: that
decorator refuses every non-safe method centrally, on purpose, because
ten of the seventeen routes behind the patient identity are POST and
they are the spärr and consent controls. Punching a method exception
through it would reopen exactly the hole it exists to close. A separate
route with a separate decorator cannot widen that surface by accident.
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from uuid import UUID

from flask import Blueprint, current_app, g, jsonify, request

from app.models.base import db, utcnow
from app.models.patient_index import PatientIndex
from app.models.patient_proxy_grant import (
    PatientProxyGrant, PROXY_SCOPES, PROXY_GRANTED_VIA,
    SCOPE_READ_AS_PATIENT, ENDED_BY_PATIENT, ENDED_BY_PROXY,
)
from app.models.patient_proxy_invite import (
    PatientProxyInvite, STATUS_REDEEMED, STATUS_REVOKED,
)
from app.services.auth_service import (
    require_patient, require_proxy_self, require_auth, require_scope,
    SCOPE_PATIENTS_PROXY_ADMIN,
)
from app.services.care_access_policy import proxy_mutation_allowed

bp = Blueprint(
    "patient_proxy_api", __name__,
    url_prefix="/api/v1/patient/proxy-grants",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bad(message, code=400, extra=None):
    body = {"error": message}
    if extra:
        body.update(extra)
    return jsonify(body), code


def _patient_or_404(patient_guid):
    try:
        guid_obj = UUID(str(patient_guid))
    except (ValueError, TypeError):
        return None
    return db.session.query(PatientIndex).filter_by(guid=guid_obj).first()


def _parse_dt(raw, field):
    """Parse an ISO-8601 instant, or return (None, error_response)."""
    if raw in (None, ""):
        return None, None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")), None
    except (ValueError, TypeError):
        return None, _bad(f"{field} must be an ISO-8601 instant")


def _proxy_audit(event_type, *, grant, actor_guid, actor_type,
                 detail_extra=None):
    base = {
        "mechanism": "patient_proxy",
        "grant_guid": str(grant.guid),
        "proxy_user_guid": str(grant.proxy_user_guid),
    }
    if detail_extra:
        base.update(detail_extra)

    from app.models.audit_log import AuditLog
    entry = AuditLog(
        actor_guid=UUID(str(actor_guid)) if actor_guid else None,
        actor_type=actor_type,
        actor_label=f"{actor_type}:{actor_guid}",
        patient_guid=UUID(str(grant.patient_guid)),
        event_type=event_type,
        resource_type="PatientProxyGrant",
        resource_guid=grant.guid,
        request_path=request.path,
        request_method=request.method,
        ip_address=request.remote_addr,
        session_id=(
            g.access_blob.get("session_id")
            if isinstance(getattr(g, "access_blob", None), dict)
            else None
        ),
        detail=base,
    )
    db.session.add(entry)
    db.session.flush()
    return entry


# ---------------------------------------------------------------------------
# GET — the patient lists their own grants
# ---------------------------------------------------------------------------

@bp.route("", methods=["GET"])
@require_patient
def list_own_grants():
    patient = _patient_or_404(g.patient_guid)
    if patient is None:
        return _bad("Patient record not found in IPS", 404)

    active_only = request.args.get("active", "false").lower() in (
        "1", "true", "yes",
    )
    rows = (
        PatientProxyGrant.query
        .filter(PatientProxyGrant.patient_guid == patient.guid)
        .order_by(PatientProxyGrant.granted_at.desc())
        .all()
    )
    if active_only:
        rows = [r for r in rows if r.is_active()]
    return jsonify({
        "patient_guid": str(patient.guid),
        "count": len(rows),
        "grants": [r.to_dict() for r in rows],
    }), 200


# ---------------------------------------------------------------------------
# POST — the patient grants a privilege. ONLY the patient (A3).
# ---------------------------------------------------------------------------

@bp.route("", methods=["POST"])
@require_patient
def create_grant():
    if not proxy_mutation_allowed(actor_role="patient", mutation="create"):
        # Unreachable via require_patient today; asserted so that the
        # policy stays the authority even if the decorator changes.
        return _bad("Only the patient may create a proxy grant", 403)

    patient = _patient_or_404(g.patient_guid)
    if patient is None:
        return _bad("Patient record not found in IPS", 404)

    data = request.get_json(silent=True) or {}

    raw_proxy = (data.get("proxy_user_guid") or "").strip()
    if not raw_proxy:
        return _bad("proxy_user_guid is required")
    try:
        proxy_guid = UUID(raw_proxy)
    except (ValueError, TypeError):
        return _bad("proxy_user_guid must be a GUID")

    scope = (data.get("scope") or SCOPE_READ_AS_PATIENT).strip()
    if scope not in PROXY_SCOPES:
        return _bad(
            "scope must be one of: " + ", ".join(PROXY_SCOPES),
            extra={"allowed_scopes": list(PROXY_SCOPES)},
        )

    granted_via = (data.get("granted_via") or "portal").strip()
    if granted_via not in PROXY_GRANTED_VIA:
        return _bad("granted_via must be one of: " + ", ".join(PROXY_GRANTED_VIA))

    valid_from, err = _parse_dt(data.get("valid_from"), "valid_from")
    if err:
        return err
    valid_to, err = _parse_dt(data.get("valid_to"), "valid_to")
    if err:
        return err
    if valid_from and valid_to and valid_to <= valid_from:
        return _bad("valid_to must be after valid_from")

    # "Only one ACTIVE grant per (patient, proxy)" — enforced here and
    # not by a database UNIQUE, because a UNIQUE over the pair would
    # make revocation terminal for that pair for ever (#891).
    existing = (
        PatientProxyGrant.query
        .filter(
            PatientProxyGrant.patient_guid == patient.guid,
            PatientProxyGrant.proxy_user_guid == proxy_guid,
        )
        .all()
    )
    if any(r.is_active() for r in existing):
        return _bad(
            "An active grant already exists for this person; revoke it "
            "before granting again", 409,
        )

    grant = PatientProxyGrant(
        patient_guid=patient.guid,
        proxy_user_guid=proxy_guid,
        proxy_label=(data.get("proxy_label") or None),
        scope=scope,
        valid_from=valid_from or utcnow(),
        valid_to=valid_to,
        granted_by_user_guid=UUID(str(g.patient_guid)),
        granted_via=granted_via,
        granted_note=(data.get("granted_note") or None),
    )
    db.session.add(grant)
    db.session.flush()
    _proxy_audit(
        "proxy_grant_created", grant=grant,
        actor_guid=g.patient_guid, actor_type="patient",
        detail_extra={"scope": scope, "granted_via": granted_via},
    )
    db.session.commit()
    return jsonify(grant.to_dict()), 201


# ---------------------------------------------------------------------------
# POST revoke — the PATIENT ends a grant.
# ---------------------------------------------------------------------------

@bp.route("/<grant_guid>/revoke", methods=["POST"])
@require_patient
def revoke_grant(grant_guid):
    if not proxy_mutation_allowed(actor_role="patient", mutation="revoke"):
        return _bad("Not permitted", 403)

    try:
        guid_obj = UUID(str(grant_guid))
    except (ValueError, TypeError):
        return _bad("grant_guid must be a GUID", 404)

    grant = PatientProxyGrant.query.filter_by(guid=guid_obj).first()
    # Scoped to the acting patient: a grant belonging to somebody else
    # is reported ABSENT, not refused, so a caller learns nothing about
    # guids that are not theirs.
    if grant is None or str(grant.patient_guid) != str(g.patient_guid):
        return _bad("Grant not found", 404)

    if grant.revoked_at is not None:
        return jsonify(grant.to_dict()), 200  # idempotent

    data = request.get_json(silent=True) or {}
    grant.revoked_at = utcnow()
    grant.revoked_by_user_guid = UUID(str(g.patient_guid))
    grant.revoked_by_role = ENDED_BY_PATIENT
    grant.revoked_reason = (data.get("reason") or None)
    _proxy_audit(
        "proxy_grant_revoked", grant=grant,
        actor_guid=g.patient_guid, actor_type="patient",
        detail_extra={"revoked_by_role": ENDED_BY_PATIENT},
    )
    db.session.commit()
    return jsonify(grant.to_dict()), 200


# ---------------------------------------------------------------------------
# POST revoke-own — the PROXY ends their own access (A3, clause 4).
#
# The only write a relative may perform anywhere in ips, and it can only
# ever REDUCE access.
# ---------------------------------------------------------------------------

@bp.route("/mine/<grant_guid>/revoke", methods=["POST"])
@require_proxy_self
def revoke_own_grant(grant_guid):
    if not proxy_mutation_allowed(actor_role="proxy", mutation="revoke"):
        return _bad("Not permitted", 403)

    try:
        guid_obj = UUID(str(grant_guid))
    except (ValueError, TypeError):
        return _bad("grant_guid must be a GUID", 404)

    grant = PatientProxyGrant.query.filter_by(guid=guid_obj).first()
    # Must name THIS proxy. Anything else is absent, not refused.
    if grant is None or str(grant.proxy_user_guid) != str(g.proxy_user_guid):
        return _bad("Grant not found", 404)

    if grant.revoked_at is not None:
        return jsonify(grant.to_dict()), 200  # idempotent

    data = request.get_json(silent=True) or {}
    grant.revoked_at = utcnow()
    grant.revoked_by_user_guid = UUID(str(g.proxy_user_guid))
    grant.revoked_by_role = ENDED_BY_PROXY
    grant.revoked_reason = (data.get("reason") or None)
    _proxy_audit(
        "proxy_grant_revoked", grant=grant,
        actor_guid=g.proxy_user_guid, actor_type="proxy",
        detail_extra={"revoked_by_role": ENDED_BY_PROXY},
    )
    db.session.commit()
    return jsonify(grant.to_dict()), 200


# ---------------------------------------------------------------------------
# EPS C3b (#1101) — invite a relative who has NO account yet, via a QR/OCR code.
#
# The patient generates a scannable invite in the patient app. The relative
# scans it, logs in / creates a 'relative' account (sso, #890), and the invite
# is REDEEMED into a real PatientProxyGrant bound to that account. The patient
# can also "drag the invite back in" (revoke) before anyone scans it.
# See plans/eps_relative_identity.md §2.
# ---------------------------------------------------------------------------

DEFAULT_INVITE_TTL_HOURS = 168   # 7 days — the QR must not work for ever.
MAX_INVITE_TTL_HOURS = 720       # 30 days.


def _hash_token(raw: str) -> str:
    """sha256 hex — the same at-rest treatment as api_keys. The raw token is
    never stored, so a database read cannot reconstruct a live invite."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _redeem_base_url():
    # The relative's account comes into being in sso (#890), so the redeem page
    # lives there. Configurable; defaults to the sso base ips already knows.
    base = (current_app.config.get("RELATIVE_REDEEM_BASE_URL")
            or current_app.config.get("OAUTH_BASE_URL")
            or "https://sso.pdhc.se")
    return base.rstrip("/")


def _invite_audit(event_type, *, invite, actor_guid, actor_type,
                  detail_extra=None):
    base = {"mechanism": "patient_proxy_invite",
            "invite_guid": str(invite.guid)}
    if detail_extra:
        base.update(detail_extra)
    from app.models.audit_log import AuditLog
    entry = AuditLog(
        actor_guid=UUID(str(actor_guid)) if actor_guid else None,
        actor_type=actor_type,
        actor_label=f"{actor_type}:{actor_guid}",
        patient_guid=UUID(str(invite.patient_guid)),
        event_type=event_type,
        resource_type="PatientProxyInvite",
        resource_guid=invite.guid,
        request_path=request.path,
        request_method=request.method,
        ip_address=request.remote_addr,
        session_id=(g.access_blob.get("session_id")
                    if isinstance(getattr(g, "access_blob", None), dict)
                    else None),
        detail=base,
    )
    db.session.add(entry)
    db.session.flush()
    return entry


@bp.route("/mine-as-proxy", methods=["GET"])
@require_proxy_self
def list_my_grants_as_proxy():
    """#1104: the authenticated RELATIVE's own ACTIVE grants, so the patient app
    can resolve which patient(s) they may read (and default when there is one).

    Admitted by ``require_proxy_self`` — the caller, not a patient, not care.
    Returns only grants naming THIS proxy and active now; a revoked or expired
    grant is omitted. ``patient_display`` is the name; the personnummer is NEVER
    returned. ``care_unit_guid`` is the patient's ACTIVE clinic's organisation.
    """
    from app.models.patient_index import PatientIndex, PatientClinicAssignment
    from app.models.clinic import Clinic
    proxy_user_guid = g.proxy_user_guid
    grants = (PatientProxyGrant.query
              .filter(PatientProxyGrant.proxy_user_guid == proxy_user_guid)
              .order_by(PatientProxyGrant.granted_at.desc()).all())
    out = []
    for gr in grants:
        if not gr.is_active():
            continue
        pi = PatientIndex.query.filter_by(guid=gr.patient_guid).first()
        display = None
        org = None
        if pi is not None:
            display = (f"{pi.given_name or ''} {pi.family_name or ''}".strip()
                       or None)
            asg = (PatientClinicAssignment.query
                   .filter_by(patient_guid=pi.guid, ended_at=None).first())
            if asg is not None:
                clinic = Clinic.query.filter_by(guid=asg.clinic_guid).first()
                if clinic is not None and clinic.organisation_guid:
                    org = str(clinic.organisation_guid)
        out.append({
            "grant_guid": str(gr.guid),
            "patient_guid": str(gr.patient_guid),
            "patient_display": display,
            "care_unit_guid": org,
            "granted_at": gr.granted_at.isoformat() if gr.granted_at else None,
            "scope": gr.scope,
        })
    return jsonify({"grants": out}), 200


@bp.route("/invites", methods=["POST"])
@require_patient
def create_invite():
    """The patient mints an invite and gets a one-time token for a QR/OCR code.

    ONLY the patient (A3). The raw token is returned ONCE and never stored —
    only its sha256 hash is kept. Body (all optional): proxy_label, scope,
    grant_valid_from, grant_valid_to, invite_ttl_hours.
    """
    if not proxy_mutation_allowed(actor_role="patient", mutation="create"):
        return _bad("Only the patient may create a proxy invite", 403)
    patient = _patient_or_404(g.patient_guid)
    if patient is None:
        return _bad("Patient record not found in IPS", 404)

    data = request.get_json(silent=True) or {}

    scope = (data.get("scope") or SCOPE_READ_AS_PATIENT).strip()
    if scope not in PROXY_SCOPES:
        return _bad("scope must be one of: " + ", ".join(PROXY_SCOPES),
                    extra={"allowed_scopes": list(PROXY_SCOPES)})

    valid_from, err = _parse_dt(data.get("grant_valid_from"), "grant_valid_from")
    if err:
        return err
    valid_to, err = _parse_dt(data.get("grant_valid_to"), "grant_valid_to")
    if err:
        return err
    if valid_from and valid_to and valid_to <= valid_from:
        return _bad("grant_valid_to must be after grant_valid_from")

    ttl = data.get("invite_ttl_hours", DEFAULT_INVITE_TTL_HOURS)
    try:
        ttl = int(ttl)
    except (ValueError, TypeError):
        return _bad("invite_ttl_hours must be a whole number of hours")
    if ttl < 1 or ttl > MAX_INVITE_TTL_HOURS:
        return _bad(
            f"invite_ttl_hours must be between 1 and {MAX_INVITE_TTL_HOURS}")

    raw_token = secrets.token_urlsafe(32)  # 256 bits of entropy
    invite = PatientProxyInvite(
        patient_guid=patient.guid,
        token_hash=_hash_token(raw_token),
        scope=scope,
        proxy_label=(data.get("proxy_label") or None),
        grant_valid_from=valid_from,
        grant_valid_to=valid_to,
        created_by_user_guid=UUID(str(g.patient_guid)),
        expires_at=utcnow() + timedelta(hours=ttl),
    )
    db.session.add(invite)
    db.session.flush()
    _invite_audit("proxy_invite_created", invite=invite,
                  actor_guid=g.patient_guid, actor_type="patient",
                  detail_extra={"scope": scope})
    db.session.commit()

    body = invite.to_dict()
    # The one-time secret and what the app needs to render the code — returned
    # ONLY here, never again. The QR encodes redeem_url; ocr_code is the same
    # secret as a typed fallback for a reader who cannot scan.
    body["token"] = raw_token
    body["redeem_url"] = f"{_redeem_base_url()}/relative/redeem/{raw_token}"
    body["ocr_code"] = raw_token
    return jsonify(body), 201


@bp.route("/invites", methods=["GET"])
@require_patient
def list_invites():
    """The patient lists their own invites. The token is NEVER returned."""
    patient = _patient_or_404(g.patient_guid)
    if patient is None:
        return _bad("Patient record not found in IPS", 404)
    pending_only = request.args.get("pending", "false").lower() in (
        "1", "true", "yes")
    rows = (PatientProxyInvite.query
            .filter(PatientProxyInvite.patient_guid == patient.guid)
            .order_by(PatientProxyInvite.created_at.desc())
            .all())
    if pending_only:
        rows = [r for r in rows if r.is_redeemable()]
    return jsonify({"patient_guid": str(patient.guid),
                    "count": len(rows),
                    "invites": [r.to_dict() for r in rows]}), 200


@bp.route("/invites/<invite_guid>/revoke", methods=["POST"])
@require_patient
def revoke_invite(invite_guid):
    """The patient drags a not-yet-redeemed invite back in."""
    if not proxy_mutation_allowed(actor_role="patient", mutation="revoke"):
        return _bad("Not permitted", 403)
    try:
        guid_obj = UUID(str(invite_guid))
    except (ValueError, TypeError):
        return _bad("invite_guid must be a GUID", 404)
    invite = PatientProxyInvite.query.filter_by(guid=guid_obj).first()
    # Scoped to the acting patient: another patient's invite is ABSENT.
    if invite is None or str(invite.patient_guid) != str(g.patient_guid):
        return _bad("Invite not found", 404)
    status = invite.status()
    if status == STATUS_REVOKED:
        return jsonify(invite.to_dict()), 200  # idempotent
    if status == STATUS_REDEEMED:
        # Too late to drag back — it is already a grant. Revoke the grant.
        return _bad("Invite already redeemed; revoke the grant instead", 409,
                    extra={"grant_guid": str(invite.grant_guid)})
    invite.revoked_at = utcnow()
    invite.revoked_by_user_guid = UUID(str(g.patient_guid))
    _invite_audit("proxy_invite_revoked", invite=invite,
                  actor_guid=g.patient_guid, actor_type="patient")
    db.session.commit()
    return jsonify(invite.to_dict()), 200


@bp.route("/redeem", methods=["POST"])
@require_proxy_self
def redeem_invite():
    """The relative redeems an invite as THEMSELVES, minting the grant.

    Authenticated as a logged-in relative (require_proxy_self). Body: {token}.
    The token is the authority the PATIENT created; redemption binds the grant
    to the relative's own sso user_guid. Every non-redeemable case (not found,
    expired, revoked, already redeemed) returns one flat 404 so a token learns
    nothing.
    """
    data = request.get_json(silent=True) or {}
    raw_token = (data.get("token") or "").strip()
    if not raw_token:
        return _bad("token is required")
    invite = PatientProxyInvite.query.filter_by(
        token_hash=_hash_token(raw_token)).first()
    if invite is None or not invite.is_redeemable():
        return _bad("Invite not found or no longer valid", 404)

    proxy_guid = UUID(str(g.proxy_user_guid))
    patient = _patient_or_404(invite.patient_guid)
    if patient is None:
        return _bad("Patient record not found in IPS", 404)

    # "Only one ACTIVE grant per (patient, proxy)" — the same rule create_grant
    # enforces, so a redeem cannot stack a second live grant on the pair.
    existing = (PatientProxyGrant.query
                .filter(PatientProxyGrant.patient_guid == patient.guid,
                        PatientProxyGrant.proxy_user_guid == proxy_guid)
                .all())
    if any(r.is_active() for r in existing):
        return _bad("You already have active access to this patient", 409)

    grant = PatientProxyGrant(
        patient_guid=patient.guid,
        proxy_user_guid=proxy_guid,
        proxy_label=invite.proxy_label,
        scope=invite.scope,
        valid_from=invite.grant_valid_from or utcnow(),
        valid_to=invite.grant_valid_to,
        granted_by_user_guid=UUID(str(invite.patient_guid)),
        granted_via="portal",
        granted_note="redeemed from invite",
    )
    db.session.add(grant)
    db.session.flush()

    invite.redeemed_at = utcnow()
    invite.redeemed_by_user_guid = proxy_guid
    invite.grant_guid = grant.guid

    _invite_audit("proxy_invite_redeemed", invite=invite,
                  actor_guid=g.proxy_user_guid, actor_type="proxy",
                  detail_extra={"grant_guid": str(grant.guid)})
    _proxy_audit("proxy_grant_created", grant=grant,
                 actor_guid=g.proxy_user_guid, actor_type="proxy",
                 detail_extra={"via": "invite_redeem"})
    db.session.commit()
    return jsonify(grant.to_dict()), 201


# ---------------------------------------------------------------------------
# EPS C3b (#1101) — the "patient app ceased" cascade.
#
# Service-only, called by sso when a patient's app access ends (account
# suspended/closed, patient-link removed, or long inactivity). Revokes ALL that
# patient's active grants AND pending invites, so a relative's delegation is
# withdrawn the moment the patient stops being present. The grant resolving live
# every request (is_active) is what makes the withdrawal immediate; this writes
# the revoke that the live resolution then enforces.
# ---------------------------------------------------------------------------

ENDED_BY_SYSTEM = "system"


@bp.route("/system-revoke", methods=["POST"])
@require_auth
@require_scope(SCOPE_PATIENTS_PROXY_ADMIN)
def system_revoke():
    """Revoke a patient's proxy grants + pending invites. Idempotent.

    Body: {patient_guid, reason?}. `reason` is recorded for the audit — e.g.
    'account_suspended', 'patient_unlinked', 'inactivity'. An absent patient is
    not an error (nothing to revoke); the cascade is fire-and-forget.
    """
    data = request.get_json(silent=True) or {}
    raw = (data.get("patient_guid") or "").strip()
    try:
        patient_guid = UUID(raw)
    except (ValueError, TypeError):
        return _bad("patient_guid must be a GUID")
    reason = (data.get("reason") or "patient_app_access_ended").strip()[:200]

    now = utcnow()
    grants_revoked = 0
    for grant in (PatientProxyGrant.query
                  .filter(PatientProxyGrant.patient_guid == patient_guid).all()):
        if grant.revoked_at is not None:
            continue
        grant.revoked_at = now
        grant.revoked_by_role = ENDED_BY_SYSTEM
        grant.revoked_reason = reason
        _proxy_audit("proxy_grant_revoked", grant=grant,
                     actor_guid=None, actor_type="system",
                     detail_extra={"revoked_by_role": ENDED_BY_SYSTEM,
                                   "reason": reason})
        grants_revoked += 1

    invites_revoked = 0
    for inv in (PatientProxyInvite.query
                .filter(PatientProxyInvite.patient_guid == patient_guid).all()):
        if not inv.is_redeemable():
            continue
        inv.revoked_at = now
        inv.revoked_by_user_guid = None
        _invite_audit("proxy_invite_revoked", invite=inv,
                      actor_guid=None, actor_type="system",
                      detail_extra={"reason": reason})
        invites_revoked += 1

    db.session.commit()
    return jsonify({"patient_guid": str(patient_guid),
                    "grants_revoked": grants_revoked,
                    "invites_revoked": invites_revoked,
                    "reason": reason}), 200
