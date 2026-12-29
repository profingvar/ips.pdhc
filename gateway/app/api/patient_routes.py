"""Patient-centric query routes.

Today this blueprint only carries the inverse of
`GET /api/v1/clinics/<guid>/patients` — i.e. given a patient, return
the clinics they are assigned to. Future patient-portal routes
(self-block management, self-consent — IPS Renov tickets #199 / #200)
will mount here too.
"""
import uuid
import json
from datetime import date, datetime, timezone

from flask import (Blueprint, current_app, g, jsonify, make_response,
                   request)

from app.models.base import db
from app.models.clinic import Clinic
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex, PatientClinicAssignment
from app.services import euips_header as euips_hdr
from app.services import euips_sections as euips
from app.services.auth_service import (require_auth, require_scope, SCOPE_EXTERNAL_SUMMARY,
                                       SCOPE_PATIENTS_SELF_REGISTER,
                                       SCOPE_PATIENTS_IDENTIFIER_MATCH,
                                       may_act_for_unit, require_care_professional,
                                       require_auth_or_care_bearer)
from app.services.consent_policy import evaluate_patient
from app.services import personnummer as pnr
from app.services.guids import is_uuid
from app.services.ips_generator import (
    _custodian_clinic, custodian_disagreement, generate_ips_bundle,
)

bp = Blueprint("patient_api", __name__, url_prefix="/api/v1/patients")


#: The UUID check now lives in `app/services/guids.py`, because #805 found the
#: same need in `clinic_routes` and borrowing it from one API module into
#: another would have been the second-definition problem one step removed.
#: Hoisted out of `analysis_filter` by #791 (#730 added it inline); this alias
#: keeps the existing call sites unchanged.
_is_uuid = is_uuid


def _patient_by_either_id(value):
    """Find a patient by `PatientIndex.guid` OR by `resource_id`.

    ips keeps TWO identifiers for one patient — the platform `guid` that every
    other service uses, and the FHIR `resource_id` that `/fhir/Patient/<id>`
    is keyed by. They are different values for the same person, which is the
    #771 shape.

    Consumers hold whichever one they were handed, and the mismatch is not
    theoretical: request.pdhc's patient pages are built on the FHIR id, so
    `GET /api/v1/patients/<that id>/clinics` answered **404 "Patient not
    found"** for a patient who plainly exists — the page could not reach the
    very assignment it needed to display. Verified 2026-10-08 on
    612a2995-… (resource_id) whose index guid is eaf95fd1-….

    `PatientIndex.to_dict()` already returns both keys, so the mapping was
    present in the data and simply not reachable by a lookup. Accepting either
    is additive: no existing caller changes behaviour, because a value that
    matched before still matches first.

    `guid` is a UUID column, so a non-UUID value must not reach that filter —
    it raises at the driver and becomes a 500 (see #805). `resource_id` is a
    string column and takes anything.
    """
    if _is_uuid(value):
        hit = db.session.query(PatientIndex).filter_by(guid=value).first()
        if hit:
            return hit
    return db.session.query(PatientIndex).filter_by(resource_id=str(value)).first()


@bp.route("/<guid>/clinics", methods=["GET"])
@require_auth_or_care_bearer
def list_patient_clinics(guid):
    """List active clinics a patient is assigned to.

    Used by request.pdhc (and other downstream services) to enforce
    patient-org need-to-know at write-side endpoints — see PDL
    Ch 4 §§ 1-2 and ticket #225.

    Returns the Clinic.to_dict() shape, ordered by name. Empty list
    when the patient exists but has no assignments. 404 when the
    patient does not exist.
    """
    patient = _patient_by_either_id(guid)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404
    # #1050: a care professional on their SSO bearer without an eps users row
    # (dashboard's invite) sees only a patient in their scope — the SAME
    # `patient_export.exportable` question as /state, answering the same 404
    # as "no such patient". Keys and eps users rows are unchanged.
    if getattr(g, "care_bearer_transient", False):
        from app.services import patient_export as px
        try:
            allowed, _ = px.exportable([str(patient.guid)])
        except Exception:
            allowed = []
        if str(patient.guid) not in allowed:
            return jsonify({"error": "Patient not found"}), 404

    clinics = (
        db.session.query(Clinic)
        .join(
            PatientClinicAssignment,
            PatientClinicAssignment.clinic_guid == Clinic.guid,
        )
        .filter(PatientClinicAssignment.patient_guid == patient.guid)
        .filter(Clinic.is_active.is_(True))
    )
    # #1040: the docstring says ACTIVE, and callers decide access on this
    # list (request's need-to-know, sso's patient link). An ended assignment
    # must not count. The canonical rule, not an inline ended_at test (#899).
    clinics = PatientClinicAssignment.active_only(clinics).order_by(Clinic.name).all()
    resp = jsonify([c.to_dict() for c in clinics])
    # The route also resolves a FHIR resource_id. The body is a bare list, so
    # the platform guid goes in a header: a caller that stores the identifier
    # (sso's patient link) can refuse one that is not the platform guid.
    resp.headers["X-PDHC-Patient-Guid"] = str(patient.guid)
    return resp


#: Cap on one validate-identifier call. A patient record carries a handful of
#: identifiers, and request.pdhc's patient view asks about one patient at a
#: time, so this is generous. It exists so an unbounded list cannot turn a
#: validation helper into a CPU sink.
MAX_IDENTIFIERS_PER_CALL = 100


@bp.route("/validate-identifier", methods=["POST"])
@require_auth
def validate_identifier():
    """Is this personnummer valid, and if not, why? (#813)

    ips owns the authoritative rule — `app/services/personnummer.py` (#789) —
    so ips answers the question. There was no endpoint for it, which is why
    request.pdhc grew a SECOND Luhn implementation, got it wrong, and then had
    the check deleted outright. Two implementations of one rule is the shape
    that cost #784 and #786 a day each; this is the first rule to stop being
    duplicated rather than re-synchronised.

    Takes no patient guid: it is a pure function over a value, and a caller
    often has an identifier precisely because it does not yet have a patient.

    **POST, with the value in the BODY, deliberately.** A personnummer is
    personal data. In a URL path it would be written to the app's access log,
    to nginx's, to any proxy in between and to a Referer header — all places it
    is hard to find later and harder to erase. The value is also never logged
    here.

    Body::

        {"identifiers": [
            {"value": "19121212-1212", "birth_date": "1912-12-12"},
            {"value": "19611015-9638"}
        ]}

    `birth_date` is optional and enables the check that matters most in this
    data set: whether the identifier AGREES with the record. #789 produced
    identifiers whose encoded birth date contradicted the patient's own
    `birth_date`, and neither a length check nor a checksum alone catches that.

    Returns one result per input, in the same order::

        {"results": [
            {"value": "...", "valid": true,  "problem": null,
             "normalised": "19121212-1212"},
            {"value": "...", "valid": false,
             "problem": "19611015-9638 has check digit 8; the Luhn digit for
                         6110159 63 is 1", "normalised": "19611015-9638"}
        ]}

    `problem` is `describe_invalid`'s message, which names the field and the
    expected value — "invalid personnummer" alone sends an operator looking at
    the wrong thing.
    """
    data = request.get_json(silent=True) or {}
    items = data.get("identifiers")
    if items is None:
        return jsonify({"error": "identifiers is required"}), 400
    if not isinstance(items, list):
        return jsonify({"error": "identifiers must be a list"}), 400
    if len(items) > MAX_IDENTIFIERS_PER_CALL:
        return jsonify({
            "error": f"at most {MAX_IDENTIFIERS_PER_CALL} identifiers per "
                     f"call; got {len(items)}"}), 400

    results = []
    for item in items:
        # Accept a bare string as well as an object. A caller with a list of
        # identifiers and no birth dates should not have to wrap each one.
        if isinstance(item, str):
            value, birth = item, None
        elif isinstance(item, dict):
            value, birth = item.get("value"), item.get("birth_date")
        else:
            # A malformed ENTRY must not fail the whole batch, or one bad row
            # hides the verdict on every good one.
            results.append({"value": None, "valid": False,
                            "problem": "entry must be a string or an object "
                                       "with a `value`",
                            "normalised": None})
            continue
        results.append({
            "value": value,
            # `valid` keeps its #813 meaning: a structurally valid, real-format
            # personnummer. A synthetic number is NOT valid by that test —
            # which is the point of it — so callers must read `kind` and
            # `policy_problem` too (#990).
            "valid": pnr.is_valid(value, birth=birth) if value else False,
            "problem": pnr.describe_invalid(value, birth=birth),
            "kind": pnr.classify(value),
            "policy_problem": pnr.policy_problem(value, birth=birth),
            "normalised": pnr.normalise(value) if value else None,
        })
    return jsonify({"results": results})



