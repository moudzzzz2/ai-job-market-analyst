"""Operations: consistent backup, verified restore, integrity and index repair, diagnostics.

Everything here works on a SQLite file or an app-data directory, so the same code serves the CLI
(`jma backup|restore|check`) and the API. Restore never touches the active profile until a staged
copy has passed every check, and the previous directory is kept.
"""
from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__, db
from .config import Settings

FORMAT = 1
COUNT_TABLES = ("jobs", "posting_versions", "study_tasks", "ai_operations", "snapshots", "boards")


class OpsError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _stamp(now: str) -> str:
    return re.sub(r"[^0-9]", "", now)[:20]


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _ro(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    c.row_factory = sqlite3.Row
    return c


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in COUNT_TABLES if t in have}  # fixed names


def require_space(directory: Path, need: int) -> None:
    free = shutil.disk_usage(directory).free
    if free < need * 2:  # a copy plus headroom
        raise OpsError("disk_full", f"Not enough free disk space ({free // 1_000_000} MB free, "
                       f"about {need * 2 // 1_000_000} MB needed)", 507)


# ------------------------------------------------------------------ integrity and derived indexes

def fts_consistent(conn: sqlite3.Connection, deep: bool = True) -> bool:
    """The section FTS index must agree with the canonical section text. `deep` also runs FTS5's own
    integrity-check, which takes the write lock; the light form only compares row counts."""
    try:
        n = conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
        m = conn.execute("SELECT COUNT(*) FROM sections_fts_docsize").fetchone()[0]
        if n != m:
            return False
        if deep:
            conn.execute("INSERT INTO sections_fts(sections_fts, rank) VALUES('integrity-check', 1)")
    except sqlite3.DatabaseError:
        return False
    return True


def check(conn: sqlite3.Connection, deep: bool = True) -> dict[str, Any]:
    """`deep=False` (status screen) uses quick_check and no write lock; `jma check` and restores go deep."""
    try:
        integrity = conn.execute("PRAGMA integrity_check" if deep else "PRAGMA quick_check").fetchone()[0] == "ok"
        fk = not conn.execute("PRAGMA foreign_key_check").fetchall()
    except sqlite3.DatabaseError:
        integrity, fk = False, False
    fts = fts_consistent(conn, deep)
    return {"ok": integrity and fk and fts, "integrity": integrity, "foreign_keys": fk, "fts": fts,
            "schema_version": db.current_version(conn)}


