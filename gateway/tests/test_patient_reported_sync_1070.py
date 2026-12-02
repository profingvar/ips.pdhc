"""#1070 part 2 — what care ENDORSED of the patient's own answers (allergies,
warnings, medication, ...) reaches the card without a hand-run export.
The CDR is faked at the httpx boundary; the real sync, derivation, endpoint,
gate and card run. Synthetic data only."""
from __future__ import annotations

import uuid

import httpx
import pytest

from app.models.audit_log import AuditLog
from app.services import cdr_condition_sync as sync
from tests.test_patientkort_api import _reader, auth_on, world  # noqa: F401

KEY = "test-eps-cdr-key-1070"
BASE = "https://cdr1.test"
NURSE = {"reviewed_by_user_guid": "0a1b2c3d-0000-4000-8000-000000000001",
         "reviewed_by_name": "Sara Sjuksköterska", "reviewed_at": "2026-12-02T09:00:00+00:00",
         "author_org_guid": "11111111-2222-4333-8444-555555555555"}


@pytest.fixture
def cdr1(monkeypatch):
    monkeypatch.setenv("EPS_ENDORSEMENT_CDRS", f"cdr1={BASE}")
    monkeypatch.setenv("EPS_CDR_SERVICE_KEY", KEY)
    rows: list[dict] = []
    calls: list[tuple] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {})))
        if headers.get("X-Service-Key") != KEY or headers.get("X-Source-Service") != "eps.pdhc":
            return httpx.Response(401, json={})
        if url == f"{BASE}/api/v1/reviews/eps-endorsements":
            p = (params or {}).get("patient")
            out = [r for r in rows if not p or r["patient_guid"] == p]
            return httpx.Response(200, json={"rows": out, "count": len(out)})
        return httpx.Response(404, json={})

    monkeypatch.setattr(sync.httpx, "get", fake_get)
    return {"rows": rows, "calls": calls}


def _endorsed(patient, value="Penicillin", guid=None):
    return {"cdr": "cdr1", "guid": guid or str(uuid.uuid4()), "patient_guid": str(patient),
            "link_id": "allergy.substance", "value": value, "data_origin": None,
            "endorses_guid": str(uuid.uuid4()), **NURSE}


def _url(guid):
    return f"/api/v1/patients/{guid}/patient-reported/sync-from-cdr"


def _card(client, guid, h):
    return client.get(f"/api/v1/patients/{guid}/patientkort", headers=h).get_json()["patientkort"]


def _allergy_texts(pk):
    sec = {s["key"]: s for s in pk["sections"]}["allergies"]
    return [str(e) for e in sec["entries"]]


def test_an_endorsed_allergy_reaches_the_card_at_once(auth_on, db, world, cdr1):
    p = world["p"]
    cdr1["rows"].append(_endorsed(p.guid))
    h = _reader(db, world["a"])
    before = _allergy_texts(_card(auth_on, p.guid, h))
    r = auth_on.post(_url(p.guid), headers=h)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["created"] == 1
    after = _allergy_texts(_card(auth_on, p.guid, h))
    assert not any("Penicillin" in t for t in before)
    assert any("Penicillin" in t for t in after)
    ev = db.session.query(AuditLog).filter_by(event_type="patient_reported_derived_from_cdr").all()
    assert len(ev) == 1 and ev[0].detail["trigger"].startswith("api:")


def test_a_rerun_changes_nothing(auth_on, db, world, cdr1):
    p = world["p"]
    cdr1["rows"].append(_endorsed(p.guid))
    h = _reader(db, world["a"])
    auth_on.post(_url(p.guid), headers=h)
    body = auth_on.post(_url(p.guid), headers=h).get_json()
    assert body["created"] == body["updated"] == body["retired"] == 0


def test_an_amended_endorsement_is_a_new_version(auth_on, db, world, cdr1):
    p = world["p"]
    row = _endorsed(p.guid)
    cdr1["rows"].append(row)
    h = _reader(db, world["a"])
    auth_on.post(_url(p.guid), headers=h)
    row["value"] = "Amoxicillin"
    assert auth_on.post(_url(p.guid), headers=h).get_json()["updated"] == 1
    assert any("Amoxicillin" in t for t in _allergy_texts(_card(auth_on, p.guid, h)))


def test_a_refused_plan_writes_nothing_for_that_patient(auth_on, db, world, cdr1):
    p = world["p"]
    bad = _endorsed(p.guid)
    bad["data_origin"] = "patient_generated"         # dressed as an endorsement
    cdr1["rows"].append(bad)
    body = auth_on.post(_url(p.guid), headers=_reader(db, world["a"])).get_json()
    assert body["created"] == 0 and body["skipped"] == 1


def test_an_out_of_scope_caller_cannot_trigger_it(auth_on, db, world, cdr1):
    r = auth_on.post(_url(world["p"].guid), headers=_reader(db, world["c"]))
    assert r.status_code == 404 and not cdr1["calls"]


def test_the_cron_sweep_catches_a_missed_call(db, world, cdr1, app):
    p = world["p"]
    cdr1["rows"].append(_endorsed(p.guid))
    cdr1["rows"].append(_endorsed(uuid.uuid4()))       # not an eps patient
    res = app.test_cli_runner().invoke(args=["sync-patient-reported-from-cdr"])
    assert res.exit_code == 0, res.output
    assert "created=1" in res.output and "unknown_patients=1" in res.output
