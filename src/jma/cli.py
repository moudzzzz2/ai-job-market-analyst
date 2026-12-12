"""Launcher: `jma start`. Single instance, loopback port fallback, clean shutdown."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from . import db, ops
from .config import Settings


def bind_socket(host: str, preferred: int, tries: int = 20) -> socket.socket:
    """Bind once and hand the socket to uvicorn: no probe/bind race. SO_REUSEADDR only skips
    TIME_WAIT leftovers; a live listener on the port still makes bind fail."""
    for p in range(preferred, preferred + tries):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, p))
            s.listen(128)
            return s
        except OSError:
            s.close()
    raise SystemExit(f"No free loopback port in {preferred}-{preferred + tries - 1}. "
                     "Pass --port with a free port.")


def running_instance(lock: Path) -> dict[str, Any] | None:
    """Return live instance info, or None if the lock is absent/stale."""
    try:
        info = json.loads(lock.read_text())
        # Lock contents are untrusted input: loopback host and unprivileged port only.
        if info["host"] != "127.0.0.1" or not 1024 <= int(info["port"]) <= 65535:
            return None
        r = httpx.get(f"http://127.0.0.1:{int(info['port'])}/api/v1/health", timeout=2.0)
        body = r.json()
        # pid must match the lock so a squatter answering "ok" is not mistaken for us.
        if r.status_code == 200 and body.get("status") == "ok" and body.get("pid") == info["pid"]:
            return dict(info)
    except (OSError, ValueError, KeyError, httpx.HTTPError):
        pass
    return None


def default_frontend() -> Path | None:
    for c in (Path(__file__).parent / "web", Path(__file__).parents[2] / "frontend" / "dist"):
        if (c / "index.html").exists():
            return c
    return None


def _hold_lock(path: Path) -> int | None:
    """Exclusive process-lifetime lock; None if another process holds it."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd  # intentionally kept open until process exit


def _open_when_up(settings: Settings, url: str) -> None:
    for _ in range(100):
        try:
            if httpx.get(f"http://{settings.host}:{settings.port}/api/v1/health",
                         timeout=0.5).status_code == 200:
                webbrowser.open(url)
                return
        except httpx.HTTPError:
            time.sleep(0.1)