#: Longest name / telecom value accepted from a self-registration. The
#: PatientIndex columns are String(255); a longer value would fail at the
#: driver as a 500 instead of a named refusal.
_SELF_REGISTER_MAX = 255


def _clinic_for_unit(care_unit_guid: str):
    """The ACTIVE clinic that IS this care unit, or None.

    Matched on `Clinic.organisation_guid`, which `to_dict()` also publishes as
    `care_unit_guid` -- the field sso's `verify_patient` reads -- and compared
    case-insensitively as sso does. Never on `Clinic.guid`: sso holds unit
    guids, not eps clinic guids.
    """
    wanted = str(care_unit_guid).strip().lower()
    return (db.session.query(Clinic)
            .filter(db.func.lower(Clinic.organisation_guid) == wanted)
            .filter(Clinic.is_active.is_(True))
            .first())


def _identifier_taken(normalised: str) -> bool:
    """Does ANY patient already carry this personnummer?

    Any system, archived or inactive patients included: "exists" is the
    conservative answer, because sso then creates the account UNLINKED and a
    professional decides (contract s7.1). Both stored spellings are checked,
    `YYYYMMDD-NNNN` (what every eps writer stores) and the 12 digits without
    the dash (what a FHIR client may have sent).
    """
    forms = {normalised, normalised.replace("-", "")}
    return db.session.query(
        db.session.query(PatientIndex)
        .filter(PatientIndex.identifier_value.in_(forms)).exists()).scalar()


def _personnummer_refusal(raw_pnr: str):
    """The pilot's personnummer rule, ONE copy for every eps door that takes
    a number from outside (#1049 self-register, #1050 register-at-unit):
    not a personnummer with a real date -> 422 `invalid_personnummer`; a
    VALID check digit while `SELF_REGISTER_SYNTHETIC_ONLY` (default true) ->
    422 `real_personnummer`. None when the number may be used."""
    kind = pnr.classify(raw_pnr)
    if kind == "malformed":
        return jsonify({"error": "invalid_personnummer"}), 422
    if kind == "real_format" and current_app.config.get(
            "SELF_REGISTER_SYNTHETIC_ONLY", True):
        return jsonify({"error": "real_personnummer"}), 422
    return None


@bp.route("/self-register", methods=["POST"])
@require_auth
@require_scope(SCOPE_PATIENTS_SELF_REGISTER)
def self_register():
    """A patient registered themselves in the patient app (#1049, s7.2).

    Caller: sso.pdhc's `/register-patient`, with its own eps key carrying
    scope `patients:self-register`. A human (SSO bearer) is refused by
    `require_scope`, SU included.

    Body: {"personnummer", "given_name", "family_name", "care_unit_guid",
    "email"?, "mobile"?}

    * 422 {"error": "validation", "fields": [...]} -- a field missing or too long
    * 422 {"error": "invalid_personnummer"} -- not a personnummer with a real date
    * 422 {"error": "real_personnummer"} -- a VALID check digit while
      `SELF_REGISTER_SYNTHETIC_ONLY` (default true): the pilot holds
      synthetic people only
    * 422 {"error": "unknown_unit"} -- no ACTIVE clinic is that care unit
    * 409 {"error": "exists"} -- a patient with that identifier exists. No guid
      and no detail: the caller is a registration form anyone can fill in, and
      the answer must not confirm WHO is registered
    * 201 {"patient_guid"} + `X-PDHC-Patient-Guid`

    The patient is created exactly as the admin form and the clinic import
    create one -- a FHIR Patient through `create_resource`, which materialises
    the PatientIndex row with guid == resource_id -- so every reader finds
    them. The assignment is ACTIVE and says `origin = self-registered`.
    The personnummer is never logged or audited.
    """
    from app.models.patient_index import ORIGIN_SELF_REGISTERED
    from app.services.audit_service import log_event
    from app.services.fhir_service import create_resource
    from app.services.patient_state import rebuild_for_patient

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "validation", "fields": ["body"]}), 422

    def text(name):
        v = data.get(name)
        return v.strip() if isinstance(v, str) else ""

    given, family = text("given_name"), text("family_name")
    raw_pnr, unit = text("personnummer"), text("care_unit_guid")
    email, mobile = text("email"), text("mobile")
    bad = [n for n, v in (("personnummer", raw_pnr), ("given_name", given),
                          ("family_name", family), ("care_unit_guid", unit)) if not v]
    bad += [n for n, v in (("given_name", given), ("family_name", family),
                           ("email", email), ("mobile", mobile))
            if len(v) > _SELF_REGISTER_MAX]
    for n in ("email", "mobile"):
        if data.get(n) is not None and not isinstance(data.get(n), str):
            bad.append(n)
    if bad:
        return jsonify({"error": "validation", "fields": sorted(set(bad))}), 422

    refusal = _personnummer_refusal(raw_pnr)
    if refusal is not None:
        return refusal
    normalised = pnr.normalise(raw_pnr)

    clinic = _clinic_for_unit(unit)
    if clinic is None:
        log_event("patient_self_register_refused",
                  detail={"reason": "unknown_unit", "care_unit_guid": unit[:64]})
        db.session.commit()
        return jsonify({"error": "unknown_unit"}), 422

    if _identifier_taken(normalised):
        log_event("patient_self_register_refused",
                  detail={"reason": "exists", "care_unit_guid": clinic.organisation_guid})
        db.session.commit()
        return jsonify({"error": "exists"}), 409

    patient_id = str(uuid.uuid4())
    telecom = []
    if email:
        telecom.append({"system": "email", "value": email})
    if mobile:
        telecom.append({"system": "phone", "value": mobile, "use": "mobile"})
    patient_fhir = {
        "resourceType": "Patient",
        "id": patient_id,
        "identifier": [{"system": pnr.PERSONNUMMER_SYSTEM, "value": normalised}],
        "name": [{"use": "official", "family": family, "given": [given]}],
        "gender": "unknown",
        # The date the number encodes, so the record and its identifier agree
        # (#789's self-contradictory rows were exactly this disagreement).
        "birthDate": f"{normalised[:4]}-{normalised[4:6]}-{normalised[6:8]}",
        "managingOrganization": {
            "reference": f"Organization/{clinic.organisation_guid}",
            "display": clinic.name,
        },
    }
    if telecom:
        patient_fhir["telecom"] = telecom

    create_resource("Patient", patient_fhir)
    patient = db.session.query(PatientIndex).filter_by(resource_id=patient_id).first()
    if patient is None:                               # pragma: no cover
        db.session.rollback()
        current_app.logger.error("self-register: PatientIndex was not created")
        return jsonify({"error": "server_error"}), 500
    db.session.add(PatientClinicAssignment(
        patient_guid=patient.guid, clinic_guid=clinic.guid,
        origin=ORIGIN_SELF_REGISTERED))
    db.session.flush()
    # #901a: the assignment is a state fact; `_sync_patient_index` ran before
    # it existed.
    rebuild_for_patient(patient.guid)
    log_event("patient_self_registered", patient_guid=patient.guid,
              resource_type="Patient",
              detail={"clinic_guid": str(clinic.guid),
                      "care_unit_guid": clinic.organisation_guid,
                      "origin": ORIGIN_SELF_REGISTERED,
                      "telecom": sorted(t["system"] for t in telecom)})
    db.session.commit()
    resp = jsonify({"patient_guid": str(patient.guid)})
    resp.status_code = 201
    resp.headers["X-PDHC-Patient-Guid"] = str(patient.guid)
    return resp


# --------------------------------------------------------------------------
# #1050: patients join the patient app ONLY by invitation from their unit.
# --------------------------------------------------------------------------

def _patients_with_identifier(normalised: str) -> list:
    """Every patient carrying this personnummer, in either stored spelling
    (`YYYYMMDD-NNNN` and the 12 digits), any system, archived included --
    the same match as `_identifier_taken`."""
    forms = {normalised, normalised.replace("-", "")}
    return (db.session.query(PatientIndex)
            .filter(PatientIndex.identifier_value.in_(forms)).all())


