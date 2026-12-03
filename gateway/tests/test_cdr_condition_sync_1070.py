"""#1070 — a diagnosis recorded in the CDR reaches the EPS (and so the patient
card) WITHOUT a hand-run step. Operator 2026-12-02: the card is STATE.

The CDR is faked at the httpx boundary (feedback: patch the HTTP boundary, not
our own client), so the real sync, derivation, endpoint, gate and card run.
Synthetic data only."""
from __future__ import annotations

import uuid
from unittest.mock import patch

import httpx
import pytest

from app.models.audit_log import AuditLog
from app.models.fhir_resource import FhirResource
from app.services import cdr_condition_derivation as der
from app.services import cdr_condition_sync as sync
from tests.test_patientkort_api import _reader, auth_on, world  # noqa: F401

KEY = "test-eps-cdr-key-1070"
BASE = "https://cdr2.test"


@pytest.fixture
def cdr(monkeypatch):
    """A fake cdr2: {patient_guid: [Condition,...]}, plus a call log."""
    monkeypatch.setenv("EPS_CONDITION_CDRS", f"cdr2={BASE}")
    monkeypatch.setenv("EPS_CDR_SERVICE_KEY", KEY)
    store: dict[str, list[dict]] = {}
    calls: list[tuple] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {}), dict(headers or {})))
        if headers.get("X-Service-Key") != KEY or headers.get("X-Source-Service") != "eps.pdhc":
            return httpx.Response(401, json={})
        if url == f"{BASE}/api/v1/fhir/Condition":
            ents = [{"resource": c} for c in store.get(params["patient"], [])]
            return httpx.Response(200, json={"resourceType": "Bundle", "entry": ents})
        if url == f"{BASE}/api/v1/fhir/events":
            evs = [{"seq": i + 1, "patient_guid": pg} for i, pg in enumerate(store)
                   if i + 1 > int(params["since"])]
            return httpx.Response(200, json={"events": evs,
                                             "next_since": evs[-1]["seq"] if evs else params["since"]})
        return httpx.Response(404, json={})

    monkeypatch.setattr(sync.httpx, "get", fake_get)
    return {"store": store, "calls": calls}


def _icd11_condition(patient, *, status="active", code="5A11", text="Diabetes mellitus typ 2"):
    g = str(uuid.uuid4())
    return {"resourceType": "Condition", "id": g,
            "subject": {"reference": f"Patient/{patient}"},
            "clinicalStatus": {"coding": [{"code": status}]},
            "code": {"text": text, "coding": [
                {"system": "http://id.who.int/icd/release/11/mms", "code": code, "display": text}]},
            "recordedDate": "2026-12-02T09:28:29+00:00"}


def _sync_url(guid):
    return f"/api/v1/patients/{guid}/conditions/sync-from-cdr"


def _eps_conditions(db, pg):
    return [r.resource_json for r in db.session.query(FhirResource).filter_by(
        resource_type="Condition", status="active", patient_guid=pg)]


def test_icd11s_call_brings_the_diagnosis_onto_the_card(auth_on, db, world, cdr):
    p = world["p"]
    c = _icd11_condition(p.guid)
    cdr["store"][str(p.guid)] = [c]
    h = _reader(db, world["a"])
    r = auth_on.post(_sync_url(p.guid), headers=h)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["created"] == 1
    card = auth_on.get(f"/api/v1/patients/{p.guid}/patientkort", headers=h).get_json()
    assert "Diabetes mellitus typ 2" in [d["display"] for d in card["patientkort"]["diagnoses"]]
    # eps asked the CDR itself, with its own key; the call carried no diagnosis
    (url, params, hdr), = [x for x in cdr["calls"] if x[0].endswith("/Condition")]
    assert params["patient"] == str(p.guid) and hdr["X-Source-Service"] == "eps.pdhc"


def test_a_rerun_changes_nothing(auth_on, db, world, cdr):
    p = world["p"]
    cdr["store"][str(p.guid)] = [_icd11_condition(p.guid)]
    h = _reader(db, world["a"])
    auth_on.post(_sync_url(p.guid), headers=h)
    before = db.session.query(FhirResource).filter_by(resource_type="Condition").count()
    body = auth_on.post(_sync_url(p.guid), headers=h).get_json()
    assert body["created"] == body["updated"] == 0 and body["unchanged"] == 1
    assert db.session.query(FhirResource).filter_by(resource_type="Condition").count() == before


