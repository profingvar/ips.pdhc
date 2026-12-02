"""Operator 2026-12-02: "Ändra" on the card's Patientsammanfattning opens eps's
edit page, which writes alert information to the CDR (its one home) and goes
back to where the user came from."""
import uuid

import pytest

from app.models.audit_log import AuditLog
from app.models.clinic import Clinic
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientClinicAssignment, PatientIndex
from app.services import cdr_alert_sync as sync
from app.services import cdr_alert_write as w
from app import admin

UNIT = str(uuid.uuid4())
DASH = "https://dashboard.pdhc.se/dashboard/view/x"


@pytest.fixture
def seed(client, db, monkeypatch):
    monkeypatch.setenv("EPS_RECORD_WRITE_KEY", "w" * 43)
    monkeypatch.setenv("EPS_CDR_SERVICE_KEY", "r" * 43)
    monkeypatch.setenv("EPS_ALERT_CDRS", "cdr1=https://cdr.test")
    fhir = FhirResource(resource_type="Patient", resource_id=str(uuid.uuid4()),
                        resource_json={"resourceType": "Patient"})
    db.session.add(fhir); db.session.flush()
    p = PatientIndex(fhir_resource_guid=fhir.guid, resource_id=str(uuid.uuid4()),
                     family_name="Testsson", given_name="Test")
    c = Clinic(name="Enhet", organisation_guid=UNIT, is_active=True)
    db.session.add_all([p, c]); db.session.flush()
    db.session.add(PatientClinicAssignment(patient_guid=p.guid, clinic_guid=c.guid))
    db.session.commit()
    _login(client, role="doctor", unit=UNIT)
    return p


def _login(client, *, role, unit, su=False):
    with client.session_transaction() as s:
        s["sso_user"] = {"is_su_admin": su, "user_type": "professional",
                         "user_guid": str(uuid.uuid4()), "display_name": "Dr Test",
                         "affiliations": [{"care_unit_guid": unit, "role": role}]}


class FakeCdr:
    def __init__(self):
        self.sent, self.synced = [], []
        self.current = {}

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.sent.append((method, url, json, dict(headers)))
        return _R(201 if method == "POST" else 200, {"id": "x"})

    def get(self, url, headers=None, timeout=None):
        return _R(200, self.current, {"ETag": 'W/"3"'})


class _R:
    def __init__(self, status, body, headers=None):
        self.status_code, self._b, self.headers, self.text = status, body, headers or {}, ""

    def json(self):
        return self._b


@pytest.fixture
def cdr(monkeypatch):
    f = FakeCdr()
    monkeypatch.setattr(w.httpx, "request", f.request)
    monkeypatch.setattr(w.httpx, "get", f.get)
    monkeypatch.setattr(sync, "sync_patient",
                        lambda pg, trigger: f.synced.append((pg, trigger)) or {"created": 1})
    return f


def _csrf(client, p):
    client.get(f"/admin/patients/{p.guid}/sammanfattning")
    with client.session_transaction() as s:
        return s["summary_csrf"]


# ── pure rules ──

def test_return_url_only_to_allowed_origins(app):
    with app.app_context():
        assert admin.safe_return_url(DASH) == DASH
        for bad in ("https://evil.test/x", "http://dashboard.pdhc.se/x", "//dashboard.pdhc.se",
                    "javascript:alert(1)", "https://dashboard.pdhc.se.evil.test/",
                    "https://u:p@dashboard.pdhc.se/", "", None):
            assert admin.safe_return_url(bad) is None, bad


def test_who_may_write():
    d = admin.summary_edit_decision
    unit = UNIT.lower()
    assert d({"is_su_admin": True}, None)[0] is True
    assert d({"affiliations": [{"care_unit_guid": unit, "role": "nurse"}]}, unit)[:2] == (True, "nurse")
    assert d({"affiliations": [{"care_unit_guid": unit, "role": "admin_staff"}]}, unit)[0] is False
    assert d({"affiliations": [{"care_unit_guid": str(uuid.uuid4()), "role": "doctor"}]}, unit)[0] is False
    assert "Logga ut" in d({}, unit)[2]          # an old session without affiliations


