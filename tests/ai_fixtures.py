"""Scripted provider adapter: drives the real gateway, ledger and graph with no network."""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from jma import ai_ledger
from jma.ai_gateway import ProviderError, ProviderRequest, ProviderResult

NOW = "2026-12-12T10:00:00+00:00"
MODEL = "test/model-1"


def reply(obj: BaseModel | dict[str, Any] | str, cost: int | None = 2000, tin: int = 400,
          tout: int = 120) -> ProviderResult:
    body = obj if isinstance(obj, str) else json.dumps(obj.model_dump() if isinstance(obj, BaseModel) else obj)
    return ProviderResult(body, tin, tout, cost, "gen-test")


class ScriptedProvider:
    """Responses are queued per output-schema name, so the test states what each agent says."""

    def __init__(self, script: dict[str, list[Any]] | None = None, key: bool = True) -> None:
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.requests: list[ProviderRequest] = []
        self.key = key
        self.lock = threading.Lock()
        self.gate: Callable[[ProviderRequest], None] | None = None

    def available(self) -> bool:
        return self.key

    def complete(self, req: ProviderRequest) -> ProviderResult:
        with self.lock:
            self.requests.append(req)
            queue = self.script.get(req.schema_name)
            if not queue:
                raise AssertionError(f"unscripted call to {req.schema_name}")
            step = queue.pop(0)
        if self.gate:
            self.gate(req)
        if isinstance(step, Exception):
            raise step
        return step(req) if callable(step) else step

    def names(self) -> list[str]:
        return [r.schema_name for r in self.requests]


def enable_ai(conn, limit_micro: int = 5_000_000, prompt_umtok: int = 2_000_000,
              completion_umtok: int = 8_000_000, structured: int = 1) -> None:
    conn.execute("INSERT OR REPLACE INTO ai_models VALUES(?,?,?,?,?,?,?,?)",
                 (MODEL, "Test model", prompt_umtok, completion_umtok, 100000, structured, 1, NOW))
    ai_ledger.update_settings(conn, ai_ledger.get_settings(conn)["revision"],
                              {"enabled": True, "daily_limit_micro": limit_micro, "model_id": MODEL}, NOW)


__all__ = ["MODEL", "NOW", "ProviderError", "ScriptedProvider", "enable_ai", "reply"]


CATALOG = {"data": [
    {"id": MODEL, "name": "Test model", "pricing": {"prompt": "0.000002", "completion": "0.000008"},
     "supported_parameters": ["structured_outputs", "tools"], "context_length": 100000},
    {"id": "free/auto", "name": "Auto", "pricing": {"prompt": "-1", "completion": "-1"}, "supported_parameters": []}]}
