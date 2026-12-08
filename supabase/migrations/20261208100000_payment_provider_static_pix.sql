CREATE TABLE IF NOT EXISTS payment_provider_static_pix (
 account_id BIGINT PRIMARY KEY REFERENCES payment_provider_accounts(id) ON DELETE RESTRICT,
 pix_key TEXT NOT NULL,
 merchant_name TEXT NOT NULL,
 merchant_city TEXT NOT NULL,
 updated_by BIGINT NOT NULL REFERENCES users(id),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE payment_provider_static_pix ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON payment_provider_static_pix FROM PUBLIC, anon, authenticated;
