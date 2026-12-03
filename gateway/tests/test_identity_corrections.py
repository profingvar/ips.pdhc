"""Operator 2026-12-03: "Bygg alternativ 1, patienten ber om rättelse".

The patient asks (via patientapp, her own bearer); nothing is changed; an SU
handles it on the eps patient page."""
import uuid
from datetime import date

from app.models.audit_log import AuditLog
from app.models.identity_correction_request import IdentityCorrectionRequest as ICR
from app.models.patient_index import PatientIndex
from app.services import personnummer as pnr
from app.services.fhir_service import create_resource

URL = "/api/v1/patient/identity-corrections"
BIRTH = date(1980, 5, 17)


def _patient(db):
    rid = str(uuid.uuid4())
    create_resource("Patient", {
        "resourceType": "Patient", "id": rid, "gender": "female",
        "birthDate": BIRTH.isoformat(),
        "identifier": [{"system": pnr.PERSONNUMMER_SYSTEM,
                        "value": pnr.build_synthetic(BIRTH)}],
        "name": [{"use": "official", "family": "Gammal", "given": ["Anna"]}]})
    db.session.commit()
    return db.session.query(PatientIndex).filter_by(resource_id=rid).one()


def _dev(p):
    return {"X-Dev-Patient-Guid": str(p.guid)}


def _ask(client, p, **body):
    b = {"fields": ["name"], "message": "Jag heter Anna Maria."}
    b.update(body)
    return client.post(URL, json=b, headers=_dev(p))


# ── the patient API ───────────────────────────────────────────────────────

def test_patient_asks_and_nothing_is_changed(client, db):
    p = _patient(db)
    num = pnr.build_synthetic(date(1981, 1, 1))
    r = _ask(client, p, fields=["gender", "name", "name"], message=f"  Rätt nummer {num}  ")
    assert r.status_code == 201
    assert r.json["status"] == "open" and uuid.UUID(r.json["guid"])
    row = db.session.query(ICR).one()
    assert row.fields == ["name", "gender"]            # canonical order, folded
    assert row.message == f"Rätt nummer {num}"
    db.session.expire_all()
    assert db.session.get(PatientIndex, p.guid).family_name == "Gammal"
    a = db.session.query(AuditLog).filter_by(
        event_type="patient.identity_correction_requested").one()
    assert a.actor_type == "patient" and a.actor_guid == p.guid
    assert a.detail == {"fields": ["name", "gender"]}
    assert num not in str(a.detail) and "Rätt" not in str(a.detail)


def test_bad_bodies_are_refused_by_name(client, db):
    p = _patient(db)
    cases = [({"fields": []}, "fields_required"),
             ({"fields": "name"}, "fields_required"),
             ({"fields": ["address"]}, "unknown_field"),
             ({"message": "   "}, "message_required"),
             ({"message": "x" * 1001}, "message_too_long")]
    for body, code in cases:
        r = _ask(client, p, **body)
        assert (r.status_code, r.json["error"]) == (400, code), body
    assert _ask(client, p, message="x" * 1000).status_code == 201
    assert db.session.query(ICR).count() == 1


def test_at_most_three_open(client, db):
    p = _patient(db)
    for _ in range(3):
        assert _ask(client, p).status_code == 201
    r = _ask(client, p, fields=["birth_date"])
    assert (r.status_code, r.json["error"]) == (409, "too_many_open")
    assert db.session.query(ICR).count() == 3
    refused = db.session.query(AuditLog).filter_by(
        event_type="patient.identity_correction_refused").one()
    assert refused.detail == {"reason": "too_many_open", "fields": ["birth_date"]}
    # one handled frees a place
    row = db.session.query(ICR).first()
    row.status = "done"
    db.session.commit()
    assert _ask(client, p).status_code == 201


def test_list_is_own_newest_first_and_never_names_the_handler(client, db):
    p, other = _patient(db), _patient(db)
    _ask(client, other, message="annan patient")
    _ask(client, p, message="första")
    _ask(client, p, message="andra")
    first = db.session.query(ICR).filter_by(message="första").one()
    first.status, first.handled_by_guid, first.handled_by_name = "rejected", uuid.uuid4(), "Su Admin"
    first.handled_note = "Stämmer med folkbokföringen."
    db.session.commit()
    r = client.get(URL, headers=_dev(p))
    assert r.status_code == 200
    items = r.json["items"]
    assert [i["message"] for i in items] == ["andra", "första"]
    assert items[1]["status"] == "rejected"
    assert items[1]["handled_note"] == "Stämmer med folkbokföringen."
    assert "handled_by_guid" not in items[1] and "Su Admin" not in r.get_data(as_text=True)


def test_patient_identity_is_never_taken_from_the_body(client, db):
    p, other = _patient(db), _patient(db)
    r = _ask(client, p, patient_guid=str(other.guid))
    assert r.status_code == 201
    assert db.session.query(ICR).one().patient_guid == p.guid


def test_unknown_patient_is_404(client, db):
    r = client.post(URL, json={"fields": ["name"], "message": "x"},
                    headers={"X-Dev-Patient-Guid": str(uuid.uuid4())})
    assert r.status_code == 404


# ── the SSO path: the LINKED eps guid, not sso's own patient guid ────────

def _bearer(client, monkeypatch, blob):
    from app.services import auth_service
    monkeypatch.setitem(client.application.config, "AUTH_DISABLED", False)
    monkeypatch.setattr(auth_service, "resolve_sso_user", lambda tok: blob)


