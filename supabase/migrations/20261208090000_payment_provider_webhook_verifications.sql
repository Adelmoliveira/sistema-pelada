-- Administrative webhook verification sessions.
-- No financial records or receiver activation are changed.

CREATE TABLE IF NOT EXISTS payment_provider_webhook_verifications (
    id BIGSERIAL PRIMARY KEY,

    account_id BIGINT NOT NULL
        REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT,

    credential_id BIGINT NOT NULL
        REFERENCES payment_provider_credentials(id) ON DELETE RESTRICT,

    requested_by BIGINT NOT NULL
        REFERENCES users(id) ON DELETE RESTRICT,

    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','verified','expired','canceled')),

    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    expires_at TIMESTAMPTZ NOT NULL,

    verified_at TIMESTAMPTZ,

    provider_request_id TEXT,

    provider_order_id TEXT,

    external_reference TEXT NOT NULL UNIQUE,
    payer_email TEXT,

    CHECK (expires_at > created_at),

    CHECK (
        status <> 'verified'
        OR (
            verified_at IS NOT NULL
            AND provider_request_id IS NOT NULL
            AND provider_order_id IS NOT NULL
        )
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_mp_webhook_verification_pending
    ON payment_provider_webhook_verifications(account_id)
    WHERE status='pending';

CREATE UNIQUE INDEX IF NOT EXISTS idx_mp_webhook_verification_request
    ON payment_provider_webhook_verifications(provider_request_id)
    WHERE provider_request_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_mp_webhook_verification_order
    ON payment_provider_webhook_verifications(provider_order_id)
    WHERE provider_order_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_mp_webhook_verification_history
    ON payment_provider_webhook_verifications(account_id,created_at);

ALTER TABLE payment_provider_webhook_verifications
    ENABLE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE
    payment_provider_webhook_verifications FROM PUBLIC;

REVOKE ALL PRIVILEGES ON SEQUENCE
    payment_provider_webhook_verifications_id_seq FROM PUBLIC;

DO $webhook_verification_private$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE '
            'payment_provider_webhook_verifications FROM anon';

        EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE '
            'payment_provider_webhook_verifications_id_seq FROM anon';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'authenticated'
    ) THEN
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE '
            'payment_provider_webhook_verifications FROM authenticated';

        EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE '
            'payment_provider_webhook_verifications_id_seq FROM authenticated';
    END IF;
END
$webhook_verification_private$;
