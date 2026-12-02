"""Operator 2026-12-02: alert information (allergies, medical alerts) is
changed in ONE place -- the CDR, through the journal -- and every change is
logged there; the EPS and the cards follow it automatically.

The CDR is faked at the httpx boundary so the real sync, derivation, endpoint,
gate and card run. Synthetic data only."""
from __future__ import annotations

import uuid

import httpx
import pytest

from app.models.audit_log import AuditLog
from app.models.fhir_resource import FhirResource
from app.services import cdr_alert_sync as alerts
from app.services import cdr_condition_sync as base_sync
from tests.test_patientkort_api import _reader, auth_on, world  # noqa: F401

KEY = "test-eps-cdr-key-alerts"
BASE = "https://cdr1.test"
DOC = {"reference": "Practitioner/0d0c0000-0000-4000-8000-000000001202",
       "display": "Dr Doris Diagnos"}


@pytest.fixture
def cdr(monkeypatch):
    monkeypatch.setenv("EPS_ENDORSEMENT_CDRS", f"cdr1={BASE}")
    monkeypatch.delenv("EPS_ALERT_CDRS", raising=False)
    monkeypatch.setenv("EPS_CDR_SERVICE_KEY", KEY)
    store: dict[str, dict[str, list[dict]]] = {t: {} for t in alerts.TYPES}
    #: types this fake CDR answers 404 for (a cdr1 not yet extended)
    store_not_served: set = set()

    def fake_get(url, params=None, headers=None, timeout=None):
        if headers.get("X-Service-Key") != KEY or headers.get("X-Source-Service") != "eps.pdhc":
            return httpx.Response(401, json={})
        if any(url == f"{BASE}/api/v1/fhir/{t}" for t in store_not_served) or (
                url == f"{BASE}/api/v1/fhir/events"
                and params.get("resource_type") in store_not_served):
            return httpx.Response(404, json={})
        for t in store:
            if url == f"{BASE}/api/v1/fhir/{t}":
                ents = [{"resource": r} for r in store[t].get(params["patient"], [])]
                return httpx.Response(200, json={"resourceType": "Bundle", "entry": ents})
        if url == f"{BASE}/api/v1/fhir/events":
            pats = list(store.get(params["resource_type"], {}))
            evs = [{"seq": i + 1, "patient_guid": pg} for i, pg in enumerate(pats)
                   if i + 1 > int(params["since"])]
            return httpx.Response(200, json={"events": evs,
                                             "next_since": evs[-1]["seq"] if evs else params["since"]})
        return httpx.Response(404, json={})

    monkeypatch.setattr(base_sync.httpx, "get", fake_get)
    store["_not_served"] = store_not_served
    return store


def _allergy(pid, status="active", gid=None):
    return {"resourceType": "AllergyIntolerance", "id": gid or str(uuid.uuid4()),
            "subject": {"reference": f"Patient/{pid}"},
            "clinicalStatus": {"coding": [{"code": status}]},
            "category": ["medication"], "criticality": "high",
            "code": {"text": "Penicillin"}, "recordedDate": "2026-12-02T10:00:00+00:00",
            "participant": [{"function": {"coding": [{"code": "author"}]}, "actor": DOC}]}


def _flag(pid, status="active", gid=None):
    return {"resourceType": "Flag", "id": gid or str(uuid.uuid4()), "status": status,
            "subject": {"reference": f"Patient/{pid}"},
            "code": {"text": "Bärare av MRSA"}, "author": DOC,
            "period": {"start": "2026-12-02T10:00:00+00:00"}}


def _eps(db, pg, rtype):
    return [r.resource_json for r in db.session.query(FhirResource).filter_by(
        resource_type=rtype, status="active", patient_guid=pg)]


def _url(g):
    return f"/api/v1/patients/{g}/alerts/sync-from-cdr"


