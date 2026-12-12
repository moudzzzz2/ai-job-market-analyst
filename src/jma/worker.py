"""Local worker. Slice 0: heartbeat only; the refresh queue plugs into `tick` in slice 1."""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from . import db

log = logging.getLogger("jma.worker")


class Worker:
    def __init__(self, db_path: Path, poll_seconds: float) -> None:
        self._db_path = db_path
        self._poll = poll_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="jma-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def _run(self) -> None:
        conn = db.connect(self._db_path)
        try:
            while not self._stop.is_set():
                try:
                    self.tick(conn)
                except sqlite3.Error:
                    log.exception("worker tick failed; will retry")
                self._stop.wait(self._poll)
        finally:
            conn.close()

    def tick(self, conn: sqlite3.Connection) -> None:
        now = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO worker_heartbeat(id,beat_at,pid) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET beat_at=excluded.beat_at, pid=excluded.pid",
            (now, os.getpid()))
