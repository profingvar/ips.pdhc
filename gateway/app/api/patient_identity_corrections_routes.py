"""Correction requests of a patient's personal data: the SU side only.

Operator 2026-12-03, in two steps: patients asked through patientapp
("alternativ 1"), then "Patientappen ska inte ha ändringsknapp ... ta inte
emot rättelsebegäran". So eps no longer takes requests from patients: the
patient routes (POST/GET /api/v1/patient/identity-corrections) are GONE, not
switched off. The table and the SU views stay (empty unless a row exists);
an SU changes identity directly with the SU identity edit.
"""
from flask import Blueprint, g, jsonify

from app.models.base import db
from app.models.identity_correction_request import IdentityCorrectionRequest
from app.services.audit_service import log_event
from app.services.auth_service import require_auth_or_care_bearer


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
