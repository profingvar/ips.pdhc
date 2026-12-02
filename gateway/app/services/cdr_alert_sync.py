"""Alert information follows the CDR (operator 2026-12-02).

    "Det ska vara en ändring som loggas och det ska bara finnas på ett ställe
     så att varje representation representerar det senaste vad gäller alert
     information."

So allergies/intolerances (AllergyIntolerance) and medical alerts (Flag) are
WRITTEN in one place only: the CDR, by the journal (dashboard.pdhc, through
cdr1's /api/v1/record door), where every change is a new logged version. The
EPS holds a DERIVED copy that this module keeps equal to the CDR's current
version; the patient card and the alert card read the EPS. Nothing here is
ever edited on its own.

Same shape as #1070 (`cdr_condition_sync`):

* ``sync_patient(guid)`` -- dashboard calls
  ``POST /api/v1/patients/<guid>/alerts/sync-from-cdr`` right after its write.
  The call carries no content; eps re-reads the patient's rows from the CDR
  with its own read-only key.
* ``sweep()`` -- the safety net. Run by ``flask sync-alerts-from-cdr`` and,
  so no crontab change is needed, at the end of the existing 10-minute
  ``flask sync-patient-reported-from-cdr`` run.

Configuration: ``EPS_ALERT_CDRS`` (name=url list); unset -> the endorsement
CDRs (``EPS_ENDORSEMENT_CDRS``, cdr1), because the journal writes to cdr1.
The key is ``EPS_CDR_SERVICE_KEY``; cdr1 admits it read-only on these paths.

Every EPS write is a new version or a new resource, logged as
``alert_derived_from_cdr`` with its trigger. Nothing is deleted: an alert that
is ended in the CDR is a new INACTIVE version, and the EPS follows.
"""
from __future__ import annotations

import copy
import json
import logging
import uuid

from app.models.base import db
from app.models.fhir_resource import FhirResource
from app.services import cdr_condition_sync as base_sync
from app.services.env_names import env_value

log = logging.getLogger(__name__)

#: Operator 2026-12-02 (second request): every non-measurement section of the
#: card is written in the CDR and derived here -- not only the alert pair.
TYPES = ("AllergyIntolerance", "Flag", "MedicationStatement", "Immunization",
         "Procedure", "DeviceUsage")
#: The two types cdr1 served first. A 404 on one of THESE is an error, as it
#: always was; a 404 on one of the four newer types means this CDR does not
#: serve it yet (cdr1 is extended in parallel), so that type is skipped and
#: COUNTED (`types_not_served`), never silently -- and Flag/Allergy keep
#: syncing whichever side is deployed first.
STRICT_TYPES = ("AllergyIntolerance", "Flag")
#: R5 attaches these to the patient with `patient`, not `subject`.
PATIENT_FIELD_TYPES = ("AllergyIntolerance", "Immunization", "DeviceUsage")
CDR_IDENTIFIER_PREFIX = "https://cdr.pdhc.se/fhir/"
DERIVED_TAG = {"system": "https://ips.pdhc.se/CodeSystem/provenance",
               "code": "derived-from-cdr", "display": "Derived from the CDR"}
_NS = uuid.UUID("5a1e7c0d-2026-4c02-8b02-a1e27c0d1202")
#: Not copied from the CDR row: its own id/meta/text/security describe the
#: CDR's copy. `subject` is dropped on the PATIENT_FIELD_TYPES, which are R5
#: `patient` (the CDR door needs `subject` to know the patient). Everything
#: else -- the author fields included -- is copied as the CDR holds it.
_DROP = ("id", "meta", "text", "identifier", "contained")


class NotConfigured(base_sync.CdrSyncNotConfigured):
    pass


Unavailable = base_sync.CdrSyncUnavailable


def alert_cdrs() -> list[tuple[str, str]]:
    out = []
    for part in (env_value("ALERT_CDRS") or "").split(","):
        name, sep, url = part.strip().partition("=")
        url = url.strip().rstrip("/")
        if sep and name.strip() and url.startswith(("https://", "http://")):
            out.append((name.strip(), url))
    return out or base_sync.endorsement_cdrs()


def is_configured() -> bool:
    return bool(alert_cdrs()) and bool(base_sync._key())


# ── pure derivation ─────────────────────────────────────────────────────

def eps_id_for(rtype: str, cdr_guid: str) -> str:
    return str(uuid.uuid5(_NS, f"cdr/{rtype}/{cdr_guid}"))


def cdr_system(rtype: str) -> str:
    return f"{CDR_IDENTIFIER_PREFIX}{rtype}"


def derive(rtype: str, cdr_row: dict) -> dict:
    """The EPS resource for one CDR row (deterministic, so a re-run is a no-op)."""
    raw = cdr_row["raw_json"]
    if cdr_row.get("data_origin") is not None or raw.get("data_origin"):
        raise ValueError(f"{rtype} {cdr_row['guid']} is patient-generated; "
                         "only care's own record is an EPS source here")
    out = {k: copy.deepcopy(v) for k, v in raw.items() if k not in _DROP}
    out["resourceType"] = rtype
    out["id"] = eps_id_for(rtype, cdr_row["guid"])
    ref = {"reference": f"Patient/{cdr_row['patient_guid']}"}
    if rtype in PATIENT_FIELD_TYPES:
        out.pop("subject", None)
        out["patient"] = ref
    else:
        out["subject"] = ref
    out["identifier"] = [{"system": cdr_system(rtype), "value": cdr_row["guid"],
                          "assigner": {"display": cdr_row["cdr"]}}]
    out["meta"] = {"tag": [dict(DERIVED_TAG)]}
    return out