def _same_name(a, b) -> bool:
    """Names compared as a person reads them: case and surrounding or
    repeated whitespace ignored, nothing else."""
    def norm(v):
        return " ".join(str(v or "").split()).casefold()
    return norm(a) == norm(b)


@bp.route("/register-at-unit", methods=["POST"])
@require_care_professional
def register_at_unit():
    """Find or create a patient at a care unit, for an invitation (#1050).

    Caller: dashboard.pdhc's "Bjud in patient", with the PROFESSIONAL'S OWN
    SSO bearer (no service key: `require_care_professional` refuses one).
    Allowed for an SU admin, or a professional with an ACTIVE affiliation to
    `care_unit_guid` (the blob's `affiliations[].care_unit_guid`). An eps
    `users` row is not needed: the decision is the blob's.

    Body: {"given_name", "family_name", "personnummer", "care_unit_guid",
    "mobile"?}

    * 422 {"error": "validation", "fields": [...]}   missing / too long
    * 403 {"error": "not_affiliated"}                 not the caller's unit
      (checked BEFORE any lookup, so it tells an outsider nothing)
    * 422 {"error": "invalid_personnummer"}           not a personnummer
    * 422 {"error": "real_personnummer"}              VALID check digit in
      the pilot (`SELF_REGISTER_SYNTHETIC_ONLY`, the self-register rule)
    * 422 {"error": "unknown_unit"}                   no ACTIVE clinic is it
    * 409 {"error": "name_mismatch"}                  a patient with that
      number exists under ANOTHER name. Nothing is written: a mistyped
      number must not attach a stranger to the unit. The stored name is not
      returned.
    * 409 {"error": "ambiguous"}                      two patients carry it
    * 409 {"error": "archived"}                       the patient is archived
    * 200 {"patient_guid", "created": false, "assignment": "existing"|"added"}
      the patient exists; an ACTIVE assignment at the unit is ensured
      (origin `invited` when added; an existing one is left as it is)
    * 201 {"patient_guid", "created": true, "assignment": "added"}
      created as self-register creates one, assignment origin `invited`

    Both success answers carry `X-PDHC-Patient-Guid`. The personnummer is
    never logged or audited. The mobile number, when given, is stored on a
    NEW patient's telecom only (an existing record is not edited here).
    """
    from app.models.patient_index import ORIGIN_INVITED
    from app.services.audit_service import log_event
    from app.services.fhir_service import create_resource
    from app.services.patient_state import rebuild_for_patient

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "validation", "fields": ["body"]}), 422

    def text(name):
        v = data.get(name)
        return v.strip() if isinstance(v, str) else ""

    given, family = text("given_name"), text("family_name")
    raw_pnr, unit, mobile = text("personnummer"), text("care_unit_guid"), text("mobile")
    bad = [n for n, v in (("personnummer", raw_pnr), ("given_name", given),
                          ("family_name", family), ("care_unit_guid", unit)) if not v]
    bad += [n for n, v in (("given_name", given), ("family_name", family),
                           ("mobile", mobile)) if len(v) > _SELF_REGISTER_MAX]
    if data.get("mobile") is not None and not isinstance(data.get("mobile"), str):
        bad.append("mobile")
    if bad:
        return jsonify({"error": "validation", "fields": sorted(set(bad))}), 422

    if not may_act_for_unit(g.access_blob, unit):
        log_event("patient_register_at_unit_refused",
                  detail={"reason": "not_affiliated", "care_unit_guid": unit[:64]})
        db.session.commit()
        return jsonify({"error": "not_affiliated",
                        "message": "You are not affiliated to this care unit"}), 403

    refusal = _personnummer_refusal(raw_pnr)
    if refusal is not None:
        return refusal
    normalised = pnr.normalise(raw_pnr)

    clinic = _clinic_for_unit(unit)
    if clinic is None:
        log_event("patient_register_at_unit_refused",
                  detail={"reason": "unknown_unit", "care_unit_guid": unit[:64]})
        db.session.commit()
        return jsonify({"error": "unknown_unit"}), 422

    def refuse(reason, patient_guid=None):
        log_event("patient_register_at_unit_refused", patient_guid=patient_guid,
                  detail={"reason": reason, "care_unit_guid": clinic.organisation_guid})
        db.session.commit()
        return jsonify({"error": reason}), 409

    found = _patients_with_identifier(normalised)
    if len(found) > 1:
        return refuse("ambiguous")
    if found:
        patient = found[0]
        if patient.archived_at is not None:
            return refuse("archived", patient.guid)
        if not (_same_name(patient.given_name, given)
                and _same_name(patient.family_name, family)):
            return refuse("name_mismatch", patient.guid)
        open_row = PatientClinicAssignment.active_only(
            db.session.query(PatientClinicAssignment)
            .filter(PatientClinicAssignment.patient_guid == patient.guid)
            .filter(PatientClinicAssignment.clinic_guid == clinic.guid)).first()
        assignment = "existing"
        if open_row is None:
            db.session.add(PatientClinicAssignment(
                patient_guid=patient.guid, clinic_guid=clinic.guid,
                origin=ORIGIN_INVITED))
            db.session.flush()
            rebuild_for_patient(patient.guid)
            assignment = "added"
        created, status = False, 200
    else:
        patient_id = str(uuid.uuid4())
        patient_fhir = {
            "resourceType": "Patient",
            "id": patient_id,
            "identifier": [{"system": pnr.PERSONNUMMER_SYSTEM, "value": normalised}],
            "name": [{"use": "official", "family": family, "given": [given]}],
            "gender": "unknown",
            "birthDate": f"{normalised[:4]}-{normalised[4:6]}-{normalised[6:8]}",
            "managingOrganization": {
                "reference": f"Organization/{clinic.organisation_guid}",
                "display": clinic.name,
            },
        }
        if mobile:
            patient_fhir["telecom"] = [{"system": "phone", "value": mobile,
                                        "use": "mobile"}]
        create_resource("Patient", patient_fhir)
        patient = db.session.query(PatientIndex).filter_by(resource_id=patient_id).first()
        if patient is None:                               # pragma: no cover
            db.session.rollback()
            current_app.logger.error("register-at-unit: PatientIndex was not created")
            return jsonify({"error": "server_error"}), 500
        db.session.add(PatientClinicAssignment(
            patient_guid=patient.guid, clinic_guid=clinic.guid, origin=ORIGIN_INVITED))
        db.session.flush()
        rebuild_for_patient(patient.guid)
        assignment, created, status = "added", True, 201

    log_event("patient_registered_at_unit", patient_guid=patient.guid,
              resource_type="Patient",
              detail={"clinic_guid": str(clinic.guid),
                      "care_unit_guid": clinic.organisation_guid,
                      "created": created, "assignment": assignment,
                      "origin": ORIGIN_INVITED if assignment == "added" else None,
                      "is_su_admin": bool(g.access_blob.get("is_su_admin")),
                      "mobile": bool(mobile) and created})
    db.session.commit()
    resp = jsonify({"patient_guid": str(patient.guid), "created": created,
                    "assignment": assignment})
    resp.status_code = status
    resp.headers["X-PDHC-Patient-Guid"] = str(patient.guid)
    return resp


@bp.route("/<guid>/identifier-match", methods=["POST"])
@require_auth
@require_scope(SCOPE_PATIENTS_IDENTIFIER_MATCH)
def identifier_match(guid):
    """Does this personnummer belong to this patient? (#1050)

    Caller: sso.pdhc's invite page, with its eps key carrying scope
    `patients:identifier-match`. The invited patient types their number and
    sso asks here before it creates the account. The answer is a yes/no:
    the stored number never leaves eps and is never logged here.

    Body {"personnummer"} (in the BODY: personal data stays out of URLs).
    Matched on the PLATFORM guid only (not a FHIR resource_id), because the
    invite holds the platform guid.

    * 200 {"match": true|false}
    * 404 {"error": "Patient not found"}  (the shape `/clinics` answers)
    * 422 {"error": "invalid_personnummer"}
    """
    from app.services.audit_service import log_event
    if not _is_uuid(guid):
        return jsonify({"error": "Patient not found"}), 404
    patient = db.session.query(PatientIndex).filter_by(guid=guid).first()
    if patient is None:
        return jsonify({"error": "Patient not found"}), 404
    data = request.get_json(silent=True)
    raw = data.get("personnummer") if isinstance(data, dict) else None
    if not isinstance(raw, str) or pnr.classify(raw) == "malformed":
        return jsonify({"error": "invalid_personnummer"}), 422
    normalised = pnr.normalise(raw)
    stored = str(patient.identifier_value or "")
    match = bool(stored) and stored in {normalised, normalised.replace("-", "")}
    log_event("patient_identifier_match", patient_guid=patient.guid,
              detail={"match": match})
    db.session.commit()
    return jsonify({"match": match})


