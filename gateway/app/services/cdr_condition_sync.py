"""#1070 — the EPS problem list follows the CDR WITHOUT a hand-run step.

Operator 2026-12-02: the patient card and the alert card are STATE: what they
show holds until something else is said, and every change is logged. Diagnoses
are recorded in the CDR (#984); the EPS is derived from it. Until #1070 that
derivation ran only as `flask derive-conditions-from-cdr FILE`, by hand, so a
diagnosis set in icd11.pdhc never reached the card.

Two triggers, one derivation (`cdr_condition_derivation.plan`, unchanged in
meaning, plus the #1070 "update" for a changed CDR row):

* ``sync_patient(guid)`` — icd11.pdhc calls
  ``POST /api/v1/patients/<guid>/conditions/sync-from-cdr`` right after its CDR
  write. The call carries NO diagnosis: eps re-reads the patient's Conditions
  from the CDR with its own read-only key, so the CDR stays the only source.
* ``sweep()`` — ``flask sync-conditions-from-cdr`` from cron: walks each CDR's
  Condition change feed and syncs every patient named in it. The safety net
  for a missed call. Stateless (the whole feed, every run): idempotent, and at
  design-phase volumes cheap. A cursor is the change when the feed grows.

Configuration (EPS_ first, IPS_ fallback, as every eps setting):

    EPS_CONDITION_CDRS       comma list of name=base_url, e.g.
                             cdr2=https://cdr2.pdhc.se   (unset: nothing to do)
    EPS_CDR_SERVICE_KEY      eps's key, held by each listed CDR as
                             EPS_PDHC_SERVICE_KEY (read-only, Condition paths)

Every write is a new version or a new resource; nothing is deleted. Each is
logged (`log_event("condition_derived_from_cdr", ...)`) with what triggered it.
A row that cannot be derived (a broken link, a patient-generated row) is
skipped and logged by name; it never blocks the patient's other rows.
"""
from __future__ import annotations

import logging
import uuid

import httpx

from app.models.base import db
from app.models.fhir_resource import FhirResource
from app.services import cdr_condition_derivation as der
from app.services.env_names import env_value

log = logging.getLogger(__name__)

SOURCE_SERVICE = "eps.pdhc"
TIMEOUT = 10.0
PAGE = 1000


class CdrSyncNotConfigured(RuntimeError):
    """EPS_CONDITION_CDRS or EPS_CDR_SERVICE_KEY is unset."""


class CdrSyncUnavailable(RuntimeError):
    """A configured CDR did not answer, or answered with an error."""


class CdrSyncNotServed(CdrSyncUnavailable):
    """The CDR answered 404 for a collection: it does not serve that path.
    A subclass, so every caller that catches CdrSyncUnavailable is unchanged."""


def configured_cdrs() -> list[tuple[str, str]]:
    out = []
    for part in (env_value("CONDITION_CDRS") or "").split(","):
        name, sep, url = part.strip().partition("=")
        url = url.strip().rstrip("/")
        if sep and name.strip() and url.startswith(("https://", "http://")):
            out.append((name.strip(), url))
    return out


def _key() -> str:
    return (env_value("CDR_SERVICE_KEY") or "").strip()


def is_configured() -> bool:
    return bool(configured_cdrs()) and bool(_key())


def _get(url: str, params: dict) -> dict:
    headers = {"X-Source-Service": SOURCE_SERVICE, "X-Service-Key": _key(),
               "Accept": "application/json"}
    try:
        r = httpx.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise CdrSyncUnavailable(f"{url}: {type(exc).__name__}") from exc
    if r.status_code == 404:
        raise CdrSyncNotServed(f"{url}: HTTP 404")
    if r.status_code != 200:
        raise CdrSyncUnavailable(f"{url}: HTTP {r.status_code}")
    return r.json()


def fetch_patient_rows(cdr: str, base: str, patient_guid: str) -> list[dict]:
    """The patient's CARE-recorded Conditions in one CDR, as derivation rows."""
    body = _get(f"{base}/api/v1/fhir/Condition",
                {"patient": patient_guid, "_count": PAGE})
    rows = []
    for e in body.get("entry") or []:
        res = e.get("resource") or {}
        if res.get("resourceType") != "Condition" or not res.get("id"):
            continue
        rows.append({"cdr": cdr, "guid": res["id"], "patient_guid": patient_guid,
                     "raw_json": res})
    return rows