def _same(a: dict, b: dict) -> bool:
    strip = lambda r: {k: v for k, v in r.items() if k != "meta"} | \
        {"tag": (r.get("meta") or {}).get("tag")}   # noqa: E731
    return json.dumps(strip(a), sort_keys=True, default=str) == \
        json.dumps(strip(b), sort_keys=True, default=str)


def plan(rtype: str, rows: list[dict], current: dict[str, dict]) -> list[tuple]:
    """(action, eps_id, new_json) per row: "create", "update" or nothing."""
    out = []
    for row in rows:
        new = derive(rtype, row)
        cur = current.get(new["id"])
        if cur is None:
            out.append(("create", new["id"], new))
        elif not _same(cur, new):
            out.append(("update", new["id"], new))
    return out


# ── I/O ─────────────────────────────────────────────────────────────────

def fetch_patient_rows(rtype: str, cdr: str, base: str, patient_guid: str) -> list[dict]:
    body = base_sync._get(f"{base}/api/v1/fhir/{rtype}",
                          {"patient": patient_guid, "_count": base_sync.PAGE})
    rows = []
    for e in body.get("entry") or []:
        res = e.get("resource") or {}
        if res.get("resourceType") == rtype and res.get("id"):
            rows.append({"cdr": cdr, "guid": res["id"], "patient_guid": patient_guid,
                         "raw_json": res})
    return rows


def _current(rtype: str, patient_guid: str) -> dict[str, dict]:
    return {r.resource_id: r.resource_json for r in
            db.session.query(FhirResource).filter_by(
                resource_type=rtype, status="active",
                patient_guid=uuid.UUID(patient_guid))}


def apply_rows(rtype: str, rows: list[dict], patient_guid: str, *, trigger: str) -> dict:
    from app.services.audit_service import log_event
    from app.services.fhir_service import create_resource, update_resource

    counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    current = _current(rtype, patient_guid)
    pg = uuid.UUID(patient_guid)
    for row in rows:
        try:
            changes = plan(rtype, [row], current)
        except ValueError as exc:
            counts["skipped"] += 1
            log_event("alert_derive_skipped", patient_guid=pg, resource_type=rtype,
                      detail={"cdr": row["cdr"], "cdr_guid": row["guid"],
                              "reason": str(exc)[:300], "trigger": trigger})
            continue
        if not changes:
            counts["unchanged"] += 1
            continue
        for action, rid, js in changes:
            if action == "update":
                if update_resource(rtype, rid, js) is None:
                    counts["skipped"] += 1
                    continue
                counts["updated"] += 1
            else:
                create_resource(rtype, js, patient_guid=pg)
                counts["created"] += 1
            current[rid] = js
            log_event("alert_derived_from_cdr", patient_guid=pg, resource_type=rtype,
                      detail={"action": action, "eps_id": rid, "cdr": row["cdr"],
                              "cdr_guid": row["guid"], "trigger": trigger})
    db.session.commit()
    return counts


def _add(total: dict, c: dict) -> None:
    for k, v in c.items():
        total[k] = total.get(k, 0) + v


def sync_patient(patient_guid: str, *, trigger: str) -> dict:
    if not is_configured():
        raise NotConfigured("EPS_ALERT_CDRS / EPS_ENDORSEMENT_CDRS / EPS_CDR_SERVICE_KEY unset")
    total = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0,
             "types_not_served": 0}
    for rtype in TYPES:
        rows, served = [], True
        for cdr, base in alert_cdrs():
            try:
                rows.extend(fetch_patient_rows(rtype, cdr, base, patient_guid))
            except base_sync.CdrSyncNotServed:
                if rtype in STRICT_TYPES:
                    raise
                log.warning("%s does not serve %s yet; skipped", cdr, rtype)
                served = False
        if not served:
            # A CDR that does not serve the type: leave eps's rows as they are
            # rather than derive from a partial set.
            total["types_not_served"] += 1
            continue
        _add(total, apply_rows(rtype, rows, patient_guid, trigger=trigger))
    return total


def feed_patients(base: str, rtype: str) -> list[str]:
    seen: dict[str, None] = {}
    since = 0
    while True:
        body = base_sync._get(f"{base}/api/v1/fhir/events",
                              {"resource_type": rtype, "since": since,
                               "_count": base_sync.PAGE})
        for ev in body.get("events") or []:
            if ev.get("patient_guid"):
                seen.setdefault(str(ev["patient_guid"]), None)
        nxt = body.get("next_since", since)
        if not body.get("events") or nxt == since:
            return list(seen)
        since = nxt


def sweep(*, trigger: str = "cron") -> dict:
    from app.models.patient_index import PatientIndex

    if not is_configured():
        raise NotConfigured("EPS_ALERT_CDRS / EPS_ENDORSEMENT_CDRS / EPS_CDR_SERVICE_KEY unset")
    patients: dict[str, None] = {}
    for _cdr, base in alert_cdrs():
        for rtype in TYPES:
            try:
                found = feed_patients(base, rtype)
            except base_sync.CdrSyncNotServed:
                if rtype in STRICT_TYPES:
                    raise
                found = []
            for pg in found:
                patients.setdefault(pg, None)
    total = {"patients": 0, "unknown_patients": 0, "created": 0, "updated": 0,
             "unchanged": 0, "skipped": 0, "types_not_served": 0}
    for pg in patients:
        try:
            known = db.session.query(PatientIndex).filter_by(guid=uuid.UUID(pg)).first() is not None
        except ValueError:
            known = False
        if not known:
            total["unknown_patients"] += 1
            continue
        total["patients"] += 1
        _add(total, sync_patient(pg, trigger=trigger))
    return total
