-- Receiver-account infrastructure only. No account is activated and no
-- historical financial record is assigned by this migration.
CREATE TABLE IF NOT EXISTS payment_provider_accounts (
    id BIGSERIAL PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('mercadopago')),
    display_name TEXT NOT NULL CHECK (length(trim(display_name)) > 0),
    provider_user_id TEXT,
    provider_email_masked TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'validating'
        CHECK (status IN ('validating','validated','active','historical','validation_failed','disabled')),
    credential_source TEXT NOT NULL DEFAULT 'encrypted_database'
        CHECK (credential_source IN ('encrypted_database','legacy_environment')),
    identity_verified_at TIMESTAMPTZ,
    webhook_verified_at TIMESTAMPTZ,
    operational_tested_at TIMESTAMPTZ,
    activated_at TIMESTAMPTZ,
    deactivated_at TIMESTAMPTZ,
    created_by BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    validated_by BIGINT REFERENCES users(id) ON DELETE RESTRICT,
    activated_by BIGINT REFERENCES users(id) ON DELETE RESTRICT,
    deactivated_by BIGINT REFERENCES users(id) ON DELETE RESTRICT,
    last_validation_error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_provider_accounts_active
    ON payment_provider_accounts(provider) WHERE status='active';
CREATE INDEX IF NOT EXISTS idx_payment_provider_accounts_status
    ON payment_provider_accounts(provider,status,created_at);

CREATE TABLE IF NOT EXISTS payment_provider_credentials (
    id BIGSERIAL PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT,
    version INTEGER NOT NULL CHECK (version > 0),
    access_token_ciphertext BYTEA NOT NULL CHECK (octet_length(access_token_ciphertext) > 16),
    access_token_nonce BYTEA NOT NULL CHECK (octet_length(access_token_nonce) = 12),
    webhook_secret_ciphertext BYTEA NOT NULL CHECK (octet_length(webhook_secret_ciphertext) > 16),
    webhook_secret_nonce BYTEA NOT NULL CHECK (octet_length(webhook_secret_nonce) = 12),
    algorithm TEXT NOT NULL DEFAULT 'AES-256-GCM' CHECK (algorithm='AES-256-GCM'),
    encryption_key_id TEXT NOT NULL CHECK (length(trim(encryption_key_id)) > 0),
    created_by BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    retired_at TIMESTAMPTZ,
    UNIQUE(account_id,version)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_provider_credentials_current
    ON payment_provider_credentials(account_id) WHERE retired_at IS NULL;

CREATE TABLE IF NOT EXISTS payment_provider_audit (
    id BIGSERIAL PRIMARY KEY,
    account_id BIGINT REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT,
    provider TEXT NOT NULL CHECK (provider IN ('mercadopago')),
    action TEXT NOT NULL CHECK (action IN (
        'create','validate','validation_failed','activate','deactivate',
        'change_attempt','credential_rotate','webhook_verify','operational_test'
    )),
    success BOOLEAN NOT NULL,
    actor_user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    request_id TEXT NOT NULL DEFAULT '',
    source_ip TEXT NOT NULL DEFAULT '',
    details_json JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(details_json) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_payment_provider_audit_account
    ON payment_provider_audit(account_id,created_at,id);
CREATE INDEX IF NOT EXISTS idx_payment_provider_audit_actor
    ON payment_provider_audit(actor_user_id,created_at,id);

ALTER TABLE sales
    ADD COLUMN IF NOT EXISTS provider_account_id BIGINT
    REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT;
ALTER TABLE bar_credit_topups
    ADD COLUMN IF NOT EXISTS provider_account_id BIGINT
    REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT;
ALTER TABLE bar_installment_payment_attempts
    ADD COLUMN IF NOT EXISTS provider_account_id BIGINT
    REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT;
ALTER TABLE sports_installment_payment_attempts
    ADD COLUMN IF NOT EXISTS provider_account_id BIGINT
    REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT;

CREATE INDEX IF NOT EXISTS idx_sales_provider_account
    ON sales(provider_account_id);
CREATE INDEX IF NOT EXISTS idx_bar_credit_topups_provider_account
    ON bar_credit_topups(provider_account_id);
CREATE INDEX IF NOT EXISTS idx_bar_installment_payment_attempts_provider_account
    ON bar_installment_payment_attempts(provider_account_id);
CREATE INDEX IF NOT EXISTS idx_sports_installment_payment_attempts_provider_account
    ON sports_installment_payment_attempts(provider_account_id);

-- These tables are server-private. No policy is intentionally created: RLS
-- therefore denies Supabase API roles while the table owner used by the
-- backend retains its normal PostgreSQL owner access.
ALTER TABLE payment_provider_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_provider_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_provider_audit ENABLE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE
    payment_provider_accounts,
    payment_provider_credentials,
    payment_provider_audit
FROM PUBLIC;
REVOKE ALL PRIVILEGES ON SEQUENCE
    payment_provider_accounts_id_seq,
    payment_provider_credentials_id_seq,
    payment_provider_audit_id_seq
FROM PUBLIC;

-- Plain PostgreSQL test instances may not define Supabase's API roles.
DO $payment_provider_private$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE '
            'payment_provider_accounts, payment_provider_credentials, '
            'payment_provider_audit FROM anon';
        EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE '
            'payment_provider_accounts_id_seq, payment_provider_credentials_id_seq, '
            'payment_provider_audit_id_seq FROM anon';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE '
            'payment_provider_accounts, payment_provider_credentials, '
            'payment_provider_audit FROM authenticated';
        EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE '
            'payment_provider_accounts_id_seq, payment_provider_credentials_id_seq, '
            'payment_provider_audit_id_seq FROM authenticated';
    END IF;
END
$payment_provider_private$;
