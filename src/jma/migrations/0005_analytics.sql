CREATE TABLE job_locations(
  id INTEGER PRIMARY KEY,
  version_id INTEGER NOT NULL REFERENCES posting_versions(id),
  raw TEXT NOT NULL,
  kind TEXT NOT NULL,
  country TEXT
);
CREATE INDEX idx_job_locations_version ON job_locations(version_id);
CREATE INDEX idx_job_locations_country ON job_locations(country, kind);
CREATE TABLE role_labels(
  version_id INTEGER PRIMARY KEY REFERENCES posting_versions(id),
  family TEXT NOT NULL,
  seniority TEXT NOT NULL,
  arrangement TEXT NOT NULL,
  confidence REAL NOT NULL,
  taxonomy_version TEXT NOT NULL,
  geo_version TEXT NOT NULL
);
CREATE INDEX idx_role_labels_family ON role_labels(family, seniority);
CREATE TABLE job_overrides(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL REFERENCES jobs(id),
  field TEXT NOT NULL,
  value TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_job_overrides ON job_overrides(job_id, field, id);
CREATE TABLE snapshots(
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL,
  run_id INTEGER,
  content_id INTEGER NOT NULL,
  state_hash TEXT NOT NULL,
  override_seq INTEGER NOT NULL,
  versions TEXT NOT NULL,
  job_count INTEGER NOT NULL
);
CREATE INDEX idx_snapshots_hash ON snapshots(state_hash);
CREATE TABLE snapshot_jobs(
  snapshot_id INTEGER NOT NULL,
  job_id INTEGER NOT NULL,
  version_id INTEGER NOT NULL,
  boards TEXT NOT NULL,
  PRIMARY KEY(snapshot_id, job_id)
) WITHOUT ROWID;
CREATE TABLE snapshot_boards(
  snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
  board_id INTEGER NOT NULL,
  employer TEXT NOT NULL,
  provider TEXT NOT NULL,
  site TEXT NOT NULL,
  last_success_at TEXT,
  last_status TEXT,
  active_jobs INTEGER NOT NULL,
  PRIMARY KEY(snapshot_id, board_id)
) WITHOUT ROWID
