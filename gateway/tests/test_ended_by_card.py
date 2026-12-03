"""Operator 2026-12-02: "Visa även vem som avslutade en post på kortet."

The version that ENDS an entry names who ended it and when, in the
`urn:pdhc:fhir:extension:ended-by` extension; the original author stays. The
card shows "avslutad av <namn>" (or "felregistrerad av <namn>") compactly and
keeps the date and guid in the pop-out; the edit page lists it too.

Diagnoses: icd11.pdhc keeps the ORIGINAL setter as the R5 participant author
and stamps the same extension; eps must read set_by from that author (not
from the recorder of the latest version, who is the one who ended it).
Synthetic data only."""
from __future__ import annotations

import uuid

import pytest
from flask import render_template

from app.services import cdr_alert_write as w
from app.services import cdr_condition_derivation as der
from app.services import euips_summary
from app.services import patientkort_view as pv
from tests.test_cdr_condition_sync_1070 import _card_dx, _icd11_condition, _sync_url, cdr as cdr1070  # noqa: F401
from tests.test_patientkort_api import _reader, auth_on, world  # noqa: F401
from tests.test_summary_edit import (GUID, UNIT, _login_as, _post, cdr, seed,  # noqa: F401
                                     _eps_row)

ENDER = "0e0e0000-0000-4000-8000-0000000012ee"
SETTER = {"reference": f"Practitioner/{GUID}", "display": "Dr Doris"}


def _ext(body):
    return [x for x in body.get("extension") or [] if x.get("url") == w.ENDED_BY_URL]


# ── the write ────────────────────────────────────────────────────────────

def test_ending_stamps_who_and_when_and_keeps_the_original_author(client, seed, cdr):
    cg = str(uuid.uuid4())
    cdr.current = {"resourceType": "Flag", "id": cg, "status": "active",
                   "subject": {"reference": f"Patient/{seed.guid}"}, "code": {"text": "MRSA"},
                   "period": {"start": "2026-11-01"}, "author": SETTER}
    _login_as(client, unit=UNIT, user_guid=ENDER, display_name="Sköterska Stina")
    _post(client, seed, resource_type="Flag", action="end", cdr_guid=cg)
    (_m, _u, body, _h), = cdr.sent
    assert body["author"] == SETTER                  # the original author stays
    (x,), = [_ext(body)]
    sub = {e["url"]: e for e in x["extension"]}
    assert sub["who"]["valueReference"] == {"reference": f"Practitioner/{ENDER}",
                                            "display": "Sköterska Stina"}
    assert sub["when"]["valueDateTime"] == body["period"]["end"]


def test_an_end_with_no_identity_is_refused_and_nothing_is_written(client, seed, cdr):
    cg = str(uuid.uuid4())
    cdr.current = {"resourceType": "Flag", "id": cg, "status": "active",
                   "subject": {"reference": f"Patient/{seed.guid}"}, "author": SETTER}
    _login_as(client, unit=UNIT)                     # no guid, no name, no e-mail
    r = _post(client, seed, resource_type="Flag", action="end", cdr_guid=cg)
    assert r.status_code == 302 and cdr.sent == []


@pytest.mark.parametrize("rtype", ["Flag", "AllergyIntolerance", "MedicationStatement",
                                   "Immunization", "Procedure", "DeviceUsage"])
def test_ended_requires_an_identity_for_every_type(rtype):
    with pytest.raises(ValueError):
        w.ended(rtype, {"status": "active"})
    with pytest.raises(ValueError):
        w.ended(rtype, {"status": "active"}, by={})
    out = w.ended(rtype, {"status": "active", "extension": [{"url": "x", "valueString": "kept"}]},
                  "2026-12-02T10:00:00+00:00", by={"display": "N"})
    assert out["extension"][0] == {"url": "x", "valueString": "kept"}
    assert len(_ext(out)) == 1


def test_ending_twice_never_stacks_two_stamps():
    once = w.ended("Flag", {"status": "active"}, "2026-12-01", by={"display": "A"})
    twice = w.ended("Flag", once, "2026-12-02", by={"display": "B"})
    assert [der.ended_by(twice)["name"]] == ["B"] and len(_ext(twice)) == 1


# ── the read ─────────────────────────────────────────────────────────────

class _Row:
    def __init__(self, rtype, rj):
        self.resource_type, self.resource_id, self.resource_json = rtype, "r1", rj


def test_summary_entry_exposes_ended_by_and_none_without_it():
    rj = w.ended("Flag", {"resourceType": "Flag", "status": "active", "author": SETTER,
                          "code": {"text": "MRSA"}},
                 "2026-12-02T10:00:00+00:00",
                 by={"reference": f"Practitioner/{ENDER}", "display": "Sköterska Stina"})
    e = euips_summary.entry(_Row("Flag", rj))
    assert e["ended_by"] == {"name": "Sköterska Stina", "reference": f"Practitioner/{ENDER}",
                             "at": "2026-12-02T10:00:00+00:00"}
    assert e["set_by"]["name"] == "Dr Doris"
    assert euips_summary.entry(_Row("Flag", {"status": "inactive", "author": SETTER}))["ended_by"] is None


# ── the card ─────────────────────────────────────────────────────────────

