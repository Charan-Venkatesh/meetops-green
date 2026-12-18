-- Google sign-in: people who sign in themselves are "self registered". They are NOT in the shared directory;
-- they appear to someone only after that person adds them by email (user_links).
ALTER TABLE users ADD COLUMN IF NOT EXISTS self_registered boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS user_links (
    owner_id int NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    user_id  int NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, user_id)
);
ALTER TABLE user_connectors DROP CONSTRAINT IF EXISTS user_connectors_provider_check;
ALTER TABLE user_connectors ADD CONSTRAINT user_connectors_provider_check CHECK (provider IN ('google','google_login'));
GRANT SELECT, INSERT, UPDATE, DELETE ON user_links TO app_rw;
