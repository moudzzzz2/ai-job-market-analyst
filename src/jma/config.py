"""Typed configuration. One place decides the app-data path and server defaults."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

from pydantic import BaseModel, Field


def default_data_dir() -> Path:
    override = os.environ.get("JMA_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Application Support" / "JobMarketAnalyst"


class Settings(BaseModel):
    data_dir: Path = Field(default_factory=default_data_dir)
    host: str = "127.0.0.1"  # loopback only; never configurable to a public interface
    port: int = 8765
    frontend_dir: Path | None = None
    # Per-launch token for state-changing requests (PRD §14).
    launch_token: str = Field(default_factory=lambda: secrets.token_urlsafe(24))
    worker_enabled: bool = True
    worker_poll_seconds: float = 1.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jma.sqlite3"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "instance.json"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.log_dir, self.backup_dir):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            d.chmod(0o700)