def feed_patients(base: str) -> list[str]:
    """Every patient named in the CDR's Condition change feed, in feed order."""
    seen: dict[str, None] = {}
    since = 0
    while True:
        body = _get(f"{base}/api/v1/fhir/events",
                    {"resource_type": "Condition", "since": since, "_count": PAGE})
        for ev in body.get("events") or []:
            if ev.get("patient_guid"):
                seen.setdefault(str(ev["patient_guid"]), None)
        nxt = body.get("next_since", since)
        if not body.get("events") or nxt == since:
            return list(seen)
        since = nxt


def _current(patient_guid: str) -> dict[str, dict]:
    pg = uuid.UUID(patient_guid)
    return {r.resource_id: r.resource_json for r in
            db.session.query(FhirResource).filter_by(
                resource_type="Condition", status="active", patient_guid=pg)}


def apply_rows(rows: list[dict], *, trigger: str) -> dict:
    """Derive `rows` (one patient's, any CDRs) into the EPS. Commits.
    Returns counts {created, updated, linked, unchanged, skipped}."""
    from app.services.audit_service import log_event
    from app.services.fhir_service import create_resource, update_resource

    counts = {"created": 0, "updated": 0, "linked": 0, "unchanged": 0, "skipped": 0}
    by_patient: dict[str, list[dict]] = {}
    for row in rows:
        by_patient.setdefault(row["patient_guid"], []).append(row)
    for pg, prow in by_patient.items():
        current = _current(pg)
        for row in prow:
            try:
                changes = der.plan([row], current)
            except ValueError as exc:
                counts["skipped"] += 1
                log.warning("#1070 skipped CDR %s Condition %s: %s",
                            row["cdr"], row["guid"], exc)
                log_event("condition_derive_skipped", patient_guid=uuid.UUID(pg),
                          resource_type="Condition",
                          detail={"cdr": row["cdr"], "cdr_guid": row["guid"],
                                  "reason": str(exc)[:300], "trigger": trigger})
                continue
            if not changes:
                counts["unchanged"] += 1
                continue
            for action, rid, _pg, js in changes:
                if action in ("link", "update"):
                    if update_resource("Condition", rid, js) is None:
                        counts["skipped"] += 1
                        continue
                else:
                    create_resource("Condition", js, patient_guid=uuid.UUID(pg))
                current[rid] = js
                counts[{"create": "created", "update": "updated",
                        "link": "linked"}[action]] += 1
                log_event("condition_derived_from_cdr", patient_guid=uuid.UUID(pg),
                          resource_type="Condition",
                          detail={"action": action, "eps_id": rid, "cdr": row["cdr"],
                                  "cdr_guid": row["guid"], "trigger": trigger})
    db.session.commit()
    return counts


def sync_patient(patient_guid: str, *, trigger: str) -> dict:
    """Re-read one patient's Conditions from every configured CDR and derive."""
    if not is_configured():
        raise CdrSyncNotConfigured("EPS_CONDITION_CDRS / EPS_CDR_SERVICE_KEY unset")
    rows = []
    for cdr, base in configured_cdrs():
        rows.extend(fetch_patient_rows(cdr, base, patient_guid))
    return apply_rows(rows, trigger=trigger)


def sweep(*, trigger: str = "cron") -> dict:
    """Every patient in every configured CDR's Condition feed. A patient eps
    does not know is skipped by name (the EPS cannot hold a stranger's card)."""
    from app.models.patient_index import PatientIndex

    if not is_configured():
        raise CdrSyncNotConfigured("EPS_CONDITION_CDRS / EPS_CDR_SERVICE_KEY unset")
    total = {"patients": 0, "unknown_patients": 0, "created": 0, "updated": 0,
             "linked": 0, "unchanged": 0, "skipped": 0}
    for cdr, base in configured_cdrs():
        for pg in feed_patients(base):
            try:
                known = db.session.query(PatientIndex).filter_by(
                    guid=uuid.UUID(pg)).first() is not None
            except ValueError:
                known = False
            if not known:
                total["unknown_patients"] += 1
                continue
            total["patients"] += 1
            c = apply_rows(fetch_patient_rows(cdr, base, pg), trigger=trigger)
            for k, v in c.items():
                total[k] += v
    return total


# ---------------------------------------------------------------------------
# #1070 part 2: what the patient reported AND CARE ENDORSED (#1044/#1049) --
# allergies, warnings, medication, history, ... -- reaches the card the same
# way. Source: the CDR's endorsement rows (cdr1's /api/v1/reviews/
# eps-endorsements, the rows `flask export-eps-endorsements` used to write to
# a file). Derivation: `cdr_patient_reported_derivation.plan`, unchanged.
#
#     EPS_ENDORSEMENT_CDRS   comma list of name=base_url (cdr1=https://cdr.pdhc.se)
#     EPS_CDR_SERVICE_KEY    the same key; each listed CDR holds it as
#                            EPS_PDHC_SERVICE_KEY
# ---------------------------------------------------------------------------

