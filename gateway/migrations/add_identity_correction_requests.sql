-- Operator 2026-12-03: the patient asks for her personal data to be corrected
-- (patientapp "Mina personuppgifter"); an SU admin handles it in eps.
--
-- A NEW TABLE, so `db.create_all()` creates it on app start (the gunicorn
-- workers race for it and the loser logs and skips, app/__init__.py). This
-- file is the same thing, explicit and idempotent, for an operator who wants
-- the table to exist before the new code serves its first request.
--
-- Additive only: no existing table, column or row is touched.
-- `fields` is a JSON list, a subset of name / personnummer / birth_date /
-- gender. `message` is the patient's own text (<= 1000, checked in the API)
-- and is never copied into audit_log.
--
-- Run on miserver:
--   docker exec -i ips-db-1 psql -1 -v ON_ERROR_STOP=1 -U ips_user -d ips_db \
--       -f - < add_identity_correction_requests.sql

CREATE TABLE IF NOT EXISTS identity_correction_requests (
    guid             UUID PRIMARY KEY,
    patient_guid     UUID         NOT NULL,
    fields           JSONB        NOT NULL,
    message          TEXT,
    status           VARCHAR(16)  NOT NULL DEFAULT 'open',
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    handled_at       TIMESTAMPTZ,
    handled_by_guid  UUID,
    handled_by_name  VARCHAR(255),
    handled_note     TEXT
);

CREATE INDEX IF NOT EXISTS ix_identity_correction_requests_patient
    ON identity_correction_requests (patient_guid);
CREATE INDEX IF NOT EXISTS ix_identity_correction_requests_status
    ON identity_correction_requests (status);
