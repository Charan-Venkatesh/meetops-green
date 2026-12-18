-- Contacts: a person can add up to 20 invitees (users without a login token) by name + email.
ALTER TABLE users ADD COLUMN IF NOT EXISTS created_by int REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS users_created_by_idx ON users(created_by);
ALTER TABLE users ADD COLUMN IF NOT EXISTS removed_at timestamptz;   -- removed contacts are hidden, history is kept
