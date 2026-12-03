"""Operator 2026-12-03: "Gör en SU bunden Editeringsfunktion för namn delen"."""
import uuid

from app.models.audit_log import AuditLog
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex
from app.services.fhir_service import create_resource


def _patient(db):
    rid = str(uuid.uuid4())
    create_resource("Patient", {"resourceType": "Patient", "id": rid,
                                "name": [{"use": "official", "family": "Gammal", "given": ["Anna"]}]})
    db.session.commit()
    return db.session.query(PatientIndex).filter_by(resource_id=rid).one()


def _login(client, su):
    with client.session_transaction() as s:
        s["sso_user"] = {"is_su_admin": su, "user_type": "professional",
                         "user_guid": "11111111-1111-4111-8111-111111111111",
                         "display_name": "Su Admin", "affiliations": []}
        s["summary_csrf"] = "tok"


def test_su_changes_the_name_as_a_new_logged_version(client, db):
    p = _patient(db)
    _login(client, su=True)
    page = client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    assert 'id="pd-name-edit"' in page
    r = client.post(f"/admin/patients/{p.guid}/name",
                    data={"csrf": "tok", "given": " Anna  Maria ", "family": "Ny"})
    assert r.status_code == 302
    db.session.expire_all()
    pi = db.session.get(PatientIndex, p.guid)
    assert (pi.given_name, pi.family_name) == ("Anna Maria", "Ny")
    vs = db.session.query(FhirResource).filter_by(resource_type="Patient",
                                                  resource_id=p.resource_id).all()
    assert sorted(v.status for v in vs) == ["active", "superseded"]
    a = db.session.query(AuditLog).filter_by(event_type="patient.name_changed").one()
    assert a.actor_label == "Su Admin" and str(a.actor_guid).startswith("11111111")
    assert a.detail["fields"] == ["given", "family"]


def test_a_non_su_admin_gets_no_form_and_is_refused(client, db):
    p = _patient(db)
    _login(client, su=False)
    assert 'id="pd-name-edit"' not in client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    r = client.post(f"/admin/patients/{p.guid}/name",
                    data={"csrf": "tok", "given": "X", "family": "Y"})
    assert r.status_code == 403
    db.session.expire_all()
    assert db.session.get(PatientIndex, p.guid).family_name == "Gammal"
    assert db.session.query(AuditLog).filter_by(event_type="patient.name_change_refused").count() == 1


def test_no_csrf_or_empty_name_writes_nothing(client, db):
    p = _patient(db)
    _login(client, su=True)
    assert client.post(f"/admin/patients/{p.guid}/name",
                       data={"csrf": "bad", "given": "X", "family": "Y"}).status_code == 400
    client.post(f"/admin/patients/{p.guid}/name", data={"csrf": "tok", "given": "X", "family": ""})
    db.session.expire_all()
    assert db.session.get(PatientIndex, p.guid).family_name == "Gammal"