def test_a_status_change_in_the_cdr_is_a_new_version_on_the_card(auth_on, db, world, cdr):
    p = world["p"]
    c = _icd11_condition(p.guid)
    cdr["store"][str(p.guid)] = [c]
    h = _reader(db, world["a"])
    auth_on.post(_sync_url(p.guid), headers=h)
    c2 = dict(c, clinicalStatus={"coding": [{"code": "resolved"}]},
              abatementDateTime="2026-12-02T10:00:00+00:00")
    cdr["store"][str(p.guid)] = [c2]
    assert auth_on.post(_sync_url(p.guid), headers=h).get_json()["updated"] == 1
    eid = der.eps_id_for(c["id"])
    versions = db.session.query(FhirResource).filter_by(
        resource_type="Condition", resource_id=eid).order_by(FhirResource.version_id).all()
    assert len(versions) == 2                                   # logged: nothing overwritten
    cur = [v for v in versions if v.status == "active"][-1].resource_json
    assert cur["clinicalStatus"]["coding"][0]["code"] == "resolved"


def test_every_change_is_logged_with_its_trigger(auth_on, db, world, cdr):
    p = world["p"]
    cdr["store"][str(p.guid)] = [_icd11_condition(p.guid)]
    auth_on.post(_sync_url(p.guid), headers=_reader(db, world["a"]))
    ev = db.session.query(AuditLog).filter_by(event_type="condition_derived_from_cdr").all()
    assert len(ev) == 1 and ev[0].detail["action"] == "create"
    assert ev[0].detail["trigger"].startswith("api:")


def test_an_out_of_scope_caller_cannot_trigger_it(auth_on, db, world, cdr):
    p = world["p"]
    cdr["store"][str(p.guid)] = [_icd11_condition(p.guid)]
    r = auth_on.post(_sync_url(p.guid), headers=_reader(db, world["c"]))
    assert r.status_code == 404
    assert not cdr["calls"]


def test_unconfigured_is_503_by_name(auth_on, db, world, monkeypatch):
    monkeypatch.delenv("EPS_CONDITION_CDRS", raising=False)
    monkeypatch.delenv("IPS_CONDITION_CDRS", raising=False)
    r = auth_on.post(_sync_url(world["p"].guid), headers=_reader(db, world["a"]))
    assert r.status_code == 503 and r.get_json()["error"] == "cdr_sync_not_configured"