def test_dashboards_call_brings_allergy_and_alert_onto_the_card(auth_on, db, world, cdr):
    p = world["p"]
    cdr["AllergyIntolerance"][str(p.guid)] = [_allergy(p.guid)]
    cdr["Flag"][str(p.guid)] = [_flag(p.guid)]
    h = _reader(db, world["a"])
    r = auth_on.post(_url(p.guid), headers=h)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["created"] == 2
    a = _eps(db, p.guid, "AllergyIntolerance")[0]
    assert a["patient"] == {"reference": f"Patient/{p.guid}"} and "subject" not in a
    assert a["identifier"][0]["system"] == "https://cdr.pdhc.se/fhir/AllergyIntolerance"
    card = auth_on.get(f"/api/v1/patients/{p.guid}/patientkort", headers=h).get_json()["patientkort"]
    entries = {e["display"]: e for s in card["sections"] for e in s.get("entries") or []}
    assert {"Penicillin", "Bärare av MRSA"} <= set(entries)
    for name in ("Penicillin", "Bärare av MRSA"):
        first = entries[name]["prov"]["origin"][0]
        assert first["text"] == "Registrerad" and first["who"] == "Dr Doris Diagnos"
    assert AuditLog.query.filter_by(event_type="alert_derived_from_cdr").count() == 2


def test_an_ended_alert_becomes_a_new_version_and_a_rerun_changes_nothing(auth_on, db, world, cdr):
    p = world["p"]
    gid = str(uuid.uuid4())
    cdr["Flag"][str(p.guid)] = [_flag(p.guid, gid=gid)]
    h = _reader(db, world["a"])
    auth_on.post(_url(p.guid), headers=h)
    cdr["Flag"][str(p.guid)] = [_flag(p.guid, "inactive", gid=gid)]
    assert auth_on.post(_url(p.guid), headers=h).get_json()["updated"] == 1
    assert _eps(db, p.guid, "Flag")[0]["status"] == "inactive"
    versions = db.session.query(FhirResource).filter_by(
        resource_type="Flag", resource_id=alerts.eps_id_for("Flag", gid)).count()
    assert versions == 2                       # the old version is kept
    assert auth_on.post(_url(p.guid), headers=h).get_json()["unchanged"] == 1


def test_the_sweep_finds_patients_in_the_feed_and_skips_strangers(db, world, cdr):
    p = world["p"]
    cdr["AllergyIntolerance"][str(p.guid)] = [_allergy(p.guid)]
    cdr["Flag"][str(uuid.uuid4())] = [_flag(uuid.uuid4())]
    c = alerts.sweep()
    assert (c["patients"], c["unknown_patients"], c["created"]) == (1, 1, 1)


def test_a_patient_generated_row_is_never_a_source(db, world, cdr):
    p = world["p"]
    cdr["Flag"][str(p.guid)] = [dict(_flag(p.guid), data_origin="patient_generated")]
    c = alerts.sync_patient(str(p.guid), trigger="test")
    assert (c["created"], c["skipped"]) == (0, 1)


def test_unconfigured_is_refused_by_name(auth_on, db, world, monkeypatch):
    for k in ("EPS_ALERT_CDRS", "EPS_ENDORSEMENT_CDRS", "IPS_ALERT_CDRS", "IPS_ENDORSEMENT_CDRS"):
        monkeypatch.delenv(k, raising=False)
    r = auth_on.post(_url(world["p"].guid), headers=_reader(db, world["a"]))
    assert r.status_code == 503 and r.get_json()["error"] == "cdr_sync_not_configured"


# ── operator 2026-12-02, second request: every non-measurement section ──

def _med(pid, gid=None):
    return {"resourceType": "MedicationStatement", "id": gid or str(uuid.uuid4()),
            "status": "recorded", "subject": {"reference": f"Patient/{pid}"},
            "medication": {"concept": {"text": "Waran", "coding": [
                {"system": "http://www.whocc.no/atc", "code": "B01AA03"}]}},
            "effectivePeriod": {"start": "2026-11-01"}, "dosage": [{"text": "enl. ordination"}],
            "dateAsserted": "2026-12-02T10:00:00+00:00", "informationSource": [DOC]}


