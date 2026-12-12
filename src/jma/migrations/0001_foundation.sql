CREATE TABLE app_settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE worker_heartbeat(
  id INTEGER PRIMARY KEY CHECK (id = 1),
  beat_at TEXT NOT NULL,
  pid INTEGER NOT NULL
);
CREATE TABLE app_events(
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL DEFAULT (datetime('now')),
  kind TEXT NOT NULL,
  detail TEXT
)
