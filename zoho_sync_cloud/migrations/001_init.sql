-- Durable state for the Zoho Books MCP server.
-- Only the service connects to this database. Claude/MCP clients never do.

CREATE TABLE IF NOT EXISTS payment_previews (
    id                  UUID PRIMARY KEY,
    token_hash          TEXT NOT NULL UNIQUE,
    customer_id         TEXT NOT NULL,
    customer_name       TEXT,
    amount              NUMERIC(14, 2) NOT NULL CHECK (amount > 0),
    payment_date        DATE NOT NULL,
    bank_ref            TEXT NOT NULL,
    allow_remainder     BOOLEAN NOT NULL DEFAULT FALSE,
    status              TEXT NOT NULL CHECK (
                            status IN (
                                'pending', 'executing', 'recorded',
                                'failed', 'cancelled', 'expired'
                            )
                        ),
    allocations         JSONB NOT NULL,
    applied_total       NUMERIC(14, 2) NOT NULL CHECK (applied_total >= 0),
    unapplied_remainder NUMERIC(14, 2) NOT NULL CHECK (unapplied_remainder >= 0),
    idempotency_key     TEXT NOT NULL UNIQUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at          TIMESTAMPTZ NOT NULL,
    used_at             TIMESTAMPTZ,
    failed_at           TIMESTAMPTZ,
    failure_reason      TEXT,
    zoho_payment_id     TEXT,
    zoho_response       JSONB
);

CREATE INDEX IF NOT EXISTS idx_payment_previews_expires_at
    ON payment_previews (expires_at);

CREATE INDEX IF NOT EXISTS idx_payment_previews_status
    ON payment_previews (status);

-- One active preview or recorded payment per customer and bank reference.
CREATE UNIQUE INDEX IF NOT EXISTS ux_payment_previews_active_bank_ref
    ON payment_previews (customer_id, lower(bank_ref))
    WHERE status IN ('pending', 'executing', 'recorded');

CREATE TABLE IF NOT EXISTS recorded_payments (
    id                  UUID PRIMARY KEY,
    preview_id          UUID NOT NULL UNIQUE REFERENCES payment_previews (id),
    idempotency_key     TEXT NOT NULL UNIQUE,
    customer_id         TEXT NOT NULL,
    customer_name       TEXT,
    bank_ref            TEXT NOT NULL,
    amount              NUMERIC(14, 2) NOT NULL CHECK (amount > 0),
    payment_date        DATE NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('pending', 'recorded', 'failed')),
    zoho_payment_id     TEXT,
    zoho_payment_number TEXT,
    response            JSONB,
    failure_reason      TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_at         TIMESTAMPTZ
);

-- Prevent double-posting the same bank reference while a write is in flight
-- and after Zoho accepts it. Failed attempts do not block a fresh preview.
CREATE UNIQUE INDEX IF NOT EXISTS ux_recorded_payments_active_bank_ref
    ON recorded_payments (lower(bank_ref))
    WHERE status IN ('pending', 'recorded');

CREATE TABLE IF NOT EXISTS audit_logs (
    id               BIGSERIAL PRIMARY KEY,
    request_id       TEXT NOT NULL,
    actor            TEXT,
    tool             TEXT NOT NULL,
    action           TEXT NOT NULL,
    resource_id      TEXT,
    request_payload  JSONB NOT NULL DEFAULT '{}'::jsonb,
    response_payload JSONB,
    outcome          TEXT NOT NULL CHECK (outcome IN ('success', 'error')),
    error_code       TEXT,
    duration_ms      INTEGER,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at
    ON audit_logs (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_logs_tool
    ON audit_logs (tool, created_at DESC);

CREATE OR REPLACE FUNCTION prevent_audit_log_mutation()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_logs_immutable ON audit_logs;
CREATE TRIGGER audit_logs_immutable
BEFORE UPDATE OR DELETE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION prevent_audit_log_mutation();
