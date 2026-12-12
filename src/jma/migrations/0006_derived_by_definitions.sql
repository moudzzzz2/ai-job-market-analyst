DROP TABLE job_locations;
DROP TABLE role_labels;
CREATE TABLE job_locations(
  id INTEGER PRIMARY KEY,
  version_id INTEGER NOT NULL REFERENCES posting_versions(id),
  defs TEXT NOT NULL,
  raw TEXT NOT NULL,
  kind TEXT NOT NULL,
  country TEXT
);
CREATE INDEX idx_job_locations_version ON job_locations(version_id, defs);
CREATE INDEX idx_job_locations_country ON job_locations(country, kind);
CREATE TABLE role_labels(
  version_id INTEGER NOT NULL REFERENCES posting_versions(id),
  defs TEXT NOT NULL,
  family TEXT NOT NULL,
  seniority TEXT NOT NULL,
  arrangement TEXT NOT NULL,
  confidence REAL NOT NULL,
  taxonomy_version TEXT NOT NULL,
  geo_version TEXT NOT NULL,
  PRIMARY KEY(version_id, defs)
) WITHOUT ROWID;
CREATE INDEX idx_role_labels_family ON role_labels(defs, family, seniority)
