-- Contact groups: a person names a set of their contacts and books / reschedules / cancels for the whole group.
CREATE TABLE IF NOT EXISTS contact_groups (
    id         serial PRIMARY KEY,
    owner_id   int  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name       text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS contact_groups_owner_name ON contact_groups(owner_id, lower(name));
CREATE TABLE IF NOT EXISTS contact_group_members (
    group_id int NOT NULL REFERENCES contact_groups(id) ON DELETE CASCADE,
    user_id  int NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (group_id, user_id)
);
GRANT SELECT, INSERT, UPDATE, DELETE ON contact_groups, contact_group_members TO app_rw;
GRANT USAGE, SELECT ON SEQUENCE contact_groups_id_seq TO app_rw;