def endorsement_cdrs() -> list[tuple[str, str]]:
    out = []
    for part in (env_value("ENDORSEMENT_CDRS") or "").split(","):
        name, sep, url = part.strip().partition("=")
        url = url.strip().rstrip("/")
        if sep and name.strip() and url.startswith(("https://", "http://")):
            out.append((name.strip(), url))
    return out


def endorsements_configured() -> bool:
    return bool(endorsement_cdrs()) and bool(_key())


def fetch_endorsements(base: str, patient_guid: str | None = None) -> list[dict]:
    params = {"patient": patient_guid} if patient_guid else {}
    return list(_get(f"{base}/api/v1/reviews/eps-endorsements", params).get("rows") or [])


def apply_patient_reported(rows: list[dict], patient_guid: str, *, trigger: str) -> dict:
    """Derive ONE patient's endorsement rows into the EPS. Commits.
    Only this patient's derived resources are compared, so nothing of another
    patient can be retired or reported orphaned. A refused plan (the derivation
    found a broken record) writes nothing for this patient and is logged."""
    from app.services import cdr_patient_reported_derivation as prd
    from app.services.audit_service import log_event
    from app.services.fhir_service import create_resource, retire_resource, update_resource

    counts = {"created": 0, "updated": 0, "retired": 0, "skipped": 0}
    pg = uuid.UUID(patient_guid)
    q = (db.session.query(FhirResource)
         .filter(FhirResource.resource_type.in_(prd.DERIVED_TYPES),
                 FhirResource.patient_guid == pg))
    current = {r.resource_id: r.resource_json for r in q.filter_by(status="active")}
    retired = {rid for (rid,) in q.filter_by(status=prd.RETIRED)
               .with_entities(FhirResource.resource_id)} - set(current)
    mine = [r for r in rows if str(r.get("patient_guid")) == patient_guid]
    try:
        changes, _report = prd.plan(mine, current, retired)
    except ValueError as exc:
        counts["skipped"] = len(mine)
        log.warning("#1070 patient-reported derivation refused for a patient: %s", exc)
        log_event("patient_reported_derive_skipped", patient_guid=pg,
                  detail={"reason": str(exc)[:300], "trigger": trigger})
        db.session.commit()
        return counts
    for action, rtype, rid, _pg, js in changes:
        if action == "update":
            done = update_resource(rtype, rid, js)
        elif action == "retire":
            done = retire_resource(rtype, rid)
        else:
            done = create_resource(rtype, js, patient_guid=pg)
        if done is None:
            counts["skipped"] += 1
            continue
        counts[{"create": "created", "update": "updated", "retire": "retired"}[action]] += 1
        log_event("patient_reported_derived_from_cdr", patient_guid=pg, resource_type=rtype,
                  detail={"action": action, "eps_id": rid, "trigger": trigger})
    db.session.commit()
    return counts


def sync_patient_reported(patient_guid: str, *, trigger: str) -> dict:
    if not endorsements_configured():
        raise CdrSyncNotConfigured("EPS_ENDORSEMENT_CDRS / EPS_CDR_SERVICE_KEY unset")
    rows = []
    for _cdr, base in endorsement_cdrs():
        rows.extend(fetch_endorsements(base, patient_guid))
    return apply_patient_reported(rows, patient_guid, trigger=trigger)


def sweep_patient_reported(*, trigger: str = "cron") -> dict:
    from app.models.patient_index import PatientIndex

    if not endorsements_configured():
        raise CdrSyncNotConfigured("EPS_ENDORSEMENT_CDRS / EPS_CDR_SERVICE_KEY unset")
    rows = []
    for _cdr, base in endorsement_cdrs():
        rows.extend(fetch_endorsements(base))
    total = {"patients": 0, "unknown_patients": 0, "created": 0, "updated": 0,
             "retired": 0, "skipped": 0}
    for pg in dict.fromkeys(str(r.get("patient_guid")) for r in rows):
        try:
            known = db.session.query(PatientIndex).filter_by(
                guid=uuid.UUID(pg)).first() is not None
        except ValueError:
            known = False
        if not known:
            total["unknown_patients"] += 1
            continue
        total["patients"] += 1
        for k, v in apply_patient_reported(rows, pg, trigger=trigger).items():
            total[k] += v
    return total
