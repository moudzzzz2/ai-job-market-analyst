"""Saved study tasks. The evidence is copied in, so a task stays readable after a job closes."""
import json
import sqlite3
from typing import Any

from .ai_service import AiError


def _view(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    for k in ("filters", "facts", "quotes"):
        d[k] = json.loads(d[k])
    return d


def save(conn: sqlite3.Connection, operation_id: int, index: int, now: str) -> tuple[dict[str, Any], bool]:
    op = conn.execute("SELECT * FROM ai_operations WHERE id=? AND kind='question'", (operation_id,)).fetchone()
    res = json.loads(op["result"]) if op and op["result"] else None
    if not res or not 0 <= index < len(res.get("study_actions", [])):
        raise AiError(404, "not_found", "That answer has no such suggested task")
    a = res["study_actions"][index]
    facts = [f for f in res["measured_demand"] if f["id"] in a["fact_ids"]]
    quotes = [q for q in res["employer_quotes"] if q["passage_id"] in a["passage_ids"]]
    cur = conn.execute(
        "INSERT OR IGNORE INTO study_tasks(operation_id,action_index,snapshot_id,skill,exercise,completion_test,label,"
        "question,filters,facts,quotes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (operation_id, index, op["snapshot_id"], a["skill"], a["exercise"], a["completion_test"], a["label"],
         op["question"], json.dumps(res["filters"]), json.dumps(facts), json.dumps(quotes), now, now))
    row = conn.execute("SELECT * FROM study_tasks WHERE operation_id=? AND action_index=?", (operation_id, index)).fetchone()
    return _view(row), cur.rowcount == 1


def listing(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_view(r) for r in conn.execute("SELECT * FROM study_tasks ORDER BY id DESC LIMIT 500")]


def update(conn: sqlite3.Connection, task_id: int, status: str | None, note: str | None, now: str) -> dict[str, Any]:
    if not conn.execute("SELECT 1 FROM study_tasks WHERE id=?", (task_id,)).fetchone():
        raise AiError(404, "not_found", "Task not found")
    conn.execute("UPDATE study_tasks SET status=COALESCE(?,status), note=COALESCE(?,note), updated_at=? WHERE id=?",
                 (status, note, now, task_id))
    return _view(conn.execute("SELECT * FROM study_tasks WHERE id=?", (task_id,)).fetchone())
