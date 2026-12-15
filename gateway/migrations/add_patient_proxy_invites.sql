-- EPS C3b (#1101): a patient-minted invite that becomes a grant on redemption.
--
-- Companion to add_patient_proxy_grants.sql (#889). An invite is the step
-- BEFORE the relative has an account: the patient generates a scannable
-- QR/OCR code from the patient app; the relative scans it, logs in / creates a
-- 'relative' account (sso, #890), and the invite is redeemed into a real
-- patient_proxy_grants row. See plans/eps_relative_identity.md §2 and
-- app/models/patient_proxy_invite.py.
--
-- The token is a bearer secret, stored ONLY as a sha256 hash (same as api_keys
-- and onboard's provider invite). token_hash is UNIQUE so a lookup miss is
-- flat and a collision is a hard error, not an ambiguous match.
--
-- Two clocks on purpose: expires_at is the INVITE token's own short life;
-- grant_valid_from/to is the interval the MINTED grant will carry.
--
-- Idempotent: safe to re-run. (A FRESH ips DB gets this table from
-- db.create_all(); this migration is for an existing DB.)

CREATE TABLE IF NOT EXISTS patient_proxy_invites (
    guid                    UUID PRIMARY KEY,
    patient_guid            UUID NOT NULL
                                REFERENCES patient_index(guid)
                                ON DELETE CASCADE,
    -- sha256 hex of the raw token; the raw token is never stored.
    token_hash              VARCHAR(64) NOT NULL,
    scope                   VARCHAR(32) NOT NULL DEFAULT 'read_as_patient',
    proxy_label             VARCHAR(255),

    -- the MINTED GRANT's validity interval (applied at redemption).
    grant_valid_from        TIMESTAMPTZ,
    grant_valid_to          TIMESTAMPTZ,

    -- the INVITE token's own life (separate clock).
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by_user_guid    UUID,
    expires_at              TIMESTAMPTZ NOT NULL,

    -- redemption (terminal), set together.
    redeemed_at             TIMESTAMPTZ,
    redeemed_by_user_guid   UUID,
    grant_guid              UUID,

    -- revocation by the patient before anyone redeems ("drag it back in").
    revoked_at              TIMESTAMPTZ,
    revoked_by_user_guid    UUID
);

CREATE INDEX IF NOT EXISTS ix_patient_proxy_invites_patient
    ON patient_proxy_invites (patient_guid);
CREATE UNIQUE INDEX IF NOT EXISTS ix_patient_proxy_invites_token
    ON patient_proxy_invites (token_hash);