def _imm(pid, gid=None):
    return {"resourceType": "Immunization", "id": gid or str(uuid.uuid4()),
            "status": "completed", "subject": {"reference": f"Patient/{pid}"},
            "patient": {"reference": f"Patient/{pid}"}, "vaccineCode": {"text": "Stelkramp"},
            "occurrenceDateTime": "2026-10-01", "informationSource": {"reference": DOC}}


def _proc(pid, gid=None):
    return {"resourceType": "Procedure", "id": gid or str(uuid.uuid4()),
            "status": "completed", "subject": {"reference": f"Patient/{pid}"},
            "code": {"text": "Pacemakerinläggning"}, "occurrenceDateTime": "2026-09-01",
            "recorded": "2026-12-02T10:00:00+00:00", "recorder": DOC}


def _dev(pid, gid=None):
    return {"resourceType": "DeviceUsage", "id": gid or str(uuid.uuid4()),
            "status": "active", "subject": {"reference": f"Patient/{pid}"},
            "patient": {"reference": f"Patient/{pid}"}, "device": {"concept": {"text": "Pacemaker"}},
            "timingPeriod": {"start": "2026-09-01"}, "dateAsserted": "2026-12-02T10:00:00+00:00",
            "informationSource": DOC}


NEW = {"MedicationStatement": _med, "Immunization": _imm, "Procedure": _proc,
       "DeviceUsage": _dev}


def test_the_sync_covers_all_six_card_types():
    assert set(alerts.TYPES) == {"AllergyIntolerance", "Flag", *NEW}


@pytest.mark.parametrize("rtype", sorted(NEW))
def test_derive_keeps_the_cdr_link_and_the_author(rtype):
    pid = str(uuid.uuid4())
    raw = NEW[rtype](pid)
    out = alerts.derive(rtype, {"cdr": "cdr1", "guid": raw["id"], "patient_guid": pid,
                                "raw_json": raw})
    assert out["identifier"] == [{"system": f"https://cdr.pdhc.se/fhir/{rtype}",
                                  "value": raw["id"], "assigner": {"display": "cdr1"}}]
    field = {"MedicationStatement": "informationSource", "Immunization": "informationSource",
             "Procedure": "recorder", "DeviceUsage": "informationSource"}[rtype]
    assert out[field] == raw[field]               # name AND guid, as the CDR holds them
    if rtype in ("Immunization", "DeviceUsage"):  # R5 `patient`, never `subject`
        assert out["patient"] == {"reference": f"Patient/{pid}"} and "subject" not in out
    else:
        assert out["subject"] == {"reference": f"Patient/{pid}"}


def test_the_new_types_reach_the_card_with_their_author_visible(auth_on, db, world, cdr):
    p = world["p"]
    for rtype, make in NEW.items():
        cdr[rtype][str(p.guid)] = [make(p.guid)]
    h = _reader(db, world["a"])
    r = auth_on.post(_url(p.guid), headers=h)
    assert r.get_json()["created"] == 4, r.get_json()
    card = auth_on.get(f"/api/v1/patients/{p.guid}/patientkort", headers=h).get_json()["patientkort"]
    entries = {e["display"]: e for s in card["sections"] for e in s.get("entries") or []}
    for name in ("Waran", "Stelkramp", "Pacemakerinläggning", "Pacemaker"):
        assert entries[name]["by"] == "Dr Doris Diagnos", name
        first = entries[name]["prov"]["origin"][0]
        assert first["who"] == "Dr Doris Diagnos", name


def test_a_cdr_that_does_not_serve_a_new_type_yet_is_counted_not_fatal(db, world, cdr):
    p = world["p"]
    cdr["Flag"][str(p.guid)] = [_flag(p.guid)]
    cdr["_not_served"].update({"Immunization", "DeviceUsage"})
    c = alerts.sync_patient(str(p.guid), trigger="test")
    assert (c["created"], c["types_not_served"]) == (1, 2)
    assert alerts.sweep()["types_not_served"] == 2


def test_a_404_on_the_original_alert_types_is_still_an_error(db, world, cdr):
    cdr["_not_served"].add("Flag")
    with pytest.raises(alerts.Unavailable):
        alerts.sync_patient(str(world["p"].guid), trigger="test")
