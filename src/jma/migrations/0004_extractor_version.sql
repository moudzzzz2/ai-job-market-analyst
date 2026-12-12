ALTER TABLE posting_versions ADD COLUMN extractor_version TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_versions_extractor ON posting_versions(extractor_version);
CREATE INDEX idx_jobs_employer_title ON jobs(lower(employer), lower(title))
