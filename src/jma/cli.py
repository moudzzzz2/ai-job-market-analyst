"""Launcher: `jma start`. Single instance, loopback port fallback, clean shutdown."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import httpx
import uvicorn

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
    app = create_app(settings)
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="jma")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="start the app and open the browser")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=start)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