def _years_ago(today: date, years: int) -> date:
    """`today` minus `years`, leap-safe.

    29 February minus a non-leap number of years is not a date. Clamping to the
    28th keeps the boundary monotonic, which is what an age filter needs; the
    alternative (1 March) would place a 29-Feb birthday one day on the wrong
    side of its own birthday.
    """
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today.replace(year=today.year - years, day=28)

@bp.route("/search", methods=["POST"])
@require_auth
def search_patients():
    """Which patients match a demographic predicate — GUIDs only (#825).

    ips owns the patient registry, so it owns this question. Before this
    endpoint, analyse.pdhc resolved a cohort by fanning out
    `GET /api/v1/fhir/Patient` across the CDRs — and **no CDR has ever held a
    Patient resource**. Nothing on the platform writes one: cdr's ingest
    creates IngestRaw, FhirResource, ClinicalContext and an Observation row,
    gateway forwards observations, sim pushes observations. So every cohort
    resolved to the empty set, on every predicate, since the workspace was
    built. Measured 2026-10-13: cdr1/cdr2/cdr3 each had 0 rows in `patient`
    while cdr2/cdr3 held 30 patients' worth of observations apiece.

    The alternative was to copy demographics into every CDR that holds a row
    for the patient. That was rejected: it duplicates identifying data across
    the estate, and ips keeps no assignment history, so the copies drift with
    nothing to reconcile them against.

    **Returns guids and a count, never demographics.** The caller is asking
    "who matches", not "tell me about these people" — answering with
    birth dates would hand back more than was asked for, to a service whose
    whole design is to avoid holding them.

    Body (every key optional; omitted means "no constraint"):

        {
          "age_min": 40, "age_max": 70,          # inclusive, in whole years
          "sex": "female",                        # ips gender value
          "organisation_guids": ["..."],          # Rule 24 scoping
          "clinic_guids": ["..."],                # narrower than organisation
          "include_archived": false
        }

    Returns:

        {"patient_guids": [...], "count": n}
    """
    # QC DEBT-42: a narrowly scoped key is refused; a professional's cohort
    # is limited to patients with an active assignment at their clinics.
    from app.services import patient_read_scope as _scope
    _refusal = _scope.surface_refusal()
    if _refusal:
        return jsonify({"error": "forbidden", "message": _refusal}), 403

    data = request.get_json(silent=True) or {}

    def _as_list(key):
        v = data.get(key)
        if v is None:
            return None
        if not isinstance(v, list):
            return []
        return [str(x) for x in v if x]

    age_min, age_max = data.get("age_min"), data.get("age_max")
    for label, val in (("age_min", age_min), ("age_max", age_max)):
        if val is not None and not isinstance(val, int):
            return jsonify({"error": f"{label} must be a whole number of years"}), 400
    if (age_min is not None and age_max is not None and age_min > age_max):
        return jsonify({"error": "age_min is greater than age_max"}), 400

    org_guids = _as_list("organisation_guids")
    clinic_guids = _as_list("clinic_guids")
    for label, vals in (("organisation_guids", org_guids),
                        ("clinic_guids", clinic_guids)):
        if vals is not None and any(not is_uuid(g) for g in vals):
            # Same lesson as analysis-filter above: a non-UUID in an IN clause
            # raises at the driver and answers 500, which a caller cannot
            # distinguish from ips being down.
            return jsonify({"error": f"{label} contains a malformed guid"}), 400

    q = db.session.query(PatientIndex.guid).filter(
        PatientIndex.is_active.is_(True))

    if not data.get("include_archived"):
        q = q.filter(PatientIndex.archived_at.is_(None))

    sex = (data.get("sex") or "").strip().lower()
    if sex:
        q = q.filter(db.func.lower(PatientIndex.gender) == sex)

    # Age is derived from birth_date at query time rather than stored, so a
    # cohort does not silently age. The bounds convert to DATES and compare
    # against birth_date: doing it the other way (computing each patient's age
    # in SQL) cannot use the index and gets the birthday boundary wrong.
    #
    # age >= age_min  <=>  born on or before (today - age_min years)
    # age <= age_max  <=>  born after        (today - (age_max+1) years)
    today = date.today()
    if age_min is not None:
        q = q.filter(PatientIndex.birth_date.isnot(None),
                     PatientIndex.birth_date <= _years_ago(today, age_min))
    if age_max is not None:
        q = q.filter(PatientIndex.birth_date.isnot(None),
                     PatientIndex.birth_date > _years_ago(today, age_max + 1))

    if org_guids is not None or clinic_guids is not None:
        q = q.join(PatientClinicAssignment,
                   PatientClinicAssignment.patient_guid == PatientIndex.guid)
        if clinic_guids is not None:
            q = q.filter(PatientClinicAssignment.clinic_guid.in_(clinic_guids or [None]))
        if org_guids is not None:
            q = q.join(Clinic, Clinic.guid == PatientClinicAssignment.clinic_guid)
            q = q.filter(Clinic.organisation_guid.in_(org_guids or [None]))

    if not _scope.is_unrestricted():
        q = q.filter(PatientIndex.guid.in_(
            _scope.readable_patient_guids_subquery()))

    guids = sorted({str(row[0]) for row in q.distinct().all()})
    return jsonify({"patient_guids": guids, "count": len(guids)})


def _assignment_error(e):
    """Map an assignment refusal to a status and a code.

    Each refusal gets its OWN code, because "409 already assigned" and
    "409 no open assignment" need different actions from the caller and a
    shared code would make them indistinguishable in a client log.
    """
    from app.services import patient_assignment as pa
    if isinstance(e, pa.NotPermitted):
        return {"error": str(e), "code": "not_permitted"}, 403
    if isinstance(e, pa.AlreadyAssigned):
        return {"error": str(e), "code": "already_assigned"}, 409
    if isinstance(e, pa.NotAssigned):
        return {"error": str(e), "code": "not_assigned"}, 404
    if isinstance(e, pa.ImpossibleInterval):
        return {"error": str(e), "code": "impossible_interval"}, 400
    raise e


def _when(name, data):
    raw = (data.get(name) or "").strip()
    if not raw:
        return None, None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")), None
    except ValueError:
        return None, f"{name} is not a date: {raw!r}"


@bp.route("/<guid>/assignments", methods=["POST"])
@require_auth
def assign_patient_to_clinic(guid):
    """Open an assignment of this patient to a clinic (#900).

    Body: `{"clinic_guid": "...", "assigned_at": "...optional..."}`

    409 `already_assigned` when an OPEN assignment to that clinic exists. The
    partial unique index would refuse it too, but as a 500 carrying a
    constraint name — which tells a caller nothing about what to do.
    """
    from app.services import patient_assignment as pa
    if not is_uuid(guid):
        return jsonify({"error": "malformed patient guid"}), 400
    data = request.get_json(silent=True) or {}
    clinic_guid = (data.get("clinic_guid") or "").strip()
    if not is_uuid(clinic_guid):
        return jsonify({"error": "clinic_guid is required and must be a guid"}), 400
    assigned_at, err = _when("assigned_at", data)
    if err:
        return jsonify({"error": err}), 400
    try:
        row = pa.assign(guid, clinic_guid, assigned_at=assigned_at)
    except Exception as e:                       # noqa: BLE001 - mapped below
        body, status = _assignment_error(e)
        return jsonify(body), status
    db.session.commit()
    return jsonify({"patient_guid": guid, "clinic_guid": clinic_guid,
                    "assigned_at": row.assigned_at.isoformat()
                    if row.assigned_at else None,
                    "ended_at": None}), 201


