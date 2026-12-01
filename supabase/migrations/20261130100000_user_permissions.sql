-- Fine-grained authorization for high-risk administration. This migration
-- deliberately grants no permission. Initial ownership is assigned through
-- the explicit, audited deployment procedure after choosing a real authority.
CREATE TABLE IF NOT EXISTS user_permissions (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    permission TEXT NOT NULL
        CHECK (permission IN ('payment_provider_accounts_admin')),
    granted_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id,permission)
);

CREATE INDEX IF NOT EXISTS idx_user_permissions_permission
    ON user_permissions(permission,user_id);

CREATE TABLE IF NOT EXISTS user_permission_audit (
    id BIGSERIAL PRIMARY KEY,
    permission TEXT NOT NULL
        CHECK (permission IN ('payment_provider_accounts_admin')),
    action TEXT NOT NULL CHECK (action IN ('bootstrap','transfer','recovery')),
    actor_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    target_user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    previous_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    deployment_reference TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_user_permission_audit_permission
    ON user_permission_audit(permission,created_at);
