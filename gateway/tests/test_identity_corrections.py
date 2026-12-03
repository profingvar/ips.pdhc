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


def _ask(client, p, fields=("name",), message="Jag heter Anna Maria."):
    """A row as one already in the table: eps no longer takes requests from
    patients (operator 2026-12-03), so the SU tests seed the table directly."""
    from app.models.base import db as _db
    _db.session.add(ICR(patient_guid=p.guid, fields=list(fields), message=message, status="open"))
    _db.session.commit()


# ── eps takes NO requests from patients (operator 2026-12-03) ─────────────

def test_a_patient_can_no_longer_ask_for_a_correction(client, db, monkeypatch):
    """"Patientappen ska inte ha ändringsknapp ... ta inte emot rättelsebegäran":
    the patient routes are gone, by the dev header and by a linked bearer."""
    p = _patient(db)
    body = {"fields": ["name"], "message": "Jag heter Anna Maria."}
    assert client.post(URL, json=body, headers=_dev(p)).status_code == 404
    assert client.get(URL, headers=_dev(p)).status_code == 404
    blob = {"user_type": "patient", "patient_link": {"ips_patient_guid": str(p.guid)}}
    monkeypatch.setattr("app.services.auth_service.resolve_sso_user", lambda t: blob)
    assert client.post(URL, json=body, headers={"Authorization": "Bearer t"}).status_code == 404
    assert db.session.query(ICR).count() == 0


# ── the SU side (unchanged) ────────────────────────────────────────────────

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