@bp.route("/<guid>/assignments/<clinic_guid>/end", methods=["POST"])
@require_auth
def end_patient_assignment(guid, clinic_guid):
    """END this patient's assignment to a clinic (#900).

    Body: `{"ended_at": "...optional..."}` — a VALIDITY end, defaulting to now
    and accepting a PAST date, because learning of a move after the fact is the
    ordinary case. A FUTURE date is refused: that would be an expiry, and
    `ended_at` is not `expires_at` (#891).

    **This is the operation that makes #899(b) live.** Until now nothing could
    set `ended_at`, so the three authorisation paths that honour it guarded a
    state that never occurred. After this, staff at the ended clinic lose
    spärr, consent and care access for this patient — which is why the audit
    row says so.
    """
    from app.services import patient_assignment as pa
    if not is_uuid(guid) or not is_uuid(clinic_guid):
        return jsonify({"error": "malformed guid"}), 400
    data = request.get_json(silent=True) or {}
    ended_at, err = _when("ended_at", data)
    if err:
        return jsonify({"error": err}), 400
    try:
        row = pa.end(guid, clinic_guid, ended_at=ended_at)
    except Exception as e:                       # noqa: BLE001 - mapped below
        body, status = _assignment_error(e)
        return jsonify(body), status
    db.session.commit()
    return jsonify({
        "patient_guid": guid, "clinic_guid": clinic_guid,
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
        "backdated": ended_at is not None,
        "effect": ("staff at this clinic no longer have spärr, consent or "
                   "care access for this patient (#899b)"),
    })


@bp.route("/<guid>/state", methods=["GET"])
@require_auth_or_care_bearer
def patient_state_read(guid):
    """The patient's state as at a date, as it was known on another (#901c).

        ?as_at=2026-04-01          when was this TRUE of the patient
        ?as_known_on=2026-08-01    what did WE hold at that moment

    Both default to now, which gives current state as currently held — the
    ordinary question. Pass both to answer the one a single axis cannot: *what
    did the register say in April about where the patient lived in March?*

    Scoped through `patient_export.exportable`, NOT a third copy of the rule.
    The scope question here is identical to the export's ("may this reader see
    this patient"), and `care_access_policy`'s own docstring is the reason:
    "no two consumers may enforce different zone rules". There are already two
    implementations of this predicate — the per-patient gate in
    `blocks_routes` and the set filter in `patient_export` — and a test
    asserts they agree. A third would be one too many.

    A patient out of scope returns **404, not 403**: a 403 confirms the guid
    exists, which is the same reasoning as the export withholding silently and
    onboard's flat 404 on a bad invite token.
    """
    from app.services import patient_export as px
    from app.services import patient_state as pstate

    if not is_uuid(guid):
        return jsonify({"error": "malformed patient guid"}), 400

    def _when(name):
        raw = (request.args.get(name) or "").strip()
        if not raw:
            return None, None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")), None
        except ValueError:
            return None, f"{name} is not a date: {raw!r}"

    as_at, err1 = _when("as_at")
    as_known_on, err2 = _when("as_known_on")
    if err1 or err2:
        return jsonify({"error": err1 or err2}), 400

    try:
        allowed, _ = px.exportable([guid])
    except Exception:
        allowed = []
    if guid not in allowed:
        return jsonify({"error": "patient not found"}), 404

    facts = pstate.state_at(guid, as_at=as_at, as_known_on=as_known_on)
    return jsonify({
        "patient_guid": guid,
        # Echoed so a caller can see which question was answered. Omitting
        # them would make a default-to-now answer indistinguishable from an
        # explicit one.
        "as_at": as_at.isoformat() if as_at else None,
        "as_known_on": as_known_on.isoformat() if as_known_on else None,
        "facts": [f.to_dict() for f in facts],
        "count": len(facts),
        # The projection is DERIVED. Said in the response so a caller who gets
        # an empty answer knows whether to suspect the data or the rebuild.
        "projection": {
            "derived": True,
            "repair_command": "flask rebuild-patient-state --patient <guid>",
        },
    })


