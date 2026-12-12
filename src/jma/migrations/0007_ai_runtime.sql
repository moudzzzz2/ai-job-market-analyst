CREATE TABLE ai_settings(
  id INTEGER PRIMARY KEY CHECK(id=1),
  revision INTEGER NOT NULL DEFAULT 1,
  enabled INTEGER NOT NULL DEFAULT 0,
  daily_limit_micro INTEGER NOT NULL DEFAULT 0,
  timezone TEXT NOT NULL DEFAULT 'UTC',
  model_id TEXT,
  updated_at TEXT
);
INSERT INTO ai_settings(id) VALUES(1);
CREATE TABLE ai_models(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  prompt_umtok INTEGER,
  completion_umtok INTEGER,
  context_length INTEGER,
  structured INTEGER NOT NULL DEFAULT 0,
  tools INTEGER NOT NULL DEFAULT 0,
  fetched_at TEXT NOT NULL
);
CREATE TABLE ai_operations(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  idem_key TEXT NOT NULL UNIQUE,
  body_hash TEXT NOT NULL,
  status TEXT NOT NULL,
  snapshot_id INTEGER,
  question TEXT NOT NULL DEFAULT '',
  request TEXT NOT NULL,
  intent TEXT,
  max_calls INTEGER NOT NULL DEFAULT 8,
  clarification TEXT,
  result TEXT,
  error TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE ai_steps(
  operation_id INTEGER NOT NULL REFERENCES ai_operations(id),
  step_key TEXT NOT NULL,
  node TEXT NOT NULL,
  output TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(operation_id, step_key)
) WITHOUT ROWID;
CREATE TABLE ai_reservations(
  id INTEGER PRIMARY KEY,
  operation_id INTEGER REFERENCES ai_operations(id),
  step_key TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  day TEXT NOT NULL,
  model_id TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('reserved','dispatched','settled','unsent','unknown')),
  est_micro INTEGER NOT NULL,
  actual_micro INTEGER,
  provider_ref TEXT,
  note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(operation_id, step_key, attempt)
);
CREATE INDEX idx_reservations_day ON ai_reservations(day, state);
CREATE TABLE ai_events(
  id INTEGER PRIMARY KEY,
  operation_id INTEGER NOT NULL REFERENCES ai_operations(id),
  node TEXT NOT NULL,
  tool TEXT,
  model_id TEXT,
  tokens_in INTEGER,
  tokens_out INTEGER,
  cost_micro INTEGER,
  cost_status TEXT,
  elapsed_ms INTEGER,
  citations TEXT,
  at TEXT NOT NULL
);
CREATE INDEX idx_events_op ON ai_events(operation_id, id);
CREATE TABLE ai_suggestions(
  id INTEGER PRIMARY KEY,
  version_id INTEGER NOT NULL REFERENCES posting_versions(id),
  field TEXT NOT NULL,
  cache_key TEXT NOT NULL UNIQUE,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','accepted','rejected')),
  operation_id INTEGER,
  created_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE INDEX idx_suggestions_status ON ai_suggestions(status, field)
