"""#890/#1101 — a next-of-kin relative with an active grant may take out the
patient extract (GET /api/v1/patient-extract/<guid>).

The extract is a care-facing read (patient in the URL, `require_auth_or_care_bearer`).
A relative is now admitted via ``allow_proxy=True`` and gated on an active
PatientProxyGrant by ``proxy_may_read_patient``. These tests pin that: an active
grant reads, a missing/revoked grant and a grant for a DIFFERENT patient are the
same 404 as nobody. Reuses the #1059 extract fixtures and its FakeSso, adding two
relative blobs.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.models.patient_proxy_grant import PatientProxyGrant
from tests import test_invite_reads_bearer_1050 as base
from tests.test_invite_reads_bearer_1050 import H, world  # noqa: F401 — fixtures
from tests.test_patient_extract_1059 import FakeSso as _ExtractSso, X, full  # noqa: F401,E501

REL = uuid.uuid4()        # Mutter's sso users.guid
REL_OTHER = uuid.uuid4()  # a relative with no grant


class RelSso(_ExtractSso):
    """The #1059 SSO mock plus two relative accounts (#890)."""

    def __init__(self):
        super().__init__()
        self.blobs["mutter"] = {
            "user_guid": str(REL), "email": "mutter@example.test",
            "user_type": "relative", "is_su_admin": False}
        self.blobs["stranger"] = {
            "user_guid": str(REL_OTHER), "email": "stranger@example.test",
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
        granted_by_user_guid=patient_guid, granted_via="portal")
    if revoked:
        g.revoked_at = now
    db.session.add(g)
    db.session.commit()
    return g


def test_relative_with_active_grant_reads_the_extract(api, db, full):
    _grant(db, full["pa"], REL)
    r = api.get(X(full["pa"]), headers=H("mutter"))
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["patient_guid"] == full["pa"]


def test_relative_without_grant_is_the_same_404_as_nobody(api, db, full):
    r = api.get(X(full["pa"]), headers=H("stranger"))
    assert r.status_code == 404


def test_relative_with_revoked_grant_is_404(api, db, full):
    _grant(db, full["pa"], REL, revoked=True)
    r = api.get(X(full["pa"]), headers=H("mutter"))
    assert r.status_code == 404


def test_grant_for_another_patient_does_not_open_this_one(api, db, full):
    # Mutter is granted for pa, and asks for pb — refused.
    _grant(db, full["pa"], REL)
    r = api.get(X(full["pb"]), headers=H("mutter"))
    assert r.status_code == 404
