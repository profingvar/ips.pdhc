"""eps WRITES alert information to the CDR (operator 2026-12-02).

    "Lägg in en knapp på Patientsammanfattning (ändra) som tar en till eps för
     ändring av olika poster i sammanfattningen. Och tillbaka."

Alert information (AllergyIntolerance, Flag) -- and since the operator's
second request the same day, every non-measurement section of the card:
MedicationStatement, Immunization, Procedure, DeviceUsage -- has ONE writable
home, the CDR
(`project_alert_info_single_source`). So eps's edit page never edits its own
copy: it writes a new version through cdr1's journal door
(`POST|PUT /api/v1/record/fhir/<type>`) with its OWN key, which cdr1 admits
for these types only (`record_write.WRITER_TYPES`), and then re-derives
the patient's alert rows at once (`cdr_alert_sync.sync_patient`). Every change
is a logged CDR version plus an eps audit row; nothing is deleted -- ending an
alert is a new INACTIVE version.

Configuration: ``EPS_RECORD_WRITE_KEY`` (cdr1 holds the same value as
``EPS_RECORD_WRITE_KEY``). The target CDR is the first of the alert CDRs (cdr1,
where the journal writes). Unset key -> ``NotConfigured``, and the page says so
rather than offering forms that cannot save.
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone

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
#
# Operator 2026-12-02: every non-measurement section of the card is editable
# here, and every entry names its AUTHOR with both name and guid ("Författaren
# ... måste noteras ... både med namn och, eller i vart fall, med guiden").
# Each type keeps the author where R5 puts it (AUTHOR_FIELD); `_set_by` in
# euips_summary reads the same places back.

PARTICIPANT_FUNCTION = "http://terminology.hl7.org/CodeSystem/provenance-participant-type"
SNOMED = "http://snomed.info/sct"
ATC = "http://www.whocc.no/atc"
ADHERENCE = "http://hl7.org/fhir/CodeSystem/medication-statement-adherence"

#: Where each type's author lives (R5), for the docs and the tests.
AUTHOR_FIELD = {
    "Flag": "author",
    "AllergyIntolerance": "participant (function author)",
    "MedicationStatement": "informationSource",
    "Immunization": "informationSource",
    "Procedure": "recorder",
    "DeviceUsage": "informationSource",
}
#: The optional code's system per type ("SNOMED/ATC as fits").
CODE_SYSTEM = {"Flag": SNOMED, "AllergyIntolerance": SNOMED, "MedicationStatement": ATC,
               "Immunization": ATC, "Procedure": SNOMED, "DeviceUsage": SNOMED}
#: Types R5 attaches to the patient with `patient` (and only that field).
PATIENT_FIELD_TYPES = sync.PATIENT_FIELD_TYPES
#: How a type is ended: a new version, never a delete.
END_KIND = {"Flag": "end", "AllergyIntolerance": "end", "MedicationStatement": "end",
            "DeviceUsage": "end", "Immunization": "error", "Procedure": "error"}

_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,31}$")


def author_of(user: dict | None) -> dict:
    """The author Reference for the signed-in user: Practitioner/<guid> plus a
    display name. No display name -> the e-mail is the display. Neither a guid
    nor a name -> ValueError: an entry is never written without an author."""
    user = user or {}
    guid = str(user.get("user_guid") or "").strip()
    name = (str(user.get("display_name") or "").strip()
            or str(user.get("email") or "").strip())
    if not guid and not name:
        raise ValueError("inloggningen saknar både namn och användar-id, så författaren kan inte anges")
    out = {}
    if guid:
        out["reference"] = f"Practitioner/{guid}"
    out["display"] = name or guid
    return out


def _day(value: str | None) -> str:
    """A form date (YYYY-MM-DD) or today; ValueError on anything else."""
    v = (value or "").strip()
    if not v:
        return datetime.now(timezone.utc).date().isoformat()
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise ValueError(f"ogiltigt datum {v[:20]!r}") from None


def concept(rtype: str, text: str, code: str | None = None) -> dict:
    """{"text", "coding"?} from the form's name and optional code."""
    t = (text or "").strip()
    if not t:
        raise ValueError("namn saknas")
    out = {"text": t[:200]}
    c = (code or "").strip()
    if c:
        if not _CODE_RE.match(c):
            raise ValueError(f"ogiltig kod {c[:32]!r}")
        out["coding"] = [{"system": CODE_SYSTEM[rtype], "code": c}]
    return out


