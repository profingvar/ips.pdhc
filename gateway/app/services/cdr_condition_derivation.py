"""#984 — the EPS problems section is DERIVED from the CDR.

Operator decision 2026-11-16: diagnoses are recorded in the CDR; the EPS is a
summary of it. This module takes the CDR's Conditions (an export of the
`condition` table, one row per CDR Condition) and makes the EPS agree:

- a CDR Condition that came FROM the EPS (#984 backfill: it carries the ips
  identifier) gets a NEW VERSION of its ips Condition carrying the CDR link;
- a CDR Condition with no EPS twin (icd11's, for instance) is CREATED in the
  EPS, linked the same way, with a stable id so a re-run finds it;
- nothing is deleted. An EPS Condition with no CDR row stays, and is visible
  as such by having no link (`is_cdr_backed`).

Every write is a new version (#934). Re-running on the same export changes
nothing.
"""
from __future__ import annotations

import copy
import uuid

IPS_IDENTIFIER_SYSTEM = "https://ips.pdhc.se/fhir/Condition"
CDR_IDENTIFIER_SYSTEM = "https://cdr.pdhc.se/fhir/Condition"
DERIVED_TAG = {"system": "https://ips.pdhc.se/CodeSystem/provenance",
               "code": "derived-from-cdr", "display": "Derived from the CDR (#984)"}
_NS = uuid.UUID("9e4c1f0a-0984-4d84-b984-c0d1e1d1e984")
#: Copied from the CDR row onto a NEW EPS Condition. Not meta, not text, not
#: the CDR's own security labels: those describe the CDR's copy.
_COPY = ("code", "clinicalStatus", "verificationStatus", "category", "severity",
         "onsetDateTime", "onsetPeriod", "abatementDateTime", "recordedDate", "note", "bodySite")


#: Who set the diagnosis (operator 2026-12-02: the card must say). The CDR row
#: carries R4-style `asserter` / `recorder` (icd11.pdhc); EPS is R5, where both
#: are `participant[]` with a function from this system.
PARTICIPANT_FUNCTION_SYSTEM = "http://terminology.hl7.org/CodeSystem/provenance-participant-type"
_FUNCTION = {"asserter": ("author", "Ställde diagnosen"),
             "recorder": ("enterer", "Registrerade diagnosen")}


def participants(raw: dict) -> list[dict] | None:
    """R5 `participant[]` from the CDR row: its own `participant` if it has
    one, else built from `asserter` and `recorder` (one entry each; the
    recorder is left out when it is the same actor as the asserter)."""
    if isinstance(raw.get("participant"), list) and raw["participant"]:
        return copy.deepcopy(raw["participant"])
    out, seen = [], []
    for field in ("asserter", "recorder"):
        actor = raw.get(field)
        if not isinstance(actor, dict) or not (actor.get("reference") or actor.get("display")):
            continue
        key = (actor.get("reference"), actor.get("display"))
        if key in seen:
            continue
        seen.append(key)
        code, display = _FUNCTION[field]
        out.append({"function": {"coding": [{"system": PARTICIPANT_FUNCTION_SYSTEM,
                                             "code": code, "display": display}]},
                    "actor": copy.deepcopy(actor)})
    return out or None


def set_by(resource: dict) -> dict | None:
    """{"name", "reference", "at"} of who set the diagnosis (author first,
    else the enterer), or None when the resource does not say."""
    best = None
    for p in resource.get("participant") or []:
        codes = [c.get("code") for c in ((p.get("function") or {}).get("coding") or [])]
        actor = p.get("actor") or {}
        if "author" in codes or (best is None and "enterer" in codes):
            best = {"name": actor.get("display"), "reference": actor.get("reference"),
                    "at": resource.get("recordedDate")}
            if "author" in codes:
                break
    return best


#: Operator 2026-12-02: who ENDED an entry (a diagnosis resolved, inactive or
#: entered-in-error; a summary entry avslutad/felregistrerad). icd11.pdhc and
#: eps's own edit page stamp it; the original setter stays the author.
ENDED_BY_URL = "urn:pdhc:fhir:extension:ended-by"


def ended_by(resource: dict) -> dict | None:
    """{"name", "reference", "at"} from the `ended-by` extension, or None
    (older versions do not carry it)."""
    for x in resource.get("extension") or []:
        if not isinstance(x, dict) or x.get("url") != ENDED_BY_URL:
            continue
        sub = {e.get("url"): e for e in x.get("extension") or [] if isinstance(e, dict)}
        who = (sub.get("who") or {}).get("valueReference") or {}
        if not (who.get("display") or who.get("reference")):
            return None
        return {"name": who.get("display"), "reference": who.get("reference"),
                "at": (sub.get("when") or {}).get("valueDateTime")}
    return None


def _carry_ended_by(out: dict, raw: dict) -> None:
    """Give `out` exactly the CDR row's `ended-by` extension (none if it has
    none); every other extension on `out` is left alone."""
    keep = [x for x in out.get("extension") or []
            if not (isinstance(x, dict) and x.get("url") == ENDED_BY_URL)]
    mine = [copy.deepcopy(x) for x in raw.get("extension") or []
            if isinstance(x, dict) and x.get("url") == ENDED_BY_URL][:1]
    if keep or mine:
        out["extension"] = keep + mine
    else:
        out.pop("extension", None)


