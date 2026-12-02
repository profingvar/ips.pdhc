"""eps WRITES alert information to the CDR (operator 2026-12-02).

    "Lägg in en knapp på Patientsammanfattning (ändra) som tar en till eps för
     ändring av olika poster i sammanfattningen. Och tillbaka."

Alert information (AllergyIntolerance, Flag) has ONE writable home, the CDR
(`project_alert_info_single_source`). So eps's edit page never edits its own
copy: it writes a new version through cdr1's journal door
(`POST|PUT /api/v1/record/fhir/<type>`) with its OWN key, which cdr1 admits
for these two types only (`record_write.WRITER_TYPES`), and then re-derives
the patient's alert rows at once (`cdr_alert_sync.sync_patient`). Every change
is a logged CDR version plus an eps audit row; nothing is deleted -- ending an
alert is a new INACTIVE version.

Configuration: ``EPS_RECORD_WRITE_KEY`` (cdr1 holds the same value as
``EPS_RECORD_WRITE_KEY``). The target CDR is the first of the alert CDRs (cdr1,
where the journal writes). Unset key -> ``NotConfigured``, and the page says so
rather than offering forms that cannot save.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import httpx

from app.services import cdr_alert_sync as sync
from app.services import cdr_condition_sync as base_sync
from app.services.env_names import env_value

TIMEOUT = 15.0
SOURCE_SERVICE = "eps.pdhc"
ALLERGY_CLINICAL = "http://terminology.hl7.org/CodeSystem/allergyintolerance-clinical"
FLAG_CATEGORY = "http://terminology.hl7.org/CodeSystem/flag-category"
ALLERGY_CATEGORIES = ("food", "medication", "environment", "biologic")
CRITICALITIES = ("low", "high", "unable-to-assess")
FLAG_CATEGORIES = ("clinical", "safety", "behavioral", "contact", "drug", "diet")


class NotConfigured(RuntimeError):
    pass


class Refused(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Unavailable(RuntimeError):
    pass


def _key() -> str:
    return (env_value("RECORD_WRITE_KEY") or "").strip()


def target() -> tuple[str, str] | None:
    cdrs = sync.alert_cdrs()
    return cdrs[0] if cdrs else None


def is_configured() -> bool:
    return bool(_key()) and target() is not None and sync.is_configured()


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ── pure: the FHIR body for a form ───────────────────────────────────────

def allergy_body(patient_guid: str, *, text: str, category: str, criticality: str,
                 status: str = "active", recorded: str | None = None,
                 recorder: dict | None = None) -> dict:
    if not (text or "").strip():
        raise ValueError("ämne saknas")
    body = {
        "resourceType": "AllergyIntolerance",
        "subject": {"reference": f"Patient/{patient_guid}"},
        "patient": {"reference": f"Patient/{patient_guid}"},
        "clinicalStatus": {"coding": [{"system": ALLERGY_CLINICAL, "code": status}]},
        "code": {"text": text.strip()},
        "recordedDate": recorded or _now(),
    }
    if category in ALLERGY_CATEGORIES:
        body["category"] = [category]
    if criticality in CRITICALITIES:
        body["criticality"] = criticality
    if recorder:
        body["participant"] = [{"function": {"text": "recorder"}, "actor": recorder}]
    return body


def flag_body(patient_guid: str, *, text: str, category: str, status: str = "active",
              start: str | None = None, end: str | None = None,
              author: dict | None = None) -> dict:
    if not (text or "").strip():
        raise ValueError("text saknas")
    period = {"start": start or _now()}
    if end:
        period["end"] = end
    body = {
        "resourceType": "Flag", "status": status,
        "subject": {"reference": f"Patient/{patient_guid}"},
        "code": {"text": text.strip()}, "period": period,
    }
    if category in FLAG_CATEGORIES:
        body["category"] = [{"coding": [{"system": FLAG_CATEGORY, "code": category}]}]
    if author:
        body["author"] = author
    return body


def ended(rtype: str, current: dict, when: str | None = None) -> dict:
    """The next version of `current` that ENDS it (never a delete)."""
    out = {k: v for k, v in current.items() if k not in ("id", "meta", "text")}
    if rtype == "AllergyIntolerance":
        out["clinicalStatus"] = {"coding": [{"system": ALLERGY_CLINICAL, "code": "inactive"}]}
    else:
        out["status"] = "inactive"
        out["period"] = dict(out.get("period") or {}, end=when or _now())
    return out


# ── I/O ─────────────────────────────────────────────────────────────────

def _headers(*, operator_guid: str, role: str | None, patient_unit: str) -> dict:
    h = {"X-Source-Service": SOURCE_SERVICE, "X-Service-Key": _key(),
         "X-Operator-User-Guid": operator_guid, "X-Patient-Org-Guid": patient_unit,
         "X-Request-Id": str(uuid.uuid4()), "Accept": "application/fhir+json"}
    if role:
        h["X-Operator-User-Role"] = role
    return h


def _send(method: str, url: str, body: dict, headers: dict) -> dict:
    try:
        r = httpx.request(method, url, json=body, headers=headers, timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise Unavailable(f"CDR svarade inte ({type(exc).__name__})") from exc
    if r.status_code in (200, 201):
        return r.json()
    try:
        msg = r.json().get("issue", [{}])[0].get("diagnostics") or r.text[:200]
    except Exception:  # noqa: BLE001
        msg = r.text[:200]
    if r.status_code >= 500:
        raise Unavailable(f"CDR HTTP {r.status_code}: {msg}")
    raise Refused(r.status_code, msg)


def current_version(rtype: str, cdr_guid: str) -> tuple[dict, str]:
    """(resource, ETag) of the CDR's current version, read with eps's read key."""
    t = target()
    try:
        r = httpx.get(f"{t[1]}/api/v1/fhir/{rtype}/{cdr_guid}",
                      headers={"X-Source-Service": SOURCE_SERVICE,
                               "X-Service-Key": base_sync._key(),
                               "Accept": "application/fhir+json"}, timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise Unavailable(f"CDR svarade inte ({type(exc).__name__})") from exc
    if r.status_code != 200:
        raise Unavailable(f"CDR HTTP {r.status_code} vid läsning")
    return r.json(), r.headers.get("ETag") or ""


def write(rtype: str, body: dict, *, patient_guid: str, operator_guid: str,
          role: str | None, patient_unit: str, cdr_guid: str | None = None,
          etag: str | None = None) -> dict:
    """Create (cdr_guid None) or version one alert in the CDR, then re-derive
    the patient's alert rows in eps. Returns the sync counts."""
    if not is_configured():
        raise NotConfigured("EPS_RECORD_WRITE_KEY / alert CDR / EPS_CDR_SERVICE_KEY unset")
    if rtype not in sync.TYPES:
        raise ValueError(rtype)
    base = target()[1]
    h = _headers(operator_guid=operator_guid, role=role, patient_unit=patient_unit)
    if cdr_guid:
        h["If-Match"] = etag or ""
        _send("PUT", f"{base}/api/v1/record/fhir/{rtype}/{cdr_guid}", body, h)
    else:
        _send("POST", f"{base}/api/v1/record/fhir/{rtype}", body, h)
    return sync.sync_patient(patient_guid, trigger="eps_edit")