def _blob(p, **kw):
    b = {"user_type": "patient", "user_guid": str(uuid.uuid4()),
         "patient_guid": str(uuid.uuid4()),          # sso's own patients.guid
         "second_factor": {"enrolled": True, "verified": True},
         "patient_link": {"ips_patient_guid": str(p.guid)}}
    b.update(kw)
    return b


def test_bearer_reads_the_linked_eps_guid(client, db, monkeypatch):
    p = _patient(db)
    _bearer(client, monkeypatch, _blob(p))
    r = client.post(URL, json={"fields": ["name"], "message": "x"},
                    headers={"Authorization": "Bearer t"})
    assert r.status_code == 201
    assert db.session.query(ICR).one().patient_guid == p.guid
    assert client.get(URL, headers={"Authorization": "Bearer t"}).status_code == 200


def test_bearer_refusals(client, db, monkeypatch):
    p = _patient(db)
    body = {"fields": ["name"], "message": "x"}
    assert client.post(URL, json=body).status_code == 401
    for blob, code in [
        (_blob(p, user_type="professional"), 403),
        (_blob(p, second_factor={"enrolled": True, "verified": False}), 403),
        (_blob(p, patient_link=None), 403),
        (_blob(p, must_change_password=True), 403),
    ]:
        _bearer(client, monkeypatch, blob)
        assert client.post(URL, json=body, headers={"Authorization": "Bearer t"}).status_code == code
    _bearer(client, monkeypatch, None)
    assert client.post(URL, json=body, headers={"Authorization": "Bearer t"}).status_code == 401
    assert db.session.query(ICR).count() == 0


# ── SU handling in the admin UI ──────────────────────────────────────────

def _login(client, su):
    with client.session_transaction() as s:
        s["sso_user"] = {"is_su_admin": su, "user_type": "professional",
                         "user_guid": "11111111-1111-4111-8111-111111111111",
                         "display_name": "Su Admin", "affiliations": []}
        s["summary_csrf"] = "tok"


def _handle(client, row, **kw):
    f = {"csrf": "tok", "action": "done", "note": ""}
    f.update(kw)
    return client.post(f"/admin/identity-corrections/{row.guid}/handle", data=f)


def _one(db):
    db.session.expire_all()
    return db.session.query(ICR).one()


def test_su_sees_the_block_and_marks_done_audited(client, db):
    p = _patient(db)
    _ask(client, p, fields=["name", "personnummer"], message="Jag heter Anna Maria.")
    _login(client, su=True)
    page = client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    assert 'id="pd-corrections"' in page and "Begärda rättelser" in page
    assert "Namn, Personnummer" in page and "Jag heter Anna Maria." in page
    r = _handle(client, _one(db), note="Rättat.")
    assert r.status_code == 302 and r.location.endswith("#pd-corrections")
    row = _one(db)
    assert (row.status, row.handled_note, row.handled_by_name) == ("done", "Rättat.", "Su Admin")
    assert str(row.handled_by_guid).startswith("11111111") and row.handled_at
    a = db.session.query(AuditLog).filter_by(
        event_type="patient.identity_correction_handled").one()
    assert a.actor_type == "user" and a.actor_label == "Su Admin"
    assert a.detail == {"status": "done", "fields": ["name", "personnummer"], "note": True}
    # handled once only
    _handle(client, row, action="rejected")
    assert _one(db).status == "done"


def test_reject_and_bad_input(client, db):
    p = _patient(db)
    _ask(client, p)
    _login(client, su=True)
    _handle(client, _one(db), action="delete")
    assert _one(db).status == "open"
    _handle(client, _one(db), action="rejected", note="x" * 501)
    assert _one(db).status == "open"
    assert _handle(client, _one(db), csrf="bad", action="rejected").status_code == 400
    assert _one(db).status == "open"
    _handle(client, _one(db), action="rejected")
    row = _one(db)
    assert row.status == "rejected" and row.handled_note is None


def test_non_su_is_refused_and_logged(client, db):
    p = _patient(db)
    _ask(client, p, message="hemligt")
    _login(client, su=False)
    page = client.get(f"/admin/patients/{p.guid}").get_data(as_text=True)
    assert 'id="pd-corrections"' not in page and "hemligt" not in page
    assert _handle(client, _one(db)).status_code == 403
    assert _one(db).status == "open"
    assert client.get("/admin/identity-corrections").status_code == 403
    assert 'id="nav-identity-corrections"' not in client.get("/admin/").get_data(as_text=True)
    events = {a.event_type for a in db.session.query(AuditLog).all()}
    assert {"patient.identity_correction_handle_refused",
            "patient.identity_correction_list_refused"} <= events


def test_su_list_shows_open_only_with_counts_and_link(client, db):
    p = _patient(db)
    _ask(client, p, message="öppen")
    _ask(client, p, message="klar")
    done = db.session.query(ICR).filter_by(message="klar").one()
    done.status = "done"
    db.session.commit()
    _login(client, su=True)
    page = client.get("/admin/identity-corrections").get_data(as_text=True)
    assert "öppen" in page and ">klar<" not in page
    assert f'/admin/patients/{p.guid}#pd-identity-edit' in page
    assert "Gammal, Anna" in page
    dash = client.get("/admin/").get_data(as_text=True)
    assert 'id="nav-identity-corrections"' in dash and "Rättelser (1)" in dash
    assert 'id="dash-identity-corrections"' in dash
