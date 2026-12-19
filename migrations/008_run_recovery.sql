-- Agent runs that were interrupted (process restart, lost connection) must reach a terminal status.
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz NOT NULL DEFAULT now();   -- last recorded activity
ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_status_check;
ALTER TABLE agent_runs ADD CONSTRAINT agent_runs_status_check
  CHECK (status IN ('running','completed','failed','max_steps','timeout','interrupted'));
CREATE INDEX IF NOT EXISTS agent_runs_running_idx ON agent_runs (heartbeat_at) WHERE status = 'running';
