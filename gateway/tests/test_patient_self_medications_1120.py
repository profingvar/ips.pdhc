"""Patient-self medications read — GET /api/v1/patient-self/medications (#1120).

Under TestingConfig (AUTH_DISABLED=True) ``require_patient`` reads
``X-Dev-Patient-Guid``. Covers:
- missing header → 401;
- a care-recorded and an endorsed-patient-reported med both returned with
  name + dosage and the right ``source``;
- own-data-only (another patient's meds are not visible);
- superseded/retired versions excluded (status == 'active' filter, #1049);
- the read is audited as ``actor_type='patient'``;
- a real patient SSO bearer is ACCEPTED (the care summary routes 401 it).
"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from app.models.base import db
from app.models.audit_log import AuditLog
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex
from app.services.cdr_patient_reported_derivation import ENDORSEMENT_EXT

URL = "/api/v1/patient-self/medications"


def _patient(fam="Self", giv="Test"):
    rid = str(uuid.uuid4())
    res = FhirResource(resource_type="Patient", resource_id=rid,
                       resource_json={"resourceType": "Patient", "id": rid})
    db.session.add(res)
    db.session.flush()
    p = PatientIndex(fhir_resource_guid=res.guid, resource_id=rid,
                     family_name=fam, given_name=giv)
    db.session.add(p)
    db.session.commit()
    res.patient_guid = p.guid
    db.session.commit()
    return p


def _med(patient, name, dose, *, endorsed=False, status="active"):
    rid = str(uuid.uuid4())
    body = {
        "resourceType": "MedicationStatement", "id": rid,
        "status": "recorded",
        "medication": {"concept": {"text": name}},
        "dosage": [{"text": dose}],
        "dateAsserted": "2026-12-01",
    }
    if endorsed:
        body["extension"] = [{
            "url": ENDORSEMENT_EXT,
            "extension": [{"url": "endorsedBy", "extension": [
                {"url": "who", "valueReference": {
                    "display": "Dr Vård",
                    "identifier": {"value": str(uuid.uuid4())}}},
            ]}],
        }]
    r = FhirResource(resource_type="MedicationStatement", resource_id=rid,
                     resource_json=body, patient_guid=patient.guid, status=status)
    db.session.add(r)
    db.session.commit()
    return r


def _as(guid):
    return {"X-Dev-Patient-Guid": str(guid)}


@pytest.fixture
def seed(client, db):
    return {"a": _patient("Eliasson", "Elias"), "b": _patient("Bengtsson", "Bo")}


def test_missing_header_401(client, seed):
    assert client.get(URL).status_code == 401


def test_returns_both_meds_with_name_dosage_and_source(client, seed):
    a = seed["a"]
    _med(a, "Metylfenidat", "1tabl 10mg, 1 på morgonen", endorsed=True)
    _med(a, "Concerta", "1 tbl på morgon", endorsed=False)
    resp = client.get(URL, headers=_as(a.guid))
    assert resp.status_code == 200
    meds = {m["name"]: m for m in resp.get_json()["medications"]}
    assert set(meds) == {"Concerta", "Metylfenidat"}
    assert meds["Metylfenidat"]["dosage"] == "1tabl 10mg, 1 på morgonen"
    assert meds["Metylfenidat"]["source"] == "patient-reported-endorsed"
    assert meds["Concerta"]["dosage"] == "1 tbl på morgon"
    assert meds["Concerta"]["source"] == "care-recorded"


def test_only_own_meds(client, seed):
    a, b = seed["a"], seed["b"]
    _med(a, "Metylfenidat", "x")
    _med(b, "Sertralin", "y")
    meds = client.get(URL, headers=_as(a.guid)).get_json()["medications"]
    assert [m["name"] for m in meds] == ["Metylfenidat"]


def test_non_active_versions_excluded(client, seed):
    a = seed["a"]
    _med(a, "Concerta", "1 tbl", status="active")
    _med(a, "Gammalt", "old", status="superseded")
    _med(a, "Borttaget", "old", status="retired")
    meds = client.get(URL, headers=_as(a.guid)).get_json()["medications"]
    assert [m["name"] for m in meds] == ["Concerta"]


def test_read_is_audited_as_patient(client, seed):
    a = seed["a"]
    _med(a, "Concerta", "1 tbl")
    client.get(URL, headers=_as(a.guid))
    row = (db.session.query(AuditLog)
           .filter_by(event_type="patient_self_medications_read").first())
    assert row is not None
    assert row.actor_type == "patient"
    assert str(row.actor_guid) == str(a.guid)
    assert row.detail.get("count") == 1


def test_a_real_patient_bearer_is_accepted(client, seed):
    """The inverse of test_patient_bearer_not_local_user_1045: a patient's own
    SSO bearer is ACCEPTED here (it is 401'd by the care summary routes)."""
    a = seed["a"]
    _med(a, "Concerta", "1 tbl")
    blob = {"user_type": "patient", "patient_guid": str(a.guid),
            "must_change_password": False}
    with patch.dict(client.application.config, {"AUTH_DISABLED": False}), \
            patch("app.services.auth_service.resolve_sso_user", return_value=blob):
        resp = client.get(URL, headers={"Authorization": "Bearer t"})
    assert resp.status_code == 200
    assert [m["name"] for m in resp.get_json()["medications"]] == ["Concerta"]
