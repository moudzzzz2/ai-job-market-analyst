CREATE TABLE boards(
  id INTEGER PRIMARY KEY,
  provider TEXT NOT NULL,
  site TEXT NOT NULL,
  employer TEXT NOT NULL,
  hq_country TEXT,
  tags TEXT NOT NULL DEFAULT '[]',
  origin TEXT NOT NULL DEFAULT 'user',
  tracked INTEGER NOT NULL DEFAULT 1,
  added_at TEXT NOT NULL,
  last_attempt_at TEXT,
  last_success_at TEXT,
  last_status TEXT,
  last_error TEXT,
  UNIQUE(provider, site)
);
CREATE TABLE runs(
  id INTEGER PRIMARY KEY,
  status TEXT NOT NULL,
  board_key TEXT NOT NULL,
  idem_key TEXT UNIQUE,
  body_hash TEXT,
  created_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE TABLE board_runs(
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  board_id INTEGER NOT NULL REFERENCES boards(id),
  status TEXT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 0,
  lease_expires_at TEXT,
  started_at TEXT,
  finished_at TEXT,
  counts TEXT,
  error TEXT
);
CREATE INDEX idx_board_runs_queue ON board_runs(status, lease_expires_at);
CREATE INDEX idx_board_runs_run ON board_runs(run_id);
CREATE TABLE jobs(
  id INTEGER PRIMARY KEY,
  employer TEXT NOT NULL,
  title TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE source_postings(
  id INTEGER PRIMARY KEY,
  job_id INTEGER NOT NULL REFERENCES jobs(id),
  board_id INTEGER REFERENCES boards(id),
  provider TEXT NOT NULL,
  site TEXT NOT NULL,
  external_id TEXT NOT NULL,
  url TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  user_maintained INTEGER NOT NULL DEFAULT 0,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  UNIQUE(provider, site, external_id)
);
CREATE INDEX idx_source_postings_job ON source_postings(job_id);
CREATE INDEX idx_source_postings_board ON source_postings(board_id, active);
CREATE TABLE posting_versions(
  id INTEGER PRIMARY KEY,
  source_posting_id INTEGER NOT NULL REFERENCES source_postings(id),
  version_no INTEGER NOT NULL,
  title TEXT NOT NULL,
  employer TEXT NOT NULL,
  locations TEXT NOT NULL,
  text TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  published_at TEXT,
  fetched_at TEXT NOT NULL,
  is_current INTEGER NOT NULL DEFAULT 1,
  UNIQUE(source_posting_id, version_no)
);
CREATE INDEX idx_versions_current ON posting_versions(source_posting_id, is_current);
CREATE TABLE sections(
  id INTEGER PRIMARY KEY,
  version_id INTEGER NOT NULL REFERENCES posting_versions(id),
  ordinal INTEGER NOT NULL,
  heading TEXT NOT NULL,
  kind TEXT NOT NULL,
  start_off INTEGER NOT NULL,
  end_off INTEGER NOT NULL,
  text TEXT NOT NULL,
  UNIQUE(version_id, ordinal)
);
CREATE VIRTUAL TABLE sections_fts USING fts5(text, content='sections', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TABLE skills(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  category TEXT NOT NULL
);
CREATE TABLE skill_evidence(
  id INTEGER PRIMARY KEY,
  version_id INTEGER NOT NULL REFERENCES posting_versions(id),
  skill_id INTEGER NOT NULL REFERENCES skills(id),
  section_id INTEGER NOT NULL REFERENCES sections(id),
  level TEXT NOT NULL,
  match_start INTEGER NOT NULL,
  match_end INTEGER NOT NULL,
  quote_start INTEGER NOT NULL,
  quote_end INTEGER NOT NULL,
  quote TEXT NOT NULL,
  extractor_version TEXT NOT NULL
);
CREATE INDEX idx_evidence_skill ON skill_evidence(skill_id, version_id);
CREATE INDEX idx_evidence_version ON skill_evidence(version_id);
CREATE TABLE imports(
  operation_id TEXT PRIMARY KEY,
  body_hash TEXT NOT NULL,
  job_id INTEGER NOT NULL REFERENCES jobs(id),
  created_at TEXT NOT NULL
)
