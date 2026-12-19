"""Patient-self clinical reads — the patient reading THEIR OWN record (#1120).

Distinct from the care/professional summary routes (`/euips-summary`,
`/patientkort`, `/patient-extract`), which are gated by
`require_auth_or_care_bearer` + `patient_export.exportable` (professional
affiliation scope) and REJECT a patient's own bearer. This surface is the
patient's OWN door, gated by `require_patient` (identity from the SSO blob,
`g.patient_guid`), mirroring `patient_blocks_routes` / `patient_consents_routes`.

Spärr and consent are deliberately NOT applied here: spärr hides data from
OTHER care providers, never from the patient (`care_access_policy` has no
self-access branch, by design), and EPS/analysis consent gates only secondary
use, not `patient_access` (`consent_policy`). So a patient sees ALL of their
own active medications.

No minor/age gate, by operator decision 2026-12-18: no patient-self surface in
eps gates by age today (blocks and consents do not), and the platform-wide
minor / vårdnadshavare patient-self access policy is tracked in #1122.
"""
import uuid

from flask import Blueprint, g, jsonify, request

from app.models.base import db
from app.models.fhir_resource import FhirResource
from app.services import euips_summary as summ
from app.services.auth_service import require_patient

bp = Blueprint("patient_self_api", __name__, url_prefix="/api/v1/patient-self")

#: The IPS medication section's resource types.
_MED_TYPES = ("MedicationStatement", "MedicationRequest")


def _patient_audit(event_type, *, detail):
    """An audit row with the PATIENT as actor. `log_event` attributes to
    `g.current_user`, which `require_patient` leaves None, so the patient-self
    surfaces fill the actor fields explicitly (pattern: patient_blocks_routes)."""
    from app.models.audit_log import AuditLog
    entry = AuditLog(
        actor_guid=uuid.UUID(str(g.patient_guid)),
        actor_type="patient",
        actor_label=f"patient:{g.patient_guid}",
        patient_guid=uuid.UUID(str(g.patient_guid)),
        event_type=event_type,
        request_path=request.path,
        request_method=request.method,
        ip_address=request.remote_addr,
        session_id=(g.access_blob.get("session_id")
                    if isinstance(getattr(g, "access_blob", None), dict) else None),
        detail=detail,
    )
    db.session.add(entry)
    db.session.flush()
    return entry


def _dosage(rj: dict) -> str | None:
    """Dosage as one line, from `dosage[].text` — eps stores it there and
    `euips_summary.entry` omits it (same join as admin's detail column)."""
    text = "; ".join(d.get("text") for d in (rj.get("dosage") or [])
                     if isinstance(d, dict) and d.get("text"))
    return text or None


@bp.route("/medications", methods=["GET"])
@require_patient
def medications():
    """The patient's own current medicines: name, dosage, status, source.

    `status == 'active'` returns each medicine once at its current version —
    the #1049 "latest endorsed card version wins" rule expressed consumer-side
    (superseded/retired drop out), the same filter the care summary route uses.
    """
    try:
        pg = uuid.UUID(str(g.patient_guid))
    except (ValueError, TypeError):
        return jsonify({"error": "malformed patient guid"}), 400

    rows = (FhirResource.query
            .filter(FhirResource.patient_guid == pg,
                    FhirResource.status == "active",
                    FhirResource.resource_type.in_(_MED_TYPES))
            .all())
    meds = []
    for row in rows:
        e = summ.entry(row)
        rj = row.resource_json if isinstance(row.resource_json, dict) else {}
        meds.append({
            "name": e.get("display"),
            "dosage": _dosage(rj),
            "status": e.get("status"),
            "date": e.get("date"),
            # `provenance` is set only for a patient-reported, care-endorsed
            # entry (#1044); absent means care recorded the medicine directly.
            "source": ("patient-reported-endorsed" if e.get("provenance")
                       else "care-recorded"),
        })
    meds.sort(key=lambda m: (m["name"] or "").lower())
    _patient_audit("patient_self_medications_read", detail={"count": len(meds)})
    db.session.commit()
    return jsonify({"medications": meds})