def start(args: argparse.Namespace) -> int:
    os.umask(0o077)  # data dir, DB, WAL, backups private to the user
    settings = Settings(port=args.port, frontend_dir=default_frontend())
    settings.ensure_dirs()
    lock_fd = _hold_lock(settings.data_dir / "instance.lock")
    existing = running_instance(settings.lock_path)
    if lock_fd is None and not existing:
        for _ in range(20):  # another launcher is mid-startup; wait for its server
            time.sleep(0.25)
            existing = running_instance(settings.lock_path)
            if existing:
                break
        else:
            print("Another instance is starting but not responding; try again shortly.")
            return 1
    if existing:
        url = f"http://{existing['host']}:{existing['port']}/"
        print(f"Already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
        return 0
    sock = bind_socket(settings.host, args.port)
    settings.port = sock.getsockname()[1]
    if settings.port != args.port:
        print(f"Port {args.port} is busy; using {settings.port}")
    from .app import create_app
    ops.setup_logging(settings.log_dir)
    try:
        app = create_app(settings)
    except db.SchemaTooNewError as e:
        print(f"{e}\nYour data is untouched at {settings.data_dir}. Install the newer release, or restore an "
              f"older backup with `jma restore <backup>`.")
        return 2
    except Exception as e:  # noqa: BLE001 - a failed upgrade or damaged file must point at recovery, not a traceback
        last = ops.latest_verified_backup(settings.backup_dir)
        print(f"Startup stopped: {ops.redact(str(e))}\nDatabase: {settings.db_path} (left as it was; keep it for diagnosis)\n"
              + (f"Last verified backup: {last}\nRecover with: jma restore {last}" if last
                 else "No verified backup found in " + str(settings.backup_dir)))
        return 3
    settings.lock_path.write_text(json.dumps(
        {"host": settings.host, "port": settings.port, "pid": os.getpid()}))
    url = f"http://{settings.host}:{settings.port}/"
    print(f"Job Market Analyst at {url}  (data: {settings.data_dir})")
    if settings.frontend_dir is None:
        print("Note: frontend build not found; run `make build` (API only).")
    if not args.no_browser:
        threading.Thread(target=_open_when_up, args=(settings, url), daemon=True).start()
    try:
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        server.run(sockets=[sock])
    finally:  # clean shutdown: SIGINT/SIGTERM make uvicorn return, lifespan stops the worker
        settings.lock_path.unlink(missing_ok=True)
    return 0


def _now() -> str:
    from datetime import UTC, datetime
    return datetime.now(UTC).isoformat()


def _lock_held(path: Path) -> bool:
    """A starting instance holds the flock before it writes instance.json, so the lock is the authority."""
    if not path.exists():
        return False
    fd = _hold_lock(path)
    if fd is None:
        return True
    os.close(fd)
    return False


def _settings() -> Settings:
    os.umask(0o077)
    s = Settings()
    s.ensure_dirs()
    return s


def backup_cmd(args: argparse.Namespace) -> int:
    s = _settings()
    if not s.db_path.exists():
        print(f"No database at {s.db_path}")
        return 1
    conn = db.connect(s.db_path)
    try:
        m, _ = ops.create_backup(conn, s.backup_dir, _now(), "cli")
    except ops.OpsError as e:
        print(e.message)
        return 1
    finally:
        conn.close()
    print(f"Backup written: {s.backup_dir / m['file']}\n  schema v{m['schema_version']}, {m['size_bytes']} bytes, sha256 {m['sha256'][:16]}...")
    return 0


def restore_cmd(args: argparse.Namespace) -> int:
    s = _settings()
    path = Path(args.backup).expanduser().resolve()
    try:
        if args.drill:
            r = ops.restore_drill(path, s.data_dir, _now())
            print(f"Restore drill passed: schema v{r['schema_version']}, counts {r['counts']}. The active data was not changed.")
            return 0
        r = ops.restore(path, s.data_dir, _now(), running_instance(s.lock_path) is not None or _lock_held(s.data_dir / "instance.lock"))
    except ops.OpsError as e:
        print(f"Restore refused: {e.message}\nThe active data was not changed.")
        return 1
    print(f"Restored. Schema v{r['schema_version']}, counts {r['counts']}.\nPrevious data kept at: {r['previous_dir']}\n"
          "Start the app with `jma start`. Re-enter your OpenRouter key in the environment: it is never stored.")
    return 0


def check_cmd(args: argparse.Namespace) -> int:
    s = _settings()
    if not s.db_path.exists():
        print(f"No database at {s.db_path}")
        return 1
    conn = db.connect(s.db_path)
    try:
        if args.rebuild:
            print(ops.rebuild_fts(conn))
        res = ops.check(conn)
    except (ops.OpsError, sqlite3.DatabaseError) as e:
        print(f"Check failed: {getattr(e, 'message', e)}")
        return 1
    finally:
        conn.close()
    print(json.dumps(res))
    return 0 if res["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="jma")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="start the app and open the browser")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=start)
    b = sub.add_parser("backup", help="write a consistent backup of the local database")
    b.set_defaults(fn=backup_cmd)
    r = sub.add_parser("restore", help="restore a backup (stop the app first); --drill only rehearses it")
    r.add_argument("backup")
    r.add_argument("--drill", action="store_true")
    r.set_defaults(fn=restore_cmd)
    c = sub.add_parser("check", help="integrity, foreign-key and search-index checks")
    c.add_argument("--rebuild", action="store_true", help="rebuild the search index from stored text first")
    c.set_defaults(fn=check_cmd)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
