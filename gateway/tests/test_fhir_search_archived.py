"""Operator 2026-12-02: archived patients are on no patient list - the FHIR
Patient search (request.pdhc's patient list) included. An exact identifier
lookup still finds one, so a duplicate cannot be created for it."""
from datetime import datetime, timezone

from app.models.base import db as _db
from app.services.fhir_service import search_patients
from tests.test_eps_assignment_ended_at_891 import _seed_patient


def test_name_search_skips_archived_identifier_lookup_does_not(client, db):
    a = _seed_patient(db, family="Sökarkiv")
    b = _seed_patient(db, family="Sökaktiv")
    a.archived_at = datetime(2026, 12, 2, tzinfo=timezone.utc)
    a.identifier_value = "TEST-ARKIV-0001"
    _db.session.commit()
    names = [p.family_name for p in search_patients(family="Sök")]
    assert "Sökaktiv" in names and "Sökarkiv" not in names
    assert [p.family_name for p in search_patients(identifier="TEST-ARKIV-0001")] == ["Sökarkiv"]
