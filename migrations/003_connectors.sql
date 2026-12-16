-- Per-user third-party connectors (Gmail sign-in). Refresh tokens are stored ENCRYPTED (Fernet) by the app.
CREATE TABLE user_connectors (
  user_id        int NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  provider       text NOT NULL CHECK (provider IN ('google')),
  account_email  text NOT NULL,
  refresh_token_enc text NOT NULL,
  scopes         text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, provider)
);
GRANT SELECT, INSERT, UPDATE, DELETE ON user_connectors TO app_rw;
