ALTER TABLE jobs ADD COLUMN merged_into INTEGER REFERENCES jobs(id);
ALTER TABLE boards ADD COLUMN region TEXT NOT NULL DEFAULT 'global';
ALTER TABLE source_postings ADD COLUMN canonical_url TEXT;
ALTER TABLE source_postings ADD COLUMN requisition_id TEXT;
ALTER TABLE posting_versions ADD COLUMN meta TEXT NOT NULL DEFAULT '{}';
UPDATE source_postings SET canonical_url = lower(url) WHERE url IS NOT NULL AND url != '';
CREATE INDEX idx_source_canonical_url ON source_postings(canonical_url);
CREATE INDEX idx_source_requisition ON source_postings(requisition_id);
CREATE TABLE merge_candidates(
  id INTEGER PRIMARY KEY,
  job_a INTEGER NOT NULL REFERENCES jobs(id),
  job_b INTEGER NOT NULL REFERENCES jobs(id),
  reason TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL,
  decided_at TEXT,
  UNIQUE(job_a, job_b)
);
CREATE TABLE job_merges(
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  action TEXT NOT NULL,
  source_posting_id INTEGER NOT NULL REFERENCES source_postings(id),
  from_job_id INTEGER,
  to_job_id INTEGER NOT NULL REFERENCES jobs(id),
  reason TEXT NOT NULL,
  actor TEXT NOT NULL
)
