CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE users (
  id          serial PRIMARY KEY,
  name        text NOT NULL,
  email       text NOT NULL UNIQUE,
  timezone    text NOT NULL DEFAULT 'UTC',
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- Scoped bearer tokens. Only the SHA-256 hash is stored.
CREATE TABLE api_tokens (
  token_hash  text PRIMARY KEY,
  user_id     int NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  scopes      text[] NOT NULL,
  label       text,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE meetings (
  id            serial PRIMARY KEY,
  title         text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
  organizer_id  int NOT NULL REFERENCES users(id),
  start_at      timestamptz NOT NULL,
  end_at        timestamptz NOT NULL,
  status        text NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','cancelled')),
  join_url      text NOT NULL,
  cancel_reason text,
  version       int NOT NULL DEFAULT 0,          -- optimistic lock + iCalendar SEQUENCE
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  CHECK (end_at > start_at)
);
CREATE INDEX meetings_start_idx ON meetings (start_at);

CREATE TABLE meeting_members (
  meeting_id  int NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
  user_id     int NOT NULL REFERENCES users(id),
  role        text NOT NULL DEFAULT 'attendee' CHECK (role IN ('organizer','attendee')),
  added_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meeting_id, user_id)
);

-- THE double-booking guard. A user can never hold two overlapping slots, even under
-- concurrent transactions. '[)' ranges allow back-to-back meetings.
CREATE TABLE member_slots (
  user_id     int NOT NULL REFERENCES users(id),
  meeting_id  int NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
  slot        tstzrange NOT NULL,
  PRIMARY KEY (user_id, meeting_id),
  CONSTRAINT no_double_booking EXCLUDE USING gist (user_id WITH =, slot WITH &&)
);

CREATE TABLE idempotency_keys (
  user_id       int NOT NULL REFERENCES users(id),
  key           text NOT NULL,
  request_hash  text NOT NULL,
  response      jsonb,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, key)
);

-- Transactional outbox: written in the SAME transaction as the booking.
CREATE TABLE notification_outbox (
  id              bigserial PRIMARY KEY,
  meeting_id      int NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
  recipient_email text NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('invite','update','cancel')),
  ics_sequence    int NOT NULL,
  status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed')),
  attempts        int NOT NULL DEFAULT 0,
  last_error      text,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  created_at      timestamptz NOT NULL DEFAULT now(),
  sent_at         timestamptz
);
CREATE INDEX outbox_pending_idx ON notification_outbox (next_attempt_at) WHERE status = 'pending';

-- ---------- agent memory + audit ----------
CREATE TABLE conversations (
  id          uuid PRIMARY KEY,
  user_id     int NOT NULL REFERENCES users(id),
  state       jsonb NOT NULL DEFAULT '{}',      -- last_meeting_id, mentioned entities, ...
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE messages (
  id               bigserial PRIMARY KEY,
  conversation_id  uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role             text NOT NULL CHECK (role IN ('user','assistant')),
  content          text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_conv_idx ON messages (conversation_id, id);

CREATE TABLE agent_runs (
  id               uuid PRIMARY KEY,
  conversation_id  uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  user_id          int NOT NULL REFERENCES users(id),
  user_message     text NOT NULL,
  final_answer     text,
  status           text NOT NULL DEFAULT 'running' CHECK (status IN ('running','completed','failed','max_steps','timeout')),
  model            text,
  steps_used       int NOT NULL DEFAULT 0,
  latency_ms       int,
  created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE agent_steps (
  id          bigserial PRIMARY KEY,
  run_id      uuid NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
  step_no     int NOT NULL,
  kind        text NOT NULL CHECK (kind IN ('decision','tool_call','tool_result','error','final')),
  tool_name   text,
  arguments   jsonb,
  result      jsonb,
  summary     text,                    -- one-line structured decision summary (not raw chain-of-thought)
  is_error    boolean NOT NULL DEFAULT false,
  duration_ms int,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX agent_steps_run_idx ON agent_steps (run_id, id);

CREATE TABLE audit_log (
  id            bigserial PRIMARY KEY,
  actor_user_id int REFERENCES users(id),
  action        text NOT NULL,          -- e.g. appointment.book, sql.query, auth.denied
  decision      text NOT NULL CHECK (decision IN ('allowed','denied','blocked','error')),
  detail        jsonb NOT NULL DEFAULT '{}',
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_actor_idx ON audit_log (actor_user_id, id DESC);
