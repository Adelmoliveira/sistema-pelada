-- Additive multi-profile assignments. users.role remains the legacy/default profile.
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    profile TEXT NOT NULL CHECK(profile IN ('manager','staff','client','infra','maintenance','display','football_manager')),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(user_id, profile)
);

CREATE INDEX IF NOT EXISTS idx_user_profiles_profile ON user_profiles(profile,user_id);

INSERT INTO user_profiles(user_id,profile)
SELECT id,role FROM users
ON CONFLICT(user_id,profile) DO NOTHING;

ALTER TABLE user_profiles ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE user_profiles FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN
        REVOKE ALL ON TABLE user_profiles FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN
        REVOKE ALL ON TABLE user_profiles FROM authenticated;
    END IF;
END $$;
