"""Optional, user-started enrichment batch (PRD §5 "Enrichment route").

A second compiled graph: select flagged fields → dispatch the Role Classifier or Skill Curator once
per posting version and field → finalize. Suggestions are cached by posting version, field, taxonomy
and prompt version, validated against the archived text, and wait in a review queue; nothing changes
a count until the user accepts it. Ordinary refreshes and dashboard counts never reach this module.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from . import ai_ledger as ledger
from . import analytics, extract, labels
from .ai_agents import RoleIn, RoleOut, SkillIn, SkillItem, SkillOut
from .ai_gateway import Gateway
from .ai_graph import Halt, Run
from .ai_service import AiError, _insert, get_operation
from .ai_tools import Scope
from .analytics import Filters

PROMPT_VERSION = "p1"
MAX_BATCH = 25
FIELDS = ("role", "skill")


class EState(TypedDict, total=False):
    items: list[dict[str, Any]]
    result: dict[str, Any]
    status: str


def _cache_key(version_id: int, field: str) -> str:
    tax = labels.version() if field == "role" else extract.EXTRACTOR_VERSION
    return f"{version_id}|{field}|{tax}|{PROMPT_VERSION}"


def flagged(conn: sqlite3.Connection, snapshot_id: int, fields: list[str], limit: int) -> list[dict[str, Any]]:
    versions = {int(r["version_id"]): int(r["job_id"]) for r in
                analytics.cohort_rows(conn, Filters(snapshot_id=snapshot_id))}
    ids = json.dumps(sorted(versions))
    out: list[dict[str, Any]] = []
    if "role" in fields:
        rows = conn.execute("""SELECT version_id FROM role_labels WHERE defs=? AND (family='other' OR confidence<0.5)
            AND version_id IN (SELECT value FROM json_each(?)) ORDER BY version_id""", (labels.defs(), ids))
        out += [{"version_id": r[0], "field": "role"} for r in rows]
    if "skill" in fields:
        rows = conn.execute("""SELECT DISTINCT e.version_id FROM skill_evidence e JOIN sections s ON s.id=e.section_id
            WHERE e.level='mentioned'
            AND e.version_id IN (SELECT value FROM json_each(?)) ORDER BY e.version_id""", (ids,))
        out += [{"version_id": r[0], "field": "skill"} for r in rows]
    cached = {r[0] for r in conn.execute("SELECT cache_key FROM ai_suggestions")}
    todo = [i for i in out if _cache_key(i["version_id"], i["field"]) not in cached]
    return todo[:limit]


def create_enrichment(conn: sqlite3.Connection, body: dict[str, Any], now: str) -> tuple[dict[str, Any], bool]:
    fields = [f for f in body.get("fields", []) if f in FIELDS]
    limit = int(body.get("limit", 10))
    key = str(body.get("idempotency_key") or "")
    if not fields or not 1 <= limit <= MAX_BATCH or not 8 <= len(key) <= 80:
        raise AiError(422, "validation", "Invalid field(s): fields, limit or idempotency_key")
    try:
        sid = body.get("snapshot_id") or analytics.ensure_snapshot(conn, now, "manual")["id"]
        analytics.snapshot_info(conn, int(sid))
    except analytics.AnalyticsError as e:
        raise AiError(422, "validation", e.message) from None
    pinned = {"fields": fields, "limit": limit, "snapshot_id": int(sid), "idempotency_key": key}
    sent = {"fields": sorted(fields), "limit": limit, "snapshot_id": body.get("snapshot_id")}
    return _insert(conn, "enrich", key, pinned, int(sid), "enrichment batch", None, limit * len(fields), now,
                   client_body=sent)


def _text(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row:
    r: sqlite3.Row = conn.execute("SELECT title, text FROM posting_versions WHERE id=?", (version_id,)).fetchone()
    return r


def _store(conn: sqlite3.Connection, version_id: int, field: str, payload: dict[str, Any], status: str,
           op_id: int, now: str) -> None:
    conn.execute("INSERT OR IGNORE INTO ai_suggestions(version_id,field,cache_key,payload,status,operation_id,"
                 "created_at) VALUES(?,?,?,?,?,?,?)",
                 (version_id, field, _cache_key(version_id, field), json.dumps(payload), status, op_id, now))


def _role(run: Run, version_id: int, summary: dict[str, int]) -> None:
    row = _text(run.conn, version_id)
    cur = run.conn.execute("SELECT family, seniority FROM role_labels WHERE version_id=? AND defs=?",
                           (version_id, labels.defs())).fetchone()
    out: RoleOut | None = run.agent("role_classifier", f"role:{version_id}", RoleIn(
        title=row["title"], excerpt=row["text"][:3000], families=labels.families(), seniorities=labels.seniorities(),
        current={"family": cur["family"], "seniority": cur["seniority"]} if cur else {}))
    if out is None:
        summary["left_in_review"] += 1
        return
    if out.abstain:
        _store(run.conn, version_id, "role", {"abstain": True, "reason": out.reason[:300]}, "rejected", run.op_id, run.now())
        summary["abstained"] += 1
        return
    idx = row["text"].find(out.quote.strip()) if len(out.quote.strip()) >= 8 else -1
    if idx < 0 or out.family not in labels.families() or out.seniority not in labels.seniorities():
        summary["rejected_invalid"] += 1  # unsupported span or value: not re-bought on the next batch
        _store(run.conn, version_id, "role", {"abstain": True, "invalid": True}, "rejected", run.op_id, run.now())
        run.note(f"Version {version_id}: role proposal rejected (unsupported span or value)")
        return
    q = out.quote.strip()
    _store(run.conn, version_id, "role", {"family": out.family, "seniority": out.seniority, "quote": q,
                                          "start": idx, "end": idx + len(q), "reason": out.reason[:300],
                                          "current": dict(cur) if cur else None}, "proposed", run.op_id, run.now())
    summary["suggested"] += 1


def _skill(run: Run, version_id: int, summary: dict[str, int]) -> None:
    rows = run.conn.execute("""SELECT e.id, e.quote, e.quote_start, k.name FROM skill_evidence e
        JOIN sections s ON s.id=e.section_id JOIN skills k ON k.id=e.skill_id
        WHERE e.version_id=? AND e.level='mentioned'
        ORDER BY e.quote_start LIMIT 6""", (version_id,)).fetchall()
    by_id = {f"E{r['id']}": r for r in rows}
    out: SkillOut | None = run.agent("skill_curator", f"skill:{version_id}", SkillIn(
        items=[SkillItem(item_id=i, sentence=r["quote"][:400], current_skill=r["name"], current_level="mentioned")
               for i, r in by_id.items()], known_skills=sorted(extract.dictionary())))
    if out is None:
        summary["left_in_review"] += 1
        return
    text = _text(run.conn, version_id)["text"]
    good: list[dict[str, Any]] = []
    for p in out.proposals:
        src = by_id.get(p.item_id)
        if p.abstain or not src:
            continue
        q = p.quote.strip()
        at = src["quote"].find(q) if len(q) >= 3 else -1
        start = src["quote_start"] + at
        if at < 0 or text[start:start + len(q)] != q or not (p.skill in extract.dictionary() or p.unknown_alias.strip()):
            summary["rejected_invalid"] += 1
            run.note(f"Version {version_id}: skill proposal for {p.item_id} rejected (unsupported span or skill)")
            continue
        good.append({"item_id": p.item_id, "current_skill": src["name"], "skill": p.skill, "level": p.level,
                     "negated": p.negated, "quote": q, "start": start, "end": start + len(q),
                     "unknown_alias": p.unknown_alias.strip()[:80], "sentence": src["quote"]})
    if good:
        for g in good:
            g["unknown_alias"] = g["unknown_alias"] if "://" not in g["unknown_alias"] else ""
        _store(run.conn, version_id, "skill", {"proposals": good}, "proposed", run.op_id, run.now())
        summary["suggested"] += 1
    else:
        _store(run.conn, version_id, "skill", {"abstain": True}, "rejected", run.op_id, run.now())
        summary["abstained"] += 1


def run_enrichment(conn: sqlite3.Connection, op: sqlite3.Row, gw: Gateway, now: Callable[[], str]) -> None:
    req = json.loads(op["request"])
    conn.execute("UPDATE ai_operations SET status='running', updated_at=? WHERE id=?", (now(), op["id"]))
    run = Run(op["id"], conn, gw, Scope(conn, Filters(snapshot_id=op["snapshot_id"]), now()), req, "", op["max_calls"], now)
    run.allow_repair = False  # enrichment: one paid call per posting per field
    ok, why = gw.usable()
    if not ok:
        run.down = why
    summary = {"flagged": 0, "suggested": 0, "abstained": 0, "rejected_invalid": 0, "left_in_review": 0, "cached": 0}

    def select(state: EState) -> EState:
        cached = run.stored("enrich:select")
        if cached is None:
            items = flagged(conn, op["snapshot_id"], req["fields"], req["limit"])
            run.save("enrich:select", "select", {"items": items})
        else:
            items = cached["items"]
        summary["flagged"] = len(items)
        return {"items": items}

    def dispatch(state: EState) -> EState:
        for it in state["items"]:
            run.check_cancel()
            (_role if it["field"] == "role" else _skill)(run, it["version_id"], summary)
            if run.down and run.down != "":
                remaining = len(state["items"]) - sum(summary[k] for k in ("suggested", "abstained", "rejected_invalid"))
                summary["left_in_review"] = max(summary["left_in_review"], remaining)
                break
        return {}

    def finalize(state: EState) -> EState:
        unf = run.drain()
        if run.down:
            unf.append(f"Batch stopped early: {run.down}")
        used = ledger.calls_used(conn, op["id"])
        cost = conn.execute("SELECT COALESCE(SUM(cost_micro),0) FROM ai_events WHERE operation_id=?", (op["id"],)).fetchone()[0]
        res = {"summary": summary, "calls_used": used, "cost_micro": cost, "notes": unf}
        status = "partial" if unf or summary["left_in_review"] else "succeeded"
        return {"status": status, "result": res}

    g: StateGraph[Any, Any, Any, Any] = StateGraph(EState)
    g.add_node("select", select)
    g.add_node("dispatch", dispatch)
    g.add_node("finalize", finalize)
    g.add_edge(START, "select")
    g.add_edge("select", "dispatch")
    g.add_edge("dispatch", "finalize")
    g.add_edge("finalize", END)
    status, result, err = "failed", None, None
    try:
        st = g.compile().invoke({})
        status, result = st["status"], st["result"]
    except Halt as h:
        status, err = h.status, h.message
    except Exception as e:  # noqa: BLE001
        status, err = "failed", f"Internal error ({type(e).__name__})"
    if (conn.execute("SELECT status FROM ai_operations WHERE id=?", (op["id"],)).fetchone() or {"status": ""})["status"] == "cancelled":
        return
    conn.execute("UPDATE ai_operations SET status=?, result=?, error=?, updated_at=? WHERE id=?",
                 (status, json.dumps(result) if result else None, err, now(), op["id"]))


# ------------------------------------------------------------------ review queue

def list_suggestions(conn: sqlite3.Connection, status: str = "proposed", limit: int = 50) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("""SELECT s.*, v.title, v.employer, sp.job_id FROM ai_suggestions s
        JOIN posting_versions v ON v.id=s.version_id JOIN source_postings sp ON sp.id=v.source_posting_id
        WHERE s.status=? AND json_extract(s.payload,'$.abstain') IS NULL ORDER BY s.id DESC LIMIT ?""", (status, limit)):
        out.append({"id": r["id"], "field": r["field"], "version_id": r["version_id"], "job_id": r["job_id"],
                    "title": r["title"], "employer": r["employer"], "status": r["status"],
                    "proposal": json.loads(r["payload"]), "created_at": r["created_at"]})
    return out


def decide(conn: sqlite3.Connection, sid: int, accept: bool, now: str) -> dict[str, Any]:
    r = conn.execute("""SELECT s.*, sp.job_id FROM ai_suggestions s JOIN posting_versions v ON v.id=s.version_id
        JOIN source_postings sp ON sp.id=v.source_posting_id WHERE s.id=?""", (sid,)).fetchone()
    if not r:
        raise AiError(404, "not_found", "Suggestion not found")
    if r["status"] != "proposed":
        raise AiError(409, "wrong_state", "This suggestion was already decided")
    p = json.loads(r["payload"])
    applied = False
    claimed = conn.execute("UPDATE ai_suggestions SET status=?, decided_at=? WHERE id=? AND status='proposed'",
                           ("accepted" if accept else "rejected", now, sid)).rowcount
    if not claimed:
        raise AiError(409, "wrong_state", "This suggestion was already decided")
    if accept and r["field"] == "role":
        try:
            analytics.set_overrides(conn, r["job_id"], {"role_family": p["family"], "seniority": p["seniority"]}, now)
        except analytics.AnalyticsError as e:
            conn.execute("UPDATE ai_suggestions SET status='proposed', decided_at=NULL WHERE id=?", (sid,))
            raise AiError(e.status, e.code, e.message) from None
        applied = True  # a versioned override: older snapshots keep the answer they were taken with
    return {"id": sid, "status": "accepted" if accept else "rejected", "applied_to_counts": applied}


__all__ = ["create_enrichment", "decide", "get_operation", "list_suggestions", "run_enrichment"]
