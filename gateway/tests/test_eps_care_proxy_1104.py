"""#1104 — the CARE view of next-of-kin (anhörig) read access, plus the
relative-facing grant list the patient app needs.

Care endpoints (on /api/v1/patients, gated exactly like /patientkort):
  GET  /<guid>/proxy-grants              active grants for the patient
  POST /<guid>/proxy-grants/<g>/revoke   care withdraws a grant (dra in)
  GET  /<guid>/proxy-access-log          the proxy audit for the patient
A non-affiliated professional gets the SAME 404 as nobody; a relative is refused
by the decorator.

Relative-facing (on /api/v1/patient/proxy-grants, require_proxy_self):
  GET  /mine-as-proxy                    the caller's own ACTIVE grants

Reuses the #1059 extract fixtures + its FakeSso, adding a relative blob.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.models.audit_log import AuditLog
from app.models.patient_proxy_grant import PatientProxyGrant
from app.models.base import db as _db
from tests import test_invite_reads_bearer_1050 as base
from tests.test_invite_reads_bearer_1050 import H, world  # noqa: F401 — fixtures
from tests.test_patient_extract_1059 import FakeSso as _ExtractSso, full  # noqa: F401,E501

REL = uuid.uuid4()        # Mutter's sso users.guid

PATIENTS = "/api/v1/patients"
PROXY = "/api/v1/patient/proxy-grants"


class RelSso(_ExtractSso):
    def __init__(self):
        super().__init__()
        self.blobs["mutter"] = {
            "user_guid": str(REL), "email": "mutter@example.test",
            "user_type": "relative", "is_su_admin": False}


@pytest.fixture
def api(client):
    cfg = {"AUTH_DISABLED": False, "OAUTH_BASE_URL": base.SSO,
           "SSO_CLIENT_ID": "eps-test", "SSO_CLIENT_SECRET": "eps-test-secret"}
    with patch.dict(client.application.config, cfg), \
            patch("app.services.auth_service.httpx.get", RelSso()):
        yield client


def _grant(db, patient_guid, proxy_guid, *, revoked=False):
    now = datetime.now(timezone.utc)
    g = PatientProxyGrant(
        patient_guid=patient_guid, proxy_user_guid=proxy_guid,
        scope="read_as_patient", valid_from=now, granted_at=now,
        granted_by_user_guid=patient_guid, granted_via="portal",
        proxy_label="Mutter Eliasson")
    if revoked:
        g.revoked_at = now
    db.session.add(g)
    db.session.commit()
    return g


# ── care: list active grants ────────────────────────────────────────────────

def test_care_at_unit_lists_only_active_grants(api, db, full):
    # NB: the `full` fixture already seeds one (active) grant on pa, so assert
    # on membership, not an exact count.
    _grant(db, full["pa"], REL)
    revoked_proxy = uuid.uuid4()
    _grant(db, full["pa"], revoked_proxy, revoked=True)   # must be excluded
    r = api.get(f"{PATIENTS}/{full['pa']}/proxy-grants", headers=H("pro_a"))
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    guids = [g["proxy_user_guid"] for g in body["grants"]]
    assert str(REL) in guids                      # mine is listed
    assert str(revoked_proxy) not in guids        # the revoked one is not
    mine = next(g for g in body["grants"] if g["proxy_user_guid"] == str(REL))
    assert mine["proxy_label"] == "Mutter Eliasson"


def test_care_list_out_of_scope_professional_is_404(api, db, full):
    _grant(db, full["pa"], REL)
    r = api.get(f"{PATIENTS}/{full['pa']}/proxy-grants", headers=H("nurse_b"))
    assert r.status_code == 404


def test_care_list_is_closed_to_a_relative(api, db, full):
    # the care endpoint does NOT pass allow_proxy, so a relative is refused by
    # the decorator (never 200).
    _grant(db, full["pa"], REL)
    r = api.get(f"{PATIENTS}/{full['pa']}/proxy-grants", headers=H("mutter"))
    assert r.status_code in (401, 403)


# ── care: revoke ────────────────────────────────────────────────────────────

def test_care_revokes_a_grant_and_marks_the_role(api, db, full):
    g = _grant(db, full["pa"], REL)
    r = api.post(f"{PATIENTS}/{full['pa']}/proxy-grants/{g.guid}/revoke",
                 headers=H("pro_a"), json={"reason": "fel person"})
    assert r.status_code == 200, r.get_data(as_text=True)
    db.session.expire_all()
    fresh = PatientProxyGrant.query.filter_by(guid=g.guid).first()
    assert fresh.revoked_at is not None
    assert fresh.revoked_by_role == "care"
    assert fresh.is_active() is False
    # idempotent
    r2 = api.post(f"{PATIENTS}/{full['pa']}/proxy-grants/{g.guid}/revoke",
                  headers=H("pro_a"))
    assert r2.status_code == 200


def test_care_cannot_revoke_a_grant_for_another_patient(api, db, full):
    g = _grant(db, full["pb"], REL)   # grant belongs to pb
    r = api.post(f"{PATIENTS}/{full['pa']}/proxy-grants/{g.guid}/revoke",
                 headers=H("pro_a"))
    assert r.status_code == 404


def test_care_revoke_out_of_scope_professional_is_404(api, db, full):
    g = _grant(db, full["pa"], REL)
    r = api.post(f"{PATIENTS}/{full['pa']}/proxy-grants/{g.guid}/revoke",
                 headers=H("nurse_b"))
    assert r.status_code == 404
    assert PatientProxyGrant.query.filter_by(guid=g.guid).first().revoked_at is None


# ── care: the access log ────────────────────────────────────────────────────

def test_access_log_returns_proxy_audit_for_the_patient(api, db, full):
    db.session.add(AuditLog(
        actor_guid=REL, actor_type="proxy", patient_guid=full["pa"],
        event_type="proxy_access_granted", resource_type="PatientProxyGrant",
        detail={"mechanism": "patient_proxy"}))
    db.session.add(AuditLog(
        actor_guid=uuid.uuid4(), actor_type="professional",
        patient_guid=full["pa"], event_type="patientkort_read"))  # not a proxy event
    db.session.commit()
    r = api.get(f"{PATIENTS}/{full['pa']}/proxy-access-log", headers=H("pro_a"))
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["count"] == 1
    assert body["events"][0]["event_type"] == "proxy_access_granted"


# ── relative-facing: mine-as-proxy ──────────────────────────────────────────

def test_mine_as_proxy_lists_only_the_callers_active_grants(api, db, full):
    _grant(db, full["pa"], REL)
    _grant(db, full["pb"], REL, revoked=True)         # excluded (revoked)
    _grant(db, full["pa"], uuid.uuid4())              # excluded (other proxy)
    r = api.get(f"{PROXY}/mine-as-proxy", headers=H("mutter"))
    assert r.status_code == 200, r.get_data(as_text=True)
    grants = r.get_json()["grants"]
    assert len(grants) == 1
    g0 = grants[0]
    assert g0["patient_guid"] == full["pa"]
    assert g0["scope"] == "read_as_patient"
    assert "patient_display" in g0 and "care_unit_guid" in g0


def test_mine_as_proxy_is_refused_to_a_non_relative(api, db, full):
    r = api.get(f"{PROXY}/mine-as-proxy", headers=H("pro_a"))
    assert r.status_code == 403