def test_a_cdr_that_does_not_answer_is_502_and_writes_nothing(auth_on, db, world, cdr, monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(sync.httpx, "get", boom)
    n = db.session.query(FhirResource).count()
    r = auth_on.post(_sync_url(world["p"].guid), headers=_reader(db, world["a"]))
    assert r.status_code == 502
    assert db.session.query(FhirResource).count() == n


def test_a_bad_row_is_skipped_by_name_and_does_not_block_the_others(auth_on, db, world, cdr):
    p = world["p"]
    broken = _icd11_condition(p.guid)
    broken["identifier"] = [{"system": der.IPS_IDENTIFIER_SYSTEM, "value": "no-such-eps-id"}]
    good = _icd11_condition(p.guid, code="BA00", text="Essentiell hypertoni")
    cdr["store"][str(p.guid)] = [broken, good]
    body = auth_on.post(_sync_url(p.guid), headers=_reader(db, world["a"])).get_json()
    assert body["skipped"] == 1 and body["created"] == 1


def test_the_cron_sweep_catches_a_missed_call(db, world, cdr, app):
    p = world["p"]
    cdr["store"][str(p.guid)] = [_icd11_condition(p.guid)]
    cdr["store"][str(uuid.uuid4())] = [_icd11_condition("stranger")]   # not an eps patient
    res = app.test_cli_runner().invoke(args=["sync-conditions-from-cdr"])
    assert res.exit_code == 0, res.output
    assert "created=1" in res.output and "unknown_patients=1" in res.output
    db.session.expire_all()
    assert any(c.get("code", {}).get("text") == "Diabetes mellitus typ 2"
               for c in _eps_conditions(db, p.guid))


# ── operator 2026-12-02: the card says WHO set the diagnosis ─────────────

DOC = {"type": "Practitioner", "reference": "Practitioner/0d0c0000-0000-4000-8000-000000001070",
       "display": "Dr Doris Diagnos"}


def test_the_card_says_who_set_the_diagnosis(auth_on, db, world, cdr):
    p = world["p"]
    c = dict(_icd11_condition(p.guid), recorder=DOC, asserter=DOC)
    cdr["store"][str(p.guid)] = [c]
    h = _reader(db, world["a"])
    auth_on.post(_sync_url(p.guid), headers=h)
    eps_c = [x for x in _eps_conditions(db, p.guid) if x["id"] == der.eps_id_for(c["id"])][0]
    assert eps_c["participant"] == [{"function": {"coding": [{
        "system": der.PARTICIPANT_FUNCTION_SYSTEM, "code": "author",
        "display": "Ställde diagnosen"}]}, "actor": DOC}]
    card = auth_on.get(f"/api/v1/patients/{p.guid}/patientkort", headers=h).get_json()["patientkort"]
    d = [x for x in card["diagnoses"] if x["display"] == "Diabetes mellitus typ 2"][0]
    first = d["prov"]["origin"][0]
    assert first["text"] == "Diagnosen ställd" and first["who"] == "Dr Doris Diagnos"
    assert first["at"].startswith("2026-12-02")


def test_an_already_derived_diagnosis_gains_its_author_as_a_new_version(auth_on, db, world, cdr):
    """The three diagnoses derived before this fix are upgraded by the next
    sync (cron), not by hand."""
    p = world["p"]
    c = _icd11_condition(p.guid)                      # derived WITHOUT recorder
    cdr["store"][str(p.guid)] = [c]
    h = _reader(db, world["a"])
    auth_on.post(_sync_url(p.guid), headers=h)
    cdr["store"][str(p.guid)] = [dict(c, recorder=DOC, asserter=DOC)]
    assert auth_on.post(_sync_url(p.guid), headers=h).get_json()["updated"] == 1


def test_a_different_recorder_is_kept_as_the_enterer():
    clerk = {"reference": "Practitioner/x", "display": "Sekreterare S"}
    parts = der.participants({"asserter": DOC, "recorder": clerk})
    assert [p["function"]["coding"][0]["code"] for p in parts] == ["author", "enterer"]
    assert der.set_by({"participant": parts, "recordedDate": "2026-12-02"})["name"] == "Dr Doris Diagnos"


# ── operator 2026-12-02: "Hur tar jag bort en diagnos som inte gäller?" ──

def _card_dx(auth_on, h, pg):
    card = auth_on.get(f"/api/v1/patients/{pg}/patientkort", headers=h).get_json()["patientkort"]
    return {d["display"]: d for d in card["diagnoses"]}


def test_entered_in_error_stays_marked_and_ended_shows_as_ended(auth_on, db, world, cdr):
    p = world["p"]
    c = _icd11_condition(p.guid)
    cdr["store"][str(p.guid)] = [c]
    h = _reader(db, world["a"])
    auth_on.post(_sync_url(p.guid), headers=h)
    assert _card_dx(auth_on, h, p.guid)["Diabetes mellitus typ 2"]["active"] is True
    # ended (läkt): a new version, still on the card but not active
    ended = dict(c, clinicalStatus={"coding": [{"code": "resolved"}]},
                 abatementDateTime="2026-12-02T12:00:00+00:00")
    cdr["store"][str(p.guid)] = [ended]
    auth_on.post(_sync_url(p.guid), headers=h)
    d = _card_dx(auth_on, h, p.guid)["Diabetes mellitus typ 2"]
    assert d["active"] is False and d["status_text"] == "läkt"
    # entered in error: STAYS on the card, marked (operator 2026-12-03), history kept
    err = dict(c, verificationStatus={"coding": [{"code": "entered-in-error"}]})
    cdr["store"][str(p.guid)] = [err]
    auth_on.post(_sync_url(p.guid), headers=h)
    d = _card_dx(auth_on, h, p.guid)["Diabetes mellitus typ 2"]
    assert d["error"] is True and d["active"] is False
    assert db.session.query(FhirResource).filter_by(
        resource_type="Condition", resource_id=der.eps_id_for(c["id"])).count() == 3
