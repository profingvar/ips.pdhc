"""EPS C3b (#1101) — patient-minted invite (QR/OCR) that becomes a grant.

A patient generates a scannable invite in the patient app; a relative scans it,
logs in as a 'relative' (sso #890), and the invite is REDEEMED into a real
PatientProxyGrant bound to that account. The patient can also drag an
unredeemed invite back in.

These tests pin the load-bearing properties:
  - the raw token is returned ONCE at mint and never stored (only its hash);
  - redemption as the relative mints the grant and spends the invite;
  - every non-redeemable case is one flat 404 (probing a token learns nothing);
  - the patient can revoke an invite before redemption, not after;
  - "one active grant per (patient, proxy)" is enforced on redeem too;
  - create/redeem/revoke each write an audit row (who invited / who redeemed).
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import timedelta

import pytest

from app.models.audit_log import AuditLog
from app.models.base import utcnow
from app.models.fhir_resource import FhirResource
from app.models.patient_index import PatientIndex
from app.models.patient_proxy_grant import PatientProxyGrant, SCOPE_READ_AS_PATIENT
from app.models.patient_proxy_invite import PatientProxyInvite

BASE = "/api/v1/patient/proxy-grants"


def _mk_patient(db, family="Invitsson"):
    fhir = FhirResource(resource_type="Patient", resource_id=str(uuid.uuid4()),
                        resource_json={"resourceType": "Patient"})
    db.session.add(fhir)
    db.session.flush()
    p = PatientIndex(fhir_resource_guid=fhir.guid,
                     resource_id=str(uuid.uuid4()),
                     family_name=family, given_name="Test")
    db.session.add(p)
    db.session.commit()
    return p


@pytest.fixture
def seed(client, db):
    return {
        "patient": _mk_patient(db),
        "other": _mk_patient(db, family="Annanson"),
        "proxy": uuid.uuid4(),      # the relative's sso users.guid
        "proxy2": uuid.uuid4(),
    }


def _as_patient(seed, patient=None):
    return {"X-Dev-Patient-Guid": str((patient or seed["patient"]).guid)}


def _as_proxy(seed, proxy=None):
    return {"X-Dev-Proxy-User-Guid": str(proxy or seed["proxy"])}


def _mint(client, seed, **body):
    return client.post(f"{BASE}/invites", json=body, headers=_as_patient(seed))


# --- mint -----------------------------------------------------------------

class TestMint:
    def test_mint_returns_token_once_and_is_pending(self, client, seed):
        r = _mint(client, seed, proxy_label="min mamma")
        assert r.status_code == 201
        b = r.get_json()
        assert b["token"] and b["ocr_code"] == b["token"]
        assert b["redeem_url"].endswith(b["token"])
        assert "/relative/redeem/" in b["redeem_url"]
        assert b["status"] == "pending"
        assert b["proxy_label"] == "min mamma"

    def test_token_is_stored_only_as_a_hash(self, client, db, seed):
        token = _mint(client, seed).get_json()["token"]
        inv = db.session.query(PatientProxyInvite).first()
        # The raw token is nowhere; only its sha256 is.
        assert inv.token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert token not in (inv.token_hash,)
        # to_dict (the patient-facing view) never carries the secret.
        assert "token" not in inv.to_dict()
        assert "token_hash" not in inv.to_dict()

    def test_bad_scope_refused(self, client, seed):
        assert _mint(client, seed, scope="read_everything").status_code == 400

    @pytest.mark.parametrize("ttl", [0, 721, "soon"])
    def test_ttl_bounds(self, client, seed, ttl):
        assert _mint(client, seed, invite_ttl_hours=ttl).status_code == 400

    def test_list_shows_invite_without_token(self, client, seed):
        _mint(client, seed)
        r = client.get(f"{BASE}/invites", headers=_as_patient(seed))
        assert r.status_code == 200
        data = r.get_json()
        assert data["count"] == 1
        assert "token" not in data["invites"][0]


# --- redeem ---------------------------------------------------------------

class TestRedeem:
    def test_redeem_mints_an_active_grant_bound_to_the_relative(
            self, client, db, seed):
        token = _mint(client, seed, proxy_label="min pappa").get_json()["token"]
        r = client.post(f"{BASE}/redeem", json={"token": token},
                        headers=_as_proxy(seed))
        assert r.status_code == 201
        grant = r.get_json()
        assert grant["proxy_user_guid"] == str(seed["proxy"])
        assert grant["patient_guid"] == str(seed["patient"].guid)
        assert grant["scope"] == SCOPE_READ_AS_PATIENT
        assert grant["proxy_label"] == "min pappa"
        assert grant["is_active"] is True
        # the invite is now spent and points at the grant
        inv = db.session.query(PatientProxyInvite).first()
        assert inv.status() == "redeemed"
        assert str(inv.grant_guid) == grant["guid"]
        assert str(inv.redeemed_by_user_guid) == str(seed["proxy"])

    def test_second_redeem_of_same_token_is_flat_404(self, client, seed):
        token = _mint(client, seed).get_json()["token"]
        assert client.post(f"{BASE}/redeem", json={"token": token},
                           headers=_as_proxy(seed)).status_code == 201
        # spent — and the message is the same flat one, no "already redeemed"
        r2 = client.post(f"{BASE}/redeem", json={"token": token},
                         headers=_as_proxy(seed, proxy=seed["proxy2"]))
        assert r2.status_code == 404

    def test_unknown_token_is_404(self, client, seed):
        r = client.post(f"{BASE}/redeem", json={"token": "nope"},
                        headers=_as_proxy(seed))
        assert r.status_code == 404

    def test_expired_invite_is_404(self, client, db, seed):
        token = _mint(client, seed).get_json()["token"]
        inv = db.session.query(PatientProxyInvite).first()
        inv.expires_at = utcnow() - timedelta(hours=1)
        db.session.commit()
        r = client.post(f"{BASE}/redeem", json={"token": token},
                        headers=_as_proxy(seed))
        assert r.status_code == 404

    def test_redeem_refused_when_pair_already_has_active_grant(
            self, client, db, seed):
        # an existing active grant for the same (patient, proxy)
        db.session.add(PatientProxyGrant(
            patient_guid=seed["patient"].guid, proxy_user_guid=seed["proxy"],
            scope=SCOPE_READ_AS_PATIENT, valid_from=utcnow() - timedelta(days=1),
        ))
        db.session.commit()
        token = _mint(client, seed).get_json()["token"]
        r = client.post(f"{BASE}/redeem", json={"token": token},
                        headers=_as_proxy(seed))
        assert r.status_code == 409


# --- revoke the invite ("drag it back in") --------------------------------

class TestRevokeInvite:
    def test_patient_revokes_pending_invite_then_it_cannot_redeem(
            self, client, db, seed):
        minted = _mint(client, seed).get_json()
        token = minted["token"]
        inv = db.session.query(PatientProxyInvite).first()
        r = client.post(f"{BASE}/invites/{inv.guid}/revoke",
                        headers=_as_patient(seed))
        assert r.status_code == 200 and r.get_json()["status"] == "revoked"
        # a revoked invite is no longer redeemable — flat 404
        assert client.post(f"{BASE}/redeem", json={"token": token},
                           headers=_as_proxy(seed)).status_code == 404

    def test_revoke_after_redeem_is_409_and_points_at_the_grant(
            self, client, db, seed):
        token = _mint(client, seed).get_json()["token"]
        grant = client.post(f"{BASE}/redeem", json={"token": token},
                            headers=_as_proxy(seed)).get_json()
        inv = db.session.query(PatientProxyInvite).first()
        r = client.post(f"{BASE}/invites/{inv.guid}/revoke",
                        headers=_as_patient(seed))
        assert r.status_code == 409
        assert r.get_json()["grant_guid"] == grant["guid"]

    def test_another_patients_invite_is_absent_not_refused(
            self, client, db, seed):
        _mint(client, seed)
        inv = db.session.query(PatientProxyInvite).first()
        # the OTHER patient tries to revoke it -> 404, learns nothing
        r = client.post(f"{BASE}/invites/{inv.guid}/revoke",
                        headers=_as_patient(seed, patient=seed["other"]))
        assert r.status_code == 404


# --- audit (who invited / who redeemed) -----------------------------------

class TestAudit:
    def test_invite_and_redeem_are_audited(self, client, db, seed):
        token = _mint(client, seed).get_json()["token"]
        client.post(f"{BASE}/redeem", json={"token": token},
                    headers=_as_proxy(seed))
        events = {a.event_type for a in db.session.query(AuditLog).all()}
        assert "proxy_invite_created" in events
        assert "proxy_invite_redeemed" in events
        assert "proxy_grant_created" in events
        # the redeem's actor is the relative (the proxy), the subject the patient
        red = (db.session.query(AuditLog)
               .filter_by(event_type="proxy_invite_redeemed").first())
        assert str(red.actor_guid) == str(seed["proxy"])
        assert red.actor_type == "proxy"
        assert str(red.patient_guid) == str(seed["patient"].guid)


# --- cease-of-use cascade (#1101): patient app access ends ------------------

class TestSystemRevoke:
    def test_cascade_revokes_active_grant_and_pending_invite(
            self, client, db, seed):
        # one active grant (redeemed) + one still-pending invite
        token = _mint(client, seed).get_json()["token"]
        client.post(f"{BASE}/redeem", json={"token": token},
                    headers=_as_proxy(seed))
        _mint(client, seed, proxy_label="still pending")  # unredeemed invite

        r = client.post(f"{BASE}/system-revoke",
                        json={"patient_guid": str(seed["patient"].guid),
                              "reason": "account_suspended"})
        assert r.status_code == 200
        body = r.get_json()
        assert body["grants_revoked"] == 1
        assert body["invites_revoked"] == 1

        g = db.session.query(PatientProxyGrant).first()
        assert g.revoked_at is not None and g.revoked_by_role == "system"
        assert g.is_active() is False
        pending = [i for i in db.session.query(PatientProxyInvite).all()
                   if i.status() == "revoked"]
        assert len(pending) == 1

    def test_cascade_is_idempotent(self, client, db, seed):
        _mint(client, seed)
        first = client.post(f"{BASE}/system-revoke",
                            json={"patient_guid": str(seed["patient"].guid)})
        assert first.get_json()["invites_revoked"] == 1
        again = client.post(f"{BASE}/system-revoke",
                            json={"patient_guid": str(seed["patient"].guid)})
        assert again.get_json() == {**again.get_json(),
                                    "grants_revoked": 0, "invites_revoked": 0}

    def test_cascade_does_not_touch_a_redeemed_invite_or_other_patients(
            self, client, db, seed):
        token = _mint(client, seed).get_json()["token"]
        client.post(f"{BASE}/redeem", json={"token": token},
                    headers=_as_proxy(seed))
        # another patient's pending invite must be untouched
        other_inv = client.post(f"{BASE}/invites", json={},
                                headers=_as_patient(seed, patient=seed["other"]))
        assert other_inv.status_code == 201

        client.post(f"{BASE}/system-revoke",
                    json={"patient_guid": str(seed["patient"].guid)})

        # the redeemed invite stays 'redeemed' (terminal), not 'revoked'
        red = [i for i in db.session.query(PatientProxyInvite).all()
               if str(i.patient_guid) == str(seed["patient"].guid)]
        assert red and red[0].status() == "redeemed"
        # the OTHER patient's invite is still pending
        oth = [i for i in db.session.query(PatientProxyInvite).all()
               if str(i.patient_guid) == str(seed["other"].guid)]
        assert oth and oth[0].status() == "pending"


# --- live belt (#1101): an archived patient is not readable by a proxy -----

class TestArchivedBelt:
    def _grant(self, patient_guid, proxy_guid):
        return PatientProxyGrant(
            patient_guid=patient_guid, proxy_user_guid=proxy_guid,
            scope=SCOPE_READ_AS_PATIENT,
            valid_from=utcnow() - timedelta(days=1))

    def test_archived_patient_refused_despite_active_grant(self, db, seed):
        from app.services import care_access_policy as cap
        g = self._grant(seed["patient"].guid, seed["proxy"])
        allowed, basis, reason = cap.evaluate_proxy_access(
            patient_guid=seed["patient"].guid, proxy_user_guid=seed["proxy"],
            grants=[g], method="GET", patient_archived=True)
        assert allowed is False
        assert reason == cap.REASON_PROXY_PATIENT_INACTIVE

    def test_same_grant_allows_when_not_archived(self, db, seed):
        from app.services import care_access_policy as cap
        g = self._grant(seed["patient"].guid, seed["proxy"])
        allowed, basis, reason = cap.evaluate_proxy_access(
            patient_guid=seed["patient"].guid, proxy_user_guid=seed["proxy"],
            grants=[g], method="GET", patient_archived=False)
        assert allowed is True
