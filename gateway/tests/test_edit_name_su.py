"""Operator 2026-12-03: "Gör en SU bunden Editeringsfunktion för namn delen",
then "Ta med personnummer, födelsedatum och kön också"."""
import uuid
from datetime import date, datetime, timezone

from app.models.audit_log import AuditLog
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex
from app.services import personnummer as pnr
from app.services.fhir_service import create_resource

BIRTH = date(1980, 5, 17)


def _patient(db, *, number=None, birth=BIRTH):
    rid = str(uuid.uuid4())
    body = {"resourceType": "Patient", "id": rid, "gender": "female",
            "birthDate": birth.isoformat(),
            "name": [{"use": "official", "family": "Gammal", "given": ["Anna"]}]}
    if number:
        body["identifier"] = [{"system": pnr.PERSONNUMMER_SYSTEM, "value": number}]
    create_resource("Patient", body)
    db.session.commit()
    return db.session.query(PatientIndex).filter_by(resource_id=rid).one()


def _login(client, su):
    with client.session_transaction() as s:
        s["sso_user"] = {"is_su_admin": su, "user_type": "professional",
                         "user_guid": "11111111-1111-4111-8111-111111111111",
                         "display_name": "Su Admin", "affiliations": []}
        s["summary_csrf"] = "tok"


def _form(**kw):
    f = {"csrf": "tok", "given": "Anna", "family": "Gammal", "gender": "female",
         "birth_date": BIRTH.isoformat(), "personnummer": ""}
    f.update(kw)
    return f


def _post(client, p, **kw):
    return client.post(f"/admin/patients/{p.guid}/identity", data=_form(**kw))


def _fresh(db, p):
    db.session.expire_all()
    return db.session.get(PatientIndex, p.guid)


def test_su_changes_all_five_as_a_new_logged_version(client, db):
    p = _patient(db)
    _login(client, su=True)
    page = client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    assert 'id="pd-identity-edit"' in page and 'name="personnummer"' in page
    nb = date(1981, 6, 18)
    num = pnr.build_synthetic(nb)
    r = _post(client, p, given=" Anna  Maria ", family="Ny", gender="other",
              birth_date=nb.isoformat(), personnummer=num.replace("-", ""))
    assert r.status_code == 302
    pi = _fresh(db, p)
    assert (pi.given_name, pi.family_name, pi.gender, pi.birth_date) == ("Anna Maria", "Ny", "other", nb)
    assert pi.identifier_value == num and pi.identifier_system == pnr.PERSONNUMMER_SYSTEM
    vs = db.session.query(FhirResource).filter_by(resource_type="Patient",
                                                  resource_id=p.resource_id).all()
    assert sorted(v.status for v in vs) == ["active", "superseded"]
    a = db.session.query(AuditLog).filter_by(event_type="patient.identity_changed").one()
    assert a.actor_label == "Su Admin" and str(a.actor_guid).startswith("11111111")
    assert a.detail["fields"] == ["given", "family", "identifier", "birthDate", "gender"]
    assert num not in str(a.detail)              # which fields, never the values


def test_birth_date_left_empty_is_taken_from_the_number(client, db):
    p = _patient(db)
    _login(client, su=True)
    nb = date(1975, 1, 2)
    _post(client, p, birth_date="", personnummer=pnr.build_synthetic(nb))
    assert _fresh(db, p).birth_date == nb


def _refused(client, db, p, **kw):
    r = _post(client, p, **kw)
    assert r.status_code == 302
    pi = _fresh(db, p)
    assert (pi.family_name, pi.birth_date, pi.gender) == ("Gammal", BIRTH, "female")
    assert db.session.query(AuditLog).filter_by(event_type="patient.identity_changed").count() == 0
    with client.session_transaction() as s:
        return " ".join(m for _, m in s.get("_flashes", []))


def test_a_real_format_number_is_refused(client, db):
    p = _patient(db)
    _login(client, su=True)
    assert "godtogs inte" in _refused(client, db, p, family="X", personnummer=pnr.build(BIRTH))


def test_a_number_contradicting_the_birth_date_is_refused(client, db):
    p = _patient(db)
    _login(client, su=True)
    msg = _refused(client, db, p, family="X", personnummer=pnr.build_synthetic(date(1990, 1, 1)))
    assert "godtogs inte" in msg


def test_a_number_another_patient_holds_is_refused_archived_included(client, db):
    num = pnr.build_synthetic(BIRTH)
    other = _patient(db, number=num)
    other.archived_at = datetime.now(timezone.utc)
    db.session.commit()
    p = _patient(db)
    _login(client, su=True)
    assert "används redan" in _refused(client, db, p, family="X", personnummer=num)


def test_an_existing_number_cannot_be_blanked_and_bad_input_is_refused(client, db):
    p = _patient(db, number=pnr.build_synthetic(BIRTH))
    _login(client, su=True)
    assert "kan inte tas bort" in _refused(client, db, p, family="X", personnummer="")
    assert "Välj kön" in _refused(client, db, p, family="X", gender="robot",
                                  personnummer=pnr.build_synthetic(BIRTH))
    assert "framtiden" in _refused(client, db, p, family="X", birth_date="2999-01-01",
                                   personnummer=pnr.build_synthetic(BIRTH))


def test_a_non_su_admin_gets_no_form_and_is_refused(client, db):
    p = _patient(db)
    _login(client, su=False)
    assert 'id="pd-identity-edit"' not in client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    assert _post(client, p, family="Y").status_code == 403
    assert _fresh(db, p).family_name == "Gammal"
    assert db.session.query(AuditLog).filter_by(event_type="patient.identity_change_refused").count() == 1


def test_no_csrf_writes_nothing(client, db):
    p = _patient(db)
    _login(client, su=True)
    assert _post(client, p, csrf="bad", family="Y").status_code == 400
    assert _fresh(db, p).family_name == "Gammal"


# Operator 2026-12-03: "Lägg en länk från patientkortet till Ändra personuppgifter"
def test_the_card_links_to_the_form_for_su_only(client, db):
    p = _patient(db)
    _login(client, su=True)
    page = client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    assert 'id="pk-edit-identity" href="#pd-identity-edit"' in page
    _login(client, su=False)
    assert 'id="pk-edit-identity"' not in client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)


def test_from_the_dashboard_and_back(client, db, app):
    from app.admin import safe_return_url
    back = "https://dashboard.pdhc.se/dashboard/view/x"
    if safe_return_url(back) is None:
        import pytest
        pytest.skip("dashboard origin not allowed in this config")
    p = _patient(db)
    _login(client, su=True)
    page = client.get(f"/admin/patients/{p.guid}?return={back}").get_data(as_text=True)
    assert 'id="pd-return"' in page and f'name="return" value="{back}"' in page
    r = _post(client, p, family="Ny", **{"return": back})
    assert r.status_code == 302 and r.headers["Location"] == back
    r = _post(client, p, family="", **{"return": back})          # refused: stays in eps
    assert "/admin/patients/" in r.headers["Location"] and r.headers["Location"].endswith("#pd-identity-edit")


def test_correction_requests_are_gone_for_an_su_too(client, db):
    """Operator 2026-12-03: "Ta bort de tomma SU-delarna också". No SU list,
    no handling route, no open-count API, no nav item; the identity edit stays."""
    _login(client, su=True)
    assert client.get("/admin/identity-corrections").status_code == 404
    assert client.get("/api/v1/identity-corrections/open").status_code == 404
    assert "nav-identity-corrections" not in client.get("/admin/").get_data(as_text=True)
