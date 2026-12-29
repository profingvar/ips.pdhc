"""QC Batch #3 hardening (DEBT-41, DEBT-42, DEBT-44).

* DEBT-41: `/api/v1/auth/keys*` is an SU act; scopes come from an allowlist.
* DEBT-42: a professional reads only patients with an active assignment at
  one of their clinics on the FHIR / search / IPS-card surface; a service key
  holding ONLY narrow scopes is refused there; an unscoped (legacy) key is not.
* DEBT-44: INV-04 boot guards, `.dockerignore`, no OAuth state in logs.

The tests run the REAL auth path (AUTH_DISABLED off, `resolve_sso_user`
patched), because the dev bypass would admit everything.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import boot_guard_errors, DEFAULT_DATABASE_URL
from app.models.api_key import ApiKey
from app.models.clinic import Clinic, UserClinicAssignment
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex, PatientClinicAssignment
from app.models.user import User
from app.services.auth_service import hash_api_key

GATEWAY = Path(__file__).resolve().parents[1]
REPO = GATEWAY.parent


# ---------------------------------------------------------------------------
# World
# ---------------------------------------------------------------------------

def _patient(db, family):
    rid = str(uuid.uuid4())
    fr = FhirResource(resource_type="Patient", resource_id=rid,
                      resource_json={"resourceType": "Patient", "id": rid})
    db.session.add(fr)
    db.session.flush()
    pi = PatientIndex(fhir_resource_guid=fr.guid, resource_id=rid,
                      family_name=family, given_name="Test",
                      identifier_value=f"id-{family}")
    db.session.add(pi)
    db.session.flush()
    fr.patient_guid = pi.guid
    return pi


@pytest.fixture
def world(client, db):
    clinic_a = Clinic(name="QC A", is_active=True)
    clinic_b = Clinic(name="QC B", is_active=True)
    db.session.add_all([clinic_a, clinic_b])
    db.session.flush()
    pa = _patient(db, "Aklinik")
    pb = _patient(db, "Bklinik")
    db.session.add_all([
        PatientClinicAssignment(patient_guid=pa.guid, clinic_guid=clinic_a.guid),
        PatientClinicAssignment(patient_guid=pb.guid, clinic_guid=clinic_b.guid),
    ])
    prof = User(username=f"prof-{uuid.uuid4().hex[:6]}@qc.test",
                display_name="Prof A", role="operator",
                is_active=True, is_superuser=False)
    su = User(username=f"su-{uuid.uuid4().hex[:6]}@qc.test",
              display_name="SU", role="admin",
              is_active=True, is_superuser=True)
    db.session.add_all([prof, su])
    db.session.flush()
    db.session.add(UserClinicAssignment(user_guid=prof.guid,
                                        clinic_guid=clinic_a.guid))
    db.session.commit()
    return {"pa": pa, "pb": pb, "prof": prof, "su": su,
            "clinic_a": clinic_a, "clinic_b": clinic_b}


@pytest.fixture
def real_auth(client):
    with patch.dict(client.application.config, {"AUTH_DISABLED": False}):
        yield


def _bearer(user, *, su=False):
    blob = {"email": user.username, "user_type": "professional",
            "is_su_admin": su}
    return patch("app.services.auth_service.resolve_sso_user",
                 return_value=blob)


H_BEARER = {"Authorization": "Bearer t"}


def _key(db, scopes):
    raw = f"qc-{uuid.uuid4()}"
    db.session.add(ApiKey(key_hash=hash_api_key(raw), label="qc",
                          prefix=raw[:8], scopes=scopes, is_active=True))
    db.session.commit()
    return {"Authorization": f"ApiKey {raw}"}


# ---------------------------------------------------------------------------
# DEBT-41 — /api/v1/auth/keys*
# ---------------------------------------------------------------------------

class TestKeyManagementIsSUOnly:
    def test_professional_cannot_create_list_revoke_or_rotate(
            self, client, world, real_auth, db):
        target = ApiKey(key_hash=hash_api_key("x-" + uuid.uuid4().hex),
                        label="other", prefix="otherkey", scopes=[])
        db.session.add(target)
        db.session.commit()
        with _bearer(world["prof"]):
            assert client.post("/api/v1/auth/keys", json={"label": "x"},
                               headers=H_BEARER).status_code == 403
            assert client.get("/api/v1/auth/keys",
                              headers=H_BEARER).status_code == 403
            assert client.delete(f"/api/v1/auth/keys/{target.guid}",
                                 headers=H_BEARER).status_code == 403
            assert client.post(f"/api/v1/auth/keys/{target.guid}/rotate",
                               headers=H_BEARER).status_code == 403

    def test_a_service_key_cannot_mint_keys(self, client, world, real_auth, db):
        h = _key(db, [])
        assert client.post("/api/v1/auth/keys", json={"label": "x"},
                           headers=h).status_code == 403
        assert client.get("/api/v1/auth/keys", headers=h).status_code == 403

    def test_su_creates_with_known_scopes(self, client, world, real_auth):
        with _bearer(world["su"], su=True):
            r = client.post("/api/v1/auth/keys",
                            json={"label": "ok", "scopes": ["blocks:read"]},
                            headers=H_BEARER)
            assert r.status_code == 201, r.get_data(as_text=True)
            assert r.get_json()["scopes"] == ["blocks:read"]
            assert client.get("/api/v1/auth/keys",
                              headers=H_BEARER).status_code == 200

    @pytest.mark.parametrize("scopes", [["admin:*"], ["blocks:read", "root"],
                                        "blocks:read", [1]])
    def test_su_unknown_or_malformed_scopes_are_400(
            self, client, world, real_auth, scopes):
        with _bearer(world["su"], su=True):
            r = client.post("/api/v1/auth/keys",
                            json={"label": "bad", "scopes": scopes},
                            headers=H_BEARER)
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# DEBT-42 — FHIR / search / cards scoping
# ---------------------------------------------------------------------------

class TestProfessionalIsClinicScoped:
    def test_own_clinic_patient_is_readable(self, client, world, real_auth):
        with _bearer(world["prof"]):
            r = client.get(f"/fhir/Patient/{world['pa'].resource_id}",
                           headers=H_BEARER)
        assert r.status_code == 200, r.get_data(as_text=True)

    def test_cross_clinic_patient_read_is_403(self, client, world, real_auth):
        rid = world["pb"].resource_id
        with _bearer(world["prof"]):
            assert client.get(f"/fhir/Patient/{rid}",
                              headers=H_BEARER).status_code == 403
            assert client.get(f"/fhir/Patient/{rid}/$ips",
                              headers=H_BEARER).status_code == 403

    def test_identifier_search_hides_other_clinics(self, client, world, real_auth):
        with _bearer(world["prof"]):
            r = client.get("/fhir/Patient?identifier=id-Bklinik",
                           headers=H_BEARER)
            assert r.status_code == 200
            assert r.get_json()["total"] == 0
            r = client.get("/fhir/Patient?identifier=id-Aklinik",
                           headers=H_BEARER)
            assert r.get_json()["total"] == 1

    def test_patients_search_is_scoped(self, client, world, real_auth):
        with _bearer(world["prof"]):
            r = client.post("/api/v1/patients/search", json={},
                            headers=H_BEARER)
        assert r.status_code == 200
        got = set(r.get_json()["patient_guids"])
        assert str(world["pa"].guid) in got
        assert str(world["pb"].guid) not in got

    def test_ips_cards_are_scoped(self, client, world, real_auth):
        with _bearer(world["prof"]):
            r = client.post("/api/v1/ips/cards",
                            json={"patient_guid": str(world["pb"].guid)},
                            headers=H_BEARER)
            assert r.status_code == 403
            r = client.post("/api/v1/ips/cards",
                            json={"patient_guid": str(world["pa"].guid)},
                            headers=H_BEARER)
            assert r.status_code == 201

    def test_su_reads_any_patient(self, client, world, real_auth):
        with _bearer(world["su"], su=True):
            r = client.get(f"/fhir/Patient/{world['pb'].resource_id}",
                           headers=H_BEARER)
        assert r.status_code == 200


class TestServiceKeys:
    def test_legacy_unscoped_key_is_unchanged(self, client, world, real_auth, db):
        h = _key(db, [])
        assert client.get(f"/fhir/Patient/{world['pb'].resource_id}",
                          headers=h).status_code == 200
        assert client.post("/api/v1/patients/search", json={},
                           headers=h).status_code == 200

    @pytest.mark.parametrize("scopes", [["blocks:read"], ["consents:emit"],
                                        ["blocks:read", "consents:emit"]])
    def test_narrow_key_cannot_read_patient_summaries(
            self, client, world, real_auth, db, scopes):
        h = _key(db, scopes)
        rid = world["pa"].resource_id
        assert client.get(f"/fhir/Patient/{rid}", headers=h).status_code == 403
        assert client.get(f"/fhir/Patient/{rid}/$ips",
                          headers=h).status_code == 403
        assert client.get("/fhir/Patient?identifier=id-Aklinik",
                          headers=h).status_code == 403
        assert client.post("/api/v1/patients/search", json={},
                           headers=h).status_code == 403
        assert client.get("/api/v1/ips/cards", headers=h).status_code == 403

    def test_fhir_read_scope_opens_it(self, client, world, real_auth, db):
        h = _key(db, ["blocks:read", "fhir:read"])
        assert client.get(f"/fhir/Patient/{world['pa'].resource_id}",
                          headers=h).status_code == 200


# ---------------------------------------------------------------------------
# DEBT-44 — INV-04 boot guards and hygiene
# ---------------------------------------------------------------------------

_GOOD = {"SECRET_KEY": "x" * 48,
         "SQLALCHEMY_DATABASE_URI": "postgresql+psycopg://u:p@db:5432/eps",
         "AUTH_DISABLED": False}


class TestBootGuards:
    def test_good_production_config_passes(self):
        assert boot_guard_errors(dict(_GOOD), environ={}) == []

    def test_auth_disabled_is_refused(self):
        errs = boot_guard_errors({**_GOOD, "AUTH_DISABLED": True}, environ={})
        assert any("AUTH_DISABLED" in e for e in errs)

    @pytest.mark.parametrize("secret", ["", "dev", "dev-fallback-key",
                                        "change-me", "change-me-generate-x"])
    def test_placeholder_secret_is_refused(self, secret):
        errs = boot_guard_errors({**_GOOD, "SECRET_KEY": secret}, environ={})
        assert any("SECRET_KEY" in e for e in errs)
        assert all(secret not in e for e in errs if secret)

    @pytest.mark.parametrize("url", ["", DEFAULT_DATABASE_URL,
                                     "postgresql+psycopg://u:change-me@h/db"])
    def test_default_database_url_is_refused(self, url):
        errs = boot_guard_errors({**_GOOD, "SQLALCHEMY_DATABASE_URI": url},
                                 environ={})
        assert any("DATABASE_URL" in e for e in errs)

    def test_testing_and_eps_env_development_are_exempt(self):
        bad = {"AUTH_DISABLED": True, "SECRET_KEY": "dev",
               "SQLALCHEMY_DATABASE_URI": ""}
        assert boot_guard_errors({**bad, "TESTING": True}, environ={}) == []
        assert boot_guard_errors(bad, environ={"EPS_ENV": "development"}) == []

    def test_create_app_refuses_to_boot(self, monkeypatch):
        from app import create_app
        monkeypatch.delenv("EPS_ENV", raising=False)
        monkeypatch.setenv("AUTH_DISABLED", "true")
        # Config reads env at import; patch the class attribute instead.
        from app.config import ProductionConfig
        monkeypatch.setattr(ProductionConfig, "AUTH_DISABLED", True)
        with pytest.raises(RuntimeError, match="INV-04"):
            create_app("production")


class TestHygiene:
    @pytest.mark.parametrize("path", [REPO / ".dockerignore",
                                      GATEWAY / ".dockerignore"])
    def test_dockerignore_excludes_env_backups_and_tests(self, path):
        lines = {ln.strip() for ln in path.read_text().splitlines()}
        for pat in (".env", ".env.*", ".env.bak*", "*.bak*", "*.pre*", "tests/"):
            assert pat in lines, (path, pat)

    def test_gitignore_covers_env_backups_and_pre_copies(self):
        lines = {ln.strip() for ln in (REPO / ".gitignore").read_text().splitlines()}
        assert ".env.bak*" in lines and "*.pre*" in lines

    def test_sso_state_values_are_not_logged(self):
        import inspect
        from app.api import sso_routes
        src = inspect.getsource(sso_routes.callback)
        assert "expected=%s" not in src and "got=%s" not in src