# ── the page ──

def test_the_page_offers_forms_and_the_way_back(client, seed, cdr):
    r = client.get(f"/admin/patients/{seed.guid}/sammanfattning?return={DASH}")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert f'href="{DASH}" class="btn btn-secondary" id="se-back"' in html
    assert 'value="create"' in html and "Öppna diagnoslistan i icd11" in html
    assert f"/patient?patient={seed.guid}" in html


def test_a_foreign_return_url_is_dropped(client, seed, cdr):
    html = client.get(f"/admin/patients/{seed.guid}/sammanfattning?return=https://evil.test/").get_data(as_text=True)
    assert "evil.test" not in html and "Tillbaka till patienten" in html


def test_create_writes_to_the_cdr_door_then_re_derives(client, db, seed, cdr):
    tok = _csrf(client, seed)
    r = client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                    data={"csrf": tok, "return": DASH, "resource_type": "AllergyIntolerance",
                          "action": "create", "text": "Penicillin", "category": "medication",
                          "criticality": "high"})
    assert r.status_code == 302 and "return=" in r.headers["Location"]
    (method, url, body, h), = cdr.sent
    assert (method, url) == ("POST", "https://cdr.test/api/v1/record/fhir/AllergyIntolerance")
    assert h["X-Source-Service"] == "eps.pdhc" and h["X-Patient-Org-Guid"] == UNIT.lower()
    assert h["X-Operator-User-Role"] == "doctor"
    assert body["code"]["text"] == "Penicillin" and body["criticality"] == "high"
    assert body["participant"][0]["actor"]["display"] == "Dr Test"
    assert cdr.synced == [(str(seed.guid), "eps_edit")]
    assert db.session.query(AuditLog).filter_by(event_type="summary_edit.saved").count() == 1


def test_end_is_a_new_inactive_version_with_if_match(client, seed, cdr):
    cg = str(uuid.uuid4())
    cdr.current = {"resourceType": "Flag", "id": cg, "status": "active", "meta": {"versionId": "3"},
                   "subject": {"reference": f"Patient/{seed.guid}"},
                   "code": {"text": "MRSA"}, "period": {"start": "2026-12-01T00:00:00+00:00"}}
    tok = _csrf(client, seed)
    client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                data={"csrf": tok, "resource_type": "Flag", "action": "end", "cdr_guid": cg})
    (method, url, body, h), = cdr.sent
    assert (method, url) == ("PUT", f"https://cdr.test/api/v1/record/fhir/Flag/{cg}")
    assert h["If-Match"] == 'W/"3"'
    assert body["status"] == "inactive" and body["period"]["end"] and "id" not in body


def test_ending_another_patients_alert_is_refused(client, seed, cdr):
    cdr.current = {"resourceType": "Flag", "status": "active",
                   "subject": {"reference": f"Patient/{uuid.uuid4()}"}}
    tok = _csrf(client, seed)
    r = client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                    data={"csrf": tok, "resource_type": "Flag", "action": "end",
                          "cdr_guid": str(uuid.uuid4())})
    assert r.status_code == 400 and cdr.sent == []


def test_no_csrf_no_write(client, seed, cdr):
    r = client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                    data={"resource_type": "Flag", "action": "create", "text": "x"})
    assert r.status_code == 400 and cdr.sent == []


def test_a_professional_of_another_unit_cannot_write(client, db, seed, cdr):
    tok = _csrf(client, seed)
    _login(client, role="doctor", unit=str(uuid.uuid4()))
    with client.session_transaction() as s:
        s["summary_csrf"] = tok
    r = client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                    data={"csrf": tok, "resource_type": "Flag", "action": "create", "text": "x"})
    assert r.status_code == 403 and cdr.sent == []
    assert db.session.query(AuditLog).filter_by(event_type="summary_edit.refused").count() == 1
