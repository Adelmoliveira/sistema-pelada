-- Membership Pix infrastructure.
-- Additive migration. No financial settlement or historical changes.

CREATE TABLE IF NOT EXISTS membership_pix_charges (
    id BIGSERIAL PRIMARY KEY,
    player_id BIGINT NOT NULL
        REFERENCES players(id) ON DELETE RESTRICT,
    provider_account_id BIGINT
        REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT,
    membership_payment_id BIGINT UNIQUE
        REFERENCES membership_payments(id) ON DELETE RESTRICT,

    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    months_count INTEGER NOT NULL
        CHECK (months_count BETWEEN 1 AND 12),

    external_reference TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,

    mercadopago_order_id TEXT UNIQUE,
    mercadopago_payment_id TEXT UNIQUE,

    status TEXT NOT NULL DEFAULT 'creating'
        CHECK (status IN (
            'creating',
            'pending',
            'approved',
            'settled',
            'expired',
            'cancelled',
            'failed',
            'requires_review'
        )),

    provider_status TEXT NOT NULL DEFAULT '',
    provider_status_detail TEXT NOT NULL DEFAULT '',

    qr_code TEXT,
    qr_code_base64 TEXT,

    payer_email TEXT NOT NULL,
    creation_attempted_at TIMESTAMPTZ,

    origin TEXT NOT NULL
        CHECK (origin IN ('app', 'email', 'admin')),

    last_error TEXT NOT NULL DEFAULT '',

    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ,
    approved_at TIMESTAMPTZ,
    settled_at TIMESTAMPTZ,

    UNIQUE (id, player_id)
);

CREATE TABLE IF NOT EXISTS membership_pix_charge_months (
    id BIGSERIAL PRIMARY KEY,

    charge_id BIGINT NOT NULL,
    player_id BIGINT NOT NULL,

    month TEXT NOT NULL
        CHECK (month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),

    amount_cents INTEGER NOT NULL
        CHECK (amount_cents > 0),

    reserved INTEGER NOT NULL DEFAULT 1 CHECK (reserved IN (0, 1)),

    FOREIGN KEY (charge_id, player_id)
        REFERENCES membership_pix_charges(id, player_id)
        ON DELETE RESTRICT,

    UNIQUE (charge_id, month)
);

CREATE INDEX IF NOT EXISTS idx_membership_pix_charges_player
    ON membership_pix_charges(player_id, created_at);

CREATE INDEX IF NOT EXISTS idx_membership_pix_charges_status
    ON membership_pix_charges(status, expires_at);

CREATE INDEX IF NOT EXISTS idx_membership_pix_charges_provider
    ON membership_pix_charges(provider_account_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_membership_pix_month_reserved
    ON membership_pix_charge_months(player_id, month)
    WHERE reserved = 1;

-- Server-private tables.
ALTER TABLE membership_pix_charges
    ENABLE ROW LEVEL SECURITY;

ALTER TABLE membership_pix_charge_months
    ENABLE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE
    membership_pix_charges,
    membership_pix_charge_months
FROM PUBLIC;

REVOKE ALL PRIVILEGES ON SEQUENCE
    membership_pix_charges_id_seq,
    membership_pix_charge_months_id_seq
FROM PUBLIC;

DO $membership_pix_private$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'anon'
    ) THEN
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE
            membership_pix_charges,
            membership_pix_charge_months FROM anon';

        EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE
            membership_pix_charges_id_seq,
            membership_pix_charge_months_id_seq FROM anon';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'authenticated'
    ) THEN
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE
            membership_pix_charges,
            membership_pix_charge_months FROM authenticated';

        EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE
            membership_pix_charges_id_seq,
            membership_pix_charge_months_id_seq FROM authenticated';
    END IF;
END
$membership_pix_private$;
