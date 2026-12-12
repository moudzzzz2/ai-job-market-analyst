"""Question operations: idempotent creation, checkpointed execution, clarification, cancellation,
reconciliation of uncertain charges, and the background runner (PRD §11, §12)."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import ai_ledger as ledger
from . import analytics, db
from .ai_gateway import Gateway
from .ai_graph import Halt, Run, build_graph
from .ai_tools import Scope
from .analytics import AnalyticsError, Filters

log = logging.getLogger("jma.ai")
MAX_CALLS = 8
INTENTS = {"dashboard_count", "job_question", "market_compare", "study", "trend"}
OPEN = ("queued", "running")


class AiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _view(r: sqlite3.Row, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "operation_id": r["id"], "kind": r["kind"], "status": r["status"], "snapshot_id": r["snapshot_id"],
        "question": r["question"], "intent": r["intent"], "clarification": r["clarification"],
        "error": r["error"], "status_url": f"/api/v1/questions/{r['id']}" if r["kind"] == "question"
        else f"/api/v1/enrichment/{r['id']}",
        "created_at": r["created_at"], "updated_at": r["updated_at"],
        "result": json.loads(r["result"]) if r["result"] else None}
    if conn is not None:
        out["completed_stages"] = [x[0] for x in conn.execute(
            "SELECT node FROM ai_steps WHERE operation_id=? AND node<>'_failed_reply' ORDER BY created_at", (r["id"],))]
        out["calls_used"] = ledger.calls_used(conn, r["id"])
        out["max_calls"] = r["max_calls"]
        out["uncertain_charges"] = [u for u in ledger.unresolved(conn) if u["operation_id"] == r["id"]]
    return out


def get_operation(conn: sqlite3.Connection, op_id: int, kind: str | None = None) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM ai_operations WHERE id=?", (op_id,)).fetchone()
    if not r or (kind and r["kind"] != kind):
        raise AiError(404, "not_found", "Operation not found")
    return _view(r, conn)


def _insert(conn: sqlite3.Connection, kind: str, key: str, body: dict[str, Any], snapshot_id: int | None,
            question: str, intent: str | None, max_calls: int, now: str,
            client_body: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    h = _hash(client_body if client_body is not None else body)  # what the client sent, not what we resolved
    conn.execute("BEGIN IMMEDIATE")
    try:
        old = conn.execute("SELECT * FROM ai_operations WHERE idem_key=?", (key,)).fetchone()
        if old:
            conn.execute("COMMIT")
            if old["body_hash"] != h:
                raise AiError(409, "idempotency_conflict", "This key was already used with a different request")
            return _view(old), False
        oid = conn.execute(
            "INSERT INTO ai_operations(kind,idem_key,body_hash,status,snapshot_id,question,request,intent,max_calls,"
            "created_at,updated_at) VALUES(?,?,?,'queued',?,?,?,?,?,?,?)",
            (kind, key, h, snapshot_id, question, json.dumps(body), intent, max_calls, now, now)).lastrowid
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_operation(conn, int(oid or 0)), True


def create_question(conn: sqlite3.Connection, body: dict[str, Any], now: str) -> tuple[dict[str, Any], bool]:
    question = str(body.get("question", "")).strip()
    if not question or len(question) > 500:
        raise AiError(422, "validation", "Invalid field(s): question")
    intent = body.get("intent")
    if intent is not None and intent not in INTENTS:
        raise AiError(422, "validation", "Invalid field(s): intent")
    key = str(body.get("idempotency_key") or "")
    if not 8 <= len(key) <= 80:
        raise AiError(422, "validation", "Invalid field(s): idempotency_key")
    try:
        f = Filters(**{k: v for k, v in (body.get("filters") or {}).items() if k != "snapshot_id"}, snapshot_id=None)
        sid = body.get("snapshot_id") or analytics.ensure_snapshot(conn, now, "manual")["id"]
        analytics.snapshot_info(conn, int(sid))
    except (ValueError, AnalyticsError) as e:
        raise AiError(422, "validation", f"Invalid scope: {getattr(e, 'message', e)}") from None
    pinned: dict[str, Any] = {"question": question, "filters": f.model_dump(exclude={"snapshot_id"}), "snapshot_id": int(sid),
              "intent": intent, "job_id": body.get("job_id"), "compare_snapshot_id": body.get("compare_snapshot_id"),
              "clarifications": []}
    sent = {k: body.get(k) for k in ("question", "filters", "snapshot_id", "intent", "job_id", "compare_snapshot_id")}
    return _insert(conn, "question", key, {**pinned, "idempotency_key": key}, int(sid), question, intent, MAX_CALLS,
                   now, client_body=sent)


def clarify(conn: sqlite3.Connection, op_id: int, answer: str, now: str) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM ai_operations WHERE id=?", (op_id,)).fetchone()
    if not r:
        raise AiError(404, "not_found", "Operation not found")
    if r["status"] != "needs_clarification":
        raise AiError(409, "wrong_state", "This question is not waiting for an answer")
    answer = answer.strip()
    if not answer or len(answer) > 300:
        raise AiError(422, "validation", "Invalid field(s): answer")
    req = json.loads(r["request"])
    req["clarifications"].append(answer)
    conn.execute("UPDATE ai_operations SET request=?, status='queued', clarification=NULL, cancel_requested=0, updated_at=? WHERE id=? "
                 "AND status='needs_clarification'", (json.dumps(req), now, op_id))
    return get_operation(conn, op_id)


def cancel(conn: sqlite3.Connection, op_id: int, now: str) -> dict[str, Any]:
    r = conn.execute("SELECT status FROM ai_operations WHERE id=?", (op_id,)).fetchone()
    if not r:
        raise AiError(404, "not_found", "Operation not found")
    if r["status"] in ("queued", "needs_clarification", "needs_decision"):
        conn.execute("UPDATE ai_operations SET status='cancelled', cancel_requested=1, updated_at=? WHERE id=?",
                     (now, op_id))
    elif r["status"] == "running":
        conn.execute("UPDATE ai_operations SET cancel_requested=1, updated_at=? WHERE id=?", (now, op_id))
    return get_operation(conn, op_id)


def resume(conn: sqlite3.Connection, op_id: int, now: str) -> dict[str, Any]:
    r = conn.execute("SELECT status FROM ai_operations WHERE id=?", (op_id,)).fetchone()
    if not r:
        raise AiError(404, "not_found", "Operation not found")
    if r["status"] not in ("needs_decision", "failed", "partial"):
        raise AiError(409, "wrong_state", "Nothing to resume")
    if conn.execute("SELECT 1 FROM ai_reservations WHERE operation_id=? AND state='unknown'", (op_id,)).fetchone():
        raise AiError(409, "needs_decision", "Decide on the uncertain charge first")
    conn.execute("UPDATE ai_operations SET status='queued', error=NULL, result=NULL, cancel_requested=0, updated_at=? WHERE id=?",
                 (now, op_id))
    return get_operation(conn, op_id)


def resolve_charge(conn: sqlite3.Connection, rid: int, charged: bool, actual_micro: int | None, now: str) -> None:
    try:
        ledger.resolve(conn, rid, charged, actual_micro, now)
    except ledger.LedgerError as e:
        raise AiError(409, e.code, e.message) from None


# ------------------------------------------------------------------ execution

class Executor:
    def __init__(self, db_path: Any, gateway_factory: Callable[[], Gateway], now: Callable[[], str]) -> None:
        self.db_path, self.gateway_factory, self.now = db_path, gateway_factory, now
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jma-ai")
        self.active: set[int] = set()
        self.rerun: set[int] = set()
        self.lock = threading.Lock()
        self.graph = build_graph()

    def submit(self, op_id: int) -> None:
        with self.lock:
            if op_id in self.active:
                self.rerun.add(op_id)  # a clarify/resume landed while the last run was finishing
                return
            self.active.add(op_id)
        self.pool.submit(self._guarded, op_id)

    def _guarded(self, op_id: int) -> None:
        try:
            self.execute(op_id)
        except Exception:
            log.exception("operation %s crashed", op_id)
            c = db.connect(self.db_path)
            try:
                c.execute("UPDATE ai_operations SET status='failed', error='Internal error', updated_at=? "
                          "WHERE id=? AND status IN ('queued','running')", (self.now(), op_id))
            finally:
                c.close()
        finally:
            with self.lock:
                self.active.discard(op_id)
                again = op_id in self.rerun
                self.rerun.discard(op_id)
            if again:
                self.submit(op_id)

    def recover(self) -> None:
        """At startup: close out ambiguous charges, then resume queued and interrupted work."""
        conn = db.connect(self.db_path)
        try:
            ledger.recover(conn, self.now())
            ids = [r[0] for r in conn.execute("SELECT id FROM ai_operations WHERE status IN ('queued','running')")]
        finally:
            conn.close()
        for i in ids:
            self.submit(i)

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    def execute(self, op_id: int) -> None:
        conn = db.connect(self.db_path)
        try:
            op = conn.execute("SELECT * FROM ai_operations WHERE id=?", (op_id,)).fetchone()
            if not op or op["status"] not in OPEN:
                return
            if op["kind"] == "enrich":
                from .ai_enrich import run_enrichment
                run_enrichment(conn, op, self.gateway_factory(), self.now)
                return
            conn.execute("UPDATE ai_operations SET status='running', updated_at=? WHERE id=?", (self.now(), op_id))
            req = json.loads(op["request"])
            f = Filters(**req["filters"], snapshot_id=op["snapshot_id"])
            scope = Scope(conn, f, self.now())
            if op["intent"] == "trend" or not op["intent"]:
                prev = conn.execute("SELECT id FROM snapshots WHERE id<? ORDER BY id DESC LIMIT 1",
                                    (op["snapshot_id"],)).fetchone()
                a = req.get("compare_snapshot_id") or (prev["id"] if prev else None)
                scope.trend_snapshots = (int(a), int(op["snapshot_id"])) if a else None
            gw = self.gateway_factory()
            run = Run(op_id, conn, gw, scope, req, " ".join([op["question"], *req.get("clarifications", [])]),
                      op["max_calls"], self.now, clar_n=len(req.get("clarifications", [])))
            ok, why = gw.usable()
            if not ok:
                run.down = why
            status, result, clar, err = "failed", None, None, None
            try:
                st: dict[str, Any] = self.graph.invoke({"request_id": op_id, "snapshot_id": op["snapshot_id"],
                                                "filters": f.model_dump(), "unfinished": []},
                                               config={"configurable": {"run": run}})
                status = st.get("status", "failed")
                result = st.get("result")
                clar = st.get("clarification") or None
                if status == "needs_clarification":
                    result = None
                conn.execute("UPDATE ai_operations SET intent=? WHERE id=? AND intent IS NULL", (st.get("intent"), op_id))
            except Halt as h:
                status, err = h.status, h.message
            except Exception as e:
                log.exception("graph failed for %s", op_id)
                status, err = "failed", f"Internal error ({type(e).__name__})"
            cur = conn.execute("SELECT status FROM ai_operations WHERE id=?", (op_id,)).fetchone()
            if cur and cur["status"] == "cancelled":
                return  # a cancellation that landed while the last step was finishing wins
            conn.execute("UPDATE ai_operations SET status=?, result=?, clarification=?, error=?, updated_at=? WHERE id=?",
                         (status, json.dumps(result) if result else None, clar, err, self.now(), op_id))
        finally:
            conn.close()
