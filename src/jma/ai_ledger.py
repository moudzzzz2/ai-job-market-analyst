"""AI settings and the spend ledger (PRD §7, §12). Amounts are integer micro-USD.

A paid attempt is reserved atomically (inside BEGIN IMMEDIATE, so concurrent questions and
enrichment batches see each other's holds), marked dispatched *before* the bytes leave, then
settled with provider-reported cost. An attempt that may have been sent but has no answer is
`unknown`: its estimate stays held and nothing is re-issued until the user decides.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HELD = ("reserved", "dispatched", "settled", "unknown")  # states that count toward a call/day


class LedgerError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def day_for(now_iso: str, tz: str) -> str:
    try:
        zone = ZoneInfo(tz)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    return datetime.fromisoformat(now_iso).astimezone(zone).date().isoformat()


# ------------------------------------------------------------------ settings

def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM ai_settings WHERE id=1").fetchone()
    return {"revision": r["revision"], "enabled": bool(r["enabled"]),
            "daily_limit_micro": r["daily_limit_micro"], "timezone": r["timezone"],
            "model_id": r["model_id"], "updated_at": r["updated_at"]}


def update_settings(conn: sqlite3.Connection, revision: int, changes: dict[str, Any],
                    now: str) -> dict[str, Any]:
    cur = get_settings(conn)
    new = {**cur, **changes}
    if "timezone" in changes:
        try:
            ZoneInfo(str(new["timezone"]))
        except (ZoneInfoNotFoundError, ValueError):
            raise LedgerError("validation", "Invalid field(s): timezone", 422) from None
    if not isinstance(new["daily_limit_micro"], int) or not 0 <= new["daily_limit_micro"] <= 1_000_000_000:
        raise LedgerError("validation", "Invalid field(s): daily_limit_micro", 422)
    if new["model_id"] is not None:
        m = conn.execute("SELECT * FROM ai_models WHERE id=?", (new["model_id"],)).fetchone()
        if not m or not m["structured"]:
            raise LedgerError("validation", "Invalid field(s): model_id (not in the fetched catalog "
                              "or no structured-output support)", 422)
    if new["enabled"] and (not new["daily_limit_micro"] or not new["model_id"]):
        raise LedgerError("validation", "Set a daily limit and a model before enabling paid calls", 422)
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = conn.execute(
            "UPDATE ai_settings SET revision=revision+1, enabled=?, daily_limit_micro=?, timezone=?, "
            "model_id=?, updated_at=? WHERE id=1 AND revision=?",
            (int(new["enabled"]), new["daily_limit_micro"], new["timezone"], new["model_id"], now,
             revision)).rowcount
        if not n:
            raise LedgerError("stale_revision", "Settings changed elsewhere; reload and retry")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_settings(conn)


# ------------------------------------------------------------------ reservations

def balance(conn: sqlite3.Connection, day: str) -> dict[str, int]:
    r = conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN state='settled' THEN COALESCE(actual_micro, est_micro) END),0) spent,
                  COALESCE(SUM(CASE WHEN state IN ('reserved','dispatched') THEN est_micro END),0) held,
                  COALESCE(SUM(CASE WHEN state='unknown' THEN est_micro END),0) unresolved
           FROM ai_reservations WHERE day=?""", (day,)).fetchone()
    return {"spent": r["spent"], "held": r["held"], "unresolved": r["unresolved"]}


def _committed(conn: sqlite3.Connection, day: str) -> int:
    b = balance(conn, day)
    return b["spent"] + b["held"] + b["unresolved"]


def calls_used(conn: sqlite3.Connection, op_id: int) -> int:
    return int(conn.execute(
        f"SELECT COUNT(*) FROM ai_reservations WHERE operation_id=? AND state IN {HELD}",
        (op_id,)).fetchone()[0])


