"""The single provider gateway (PRD §5, §7, §12). Every paid call in the app goes through `Gateway.call`.

Order of operations for one attempt: check settings and price → estimate worst-case cost →
reserve against the day's allowance → mark dispatched (committed) → send → settle from provider
usage. An error that proves nothing was charged releases the hold; one that leaves it unclear
keeps the hold as `unknown`. The API key is read from the environment per call and never stored,
logged or put in an exception message.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from . import ai_ledger as ledger

CATALOG_URL = "https://openrouter.ai/api/v1/models"
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_INPUT_TOKENS = 20_000
RAW_KEEP = 4_000  # chars of a failed reply kept for diagnosis
MAX_OUTPUT_TOKENS = 3_000  # live: 23 of 41 calls hit the old 1,500 cap mid-JSON and failed validation
CHARS_PER_TOKEN = 3  # conservative: real text is closer to 4, so estimates err high

T = TypeVar("T", bound=BaseModel)


@dataclass
class ProviderRequest:
    model: str
    messages: list[dict[str, str]]
    schema_name: str
    schema: dict[str, Any]
    max_tokens: int


@dataclass
class ProviderResult:
    content: str
    prompt_tokens: int
    completion_tokens: int
    cost_micro: int | None = None
    ref: str | None = None
    refusal: str | None = None


class ProviderError(Exception):
    """`definite` means the provider certainly did no billable work."""
    def __init__(self, kind: str, message: str, definite: bool) -> None:
        super().__init__(message)
        self.kind, self.definite = kind, definite


class Provider(Protocol):
    def available(self) -> bool: ...
    def complete(self, req: ProviderRequest) -> ProviderResult: ...


class GatewayError(Exception):
    def __init__(self, kind: str, message: str, status: int = 502, call: Any = None) -> None:
        super().__init__(message)
        self.kind, self.message, self.status = kind, message, status
        self.call = call  # set when a charged call produced an unusable answer


@dataclass
class Call:
    """What one paid call produced, for the trace."""
    parsed: Any
    model_id: str
    tokens_in: int
    tokens_out: int
    cost_micro: int
    cost_status: str  # reported | estimated
    elapsed_ms: int
    reservation_id: int = 0
    attempt: int = 1
    meta: dict[str, Any] = field(default_factory=dict)


class OpenRouterProvider:
    def __init__(self, http: Callable[[], httpx.Client] | None = None, timeout: float = 90.0) -> None:
        self._http = http or (lambda: httpx.Client(timeout=timeout))

    def available(self) -> bool:
        return bool(os.environ.get("OPENROUTER_API_KEY"))

    def complete(self, req: ProviderRequest) -> ProviderResult:
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise ProviderError("auth", "OPENROUTER_API_KEY is not set", True)
        body = {"model": req.model, "messages": req.messages, "max_tokens": req.max_tokens,
                "usage": {"include": True},  # no temperature: some routes refuse it under require_parameters
                "provider": {"require_parameters": True},
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": req.schema_name, "strict": True, "schema": req.schema}}}
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                   "X-Title": "Job Market Analyst"}
        try:
            with self._http() as c:
                r = c.post(CHAT_URL, headers=headers, content=json.dumps(body))
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise ProviderError("connect", "Could not reach OpenRouter", True) from None
        except httpx.HTTPError as e:
            raise ProviderError("ambiguous", f"Connection lost after sending ({type(e).__name__})",
                                False) from None
        return self._parse(r)

    @staticmethod
    def _parse(r: httpx.Response) -> ProviderResult:
        try:
            data = r.json()
        except ValueError:
            data = None
        err = data.get("error") if isinstance(data, dict) else None
        if r.status_code >= 400 or err:
            if r.status_code == 401:
                raise ProviderError("auth", "OpenRouter rejected the API key", True)
            if r.status_code == 402:
                raise ProviderError("quota", "OpenRouter credit is exhausted", True)
            if r.status_code == 429:
                raise ProviderError("rate", "OpenRouter rate limit", True)
            if r.status_code in (400, 403, 404):
                why = str(err.get("message", "")) if isinstance(err, dict) else str(err or "")
                why = " ".join("".join(ch for ch in why if ch.isprintable() or ch.isspace()).split())[:160]
                raise ProviderError("unsupported" if r.status_code != 403 else "rejected",
                                    f"OpenRouter refused the request ({r.status_code})" + (f": {why}" if why else ""), True)
            # 408, 5xx, or an error inside a 200: upstream work may have started, so the charge is uncertain
            raise ProviderError("ambiguous", f"OpenRouter reported an error after accepting the request ({r.status_code})", False)
        try:
            choice = data["choices"][0]
            msg = choice["message"]
            usage = data.get("usage") or {}
            cost = usage.get("cost")
            return ProviderResult(
                content=msg.get("content") or "", prompt_tokens=int(usage.get("prompt_tokens", 0)),
                completion_tokens=int(usage.get("completion_tokens", 0)),
                cost_micro=max(0, round(float(cost) * 1_000_000)) if cost is not None else None,
                ref=str(data.get("id"))[:80] if data.get("id") else None,
                refusal=msg.get("refusal") or ("content_filter" if choice.get("finish_reason") == "content_filter" else None))
        except (KeyError, IndexError, TypeError, ValueError):
            # A 200 we cannot read: the work happened, so keep the hold.
            raise ProviderError("ambiguous", "Unreadable provider response", False) from None


def _umtok(price: Any) -> int | None:
    """USD per token (string) → micro-USD per million tokens; None when absent or variable (-1)."""
    try:
        d = Decimal(str(price))
    except (InvalidOperation, TypeError):
        return None
    return None if d < 0 else int(d * Decimal(10) ** 12)


def parse_catalog(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for m in payload.get("data", []):
        params = m.get("supported_parameters") or []
        pr = m.get("pricing") or {}
        out.append({"id": str(m["id"]), "name": str(m.get("name") or m["id"]),
                    "prompt_umtok": _umtok(pr.get("prompt")), "completion_umtok": _umtok(pr.get("completion")),
                    "context_length": m.get("context_length"),
                    "structured": int("structured_outputs" in params), "tools": int("tools" in params)})
    return out


def store_catalog(conn: sqlite3.Connection, models: list[dict[str, Any]], now: str) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM ai_models")
        conn.executemany(
            "INSERT INTO ai_models(id,name,prompt_umtok,completion_umtok,context_length,structured,tools,"
            "fetched_at) VALUES(:id,:name,:prompt_umtok,:completion_umtok,:context_length,:structured,"
            ":tools,:now)", [{**m, "now": now} for m in models])
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return len(models)


def fetch_catalog(http: Callable[[], httpx.Client]) -> list[dict[str, Any]]:
    try:
        with http() as c:
            r = c.get(CATALOG_URL)
        r.raise_for_status()
        return parse_catalog(r.json())
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise GatewayError("catalog_unavailable",
                           f"Could not fetch the model catalog ({type(e).__name__})", 503) from None


def estimate_micro(in_tokens: int, out_tokens: int, prompt_umtok: int, completion_umtok: int) -> int:
    return math.ceil(in_tokens * prompt_umtok / 1e6) + math.ceil(out_tokens * completion_umtok / 1e6)


class Gateway:
    def __init__(self, connect: Callable[[], sqlite3.Connection], provider: Provider,
                 now: Callable[[], str], clock: Callable[[], float] = time.monotonic) -> None:
        self.connect, self.provider, self.now, self.clock = connect, provider, now, clock

    def usable(self) -> tuple[bool, str]:
        """Cheap pre-flight so callers can degrade without touching the ledger."""
        conn = self.connect()
        try:
            s = ledger.get_settings(conn)
            if not s["enabled"]:
                return False, "ai_disabled"
            if not self.provider.available():
                return False, "no_key"
            m = conn.execute("SELECT * FROM ai_models WHERE id=?", (s["model_id"],)).fetchone()
            if not m or m["prompt_umtok"] is None or m["completion_umtok"] is None or not m["structured"]:
                return False, "unknown_pricing"
            return True, "ok"
        finally:
            conn.close()

    def call(self, op_id: int, step_key: str, system: str, payload: dict[str, Any], out: type[T],
             max_calls: int, max_tokens: int = MAX_OUTPUT_TOKENS) -> Call:
        conn = self.connect()
        try:
            s = ledger.get_settings(conn)
            if not s["enabled"]:
                raise GatewayError("ai_disabled", "Paid model calls are off", 403)
            if not self.provider.available():
                raise GatewayError("no_key", "OPENROUTER_API_KEY is not set", 503)
            m = conn.execute("SELECT * FROM ai_models WHERE id=?", (s["model_id"],)).fetchone()
            if not m or m["prompt_umtok"] is None or m["completion_umtok"] is None or not m["structured"]:
                raise GatewayError("unknown_pricing", "The selected model has no known price or lacks "
                                   "structured output; paid calls are disabled for it", 409)
            messages = [{"role": "system", "content": system},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]
            in_tokens = math.ceil(sum(len(x["content"]) for x in messages) / CHARS_PER_TOKEN)
            if in_tokens > MAX_INPUT_TOKENS:
                raise GatewayError("input_too_large", f"Input is about {in_tokens} tokens; limit {MAX_INPUT_TOKENS}", 413)
            est = estimate_micro(in_tokens, max_tokens, m["prompt_umtok"], m["completion_umtok"])
            try:
                res = ledger.reserve(conn, op_id, step_key, m["id"], est, self.now(), max_calls)
            except ledger.LedgerError as e:
                raise GatewayError(e.code, e.message, e.status) from None
            rid = res["id"]
            ledger.mark_dispatched(conn, rid, self.now())  # committed before any byte is sent
            req = ProviderRequest(m["id"], messages, out.__name__, out.model_json_schema(), max_tokens)
            t0 = self.clock()
            try:
                r = self.provider.complete(req)
            except ProviderError as e:
                if e.definite:
                    ledger.release(conn, rid, self.now(), f"{e.kind}: not charged")
                    raise GatewayError(e.kind, str(e), 402 if e.kind == "quota" else 502) from None
                ledger.hold(conn, rid, self.now(), f"{e.kind}: outcome unknown")
                raise GatewayError("ambiguous", "The request may already have been charged; "
                                   "its estimate stays reserved until you decide", 502) from None
            except Exception:  # noqa: BLE001 - an unexpected failure after dispatch is an uncertain charge
                ledger.hold(conn, rid, self.now(), "unexpected error after dispatch")
                raise GatewayError("ambiguous", "The request may already have been charged; "
                                   "its estimate stays reserved until you decide", 502) from None
            actual = r.cost_micro if r.cost_micro is not None else estimate_micro(
                r.prompt_tokens, r.completion_tokens, m["prompt_umtok"], m["completion_umtok"])
            ledger.settle(conn, rid, actual, self.now(), r.ref)
            call = Call(None, m["id"], r.prompt_tokens, r.completion_tokens, actual,
                        "reported" if r.cost_micro is not None else "estimated",
                        int((self.clock() - t0) * 1000), rid, res["attempt"])
            if r.refusal:
                raise GatewayError("refusal", "The model declined this request", 422, call)
            try:
                call.parsed = out.model_validate_json(r.content)
            except (ValidationError, ValueError) as ve:
                # keep what the model said and which fields failed (locations and types only, never the input values)
                call.meta["raw"] = r.content[:RAW_KEEP]
                call.meta["complete"] = len(r.content) <= RAW_KEEP
                call.meta["fields"] = ([f"{'.'.join(map(str, x['loc']))}:{x['type']}" for x in ve.errors()[:8]]
                                       if isinstance(ve, ValidationError) else ["not_json"])
                call.meta["tokens_out"] = call.tokens_out
                raise GatewayError("malformed", "The model's answer did not match the required schema", 502, call) from None
            return call
        finally:
            conn.close()