@bp.route("/export", methods=["POST"])
@require_auth
def export_patients():
    """Export the selected patients as CSV or as a FHIR Bundle (#896).

    **On the API blueprint, not the admin HTML one, and that was a measured
    decision.** `admin.py`'s `before_request` checks only for an SSO SESSION
    and loads no user — so on that surface there is no identity to scope an
    export by, and `patient_export`'s gate would refuse every request. Here
    `@require_auth` populates `g.current_user`, which is what the scope rule
    reads. The multi-select on the patient list (#811) posts here.

    Scope, audit, the cap and the personnummer decision all live in
    `services/patient_export.py`, so a second caller cannot get a different
    answer.
    """
    from app.services import patient_export as px

    data = request.get_json(silent=True) or {}
    guids = data.get("patient_guids") or []
    fmt = (data.get("format") or "csv").strip().lower()
    mode = (data.get("mode") or "as_at").strip().lower()
    as_at_raw = (data.get("as_at") or "").strip()
    as_at = None
    if as_at_raw:
        try:
            as_at = datetime.fromisoformat(as_at_raw.replace("Z", "+00:00"))
        except ValueError:
            return jsonify({"error": f"as_at is not a date: {as_at_raw!r}"}), 400

    try:
        out = px.export(list(guids), fmt=fmt, mode=mode, as_at=as_at)
    except px.ExportTooLarge as e:
        # 413, not a 500 and not a timeout: a terminal condition reported as
        # one, so the caller splits the selection instead of retrying (#833).
        return jsonify({"error": str(e), "code": "export_too_large"}), 413
    except px.ExportNotPermitted as e:
        return jsonify({"error": str(e), "code": "export_not_permitted"}), 403
    except px.UnsupportedFhirVersion as e:
        return jsonify({"error": str(e),
                        "code": "unsupported_fhir_version"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    db.session.commit()                       # the audit rows
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ext = "csv" if fmt == "csv" else "json"
    body = out["body"] if fmt == "csv" else json.dumps(out["body"], indent=2)
    resp = make_response(body)
    resp.headers["Content-Type"] = out["content_type"]
    resp.headers["Content-Disposition"] = (
        f'attachment; filename="patients_{stamp}.{ext}"')
    # In the response, so a script reading only the body still learns the
    # selection was narrowed. The COUNT, never the list -- a list would
    # confirm which guids exist.
    resp.headers["X-Export-Exported"] = str(out["exported"])
    resp.headers["X-Export-Withheld"] = str(out["withheld"])
    return resp


@bp.route("/analysis-filter", methods=["POST"])
@require_auth
def analysis_filter():
    """Apply the canonical analysis consent policy (#422) to a set of patients.

    ips owns the D1 consent flags, so it owns the enforcement: analysis
    services (analyse.pdhc, rosetta, cdr2-6) POST the candidate patient guids +
    their read context here and receive back only the patients they may read,
    plus the reason each excluded patient was dropped.

    Body:
        {
          "patient_guids": ["...", ...],
          "purpose": "research" | "statistics" | "quality_registry" | ...,
          "research_project_guids": ["...", ...]   # reader's affiliation projects
        }

    Returns:
        {
          "purpose": "...",
          "allowed": ["...guids..."],
          "excluded": [{"patient_guid": "...", "reason": "ehds_opt_out" | ...}]
        }
    """
    data = request.get_json(silent=True) or {}
    guids = data.get("patient_guids") or []
    purpose = (data.get("purpose") or "").strip()
    reader_projects = data.get("research_project_guids") or []

    if not purpose:
        return jsonify({"error": "purpose is required"}), 400
    if not isinstance(guids, list):
        return jsonify({"error": "patient_guids must be a list"}), 400

    # `PatientIndex.guid` is a UUID column, so a guid that is not a well-formed
    # UUID made the IN clause raise at the driver — "badly formed hexadecimal
    # UUID string" — and this endpoint answered **500**.
    #
    # That is the worst available answer for a consent gate. A caller sees an
    # exception, not a verdict, and a 500 is indistinguishable from ips being
    # down: cdr's `_analysis_filter` turns it into `IpsUnreachable` and
    # fail-closes the whole read, reporting a sibling outage. One malformed
    # guid anywhere in a cohort therefore denied the entire cohort and blamed
    # the wrong service. Found by cdr's sibling smoke 2026-10-07, whose probe
    # guid is deliberately not a UUID.
    #
    # Malformed guids are now treated as UNKNOWN rather than fatal: they get
    # empty flags, so they fail closed for that patient alone, and they are
    # named in `excluded` with their own reason so the caller can see that it
    # sent something unusable instead of inferring an outage. Per-patient
    # fail-closed beats per-request, and neither should be a 500.
    queryable = [g for g in guids if _is_uuid(g)]
    malformed = {str(g) for g in guids if not _is_uuid(g)}
    if malformed:
        current_app.logger.warning(
            "analysis-filter: %d of %d patient_guids are not well-formed "
            "UUIDs; treating as unknown and excluding them: %s",
            len(malformed), len(guids), sorted(malformed)[:5])

    # Load flags for the patients we know about; unknown guids get empty flags
    # (opt-outs default False; research consent empty -> excluded from research).
    rows = (
        db.session.query(PatientIndex)
        .filter(PatientIndex.guid.in_(queryable))
        .all()
    ) if queryable else []
    flags_by_guid = {
        str(p.guid): {
            "ehds_opt_out": p.ehds_opt_out,
            "quality_registry_opt_out": p.quality_registry_opt_out,
            "consented_research_projects": p.consented_research_projects or [],
        }
        for p in rows
    }

    allowed = []
    excluded = []
    for g in guids:
        if str(g) in malformed:
            # Never allowed, and named rather than silently dropped — a guid
            # that vanished from both lists would look like a shorter cohort.
            excluded.append({"patient_guid": g, "reason": "malformed_guid"})
            continue
        ok, reason = evaluate_patient(
            flags_by_guid.get(str(g), {}), purpose, reader_projects)
        if ok:
            allowed.append(g)
        else:
            excluded.append({"patient_guid": g, "reason": reason})

    return jsonify({
        "purpose": purpose,
        "allowed": allowed,
        "excluded": excluded,
    })


@bp.route("/<guid>/euips-sections", methods=["GET"])
@require_auth
def euips_section_status(guid):
    """euIPS section coverage for one patient — #791. Read-only, COMPUTED.

    Deliberately not backed by a table. A stored copy of a derivable fact is
    the shape that produced #779 (two identifier spaces compared as if one) and
    #771 (two GUIDs for one object), so the status is derived from the
    patient's `fhir_resources` on every call.

    Each section is PRESENT, EXPLICITLY_ABSENT or MISSING. That distinction is
    the point: the euIPS guideline requires a required section to state "no
    known allergies" rather than be empty, and before this "no row" could not
    be told apart from "the clinician recorded nothing to report". Measured
    2026-10-07, 110 of 150 patients had no rows in any section.

    `conformant` reports only that every REQUIRED section is PRESENT or
    EXPLICITLY_ABSENT. It is not a conformance claim: the source document
    states the EHDS technical specifications were not confirmed adopted, and
    the section codes in the catalogue are not yet verified against the
    published IG (`codes_verified` below says so in the response rather than
    leaving the caller to assume).
    """
    if not _is_uuid(guid):
        return jsonify({"error": "malformed patient guid"}), 400

    # Accepts the platform guid OR the FHIR resource_id — see
    # _patient_by_either_id. The 400 guard above still rejects a value that is
    # not a UUID at all; every resource_id this service mints is a uuid4.
    patient = _patient_by_either_id(guid)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404

    # Current versions only (#1044): a superseded version is history (#934),
    # and counting it made a section read PRESENT on content that had been
    # replaced.
    rows = (db.session.query(FhirResource)
            .filter(FhirResource.patient_guid == patient.guid)
            .filter(FhirResource.status == "active")
            .all())
    status = euips.status_for_resources(rows)

    sections = []
    for s in euips.SECTIONS:
        sections.append({
            "key": s.key,
            "title": s.title,
            "obligation": s.obligation,
            # #906: present only where EPS differs, so a reader sees the two
            # divergences rather than comparing seventeen identical pairs.
            "obligation_eps": s.obligation_eps,
            "status": status[s.key],
            "resource_types": list(s.resource_types),
        })

    # IPS, explicitly (#906). Kept under this name and this meaning so the
    # callers already reading it are not silently re-answered; the EPS answer
    # is alongside it in `conformance` below, not in place of it.
    missing_required = [k for k in euips.required_keys(euips.PROFILE_IPS)
                        if status[k] == euips.MISSING]

    return jsonify({
        "patient_guid": str(patient.guid),
        "generation_batch_guid": (str(patient.generation_batch_guid)
                                  if patient.generation_batch_guid else None),
        "sections": sections,
        "summary": {
            lvl: {
                st: sum(1 for s in euips.SECTIONS
                        if s.obligation == lvl and status[s.key] == st)
                for st in (euips.PRESENT, euips.EXPLICITLY_ABSENT,
                           euips.MISSING)
            }
            for lvl in euips.OBLIGATION_ORDER
        },
        "required_sections_missing": missing_required,
        # #882 — EPS declares two FREE-TEXT sections this service does not
        # carry. Reported separately rather than as two permanently MISSING
        # rows above: MISSING would say "this patient lacks it", when the truth
        # is "we do not carry this section at all". A caller building an EPS
        # document needs to know the difference.
        "eps_sections_declared_not_carried": [
            {"loinc": s["loinc"], "title": s["title"],
             "eps_unique": s["eps_unique"]}
            for s in euips.EPS_TEXT_SECTIONS
        ],
        # Unqualified, and therefore IPS — unchanged in value and now
        # explicit in the response via `conformant_profile`, because #906
        # found that an unqualified "conformant" is a question with two
        # answers. The EPS answer is in `conformance`.
        "conformant": euips.is_conformant(status, profile=euips.PROFILE_IPS),
        "conformant_profile": euips.PROFILE_IPS,
        # Both answers, named. A diagnostic surface should report rather than
        # choose on its caller's behalf — choosing is what made the single
        # field ambiguous.
        "conformance": euips.conformance(status),
        # Stated in the response, not buried in a docstring: a caller must not
        # read `conformant` as an EU conformance claim.
        "codes_verified": euips.CODES_VERIFIED,
        # #885: the flag alone is not a verifiable claim — a caller needs to
        # know WHICH guide was checked and when, not least because the EPS
        # one is a ballot that changes.
        "codes_verified_against": euips.CODES_VERIFIED_AGAINST,
        "disclaimer": (
            "Checks the obligation levels described in "
            "docs/EU_Patient_Summary_ICD11.docx. NOT a claim of EU/EHDS "
            "conformance: the implementing acts were not confirmed adopted as "
            "of October 2026, and the section codes are not yet verified "
            "against the published IPS implementation guide."
        ),
    })


def _summary_reader_patient(guid):
    """The ONE gate for patient-content reads behind `@require_auth_or_care_bearer`
    (operator 2026-11-26: a professional's own SSO bearer is admitted without
    an eps users row, scoped by `affiliations[].care_unit_guid` in
    `patient_export`, as the /clinics picker is):
    `/euips-summary` (#980) and `/patientkort`. Returns `(patient, None)` or
    `(None, response)`.

    Shared rather than copied so the two reads cannot drift apart: the card
    carries the summary, so a looser card gate would be a back door to it.

    * malformed guid -> 400;
    * unknown patient and out-of-scope patient -> the SAME 404, so the guid's
      existence is not confirmed;
    * a scope check that FAILS -> 503 `scope_undetermined`, never "not found".

    Scope is `patient_export.exportable`, the one authoritative "may this
    reader see this patient".
    """
    from app.services import patient_export as px

    not_found = (jsonify({"error": "patient not found"}), 404)
    if not is_uuid(guid):
        return None, (jsonify({"error": "malformed patient guid"}), 400)
    patient = _patient_by_either_id(guid)
    if not patient:
        return None, not_found
    try:
        allowed, _ = px.exportable([str(patient.guid)])
    except Exception as exc:  # noqa: BLE001
        return None, (jsonify({
            "error": "scope_undetermined",
            "message": ("whether this reader may see the patient could not be "
                        "established; refused rather than served unchecked"),
            "detail": type(exc).__name__,
        }), 503)
    if str(patient.guid) not in {str(a) for a in allowed}:
        return None, not_found
    return patient, None


@bp.route("/<guid>/euips-summary", methods=["GET"])
@require_auth_or_care_bearer
def euips_summary(guid):
    """#980 — the live euIPS summary: each section's status AND its entries.

    The sibling of `/euips-sections`, which returns status only. Composition
    is `app/services/euips_summary.compose`, reusing `euips_sections`'s own
    classification, so the two answers cannot disagree.

    SCOPED like `/state`: through `patient_export.exportable`, the one
    authoritative "may this reader see this patient", not a third copy of the
    rule. Out of scope answers the SAME 404 as a missing patient, so the guid's
    existence is not confirmed.

    TWO DELIBERATE DIFFERENCES FROM `/state`, both because this returns
    clinical CONTENT:

    * If `exportable` FAILS, this answers 503, not 404. `/state` folds an
      exception into `allowed = []` and so reports "not found" when the truth
      is "could not check" — #827's shape.
    * The read is AUDITED, as `/snapshots/<guid>/bundle` is. `/state` is not.

    `fhir_resources` has no authoring-clinic column, so spärr cannot be
    applied per resource here; scope is per patient, via `exportable`.

    `?include=resource` (#1061): every entry and absent assertion also
    carries the stored R5 `resource`. Same gate, same audit row (its detail
    says `resources: true`). record.pdhc asks for it to build the HL7 Europe
    Patient Summary document, so eps stays the ONE builder of the sections.
    Any other `include` value is a 400, so a typo is not silently a summary
    without resources.
    """
    from app.services import euips_summary as summ
    from app.services.audit_service import log_event

    include = (request.args.get("include") or "").strip()
    if include not in ("", "resource"):
        return jsonify({"error": "bad_include",
                        "message": "include must be 'resource' or absent"}), 400
    with_resources = include == "resource"

    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused

    # Current versions only (#1044). Without the filter every superseded
    # version was returned as an entry of its own, so an entry that got a new
    # version (a CDR link, an amended endorsement) was shown twice, once with
    # its old content.
    rows = (db.session.query(FhirResource)
            .filter(FhirResource.patient_guid == patient.guid)
            .filter(FhirResource.status == "active").all())
    sections = summ.compose(rows, include_resources=with_resources)
    status = {s["key"]: s["status"] for s in sections}

    detail = {"entries": sum(len(s["entries"]) for s in sections),
              "sections_present": sum(1 for s in sections
                                      if s["status"] == euips.PRESENT)}
    if with_resources:
        detail["resources"] = True
    log_event("euips_summary_read", patient_guid=patient.guid, detail=detail)
    db.session.commit()

    return jsonify({
        "patient_guid": str(patient.guid),
        "source": "ips",
        "sections": sections,
        "eps_sections_declared_not_carried": [
            {"loinc": s["loinc"], "title": s["title"],
             "eps_unique": s["eps_unique"]}
            for s in euips.EPS_TEXT_SECTIONS
        ],
        "conformance": euips.conformance(status),
        "codes_verified": euips.CODES_VERIFIED,
        "codes_verified_against": euips.CODES_VERIFIED_AGAINST,
    })


@bp.route("/<guid>/patientkort", methods=["GET"])
@require_auth_or_care_bearer
def patientkort(guid):
    """The shared patient card's view-model, for dashboard.pdhc and record.pdhc.

    `{"patientkort": pk, "version": 1}` where `pk` is exactly what
    `_patientkort.html` renders, built by the SAME function as eps's own
    patient page (`admin._patientkort`), so the three cards cannot disagree.

    GATED EXACTLY AS `/euips-summary` — `@require_auth` and the shared
    `_summary_reader_patient` (400 / same 404 / 503), and AUDITED like it. The
    card carries the summary, so it must not be the looser door to it.

    Spärr: like the summary, `fhir_resources` has no authoring-clinic column,
    so nothing is filtered per resource. The block BANNER is the PDL Ch 4 §4
    ¶3 notice and is shown to every reader; who set a block is withheld from
    a reader outside the block's source scope, exactly as `GET .../blocks`
    redacts `created_by_user_guid`.

    JSON-safe by construction: `patientkort_view.build` emits strings, numbers,
    booleans, None, lists and dicts only (a test round-trips it).
    """
    from app.admin import _patientkort
    from app.api.blocks_routes import _scope_visible_to_caller
    from app.services import patient_export as px
    from app.services.audit_service import log_event

    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused

    pk = _patientkort(patient, block_detail_visible=(
        None if px.is_admin() else _scope_visible_to_caller))

    log_event("patientkort_read", patient_guid=patient.guid,
              detail={"entries": sum(s["count"] for s in pk["sections"]
                                     if s["state"] == "present"),
                      "diagnoses": len(pk["diagnoses"]),
                      "sections_state": pk["sections_state"]})
    db.session.commit()
    return jsonify({"patientkort": pk, "version": 1})


# ── #1104: care view of next-of-kin (anhörig) read access ───────────────────
# All three are gated EXACTLY as /patientkort — require_auth_or_care_bearer +
# _summary_reader_patient (400 / SAME 404 for unknown-or-out-of-scope / 503). A
# relative, or any professional not affiliated to the patient's unit, gets the
# same 404 as nobody: empty export scope -> patient not in `exportable`.

@bp.route("/<guid>/proxy-grants", methods=["GET"])
@require_auth_or_care_bearer
def care_list_proxy_grants(guid):
    """Which next-of-kin may READ this patient (active grants only). #1104."""
    from app.models.patient_proxy_grant import PatientProxyGrant
    from app.services.audit_service import log_event
    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused
    rows = (db.session.query(PatientProxyGrant)
            .filter(PatientProxyGrant.patient_guid == patient.guid)
            .order_by(PatientProxyGrant.granted_at.desc()).all())
    active = [r for r in rows if r.is_active()]
    log_event("proxy_grants_read", patient_guid=patient.guid,
              detail={"active": len(active)})
    db.session.commit()
    return jsonify({"patient_guid": str(patient.guid), "count": len(active),
                    "grants": [r.to_dict() for r in active]})


@bp.route("/<guid>/proxy-grants/<grant_guid>/revoke", methods=["POST"])
@require_auth_or_care_bearer
def care_revoke_proxy_grant(guid, grant_guid):
    """A professional at the patient's unit withdraws a next-of-kin grant
    ("dra in för vården"), #1104. Same gate as the read. Idempotent: an
    already-revoked grant returns 200. revoked_by_role = 'care'."""
    from app.models.patient_proxy_grant import PatientProxyGrant, ENDED_BY_CARE
    from app.services.audit_service import log_event
    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused
    if not is_uuid(grant_guid):
        return jsonify({"error": "malformed grant guid"}), 400
    grant = (db.session.query(PatientProxyGrant)
             .filter(PatientProxyGrant.guid == uuid.UUID(str(grant_guid)))
             .first())
    # A grant for another patient is reported ABSENT, like the patient-facing
    # revoke, so a caller learns nothing about guids that are not in scope.
    if grant is None or str(grant.patient_guid) != str(patient.guid):
        return jsonify({"error": "grant not found"}), 404
    if grant.revoked_at is not None:
        return jsonify(grant.to_dict()), 200  # idempotent
    blob = getattr(g, "bearer_blob", None) or {}
    actor = blob.get("user_guid")
    data = request.get_json(silent=True) or {}
    grant.revoked_at = datetime.now(timezone.utc)
    grant.revoked_by_user_guid = uuid.UUID(str(actor)) if actor else None
    grant.revoked_by_role = ENDED_BY_CARE
    grant.revoked_reason = (data.get("reason") or None)
    log_event("proxy_grant_revoked", patient_guid=patient.guid,
              detail={"grant_guid": str(grant.guid), "revoked_by_role": "care",
                      "proxy_user_guid": str(grant.proxy_user_guid),
                      "reason": grant.revoked_reason})
    db.session.commit()
    return jsonify({"revoked": grant.to_dict()}), 200


@bp.route("/<guid>/proxy-access-log", methods=["GET"])
@require_auth_or_care_bearer
def care_proxy_access_log(guid):
    """Who logged in as a next-of-kin and what was read or refused, newest
    first (#1104, the operator's logging requirement). The eps proxy audit
    (proxy_access_granted / proxy_access_refused) for this patient. Same gate."""
    from app.models.audit_log import AuditLog
    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
    except (TypeError, ValueError):
        limit = 100
    rows = (db.session.query(AuditLog)
            .filter(AuditLog.patient_guid == patient.guid)
            .filter(AuditLog.event_type.in_(
                ["proxy_access_granted", "proxy_access_refused"]))
            .order_by(AuditLog.created_at.desc()).limit(limit).all())
    return jsonify({"patient_guid": str(patient.guid),
                    "count": len(rows),
                    "events": [r.to_dict() for r in rows]})


@bp.route("/<guid>/conditions/sync-from-cdr", methods=["POST"])
@require_auth_or_care_bearer
def conditions_sync_from_cdr(guid):
    """#1070: bring this patient's EPS problem list up to the CDR, NOW.

    icd11.pdhc calls it right after writing a diagnosis, with the clinician's
    own bearer, so the patient card in dashboard shows the diagnosis when the
    clinician goes back. The request carries NO diagnosis: eps re-reads the
    patient's Conditions from the CDR with its own read-only key and derives
    them (`cdr_condition_sync`). So this door cannot be used to write a
    diagnosis into the EPS, only to make the EPS catch up with the record.

    Gated like the card itself (`_summary_reader_patient`: 400 / same 404 /
    503), so a caller can only refresh a patient it may read. Unconfigured ->
    503 by name; a CDR that does not answer -> 502 (cron catches up later).
    """
    from app.services import cdr_condition_sync as sync

    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused
    actor = (getattr(g, "access_blob", None) or {}).get("email") or "api-key"
    try:
        counts = sync.sync_patient(str(patient.guid), trigger=f"api:{actor}"[:120])
    except sync.CdrSyncNotConfigured as exc:
        return jsonify({"error": "cdr_sync_not_configured", "message": str(exc)}), 503
    except sync.CdrSyncUnavailable as exc:
        db.session.rollback()
        return jsonify({"error": "cdr_unavailable", "message": str(exc)}), 502
    return jsonify({"patient_guid": str(patient.guid), **counts})


@bp.route("/<guid>/patient-reported/sync-from-cdr", methods=["POST"])
@require_auth_or_care_bearer
def patient_reported_sync_from_cdr(guid):
    """#1070 part 2: bring what care ENDORSED of this patient's own answers
    (allergies, warnings, medication, ...) onto the card, NOW.

    dashboard.pdhc calls it right after a review decision, with the
    clinician's own bearer. Like `/conditions/sync-from-cdr` the request
    carries no content: eps re-reads the endorsement rows from the CDR with its
    own key. Gated like the card (`_summary_reader_patient`).
    """
    from app.services import cdr_condition_sync as sync

    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused
    actor = (getattr(g, "access_blob", None) or {}).get("email") or "api-key"
    try:
        counts = sync.sync_patient_reported(str(patient.guid), trigger=f"api:{actor}"[:120])
    except sync.CdrSyncNotConfigured as exc:
        return jsonify({"error": "cdr_sync_not_configured", "message": str(exc)}), 503
    except sync.CdrSyncUnavailable as exc:
        db.session.rollback()
        return jsonify({"error": "cdr_unavailable", "message": str(exc)}), 502
    return jsonify({"patient_guid": str(patient.guid), **counts})


@bp.route("/<guid>/alerts/sync-from-cdr", methods=["POST"])
@require_auth_or_care_bearer
def alerts_sync_from_cdr(guid):
    """Operator 2026-12-02: alert information (allergies, medical alerts) is
    changed in ONE place, the CDR; bring this patient's EPS copy up to it NOW.

    dashboard.pdhc calls it right after writing to the CDR, with the
    clinician's own bearer. The request carries no content: eps re-reads the
    patient's AllergyIntolerance and Flag rows with its own read-only key
    (`cdr_alert_sync`). Gated like the card (`_summary_reader_patient`).
    """
    from app.services import cdr_alert_sync as sync

    patient, refused = _summary_reader_patient(guid)
    if refused is not None:
        return refused
    actor = (getattr(g, "access_blob", None) or {}).get("email") or "api-key"
    try:
        counts = sync.sync_patient(str(patient.guid), trigger=f"api:{actor}"[:120])
    except sync.NotConfigured as exc:
        return jsonify({"error": "cdr_sync_not_configured", "message": str(exc)}), 503
    except sync.Unavailable as exc:
        db.session.rollback()
        return jsonify({"error": "cdr_unavailable", "message": str(exc)}), 502
    return jsonify({"patient_guid": str(patient.guid), **counts})


@bp.route("/<guid>/euips-header", methods=["GET"])
@require_auth
def euips_header_status(guid):
    """euIPS document-header coverage for one patient — #792. COMPUTED.

    The companion to `/euips-sections`. The sections are the summary's content;
    the header is what makes it a document — who the patient is, who may be
    contacted, who pays, who authored and attests to it, who keeps it, in what
    language and country.

    Derived on every call for the same reason the section status is: a stored
    copy of a derivable fact is the shape that produced #779 (two identifier
    spaces compared as one) and #771 (two GUIDs for one object).

    `legal_guardian` reports `not_applicable` for an adult rather than
    `missing`. That distinction is the point of #792's data-quality note: an
    adult without a guardian is correct, and scoring it as a gap would push
    the generator toward manufacturing one.

    THE CUSTODIAN IS DERIVED FROM THE CLINIC ASSIGNMENT, never from the
    Patient's `managingOrganization`. `custodian_mismatch` is non-null when
    those two disagree — the #768 shape, where three organisation identifiers
    on one datapoint failed to collapse. The assignment wins and the
    disagreement is reported rather than silently resolved.
    """
    if not _is_uuid(guid):
        return jsonify({"error": "malformed patient guid"}), 400

    # Accepts the platform guid OR the FHIR resource_id — see
    # _patient_by_either_id. The 400 guard above still rejects a value that is
    # not a UUID at all; every resource_id this service mints is a uuid4.
    patient = _patient_by_either_id(guid)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404

    rows = (db.session.query(FhirResource)
            .filter(FhirResource.patient_guid == patient.guid)
            .filter(FhirResource.status == "active")
            .all())
    patient_json = next(
        (r.resource_json for r in rows if r.resource_type == "Patient"), None)
    if patient_json is None:
        # The index row exists but the Patient resource does not — report it
        # rather than 500ing, which is what #730 taught about a gate that
        # answers with an exception instead of a verdict.
        return jsonify({"error": "patient index row has no active Patient "
                                 "resource"}), 409

    related = [r.resource_json for r in rows
               if r.resource_type == "RelatedPerson"]
    coverage = [r.resource_json for r in rows if r.resource_type == "Coverage"]

    # Build the real document so the header reported is the header shipped,
    # not a second opinion about it. Asking the generator is what keeps this
    # endpoint from drifting away from the bundle.
    bundle = generate_ips_bundle(patient)
    composition = next(
        (e["resource"] for e in bundle.get("entry", ())
         if e.get("resource", {}).get("resourceType") == "Composition"), None)

    status = euips_hdr.header_status(
        patient_json=patient_json, related=related, coverage=coverage,
        composition=composition)

    clinic = _custodian_clinic(patient)
    status.update({
        "patient_guid": str(patient.guid),
        "custodian": {
            "organisation_guid": (str(clinic.organisation_guid)
                                  if clinic else None),
            "name": clinic.name if clinic else None,
            "source": "PatientClinicAssignment (authoritative)",
        },
        "custodian_mismatch": custodian_disagreement(patient_json, clinic),
        "language": composition.get("language") if composition else None,
        "country_of_origin": euips_hdr.COUNTRY_OF_ORIGIN,
        "disclaimer": (
            "Reports the document-header elements described in "
            "docs/EU_Patient_Summary_ICD11.docx. NOT a claim of EU/EHDS "
            "conformance: the implementing acts were not confirmed adopted as "
            "of October 2026, and neither the codes nor the R5 element shapes "
            "here are verified against the published IPS implementation guide."
        ),
    })
    return jsonify(status)


@bp.route("/external-summary", methods=["POST"])
@require_auth
@require_scope(SCOPE_EXTERNAL_SUMMARY)
def external_summary():
    """De-identified IPS summary for an external read grant (2026-11-19).

    Machine-only (scope `external:summary`, held by the CDRs' own ips keys):
    the CDR has already checked the grant, its organisations and consent, and
    asks only for patients it is about to serve. Body {"patient_guids": [...]}.
    What comes back, and why nothing else does: app/services/external_summary.
    """
    from app.services import external_summary as ext
    from app.services.audit_service import log_event

    data = request.get_json(silent=True) or {}
    guids = data.get("patient_guids")
    if not isinstance(guids, list) or not guids:
        return jsonify({"error": "patient_guids must be a non-empty list"}), 400
    if len(guids) > ext.MAX_PATIENTS:
        return jsonify({"error": f"at most {ext.MAX_PATIENTS} patients per call"}), 400
    if not all(isinstance(x, str) and is_uuid(x) for x in guids):
        return jsonify({"error": "every patient guid must be a uuid"}), 400
    out = ext.summarise(guids)
    try:
        log_event("external_summary_read", detail={
            "n_requested": len(guids), "n_returned": len(out),
            "grant_guid": (data.get("grant_guid") or None)})
    except Exception:  # noqa: BLE001 -- audit must not break the read
        current_app.logger.exception("external_summary audit failed")
    return jsonify({"patients": out})
