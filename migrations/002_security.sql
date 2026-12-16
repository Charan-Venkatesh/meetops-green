-- Least-privilege roles. Passwords are substituted by the migrator from env.
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_rw') THEN
    CREATE ROLE app_rw LOGIN PASSWORD '%%RW_PW%%';
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_ro') THEN
    CREATE ROLE app_ro LOGIN PASSWORD '%%RO_PW%%';
  END IF;
END $$;

-- Per-user, column-limited views: the read-only role can ONLY see these.
-- app.user_id is set per transaction by the executor; unset => zero rows.
CREATE VIEW v_appointments AS
SELECT m.id, m.title, m.start_at, m.end_at, m.status, m.join_url, u.name AS organizer_name
FROM meetings m JOIN users u ON u.id = m.organizer_id
WHERE EXISTS (
  SELECT 1 FROM meeting_members mm
  WHERE mm.meeting_id = m.id
    AND mm.user_id = nullif(current_setting('app.user_id', true), '')::int
);

CREATE VIEW v_members AS
SELECT mm.meeting_id, u.name AS member_name, mm.role
FROM meeting_members mm JOIN users u ON u.id = mm.user_id
WHERE EXISTS (
  SELECT 1 FROM meeting_members me
  WHERE me.meeting_id = mm.meeting_id
    AND me.user_id = nullif(current_setting('app.user_id', true), '')::int
);

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, app_rw, app_ro;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO app_rw, app_ro;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_rw;
REVOKE ALL ON v_appointments, v_members FROM app_rw;       -- rw uses base tables
GRANT SELECT ON v_appointments, v_members TO app_ro;

ALTER ROLE app_ro SET default_transaction_read_only = on;
ALTER ROLE app_ro SET statement_timeout = '3s';
ALTER ROLE app_ro CONNECTION LIMIT 5;
ALTER ROLE app_rw CONNECTION LIMIT 30;