def _base(rtype: str, patient_guid: str) -> dict:
    ref = {"reference": f"Patient/{patient_guid}"}
    # R5: these types name the patient in `patient` only; cdr1's door reads
    # either field since 2026-12-02, so no non-R5 `subject` is sent.
    field = "patient" if rtype in PATIENT_FIELD_TYPES else "subject"
    return {"resourceType": rtype, field: dict(ref)}


def allergy_body(patient_guid: str, *, text: str, category: str, criticality: str,
                 status: str = "active", recorded: str | None = None,
                 recorder: dict | None = None, code: str | None = None,
                 onset: str | None = None) -> dict:
    if not (text or "").strip():
        raise ValueError("ämne saknas")
    body = _base("AllergyIntolerance", patient_guid)
    body.update({
        "clinicalStatus": {"coding": [{"system": ALLERGY_CLINICAL, "code": status}]},
        "code": concept("AllergyIntolerance", text, code),
        "recordedDate": recorded or _now(),
    })
    if onset:
        body["onsetDateTime"] = _day(onset)
    if category in ALLERGY_CATEGORIES:
        body["category"] = [category]
    if criticality in CRITICALITIES:
        body["criticality"] = criticality
    if recorder:
        # R5 participant, function AUTHOR -- the code `set_by` looks for. It
        # was `{"text": "recorder"}` before 2026-12-02, which no reader matched,
        # so an allergy written here never showed who wrote it.
        body["participant"] = [{"function": {"coding": [
            {"system": PARTICIPANT_FUNCTION, "code": "author", "display": "Author"}]},
            "actor": dict(recorder)}]
    return body


def flag_body(patient_guid: str, *, text: str, category: str, status: str = "active",
              start: str | None = None, end: str | None = None,
              author: dict | None = None, code: str | None = None) -> dict:
    if not (text or "").strip():
        raise ValueError("text saknas")
    period = {"start": _day(start) if start else _now()}
    if end:
        period["end"] = end
    body = _base("Flag", patient_guid)
    body.update({"status": status, "code": concept("Flag", text, code), "period": period})
    if category in FLAG_CATEGORIES:
        body["category"] = [{"coding": [{"system": FLAG_CATEGORY, "code": category}]}]
    if author:
        body["author"] = dict(author)
    return body


def medication_body(patient_guid: str, *, text: str, author: dict, code: str | None = None,
                    start: str | None = None, dosage: str | None = None) -> dict:
    """R5 MedicationStatement: status `recorded` (R5's only non-error status),
    medication.concept, effectivePeriod.start, dosage text."""
    body = _base("MedicationStatement", patient_guid)
    body.update({"status": "recorded",
                 "medication": {"concept": concept("MedicationStatement", text, code)},
                 "effectivePeriod": {"start": _day(start)},
                 "dateAsserted": _now(),
                 "informationSource": [dict(author)]})
    if (dosage or "").strip():
        body["dosage"] = [{"text": dosage.strip()[:200]}]
    return body


def immunization_body(patient_guid: str, *, text: str, author: dict, code: str | None = None,
                      when: str | None = None) -> dict:
    """R5 Immunization: status completed, vaccineCode, occurrenceDateTime. The
    recorder is `informationSource` (a CodeableReference in R5)."""
    body = _base("Immunization", patient_guid)
    body.update({"status": "completed",
                 "vaccineCode": concept("Immunization", text, code),
                 "occurrenceDateTime": _day(when),
                 "primarySource": True,
                 "informationSource": {"reference": dict(author)}})
    return body


def procedure_body(patient_guid: str, *, text: str, author: dict, code: str | None = None,
                   when: str | None = None) -> dict:
    """R5 Procedure: status completed, code, occurrenceDateTime, recorder."""
    body = _base("Procedure", patient_guid)
    body.update({"status": "completed",
                 "code": concept("Procedure", text, code),
                 "occurrenceDateTime": _day(when),
                 "recorded": _now(),
                 "recorder": dict(author)})
    return body


def device_body(patient_guid: str, *, text: str, author: dict, code: str | None = None,
                start: str | None = None) -> dict:
    """R5 DeviceUsage: status active, device.concept, timingPeriod.start."""
    body = _base("DeviceUsage", patient_guid)
    body.update({"status": "active",
                 "device": {"concept": concept("DeviceUsage", text, code)},
                 "timingPeriod": {"start": _day(start)},
                 "dateAsserted": _now(),
                 "informationSource": dict(author)})
    return body


