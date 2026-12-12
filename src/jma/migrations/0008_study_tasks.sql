CREATE TABLE study_tasks(
  id INTEGER PRIMARY KEY,
  operation_id INTEGER NOT NULL REFERENCES ai_operations(id),
  action_index INTEGER NOT NULL,
  snapshot_id INTEGER NOT NULL,
  skill TEXT NOT NULL,
  exercise TEXT NOT NULL,
  completion_test TEXT NOT NULL,
  label TEXT NOT NULL,
  question TEXT NOT NULL,
  filters TEXT NOT NULL,
  facts TEXT NOT NULL,
  quotes TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'todo' CHECK(status IN ('todo','doing','done')),
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(operation_id, action_index)
);
