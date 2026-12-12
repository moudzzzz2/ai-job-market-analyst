# Slice 6 evidence: backup, restore, upgrade safety, diagnostics

Date: 2026-12-12. Labels: **live** = the real 5,726-listing dataset (a copy), real commands; **fixture** = synthetic data in pytest; **unverified** = not run.

## What exists
- `jma backup`, `jma restore <file> [--drill]`, `jma check [--rebuild]`, and API `POST /backup`, `GET /backups`, `GET /diagnostics`, `POST /diagnostics/export`, `POST /maintenance/rebuild-index`. Restore is CLI-only because it needs the app stopped; Settings shows the exact command.
- A backup is SQLite's online backup written to a `.partial` file, integrity-checked, atomically renamed, with a manifest (format, app and schema version, sha256, size, row counts, operation id). A retry with the same operation id returns the same backup.
- `verify_backup` runs on a throwaway copy: manifest, checksum, schema known (a newer one is refused), integrity, foreign keys, search-index agreement, saved-task evidence versions exist, saved-task count equals the manifest, answers point at existing snapshots.
- Restore stages into a sibling directory, upgrades an older schema there, re-verifies launch readiness, then renames. The previous directory is kept as `<data>.previous-<stamp>`, `backups/` carries over, and any failure before the switch deletes staging and leaves the active profile untouched.
- Startup: search index checked against stored text and rebuilt in one transaction if it disagrees (logged in `app_events`); the worker does not start on a database that failed integrity. A newer schema exits 2 with instructions and untouched data; any other startup failure exits 3 naming the database, the last verified backup and the restore command, and leaves the file as it was. Upgrade refuses before changing anything when free disk space is under twice the database size.
- Rotating log (5 x 1 MB) with key/bearer/token/home-path redaction. Redacted diagnostics export is user-initiated and holds counts, versions, queue, board status, latency and a log tail; no posting text, no key.
- Settings: Backup (create, list, last verified, restore commands, last rehearsal) and Status (health, counts, size, measured retrieval time, worker heartbeat, queue, agent latency, per-board last success, export, rebuild).

## Gates
| Gate | Result | Label |
|---|---|---|
| `jma check` on a copy of the real dataset (5,726 listings, 241 MB): integrity, foreign keys, index | ok, 2.5 s | live |
| `jma backup` of it | 1.6 s, schema v8, checksum recorded | live |
| `jma restore --drill` of that backup into a temp dir | passed, counts match (5,726 jobs, 11,452 versions, 3 snapshots, 15 boards), 3.8 s, active data unchanged | live |
| `jma restore` of it over the data dir | ok, 4.5 s, previous dir kept, `jma check` ok after | live |
| Upgrade drill: the real v4 pre-upgrade backup (5,726 jobs) opened by `jma start` | migrated v4 to v8, ready true, integrity ok, a new pre-upgrade backup written, 3.7 s | live |
| Backup taken while another thread writes continuously: three backups all verify | pass | fixture |
| Round trip: saved question, saved task and its quotes, FTS search, snapshot pinning identical after restore through a freshly started app | pass | fixture |
| Corrupt backup byte, newer-schema backup, running instance: restore refused, active profile unchanged, no leftovers | pass | fixture |
| Older-schema backup (v6) restored: upgraded in staging through v7 and v8 | pass | fixture |
| Injected failing migration: rolled back, data kept, pre-upgrade backup exists | pass | fixture |
| Newer schema and failed startup: exit codes 2 and 3 with recovery text | pass | fixture |
| Damaged FTS index detected and rebuilt at startup | pass | fixture |
| Hostile backup with an added trigger, garbage file, missing file, held instance lock: refused | pass | fixture |
| Disk full refuses before writing | pass | fixture |
| No key or posting text in diagnostics export, log, or backup | pass | fixture |
| Settings screens for Backup and Status in a browser | built, typechecked | unverified in a browser |
| Interrupted write (process killed mid-backup) | `.partial` never renamed; not killed in a real process | unverified |
| Backup scheduled automatically | **not built**: only pre-upgrade and manual | not claimed |

## Review findings fixed (code and security reviewers)
Restore now also refuses when the `instance.lock` flock is held (a starting instance had not yet written `instance.json`); status screen uses a light, non-writing check and the full check runs only on request; startup rebuilds the index only after the integrity check passes and never crashes on a damaged table; log tracebacks and Authorization/api-key shapes are redacted; a backup that adds triggers or views, has malformed saved quotes, is not a database or does not exist is a failed check or a plain refusal, not a traceback; `check` and `backup` on a fresh install say so; a retried backup id whose file was deleted makes a new backup.

## Not claimed
- Restore does not run from the UI by design; there is no in-app undo besides the kept previous directory.
- Backups are not encrypted; they sit in the owner-only data directory.
- The OpenRouter key is never stored, so a restore needs no key step beyond the environment.