#: Operator 2026-12-02 ("Visa även vem som avslutade en post på kortet"): the
#: version that ENDS an entry names who ended it and when. A complex extension,
#: so the ORIGINAL author stays where it was (Flag.author, participant, ...).
#: icd11.pdhc stamps the same extension on an ended diagnosis.
ENDED_BY_URL = "urn:pdhc:fhir:extension:ended-by"   # = cdr_condition_derivation.ENDED_BY_URL
#: #1110: a care-authored MedicationStatement that ends a PATIENT-REPORTED med
#: names the patient-reported EPS entry it supersedes, so the summary shows ONE
#: ended row. It is an EXTENSION (cdr_alert_sync._DROP drops identifier, keeps
#: extensions) so it survives derivation back to the EPS.
SUPERSEDES_URL = "urn:pdhc:fhir:extension:supersedes-eps"


def ended_by_extension(who: dict, when: str) -> dict:
    """The `ended-by` extension: `who` (valueReference) and `when`."""
    if not isinstance(who, dict) or not (who.get("reference") or who.get("display")):
        raise ValueError("den som avslutar kan inte anges, så inget avslut skrivs")
    return {"url": ENDED_BY_URL, "extension": [
        {"url": "who", "valueReference": dict(who)},
        {"url": "when", "valueDateTime": when}]}


def ended(rtype: str, current: dict, when: str | None = None, *, by: dict | None = None) -> dict:
    """The next version of `current` that ENDS it (never a delete).

    `by` is the author Reference of whoever ends it (`author_of(user)`); it is
    REQUIRED -- an end with no identity is refused (ValueError), as a create
    is. It is stamped as the `ended-by` extension (who + when); the entry's
    original author is left untouched.

    Flag/DeviceUsage: status inactive/completed with an end date.
    AllergyIntolerance: clinicalStatus inactive.
    MedicationStatement: R5 has no "completed" status (recorded |
    entered-in-error | draft), so the end is `effectivePeriod.end` plus
    adherence `stopped`; the status stays `recorded`.
    Immunization/Procedure happened once and cannot "end": the action is
    Felregistrerad, status entered-in-error.
    """
    out = {k: v for k, v in current.items() if k not in ("id", "meta", "text")}
    when = when or _now()
    stamp = ended_by_extension(by, when)
    out["extension"] = [x for x in out.get("extension") or []
                        if not (isinstance(x, dict) and x.get("url") == ENDED_BY_URL)] + [stamp]
    if rtype == "AllergyIntolerance":
        out["clinicalStatus"] = {"coding": [{"system": ALLERGY_CLINICAL, "code": "inactive"}]}
    elif rtype == "Flag":
        out["status"] = "inactive"
        out["period"] = dict(out.get("period") or {}, end=when)
    elif rtype == "MedicationStatement":
        start = (out.get("effectivePeriod") or {}).get("start") or out.pop("effectiveDateTime", None)
        out["effectivePeriod"] = {**({"start": start} if start else {}), "end": when}
        out["adherence"] = {"code": {"coding": [{"system": ADHERENCE, "code": "stopped",
                                                 "display": "Stopped"}]}}
    elif rtype == "DeviceUsage":
        out["status"] = "completed"
        start = (out.get("timingPeriod") or {}).get("start") or out.pop("timingDateTime", None)
        out["timingPeriod"] = {**({"start": start} if start else {}), "end": when}
    elif rtype in ("Immunization", "Procedure"):
        out["status"] = "entered-in-error"
    else:
        raise ValueError(rtype)
    return out


def is_open(rtype: str, rj: dict) -> bool:
    """Still in force (so the page offers Avsluta / Felregistrerad)."""
    if rtype == "AllergyIntolerance":
        codes = [c.get("code") for c in (rj.get("clinicalStatus") or {}).get("coding") or []]
        return not codes or "active" in codes
    if rtype == "Flag":
        return (rj.get("status") or "active") == "active"
    if rtype == "MedicationStatement":
        return (rj.get("status") or "recorded") == "recorded" and \
            not (rj.get("effectivePeriod") or {}).get("end")
    if rtype == "DeviceUsage":
        return (rj.get("status") or "active") in ("active", "intended", "on-hold")
    return (rj.get("status") or "completed") not in ("entered-in-error", "not-done")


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
