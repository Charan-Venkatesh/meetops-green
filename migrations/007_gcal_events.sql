-- Google Calendar events: when the organiser signed in with Calendar access, the worker creates/updates/deletes a real
-- event on their calendar and Google sends the invitations. gcal_synced_version = meetings.version last pushed.
ALTER TABLE meetings ADD COLUMN IF NOT EXISTS gcal_event_id text;
ALTER TABLE meetings ADD COLUMN IF NOT EXISTS gcal_synced_version int NOT NULL DEFAULT -1;