def test_the_card_line_says_who_ended_it_with_guid_and_date_in_the_pop_out(app):
    ids = pv._Ids()
    base = {"resource_type": "Flag", "resource_id": "r1", "display": "MRSA", "status": "inactive",
            "set_by": {"name": "Dr Doris", "reference": SETTER["reference"], "at": "2026-11-01"},
            "ended_by": {"name": "Sköterska Stina", "reference": f"Practitioner/{ENDER}",
                         "at": "2026-12-02T10:00:00+00:00"}}
    v = pv._entry_view(ids, base, "Varningar", {})
    assert v["ended"] == "avslutad av Sköterska Stina"
    row = v["prov"]["origin"][-1]
    assert row["text"] == "Avslutad" and ENDER in row["who"] and row["at"]
    err = pv._entry_view(ids, dict(base, status="entered-in-error"), "Varningar", {})
    assert err["ended"] == "felregistrerad av Sköterska Stina"
    assert pv._entry_view(ids, dict(base, ended_by=None), "Varningar", {})["ended"] is None
    # a guid alone is never printed on the line
    assert pv._entry_view(ids, dict(base, ended_by={"reference": "Practitioner/x"}),
                          "Varningar", {})["ended"] is None
    with app.test_request_context():
        html = render_template("_patientkort.html", pk={
            "name": "X", "name_prov": None, "fields": [], "units": [], "banners": [],
            "diagnoses": [], "diagnoses_state": "ok", "sections_state": "ok",
            "entries_shown": 5, "empty_sections": [], "ids": {},
            "sections": [{"key": "alerts", "title": "Varningar", "count": 1, "state": "present",
                          "priority": True, "entries": [v], "absent_text": None}]})
    assert '<span class="pk-by pk-ended">· avslutad av Sköterska Stina</span>' in html
    assert f"Sköterska Stina (Practitioner/{ENDER})" in html     # guid in the pop-out


def test_the_edit_page_lists_who_ended_it(client, db, seed, cdr):
    rj = w.ended("Flag", {"resourceType": "Flag", "id": str(uuid.uuid4()), "status": "active",
                          "subject": {"reference": f"Patient/{seed.guid}"}, "code": {"text": "MRSA"},
                          "period": {"start": "2026-11-01"}, "author": SETTER,
                          "identifier": [{"system": "https://cdr.pdhc.se/fhir/Flag",
                                          "value": str(uuid.uuid4())}]},
                 "2026-12-02T10:00:00+00:00", by={"display": "Sköterska Stina"})
    rj["id"] = str(uuid.uuid4())
    _eps_row(db, seed, "Flag", rj)
    html = client.get(f"/admin/patients/{seed.guid}/sammanfattning").get_data(as_text=True)
    assert "Avslutad av Sköterska Stina, 2026-12-02" in html
    assert "Registrerad av Dr Doris" in html


# ── diagnoses (icd11 -> CDR -> eps) ──────────────────────────────────────

def _icd11_ended(c, *, status="resolved", vs=None):
    """What icd11.pdhc writes when ANOTHER clinician ends the diagnosis: the
    recorder/asserter is the ender, the participant author is the setter."""
    ender = {"type": "Practitioner", "reference": f"Practitioner/{ENDER}",
             "display": "Dr Erik Ender"}
    setter = {"type": "Practitioner", **SETTER}
    out = dict(c, clinicalStatus={"coding": [{"code": status}]},
               abatementDateTime="2026-12-02T12:00:00+00:00",
               recorder=ender, asserter=ender,
               participant=[{"function": {"coding": [{"system": der.PARTICIPANT_FUNCTION_SYSTEM,
                                                      "code": "author"}]}, "actor": setter},
                            {"function": {"coding": [{"system": der.PARTICIPANT_FUNCTION_SYSTEM,
                                                      "code": "enterer"}]}, "actor": ender}],
               extension=[{"url": der.ENDED_BY_URL, "extension": [
                   {"url": "who", "valueReference": {"reference": ender["reference"],
                                                     "display": ender["display"]}},
                   {"url": "when", "valueDateTime": "2026-12-02T12:00:00+00:00"}]}])
    if vs:
        out["verificationStatus"] = {"coding": [{"code": vs}]}
    return out


def test_an_ended_diagnosis_names_the_setter_and_the_ender(auth_on, db, world, cdr1070):
    p = world["p"]
    c = _icd11_condition(p.guid)
    cdr1070["store"][str(p.guid)] = [dict(c, recorder=dict(SETTER), asserter=dict(SETTER))]
    h = _reader(db, world["a"])
    auth_on.post(_sync_url(p.guid), headers=h)
    d = _card_dx(auth_on, h, p.guid)["Diabetes mellitus typ 2"]
    assert d["by"] == "Dr Doris" and d["ended"] is None
    cdr1070["store"][str(p.guid)] = [_icd11_ended(c)]
    auth_on.post(_sync_url(p.guid), headers=h)
    d = _card_dx(auth_on, h, p.guid)["Diabetes mellitus typ 2"]
    assert d["active"] is False
    assert d["by"] == "Dr Doris"                     # NOT the ender
    assert d["ended"] == "avslutad av Dr Erik Ender"


def test_derivation_carries_the_stamp_and_drops_it_when_the_cdr_does():
    pg = str(uuid.uuid4())
    c = _icd11_condition(pg)
    row = {"guid": c["id"], "patient_guid": pg, "cdr": "cdr2", "raw_json": _icd11_ended(c)}
    new = der.new_eps_condition(row)
    assert der.ended_by(new)["name"] == "Dr Erik Ender"
    assert der.set_by(new)["name"] == "Dr Doris"
    reopened = dict(row, raw_json=dict(c, recorder=dict(SETTER)))
    again = der.refreshed(new, reopened)
    assert der.ended_by(again) is None and "extension" not in again


def test_an_older_cdr_version_keeps_todays_behaviour():
    """No participant and no stamp: set_by falls back to the recorder."""
    raw = {"recorder": dict(SETTER), "asserter": dict(SETTER)}
    eps = {"participant": der.participants(raw), "recordedDate": "2026-12-02"}
    assert der.set_by(eps)["name"] == "Dr Doris" and der.ended_by(eps) is None
