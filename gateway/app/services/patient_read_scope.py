"""Who may read WHICH patient on the FHIR / search / IPS-card surface (QC DEBT-42).

Before this module, `/fhir/Patient/<id>`, `/fhir/Patient/<id>/$ips`,
`/fhir/<type>`, `GET /fhir/Patient?identifier=`, `POST /api/v1/patients/search`
and `/api/v1/ips/cards*` were behind `@require_auth` and nothing else: any
authenticated caller -- a professional at clinic A, or a service key minted
for `blocks:read` -- read any patient.

What is enforced now, per kind of caller:

* AUTH_DISABLED (tests, local dev): unchanged, everything.
* **Service API key** (`Authorization: ApiKey ...`):
    - a key with NO scopes (`scopes=[]`, every key minted before #903) is a
      legacy service key and keeps the access it had. request, dashboard,
      cdr, gateway, mirror, analyse, rosetta and patientapp integrations
      are not changed by this module.
    - a key carrying `fhir:read` (or `fhir:write`) reads, whatever else it holds.
    - a key whose scopes are ALL known narrow service scopes
      (`NARROW_SERVICE_SCOPES`: blocks:read, consents:emit, implants:write,
      external:summary, patients:*) is REFUSED here (403). It was minted for
      one door and must not open patient summaries.
    - a key carrying a scope this module does not know keeps legacy access
      (fail-open on the unknown, deliberately: an unknown scope means a key
      whose purpose eps cannot judge, and breaking a live integration is
      the larger risk). Logged as a deploy caveat.
* **SU** (local eps user with `is_superuser`): everything.
* **Professional SSO bearer** (any other `require_auth` user): only patients
  with an ACTIVE clinic assignment at a clinic the user is assigned to --
  exactly `blocks_routes._can_act_on_patient`, the #899 rule. Direct reads
  answer 403; searches and lists are filtered to that set.
"""
from __future__ import annotations

from flask import current_app, g

from app.models.base import db
from app.models.patient_index import PatientIndex, PatientClinicAssignment
from app.services.auth_service import (
    SCOPE_BLOCKS_READ,
    SCOPE_CONSENTS_EMIT,
    SCOPE_EXTERNAL_SUMMARY,
    SCOPE_IMPLANTS_WRITE,
    SCOPE_PATIENTS_IDENTIFIER_MATCH,
    SCOPE_PATIENTS_PROXY_ADMIN,
    SCOPE_PATIENTS_SELF_REGISTER,
)

#: A key holding either reads the FHIR / search / card surface.
SCOPE_FHIR_READ = "fhir:read"
SCOPE_FHIR_WRITE = "fhir:write"
FHIR_SCOPES = frozenset({SCOPE_FHIR_READ, SCOPE_FHIR_WRITE})

#: Scopes that open ONE machine door each and nothing else.
NARROW_SERVICE_SCOPES = frozenset({
    SCOPE_BLOCKS_READ,
    SCOPE_CONSENTS_EMIT,
    SCOPE_EXTERNAL_SUMMARY,
    SCOPE_IMPLANTS_WRITE,
    SCOPE_PATIENTS_IDENTIFIER_MATCH,
    SCOPE_PATIENTS_PROXY_ADMIN,
    SCOPE_PATIENTS_SELF_REGISTER,
})

#: Every scope eps knows. `POST /api/v1/auth/keys` accepts only these.
KNOWN_EPS_SCOPES = NARROW_SERVICE_SCOPES | FHIR_SCOPES


def _held_scopes(api_key) -> set[str] | None:
    """The key's scopes as a set, or None when the value is malformed."""
    held = api_key.scopes or []
    if not isinstance(held, (list, tuple, set, frozenset)):
        return None
    return {str(x) for x in held}


def key_may_read_patient_content(api_key) -> bool:
    """The service-key rule described in the module docstring."""
    held = _held_scopes(api_key)
    if held is None:
        return False  # malformed: deny (the #804 shape)
    if not held:
        return True  # legacy unscoped service key: unchanged
    if held & FHIR_SCOPES:
        return True
    if held <= NARROW_SERVICE_SCOPES:
        return False  # only narrow doors: not this one
    return True  # carries a scope eps does not know: legacy behaviour


def caller_kind() -> str:
    """'dev', 'service_key', 'su' or 'professional'."""
    if current_app.config.get("AUTH_DISABLED"):
        return "dev"
    if getattr(g, "api_key", None) is not None:
        return "service_key"
    user = getattr(g, "current_user", None)
    if user is not None and getattr(user, "is_superuser", False):
        return "su"
    blob = getattr(g, "access_blob", None)
    if isinstance(blob, dict) and blob.get("is_su_admin") is True:
        return "su"
    return "professional"


def surface_refusal() -> str | None:
    """A reason to refuse the WHOLE surface to this caller, or None.

    Only a narrowly scoped service key is refused wholesale; a professional
    is scoped per patient instead."""
    if caller_kind() == "service_key" and not key_may_read_patient_content(g.api_key):
        return ("API key scopes do not include patient-content reads "
                f"({SCOPE_FHIR_READ})")
    return None


def is_unrestricted() -> bool:
    """True when the caller sees every patient (dev, SU, admitted service key)."""
    kind = caller_kind()
    if kind in ("dev", "su"):
        return True
    if kind == "service_key":
        return key_may_read_patient_content(g.api_key)
    return False


def may_read_patient(patient_guid) -> bool:
    """Per-patient decision for a direct read."""
    if surface_refusal():
        return False
    if is_unrestricted():
        return True
    if patient_guid is None:
        return False
    from app.api.blocks_routes import _can_act_on_patient
    return _can_act_on_patient(patient_guid)


def readable_patient_guids_subquery():
    """The patient guids a professional may read, as a subquery.

    ACTIVE assignments only (#899): the same rule as
    `blocks_routes._can_act_on_patient`, recorded in
    `CONSUMERS_OF_ASSIGNMENT`. Only meaningful when `is_unrestricted()` is
    False; for a caller with no user it is the empty set.
    """
    from app.models.clinic import UserClinicAssignment
    user = getattr(g, "current_user", None)
    user_guid = getattr(user, "guid", None)
    q = PatientClinicAssignment.active_only(
        db.session.query(PatientClinicAssignment.patient_guid)
        .join(UserClinicAssignment,
              UserClinicAssignment.clinic_guid == PatientClinicAssignment.clinic_guid)
    ).filter(UserClinicAssignment.user_guid == user_guid)
    return q


def patient_guid_for_fhir_id(resource_id) -> object | None:
    pi = db.session.query(PatientIndex).filter_by(resource_id=resource_id).first()
    return pi.guid if pi else None
