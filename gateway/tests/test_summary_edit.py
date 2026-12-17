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


# ── operator 2026-12-02, second request: every non-measurement section,
#    and the AUTHOR on every entry (name and guid) ──

def _login_as(client, *, unit, **user):
    with client.session_transaction() as s:
        s["sso_user"] = {"is_su_admin": False, "user_type": "professional",
                         "affiliations": [{"care_unit_guid": unit, "role": "nurse"}], **user}


def _post(client, p, **data):
    tok = _csrf(client, p)
    return client.post(f"/admin/patients/{p.guid}/sammanfattning/uppmarksamhet",
                       data={"csrf": tok, **data})


GUID = "0d0c0000-0000-4000-8000-0000000012aa"


@pytest.mark.parametrize("rtype,form,check", [
    ("MedicationStatement", {"text": "Waran", "code": "B01AA03", "date": "2026-11-01",
                             "dosage": "1 tablett dagligen"},
     lambda b: (b["status"] == "recorded"
                and b["medication"]["concept"]["coding"][0] == {"system": "http://www.whocc.no/atc",
                                                                "code": "B01AA03"}
                and b["effectivePeriod"] == {"start": "2026-11-01"}
                and b["dosage"] == [{"text": "1 tablett dagligen"}]
                and b["informationSource"] == [{"reference": f"Practitioner/{GUID}",
                                                "display": "Sjuksköterska Siv"}])),
    ("Immunization", {"text": "Stelkramp", "date": "2026-10-01"},
     lambda b: (b["status"] == "completed" and b["vaccineCode"] == {"text": "Stelkramp"}
                and b["occurrenceDateTime"] == "2026-10-01"
                and b["patient"]["reference"].startswith("Patient/")
                and b["informationSource"] == {"reference": {"reference": f"Practitioner/{GUID}",
                                                             "display": "Sjuksköterska Siv"}})),
    ("Procedure", {"text": "Pacemakerinläggning", "code": "307280005", "date": "2026-09-01"},
     lambda b: (b["status"] == "completed" and b["occurrenceDateTime"] == "2026-09-01"
                and b["code"]["coding"][0]["system"] == "http://snomed.info/sct"
                and b["recorder"] == {"reference": f"Practitioner/{GUID}",
                                      "display": "Sjuksköterska Siv"})),
    ("DeviceUsage", {"text": "Pacemaker", "date": "2026-09-01"},
     lambda b: (b["status"] == "active" and b["device"] == {"concept": {"text": "Pacemaker"}}
                and b["timingPeriod"] == {"start": "2026-09-01"}
                and b["informationSource"] == {"reference": f"Practitioner/{GUID}",
                                               "display": "Sjuksköterska Siv"})),
    ("Flag", {"text": "Bärare av MRSA", "category": "safety"},
     lambda b: b["author"] == {"reference": f"Practitioner/{GUID}", "display": "Sjuksköterska Siv"}),
    ("AllergyIntolerance", {"text": "Penicillin", "category": "medication", "criticality": "high"},
     lambda b: b["participant"] == [{"function": {"coding": [{
         "system": "http://terminology.hl7.org/CodeSystem/provenance-participant-type",
         "code": "author", "display": "Author"}]},
         "actor": {"reference": f"Practitioner/{GUID}", "display": "Sjuksköterska Siv"}}]),
])
def test_every_card_type_is_created_in_the_cdr_with_its_author(client, seed, cdr, rtype, form, check):
    _login_as(client, unit=UNIT, user_guid=GUID, display_name="Sjuksköterska Siv",
              email="siv@example.test")
    r = _post(client, seed, resource_type=rtype, action="create", **form)
    assert r.status_code == 302
    (method, url, body, h), = cdr.sent
    assert (method, url) == ("POST", f"https://cdr.test/api/v1/record/fhir/{rtype}")
    # R5: AllergyIntolerance/Immunization/DeviceUsage name the patient in
    # `patient` ONLY; the rest in `subject`.
    from app.services.cdr_alert_write import PATIENT_FIELD_TYPES
    field, other = (("patient", "subject") if rtype in PATIENT_FIELD_TYPES
                    else ("subject", "patient"))
    assert body["resourceType"] == rtype and body[field] == {"reference": f"Patient/{seed.guid}"}
    assert other not in body
    assert check(body), body
    assert h["X-Operator-User-Guid"] == GUID