def reserve(conn: sqlite3.Connection, op_id: int, step_key: str, model_id: str, est_micro: int,
            now: str, max_calls: int) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        s = get_settings(conn)  # read inside the lock: a limit change or disable applies at once
        if not s["enabled"]:
            raise LedgerError("ai_disabled", "Paid model calls are off", 403)
        day = day_for(now, s["timezone"])
        if conn.execute("SELECT 1 FROM ai_reservations WHERE operation_id=? AND step_key=? "
                        "AND state='unknown'", (op_id, step_key)).fetchone():
            raise LedgerError("needs_decision", "An earlier attempt may already have been charged; "
                              "decide on it before retrying")
        if calls_used(conn, op_id) >= max_calls:
            raise LedgerError("call_limit", f"This question reached its {max_calls}-call limit")
        if _committed(conn, day) + est_micro > s["daily_limit_micro"]:
            raise LedgerError("budget_exhausted", "The daily allowance cannot fund this call")
        attempt = int(conn.execute("SELECT COALESCE(MAX(attempt),0)+1 FROM ai_reservations "
                                   "WHERE operation_id=? AND step_key=?", (op_id, step_key)).fetchone()[0])
        rid = conn.execute(
            "INSERT INTO ai_reservations(operation_id,step_key,attempt,day,model_id,state,est_micro,"
            "created_at,updated_at) VALUES(?,?,?,?,?,'reserved',?,?,?)",
            (op_id, step_key, attempt, day, model_id, est_micro, now, now)).lastrowid
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"id": rid, "attempt": attempt, "day": day}


def _move(conn: sqlite3.Connection, rid: int, src: tuple[str, ...], dst: str, now: str,
          actual: int | None = None, ref: str | None = None, note: str | None = None) -> None:
    marks = ",".join("?" * len(src))
    n = conn.execute(
        f"UPDATE ai_reservations SET state=?, actual_micro=COALESCE(?,actual_micro), "
        f"provider_ref=COALESCE(?,provider_ref), note=COALESCE(?,note), updated_at=? "
        f"WHERE id=? AND state IN ({marks})", (dst, actual, ref, note, now, rid, *src)).rowcount
    if not n:
        raise LedgerError("bad_transition", f"Reservation {rid} is not in {src}")


def mark_dispatched(conn: sqlite3.Connection, rid: int, now: str) -> None:
    _move(conn, rid, ("reserved",), "dispatched", now)


def settle(conn: sqlite3.Connection, rid: int, actual_micro: int, now: str, ref: str | None = None) -> None:
    _move(conn, rid, ("dispatched", "unknown"), "settled", now, actual_micro, ref)


def release(conn: sqlite3.Connection, rid: int, now: str, note: str) -> None:
    """Definitely not charged: never sent, or rejected by the provider before any work."""
    _move(conn, rid, ("reserved", "dispatched"), "unsent", now, note=note)


def hold(conn: sqlite3.Connection, rid: int, now: str, note: str) -> None:
    _move(conn, rid, ("dispatched",), "unknown", now, note=note)


def resolve(conn: sqlite3.Connection, rid: int, charged: bool, actual_micro: int | None, now: str) -> None:
    """The user's decision on an ambiguous attempt; only then may that step be re-issued."""
    if charged:
        row = conn.execute("SELECT est_micro FROM ai_reservations WHERE id=?", (rid,)).fetchone()
        _move(conn, rid, ("unknown",), "settled", now,
              actual_micro if actual_micro is not None else (row["est_micro"] if row else 0),
              note="resolved by user: charged")
    else:
        _move(conn, rid, ("unknown",), "unsent", now, note="resolved by user: not charged")


def recover(conn: sqlite3.Connection, now: str) -> int:
    """After a restart: reserved never left the process (safe to release); dispatched may have."""
    a = conn.execute("UPDATE ai_reservations SET state='unsent', updated_at=?, note='process restarted "
                     "before dispatch' WHERE state='reserved'", (now,)).rowcount
    b = conn.execute("UPDATE ai_reservations SET state='unknown', updated_at=?, note='process restarted "
                     "after dispatch' WHERE state='dispatched'", (now,)).rowcount
    return a + b


def unresolved(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT id, operation_id, step_key, attempt, day, model_id, est_micro, note, created_at "
        "FROM ai_reservations WHERE state='unknown' ORDER BY id")]