def eps_id_for(cdr_guid: str) -> str:
    return str(uuid.uuid5(_NS, f"cdr/Condition/{cdr_guid}"))


def _ident(resource: dict, system: str) -> str | None:
    for i in resource.get("identifier") or []:
        if i.get("system") == system and i.get("value"):
            return i["value"]
    return None


def is_cdr_backed(resource: dict) -> bool:
    return _ident(resource, CDR_IDENTIFIER_SYSTEM) is not None


def link(resource: dict, cdr_guid: str, cdr_name: str) -> dict:
    """`resource` with the CDR link added (a copy). Idempotent.

    A register that moved keeps its GUIDs, so an existing link only gets the
    new CDR's name."""
    out = copy.deepcopy(resource)
    if _ident(out, CDR_IDENTIFIER_SYSTEM) == cdr_guid:
        for i in out["identifier"]:
            if i.get("system") == CDR_IDENTIFIER_SYSTEM:
                i["assigner"] = {"display": cdr_name}
        return out
    ids = [i for i in out.get("identifier") or [] if i.get("system") != CDR_IDENTIFIER_SYSTEM]
    ids.append({"system": CDR_IDENTIFIER_SYSTEM, "value": cdr_guid,
                "assigner": {"display": cdr_name}})
    out["identifier"] = ids
    meta = out.setdefault("meta", {})
    tags = [t for t in meta.get("tag") or [] if t.get("code") != DERIVED_TAG["code"]]
    meta["tag"] = tags + [dict(DERIVED_TAG)]
    return out


def new_eps_condition(cdr_row: dict) -> dict:
    raw = cdr_row["raw_json"]
    out = {"resourceType": "Condition", "id": eps_id_for(cdr_row["guid"]),
           "subject": {"reference": f"Patient/{cdr_row['patient_guid']}"}}
    for k in _COPY:
        if k in raw:
            out[k] = copy.deepcopy(raw[k])
    parts = participants(raw)
    if parts:
        out["participant"] = parts
    _carry_ended_by(out, raw)
    return link(out, cdr_row["guid"], cdr_row["cdr"])


def plan(cdr_rows: list[dict], current: dict[str, dict]) -> list[tuple]:
    """The changes, as (action, resource_id, patient_guid, new_json).

    `current` maps ips Condition resource_id -> its active resource_json.
    action is "link" (new version of an existing EPS Condition), "update"
    (#1070: a new version of a DERIVED EPS Condition whose CDR row changed) or
    "create" (a CDR Condition with no EPS twin). Raises ValueError on a CDR
    row that names an ips Condition the EPS does not have: that is a
    broken link, and writing around it would hide it.
    """
    out = []
    for row in cdr_rows:
        # #1044: a patient-generated CDR row is never an EPS source. This
        # export has not carried `data_origin` so far, so the check can only
        # bite when the key is present; it must be, once the CDR's condition
        # table can hold patient-generated rows.
        if row.get("data_origin") is not None:
            raise ValueError(f"CDR {row['cdr']} Condition {row['guid']} has data_origin "
                             f"{row['data_origin']!r}: a patient-generated row is never "
                             "an EPS source")
        raw = row["raw_json"]
        ips_id = _ident(raw, IPS_IDENTIFIER_SYSTEM)
        if ips_id is not None:
            if ips_id not in current:
                raise ValueError(f"CDR {row['cdr']} Condition {row['guid']} names ips "
                                 f"Condition {ips_id}, which the EPS does not have")
            new = link(current[ips_id], row["guid"], row["cdr"])
            if new != current[ips_id]:
                out.append(("link", ips_id, row["patient_guid"], new))
            continue
        eid = eps_id_for(row["guid"])
        if eid in current:
            # #1070 (operator 2026-12-02: the card is STATE): a change in the
            # CDR -- a new status, an abatement, a corrected code -- reaches
            # the EPS as a NEW VERSION. Same content -> nothing (idempotent).
            new = refreshed(current[eid], row)
            if new != current[eid]:
                out.append(("update", eid, row["patient_guid"], new))
            continue
        out.append(("create", eid, row["patient_guid"], new_eps_condition(row)))
    return out


def refreshed(current: dict, cdr_row: dict) -> dict:
    """A DERIVED EPS Condition brought up to its CDR row's clinical content
    (#1070). Only the `_COPY` fields and the CDR's name move; the EPS id,
    identifiers and meta stay. A field the CDR no longer carries is removed (e.g. an abatement
    withdrawn). Returns a copy."""
    raw = cdr_row["raw_json"]
    out = copy.deepcopy(current)
    for k in _COPY:
        if k in raw:
            out[k] = copy.deepcopy(raw[k])
        else:
            out.pop(k, None)
    parts = participants(raw)
    if parts:
        out["participant"] = parts
    else:
        out.pop("participant", None)
    _carry_ended_by(out, raw)
    return link(out, cdr_row["guid"], cdr_row["cdr"])