def test_no_display_name_means_the_email_is_the_display_never_no_author(client, seed, cdr):
    _login_as(client, unit=UNIT, user_guid=GUID, email="siv@example.test")
    _post(client, seed, resource_type="Procedure", action="create", text="Gipsning")
    (_m, _u, body, _h), = cdr.sent
    assert body["recorder"] == {"reference": f"Practitioner/{GUID}", "display": "siv@example.test"}


def test_an_author_that_cannot_be_named_is_refused_and_nothing_is_written(client, seed, cdr):
    _login_as(client, unit=UNIT)                     # no guid, no name, no e-mail
    r = _post(client, seed, resource_type="Flag", action="create", text="x")
    assert r.status_code == 302 and cdr.sent == []


def test_author_of_rules():
    assert w.author_of({"user_guid": "g", "display_name": "N", "email": "e"}) == \
        {"reference": "Practitioner/g", "display": "N"}
    assert w.author_of({"user_guid": "g"}) == {"reference": "Practitioner/g", "display": "g"}
    assert w.author_of({"email": "e@x"}) == {"display": "e@x"}
    with pytest.raises(ValueError):
        w.author_of({})


@pytest.mark.parametrize("rtype,current,check", [
    ("MedicationStatement", {"status": "recorded", "effectivePeriod": {"start": "2026-11-01"}},
     lambda b: (b["status"] == "recorded" and b["effectivePeriod"]["start"] == "2026-11-01"
                and b["effectivePeriod"]["end"]
                and b["adherence"]["code"]["coding"][0]["code"] == "stopped")),
    ("DeviceUsage", {"status": "active", "timingDateTime": "2026-09-01"},
     lambda b: (b["status"] == "completed" and b["timingPeriod"]["start"] == "2026-09-01"
                and b["timingPeriod"]["end"] and "timingDateTime" not in b)),
    ("Immunization", {"status": "completed", "occurrenceDateTime": "2026-10-01"},
     lambda b: b["status"] == "entered-in-error"),
    ("Procedure", {"status": "completed"}, lambda b: b["status"] == "entered-in-error"),
])
def test_ending_is_a_new_version_per_type(client, seed, cdr, rtype, current, check):
    cg = str(uuid.uuid4())
    cdr.current = {"resourceType": rtype, "id": cg, "meta": {"versionId": "2"},
                   "subject": {"reference": f"Patient/{seed.guid}"}, **current}
    _post(client, seed, resource_type=rtype, action="end", cdr_guid=cg)
    (method, url, body, h), = cdr.sent
    assert (method, url) == ("PUT", f"https://cdr.test/api/v1/record/fhir/{rtype}/{cg}")
    assert "id" not in body and check(body), body


def _eps_row(db, p, rtype, js):
    from app.services.fhir_service import create_resource
    create_resource(rtype, js, patient_guid=p.guid)
    db.session.commit()


def test_the_page_names_the_author_of_every_entry_and_offers_the_right_action(client, db, seed, cdr):
    cg = str(uuid.uuid4())
    doc = {"reference": f"Practitioner/{GUID}", "display": "Dr Doris"}
    _eps_row(db, seed, "Immunization", {
        "resourceType": "Immunization", "id": str(uuid.uuid4()), "status": "completed",
        "patient": {"reference": f"Patient/{seed.guid}"}, "vaccineCode": {"text": "Stelkramp"},
        "occurrenceDateTime": "2026-10-01", "informationSource": {"reference": doc},
        "identifier": [{"system": sync.cdr_system("Immunization"), "value": cg}]})
    _eps_row(db, seed, "Flag", {
        "resourceType": "Flag", "id": str(uuid.uuid4()), "status": "active",
        "subject": {"reference": f"Patient/{seed.guid}"}, "code": {"text": "MRSA"},
        "period": {"start": "2026-12-01T09:00:00+00:00"}, "author": doc,
        "identifier": [{"system": sync.cdr_system("Flag"), "value": str(uuid.uuid4())}]})
    html = client.get(f"/admin/patients/{seed.guid}/sammanfattning").get_data(as_text=True)
    assert "Registrerad av Dr Doris, 2026-10-01" in html
    assert "Registrerad av Dr Doris, 2026-12-01" in html
    assert ">Felregistrerad</button>" in html and ">Avsluta</button>" in html
    for title in ("Varningar", "Allergier och intoleranser", "Läkemedel", "Vaccinationer",
                  "Åtgärder", "Implantat och hjälpmedel", "Resultat", "Vitalparametrar"):
        assert f">{title}</h2>" in html, title
    assert html.count('name="action" value="create"') == 6
    assert "Mätvärden kommer via vårdens beställningar" in html