def rebuild_fts(conn: sqlite3.Connection) -> dict[str, Any]:
    """Rebuild the derived index from canonical section text, in one transaction, then verify."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO sections_fts(sections_fts) VALUES('rebuild')")
        if not fts_consistent(conn):
            raise OpsError("rebuild_failed", "The index still disagrees with the stored text")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"rebuilt": True, "sections": conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0]}


# ------------------------------------------------------------------ backup

def _manifests(backup_dir: Path) -> list[dict[str, Any]]:
    out = []
    for p in sorted(backup_dir.glob("jma-backup-*.manifest.json")):
        try:
            m = json.loads(p.read_text())
            m["file"] = p.name.replace(".manifest.json", ".sqlite3")
            out.append(m)
        except (OSError, ValueError):
            continue
    return out


def list_backups(backup_dir: Path) -> list[dict[str, Any]]:
    return sorted(_manifests(backup_dir), key=lambda m: m["created_at"], reverse=True)


def create_backup(conn: sqlite3.Connection, backup_dir: Path, now: str, kind: str = "manual",
                  operation_id: str | None = None) -> tuple[dict[str, Any], bool]:
    """SQLite's online backup into a private file plus a manifest. Retrying one operation id
    returns the original backup instead of making another."""
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if operation_id:
        for m in _manifests(backup_dir):
            if m.get("operation_id") == operation_id and (backup_dir / m["file"]).exists():
                return m, False
    src = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    require_space(backup_dir, src.stat().st_size)
    name = f"jma-backup-{_stamp(now)}-{os.urandom(3).hex()}"
    part, final = backup_dir / f"{name}.sqlite3.partial", backup_dir / f"{name}.sqlite3"
    dest = sqlite3.connect(part)
    try:
        with dest:
            conn.backup(dest)
        dest.execute("PRAGMA journal_mode=DELETE")  # one self-contained file
    finally:
        dest.close()
    chk = _ro(part)
    try:
        if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise OpsError("backup_corrupt", "The new backup failed its integrity check; it was discarded")
        counts, schema = table_counts(chk), db.current_version(chk)
    finally:
        chk.close()
    os.replace(part, final)
    manifest = {"format": FORMAT, "app_version": __version__, "schema_version": schema, "created_at": now,
                "kind": kind, "sha256": _sha(final), "size_bytes": final.stat().st_size, "counts": counts,
                "operation_id": operation_id}
    mpath = backup_dir / f"{name}.manifest.json"
    tmp = mpath.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1))
    os.replace(tmp, mpath)
    return {**manifest, "file": final.name}, True


def verify_backup(db_file: Path, manifest_file: Path | None = None) -> dict[str, Any]:
    """Every check a restore depends on, reported one by one."""
    checks: dict[str, bool] = {}
    problems: list[str] = []
    manifest: dict[str, Any] = {}
    mf = manifest_file or db_file.with_name(db_file.name.replace(".sqlite3", ".manifest.json"))
    try:
        manifest = json.loads(mf.read_text())
        checks["manifest"] = manifest.get("format") == FORMAT
    except (OSError, ValueError):
        checks["manifest"] = False
    if not checks["manifest"]:
        problems.append("Manifest missing or unreadable")
    if not db_file.is_file():
        return {"ok": False, "checks": checks, "problems": [f"No such backup file: {db_file.name}"], "manifest": manifest}
    checks["checksum"] = bool(manifest) and _sha(db_file) == manifest.get("sha256")
    if not checks["checksum"]:
        problems.append("File does not match its recorded checksum")
    with tempfile.TemporaryDirectory(prefix="jma-verify-") as tmp:  # the index check writes, so it runs on a copy
        copy = Path(tmp) / "verify.sqlite3"
        shutil.copy2(db_file, copy)
        try:
            c = db.connect(copy)
        except sqlite3.Error as e:
            return {"ok": False, "checks": checks, "problems": [*problems, f"Cannot open the file: {e}"], "manifest": manifest}
        try:
            c.execute("PRAGMA trusted_schema=OFF")
            return _verify_open(c, checks, problems, manifest)
        except (sqlite3.Error, ValueError, KeyError, TypeError) as e:  # a damaged or hostile file is a failed check, not a crash
            return {"ok": False, "checks": checks, "problems": [*problems, f"Backup could not be read: {type(e).__name__}"], "manifest": manifest}
        finally:
            c.close()


_REF: set[tuple[str, str]] | None = None


def _schema_objects(c: sqlite3.Connection) -> set[tuple[str, str]]:
    return {(r[0], r[1]) for r in c.execute("SELECT type, name FROM sqlite_master WHERE type IN ('trigger','view')")}


def _reference_objects() -> set[tuple[str, str]]:
    """Triggers and views this release creates, learned by migrating an empty database once."""
    global _REF
    if _REF is None:
        with tempfile.TemporaryDirectory(prefix="jma-ref-") as tmp:
            p = Path(tmp) / "ref.sqlite3"
            c = db.connect(p)
            try:
                db.migrate(c, p, Path(tmp) / "b")
                _REF = _schema_objects(c)
            finally:
                c.close()
    return _REF


def _verify_open(c: sqlite3.Connection, checks: dict[str, bool], problems: list[str], manifest: dict[str, Any]) -> dict[str, Any]:
    has_ver = c.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
    ver = db.current_version(c) if has_ver else 0
    checks["schema"] = 0 < ver <= db.latest_version()
    if not checks["schema"]:
        problems.append(f"Schema v{ver} is newer than this release (v{db.latest_version()}) or unknown")
    else:
        res = check(c)
        extra = _schema_objects(c) - _reference_objects()  # a restored file may not add triggers or views of its own
        checks["schema_objects"] = not extra
        checks.update(integrity=res["integrity"], foreign_keys=res["foreign_keys"], fts=res["fts"])
        tasks = c.execute("SELECT quotes FROM study_tasks").fetchall() if ver >= 8 else []
        try:
            ids = {int(q["version_id"]) for t in tasks for q in json.loads(t[0])}
        except (ValueError, KeyError, TypeError):
            ids = set()
            checks["saved_evidence"] = False
        have = {r[0] for r in c.execute(
            f"SELECT id FROM posting_versions WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))} if ids else set()
        checks["saved_evidence"] = checks.get("saved_evidence", True) and ids <= have
        checks["saved_tasks"] = len(tasks) == manifest.get("counts", {}).get("study_tasks", len(tasks))
        checks["answers_pinned"] = ver < 7 or not c.execute(
            "SELECT 1 FROM ai_operations o WHERE o.snapshot_id IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM snapshots s WHERE s.id=o.snapshot_id) LIMIT 1").fetchone()
        problems += [f"Failed check: {k}" for k, v in checks.items()
                     if not v and k not in ("manifest", "checksum", "schema")]
    return {"ok": all(checks.values()), "checks": checks, "problems": problems, "manifest": manifest}


# ------------------------------------------------------------------ restore

def _log_line(path: Path, entry: dict[str, Any]) -> None:
    with path.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def last_drill(data_dir: Path) -> dict[str, Any] | None:
    p = data_dir / "restore-log.jsonl"
    try:
        lines = [ln for ln in p.read_text().splitlines() if ln.strip()]
        return dict(json.loads(lines[-1])) if lines else None
    except (OSError, ValueError):
        return None


def _stage(backup_db: Path, staging: Path, now: str) -> dict[str, Any]:
    """Copy into a fresh directory, bring the schema up to date there, and verify it launches."""
    rep = verify_backup(backup_db)
    if not rep["ok"]:
        raise OpsError("restore_rejected", "; ".join(rep["problems"]) or "The backup failed verification")
    require_space(staging, backup_db.stat().st_size)
    (staging / "logs").mkdir(mode=0o700, exist_ok=True)
    (staging / "backups").mkdir(mode=0o700, exist_ok=True)
    target = staging / "jma.sqlite3"
    shutil.copy2(backup_db, target)
    conn = db.connect(target)
    try:
        applied = db.migrate(conn, target, staging / "backups")  # an older backup is upgraded in staging only
        res = check(conn)
        ready = res["ok"] and db.current_version(conn) == db.latest_version() and db.fts5_available(conn)
        counts = table_counts(conn)
    finally:
        conn.close()
    if not ready:
        raise OpsError("restore_failed_checks", "The restored copy did not pass launch checks")
    return {"upgraded_through": applied, "counts": counts, "schema_version": db.latest_version(),
            "backup": rep["manifest"], "at": now}


def restore_drill(backup_db: Path, data_dir: Path, now: str) -> dict[str, Any]:
    """Restore into a throwaway directory, check it, record the outcome. The active data is not touched."""
    with tempfile.TemporaryDirectory(prefix="jma-drill-", dir=data_dir) as tmp:
        try:
            out = {"ok": True, "kind": "drill", **_stage(backup_db, Path(tmp), now)}
        except OpsError as e:
            out = {"ok": False, "kind": "drill", "error": e.message, "at": now, "backup": backup_db.name}
    keep = ("ok", "kind", "at", "error", "counts")
    _log_line(data_dir / "restore-log.jsonl", {**{k: v for k, v in out.items() if k in keep}, "backup": backup_db.name})
    if not out["ok"]:
        raise OpsError("restore_rejected", str(out["error"]))
    return out


def restore(backup_db: Path, data_dir: Path, now: str, instance_running: bool) -> dict[str, Any]:
    """Replace the active app-data directory with a verified copy of a backup. The previous
    directory is kept beside it so nothing is lost; any failure leaves the active profile as it was."""
    if instance_running:
        raise OpsError("instance_running", "Stop the running app before restoring (press Ctrl-C in its terminal)")
    staging = Path(tempfile.mkdtemp(prefix=f"{data_dir.name}.restore-", dir=data_dir.parent))
    try:
        info = _stage(backup_db, staging, now)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    previous = data_dir.with_name(f"{data_dir.name}.previous-{_stamp(now)}")
    moved = False
    try:
        if data_dir.exists():
            os.rename(data_dir, previous)
            moved = True
            if (previous / "backups").is_dir():  # carry the backup history forward
                shutil.copytree(previous / "backups", staging / "backups", dirs_exist_ok=True)
        os.rename(staging, data_dir)
    except BaseException:
        if moved and not data_dir.exists():
            os.rename(previous, data_dir)  # put the old profile back
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _log_line(data_dir / "restore-log.jsonl", {"ok": True, "kind": "restore", "at": now, "backup": backup_db.name,
                                                "counts": info["counts"]})
    return {**info, "previous_dir": str(previous) if moved else None, "data_dir": str(data_dir)}


def latest_verified_backup(backup_dir: Path) -> Path | None:
    for m in list_backups(backup_dir):
        p: Path = backup_dir / str(m["file"])
        if p.exists() and verify_backup(p)["ok"]:
            return p
    return None


# ------------------------------------------------------------------ logging and diagnostics

_SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]{8,}|x-jma-token\W+[A-Za-z0-9_\-]{8,}"
                     r"|OPENROUTER_API_KEY\s*=\s*[^\s,\"']+|Authorization\W+\S+(\s+\S+)?|api[_-]?key\W+[A-Za-z0-9._\-]{8,})", re.IGNORECASE)


def redact(text: str) -> str:
    out = _SECRET.sub("[redacted]", text)
    home = str(Path.home())
    return out.replace(home, "~") if home and home != "/" else out


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:  # the whole line, so tracebacks are covered too
        return redact(super().format(record))


def setup_logging(log_dir: Path) -> None:
    """Rotating local log (5 files of 1 MB), keys and home paths redacted, never posting text."""
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = logging.getLogger("jma")
    root.setLevel(logging.INFO)
    if any(isinstance(x, logging.handlers.RotatingFileHandler) for x in root.handlers):
        return
    h = logging.handlers.RotatingFileHandler(log_dir / "jma.log", maxBytes=1_000_000, backupCount=5)
    h.setFormatter(_RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(h)


def diagnostics(conn: sqlite3.Connection, settings: Settings, now: str, deep: bool = False) -> dict[str, Any]:
    beat = conn.execute("SELECT beat_at FROM worker_heartbeat WHERE id=1").fetchone()
    age = (datetime.fromisoformat(now) - datetime.fromisoformat(beat[0])).total_seconds() if beat else None
    t0 = time.perf_counter()
    conn.execute("SELECT rowid FROM sections_fts WHERE sections_fts MATCH 'python' LIMIT 10").fetchall()
    retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
    lat = [dict(r) for r in conn.execute(
        "SELECT node, COUNT(*) calls, CAST(AVG(elapsed_ms) AS INTEGER) avg_ms, MAX(elapsed_ms) max_ms "
        "FROM ai_events WHERE model_id IS NOT NULL GROUP BY node")]
    from . import ai_ledger  # local import: the AI modules stay out of the refresh path
    return {
        "app_version": __version__, "schema_version": db.current_version(conn), "latest_schema": db.latest_version(),
        "sqlite_version": sqlite3.sqlite_version, "fts5": db.fts5_available(conn), "now": now,
        "worker": {"enabled": settings.worker_enabled, "heartbeat_age_s": None if age is None else round(age, 1)},
        "queue": {k: int(v) for k, v in conn.execute("SELECT status, COUNT(*) FROM board_runs GROUP BY status")},
        "boards": [dict(r) for r in conn.execute(
            "SELECT employer, provider, last_status, last_success_at, last_attempt_at FROM boards ORDER BY employer")],
        "counts": table_counts(conn), "database_bytes": settings.db_path.stat().st_size,
        "retrieval_ms": retrieval_ms, "agent_latency": lat,
        "unresolved_charges": len(ai_ledger.unresolved(conn)),
        "integrity": check(conn, deep), "last_backup": next(iter(list_backups(settings.backup_dir)), None),
        "last_restore_drill": last_drill(settings.data_dir),
    }


def export_diagnostics(conn: sqlite3.Connection, settings: Settings, now: str) -> Path:
    """A user-initiated, redacted bundle: counts, versions and log tail. No posting text, no keys."""
    d = diagnostics(conn, settings, now)
    d["openrouter_key_present"] = bool(os.environ.get("OPENROUTER_API_KEY"))  # never the value
    tail = ""
    log = settings.log_dir / "jma.log"
    if log.exists():
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-200:])
    out_dir = settings.data_dir / "diagnostics"
    out_dir.mkdir(mode=0o700, exist_ok=True)
    path = out_dir / f"jma-diagnostics-{_stamp(now)}.json"
    path.write_text(redact(json.dumps({"diagnostics": d, "log_tail": redact(tail)}, indent=1, default=str)))
    return path
