"""Local worker. Slice 0: heartbeat only; the refresh queue plugs into `tick` in slice 1."""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from . import db, services

log = logging.getLogger("jma.worker")


class Worker:
    def __init__(self, db_path: Path, poll_seconds: float, deps: services.Deps | None = None) -> None:
        self._deps = deps or services.Deps()
        self._db_path = db_path
        self._poll = poll_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="jma-worker", daemon=True)
        self._beat_thread = threading.Thread(target=self._beat_loop, name="jma-heartbeat",
                                             daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._beat_thread.start()

    def _beat_loop(self) -> None:
        # Separate thread: a long fetch+publish must not make /ready report a dead worker.
        conn = db.connect(self._db_path)
        try:
            while not self._stop.is_set():
                try:
                    self._beat(conn)
                except Exception:
                    log.exception("heartbeat failed")
                self._stop.wait(1.0)
        finally:
            conn.close()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in (self._thread, self._beat_thread):
            if t.is_alive():
                t.join(timeout)

    def _run(self) -> None:
        conn = db.connect(self._db_path)
        try:
            while not self._stop.is_set():
                try:
                    self.tick(conn)
                except Exception:
                    log.exception("worker tick failed; will retry")
                self._stop.wait(self._poll)
        finally:
            conn.close()

    def _beat(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO worker_heartbeat(id,beat_at,pid) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET beat_at=excluded.beat_at, pid=excluded.pid",
            (datetime.now(UTC).isoformat(), os.getpid()))

    def tick(self, conn: sqlite3.Connection) -> None:
        self._beat(conn)
        # Drain the queue: claim -> network (no transaction) -> publish (one transaction).
        while not self._stop.is_set():
            task = services.claim_next(conn, self._deps.now())
            if task is None:
                break
            services.process_task(conn, task, self._deps)
            self._beat(conn)