def test_an_unbacked_medication_offers_care_an_avsluta(client, db, seed, cdr):
    # #1110: a patient-reported med is now endable by care (was "ej förankrad").
    _eps_row(db, seed, "MedicationStatement", {
        "resourceType": "MedicationStatement", "id": str(uuid.uuid4()), "status": "recorded",
        "subject": {"reference": f"Patient/{seed.guid}"},
        "medication": {"concept": {"text": "Gammal Alvedon"}}})
    html = client.get(f"/admin/patients/{seed.guid}/sammanfattning").get_data(as_text=True)
    assert "Patientrapporterade (kan avslutas av vården):" in html
    assert "Gammal Alvedon" in html
    assert 'name="action" value="end_unbacked"' in html


def test_an_unbacked_allergy_keeps_the_ej_forankrad_line(client, db, seed, cdr):
    # the Avsluta affordance is medication-only; other types keep the old line.
    _eps_row(db, seed, "AllergyIntolerance", {
        "resourceType": "AllergyIntolerance", "id": str(uuid.uuid4()),
        "patient": {"reference": f"Patient/{seed.guid}"}, "code": {"text": "Morot"}})
    html = client.get(f"/admin/patients/{seed.guid}/sammanfattning").get_data(as_text=True)
    assert "Ej förankrade i CDR (kan inte ändras här):" in html and "Morot" in html


def test_end_unbacked_authors_an_ended_care_med_superseding_the_report(client, seed, cdr):
    # #1110: ending a PATIENT-REPORTED med writes a NEW care MedicationStatement
    # already ended (adherence stopped + ended-by) that supersedes the EPS entry.
    eps_id = str(uuid.uuid4())
    tok = _csrf(client, seed)
    r = client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                    data={"csrf": tok, "resource_type": "MedicationStatement",
                          "action": "end_unbacked", "eps_id": eps_id, "text": "Metylfenidat"})
    assert r.status_code == 302
    (method, url, body, h), = cdr.sent
    assert (method, url) == ("POST", "https://cdr.test/api/v1/record/fhir/MedicationStatement")
    assert body["medication"]["concept"]["text"] == "Metylfenidat"
    assert body["adherence"]["code"]["coding"][0]["code"] == "stopped"
    exts = {e["url"]: e for e in body.get("extension", [])}
    assert w.ENDED_BY_URL in exts
    assert exts[w.SUPERSEDES_URL]["valueString"] == eps_id
    assert cdr.synced == [(str(seed.guid), "eps_edit")]


def test_end_unbacked_refuses_non_medication(client, seed, cdr):
    tok = _csrf(client, seed)
    r = client.post(f"/admin/patients/{seed.guid}/sammanfattning/uppmarksamhet",
                    data={"csrf": tok, "resource_type": "Flag", "action": "end_unbacked",
                          "eps_id": str(uuid.uuid4()), "text": "x"})
    assert r.status_code == 400 and cdr.sent == []


def test_alert_rows_hides_a_patient_reported_med_superseded_by_a_care_end(client, db, seed):
    from app.admin import _alert_rows
    pr_id = str(uuid.uuid4())
    db.session.add(FhirResource(
        resource_type="MedicationStatement", resource_id=pr_id,
        patient_guid=seed.guid, status="active",
        resource_json={"resourceType": "MedicationStatement", "id": pr_id,
                       "status": "recorded",
                       "medication": {"concept": {"text": "Metylfenidat"}}}))
    care_id, cdr_guid = str(uuid.uuid4()), str(uuid.uuid4())
    db.session.add(FhirResource(
        resource_type="MedicationStatement", resource_id=care_id,
        patient_guid=seed.guid, status="active",
        resource_json={"resourceType": "MedicationStatement", "id": care_id,
                       "status": "recorded",
                       "medication": {"concept": {"text": "Metylfenidat"}},
                       "identifier": [{"system": "https://cdr.pdhc.se/fhir/MedicationStatement",
                                       "value": cdr_guid}],
                       "extension": [{"url": w.SUPERSEDES_URL, "valueString": pr_id}]}))
    db.session.commit()
    backed, other = _alert_rows(str(seed.guid))
    assert pr_id not in [e.get("resource_id") for e in other]      # hidden
    assert care_id in [e.get("resource_id") for e in backed]       # care end shown
