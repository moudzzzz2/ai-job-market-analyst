"""SQLite connection policy and the migration runner."""
from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

BUSY_TIMEOUT_MS = 5000  # bounded write wait (PRD §10)


class SchemaTooNewError(RuntimeError):
    pass


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def fts5_available(conn: sqlite3.Connection) -> bool:
    # Read-only probe: no temp table, safe under concurrent callers.
    return conn.execute("SELECT 1 FROM pragma_module_list WHERE name='fts5'").fetchone() is not None


def _real() -> list[tuple[int, str, str]]:
    out = []
    for f in resources.files("jma.migrations").iterdir():
        name = f.name
        if name.endswith(".sql") and name[:4].isdigit():
            out.append((int(name[:4]), name, f.read_text()))
    return sorted(out)


def latest_version() -> int:
    return max(v for v, _, _ in _migrations())


def current_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations("
                 "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    return int(row[0] or 0)


def migrate(conn: sqlite3.Connection, db_path: Path, backup_dir: Path) -> list[int]:
    """Apply pending migrations. Pre-upgrade backup is taken when an existing DB has data.
    Each migration runs in one transaction; failure rolls back and leaves the prior schema."""
    if not fts5_available(conn):
        raise RuntimeError("SQLite build lacks FTS5; install a Python with FTS5 support")
    cur = current_version(conn)
    migrations = _migrations()
    newest = migrations[-1][0]
    if cur > newest:
        raise SchemaTooNewError(
            f"database schema v{cur} is newer than this release (v{newest}); "
            "run a newer release of the app")
    pending = [m for m in migrations if m[0] > cur]
    if not pending:
        return []
    if cur > 0:
        backup_dir.mkdir(parents=True, exist_ok=True)
        need = db_path.stat().st_size * 2 if db_path.exists() else 0
        free = shutil.disk_usage(backup_dir).free
        if free < need:  # refuse before changing anything
            raise OSError(f"Not enough free disk space for the pre-upgrade backup ({free // 1_000_000} MB free, "
                          f"{need // 1_000_000} MB needed). Free some space and start again; nothing was changed.")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        dest = backup_dir / f"pre-upgrade-v{cur}-{db_path.stem}-{stamp}.sqlite3"
        bk = sqlite3.connect(dest)
        with bk:
            conn.backup(bk)
        bk.close()
    applied = []
    for version, name, sql in pending:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in _split(sql):
                conn.execute(stmt)
            conn.execute("INSERT INTO schema_migrations VALUES (?,?,datetime('now'))",
                         (version, name))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        applied.append(version)
    return applied


def _split(sql: str) -> list[str]:
    """Split on semicolons that really end a statement (respects literals, comments, triggers)."""
    out: list[str] = []
    buf = ""
    for ch in sql:
        buf += ch
        if ch == ";" and sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def integrity_ok(conn: sqlite3.Connection) -> bool:
    return (conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            and not conn.execute("PRAGMA foreign_key_check").fetchall())


def _migrations() -> list[tuple[int, str, str]]:
    return _real()
