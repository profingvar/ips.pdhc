"""The patient asks for her personal data to be corrected (operator 2026-12-03).

    POST /api/v1/patient/identity-corrections   {fields, message} -> 201 {guid, status}
    GET  /api/v1/patient/identity-corrections   -> her own requests, newest first

Called by patientapp.pdhc with the PATIENT'S OWN sso bearer; no service key.
The patient is the account's linked eps patient (``require_linked_patient``),
never a guid from the request. Nothing about the patient is changed here: an
SU admin decides in the eps admin UI (``admin.handle_identity_correction``)
and corrects through the existing SU identity edit.

Audit: the request and a refusal for too many open requests are logged with
the patient as actor. The detail names the FIELDS only, never the message,
which is free text and may hold a personnummer.
"""
from uuid import UUID

from flask import Blueprint, g, jsonify, request

from app.models.base import db
from app.models.identity_correction_request import (
    CORRECTION_FIELDS, MAX_OPEN_PER_PATIENT, MESSAGE_MAX, STATUS_OPEN,
    IdentityCorrectionRequest,
)
from app.models.patient_index import PatientIndex
from app.services.audit_service import ACTOR_PATIENT, log_event
from app.services.auth_service import require_auth_or_care_bearer, require_linked_patient

bp = Blueprint("patient_identity_corrections_api", __name__,
               url_prefix="/api/v1/patient/identity-corrections")


def _bad(code, message, status):
    return jsonify({"error": code, "message": message}), status


def _patient():
    try:
        return db.session.get(PatientIndex, UUID(str(g.patient_guid)))
    except (ValueError, TypeError):
        return None


def _as_patient(row):
    """log_event names the actor from g.current_user, which a patient does not
    have; set the patient as actor, as the other patient surfaces do."""
    row.actor_type = ACTOR_PATIENT
    row.actor_guid = UUID(str(g.patient_guid))
    row.actor_label = f"patient:{g.patient_guid}"
    return row


def clean_request(payload) -> tuple[list[str] | None, str | None, str | None]:
    """(fields, message, error code). Pure, so the rules are tested alone.

    fields: a non-empty subset of CORRECTION_FIELDS, kept in that order,
    duplicates folded. message: required, stripped, at most MESSAGE_MAX.
    """
    if not isinstance(payload, dict):
        return None, None, "bad_request"
    raw = payload.get("fields")
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) for x in raw):
        return None, None, "fields_required"
    if any(x not in CORRECTION_FIELDS for x in raw):
        return None, None, "unknown_field"
    fields = [f for f in CORRECTION_FIELDS if f in raw]
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return None, None, "message_required"
    message = message.strip()
    if len(message) > MESSAGE_MAX:
        return None, None, "message_too_long"
    return fields, message, None


_ERRORS = {
    "bad_request": "Body must be a JSON object",
    "fields_required": "fields must be a non-empty list",
    "unknown_field": f"fields may only hold {', '.join(CORRECTION_FIELDS)}",
    "message_required": "message is required",
    "message_too_long": f"message is longer than {MESSAGE_MAX} characters",
}


@bp.route("", methods=["POST"])
@require_linked_patient
def create_correction():
    patient = _patient()
    if patient is None:
        return _bad("patient_not_found", "Patient record not found in eps", 404)
    fields, message, err = clean_request(request.get_json(silent=True))
    if err:
        return _bad(err, _ERRORS[err], 400)

    open_count = (db.session.query(IdentityCorrectionRequest)
                  .filter_by(patient_guid=patient.guid, status=STATUS_OPEN).count())
    if open_count >= MAX_OPEN_PER_PATIENT:
        _as_patient(log_event("patient.identity_correction_refused",
                              patient_guid=patient.guid,
                              resource_type="IdentityCorrectionRequest",
                              detail={"reason": "too_many_open", "fields": fields}))
        db.session.commit()
        return _bad("too_many_open",
                    f"At most {MAX_OPEN_PER_PATIENT} open requests per patient", 409)

    row = IdentityCorrectionRequest(patient_guid=patient.guid, fields=fields,
                                    message=message, status=STATUS_OPEN)
    db.session.add(row)
    db.session.flush()
    _as_patient(log_event("patient.identity_correction_requested",
                          patient_guid=patient.guid,
                          resource_type="IdentityCorrectionRequest",
                          resource_guid=row.guid, detail={"fields": fields}))
    db.session.commit()
    return jsonify({"guid": str(row.guid), "status": row.status}), 201


@bp.route("", methods=["GET"])
@require_linked_patient
def list_own_corrections():
    patient = _patient()
    if patient is None:
        return _bad("patient_not_found", "Patient record not found in eps", 404)
    rows = (db.session.query(IdentityCorrectionRequest)
            .filter_by(patient_guid=patient.guid)
            .order_by(IdentityCorrectionRequest.created_at.desc()).limit(50).all())
    return jsonify({"items": [r.patient_view() for r in rows]}), 200



# ── SU: which patients have OPEN requests (operator 2026-12-03) ────────────
#
# For dashboard.pdhc's patient list: one call per list, so an SU sees the mark
# on every row whatever unit the patient belongs to (the unit rosters cover
# only the caller's own units). SU only; anyone else is 403 and logged.

def reader_is_su() -> bool:
    """SU per eps's user row OR the SSO blob. A care bearer whose email
    matches an eps users row is judged by that row's is_superuser, which can
    lag sso; the blob is what sso says now."""
    from app.services import patient_export as px
    blob = getattr(g, "access_blob", None) or {}
    return px.is_admin() or blob.get("is_su_admin") is True


open_bp = Blueprint("identity_corrections_open_api", __name__,
                    url_prefix="/api/v1/identity-corrections")


def _open_counts():
    from sqlalchemy import func
    rows = (db.session.query(IdentityCorrectionRequest.patient_guid,
                             func.count(IdentityCorrectionRequest.guid))
            .filter(IdentityCorrectionRequest.status == "open")
            .group_by(IdentityCorrectionRequest.patient_guid).all())
    return {str(pg): n for pg, n in rows}


@open_bp.route("/open", methods=["GET"])
@require_auth_or_care_bearer
def open_counts():
    if not reader_is_su():
        log_event("identity_corrections.open_list_refused", detail={"reason": "not_su_admin"})
        db.session.commit()
        return jsonify({"error": "su_only"}), 403
    counts = _open_counts()
    log_event("identity_corrections.open_listed", detail={"patients": len(counts)})
    db.session.commit()
    return jsonify({"patients": counts})
