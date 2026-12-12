"""All business operations. HTTP handlers, the worker and tests call these same functions."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

import httpx

from . import adapters, extract, textproc
from .adapters import FetchResult, RawPosting, SourceError, greenhouse

LEASE_SECONDS = 120
MAX_ATTEMPTS = 3


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0), follow_redirects=False,
                        headers={"User-Agent": "jma-local/0.1"})


@dataclass
class Deps:
    """Injected clock, sleep and HTTP client factory (deterministic failure tests)."""
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    sleep: Callable[[float], None] = time.sleep
    http: Callable[[], httpx.Client] = _client
    extra: dict[str, Any] = field(default_factory=dict)

    def now(self) -> str:
        return self.clock().isoformat()


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class StaleLease(Exception):
    pass


def _h(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


# ---------------------------------------------------------------- boards

def seed_starter_boards(conn: sqlite3.Connection, now: str) -> None:
    data = json.loads(resources.files("jma.data").joinpath("starter_boards.json").read_text())
    for b in data["boards"]:
        conn.execute("INSERT OR IGNORE INTO boards(provider,site,employer,hq_country,origin,added_at)"
                     " VALUES(?,?,?,?,?,?)",
                     (b["provider"], b["site"], b["employer"], b.get("hq_country"), "starter", now))


def add_board(conn: sqlite3.Connection, url: str, employer: str | None, now: str) -> dict[str, Any]:
    try:
        provider, site = adapters.parse_board_url(url)
    except ValueError as e:
        raise ServiceError(422, "validation", str(e)) from e
    row = conn.execute("SELECT id FROM boards WHERE provider=? AND site=?",
                       (provider, site)).fetchone()
    if row:
        return {"id": row["id"], "created": False}
    name = (employer or "").strip() or site.replace("-", " ").replace("_", " ").title()
    cur = conn.execute("INSERT INTO boards(provider,site,employer,origin,added_at) VALUES(?,?,?,?,?)",
                       (provider, site, name, "user", now))
    return {"id": cur.lastrowid, "created": True}


def list_boards(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("""
        SELECT b.*, (SELECT COUNT(*) FROM source_postings sp WHERE sp.board_id=b.id AND sp.active=1)
               AS active_jobs FROM boards b ORDER BY b.employer""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = json.loads(d["tags"])
        d["stale"] = d["last_status"] in ("failed", "partial")
        out.append(d)
    return out


# ---------------------------------------------------------------- refresh queue

def start_refresh(conn: sqlite3.Connection, board_ids: list[int] | None, idem_key: str | None,
                  now: str) -> dict[str, Any]:
    ids = sorted(set(board_ids)) if board_ids else [
        r[0] for r in conn.execute("SELECT id FROM boards WHERE tracked=1 ORDER BY id")]
    if not ids:
        raise ServiceError(422, "validation", "No boards to refresh")
    known = {r[0] for r in conn.execute(
        f"SELECT id FROM boards WHERE id IN ({','.join('?' * len(ids))})", ids)}
    if known != set(ids):
        raise ServiceError(422, "validation", "Unknown board id")
    key = ",".join(map(str, ids))
    body_hash = _h(key)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if idem_key:
            r = conn.execute("SELECT id, body_hash FROM runs WHERE idem_key=?",
                             (idem_key,)).fetchone()
            if r:
                if r["body_hash"] != body_hash:
                    raise ServiceError(409, "idempotency_conflict",
                                       "Idempotency key reused with a different request")
                conn.execute("COMMIT")
                return {"run_id": r["id"], "joined": True}
        active = conn.execute("SELECT id FROM runs WHERE board_key=? AND status IN "
                              "('queued','running') ORDER BY id LIMIT 1", (key,)).fetchone()
        if active:
            conn.execute("COMMIT")
            return {"run_id": active["id"], "joined": True}
        cur = conn.execute("INSERT INTO runs(status,board_key,idem_key,body_hash,created_at)"
                           " VALUES('queued',?,?,?,?)", (key, idem_key, body_hash, now))
        run_id = cur.lastrowid
        for b in ids:
            conn.execute("INSERT INTO board_runs(run_id,board_id,status) VALUES(?,?, 'queued')",
                         (run_id, b))
        conn.execute("COMMIT")
        return {"run_id": run_id, "joined": False}
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def get_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not r:
        raise ServiceError(404, "not_found", "Run not found")
    brs = conn.execute("""SELECT br.*, b.employer FROM board_runs br JOIN boards b ON b.id=br.board_id
                          WHERE run_id=? ORDER BY br.id""", (run_id,)).fetchall()
    boards = []
    for br in brs:
        d = dict(br)
        d["counts"] = json.loads(d["counts"]) if d["counts"] else None
        boards.append(d)
    return {"id": r["id"], "status": r["status"], "created_at": r["created_at"],
            "finished_at": r["finished_at"], "boards": boards}


def claim_next(conn: sqlite3.Connection, now: str) -> dict[str, Any] | None:
    """Claim a queued or lease-expired task, bumping the fencing token (`attempt`)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        while True:
            row = conn.execute("""SELECT id, attempt, board_id FROM board_runs WHERE status='queued'
                   OR (status='running' AND lease_expires_at < ?) ORDER BY id LIMIT 1""",
                               (now,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            if row["attempt"] < MAX_ATTEMPTS:
                break
            err = "worker lease expired too many times"
            conn.execute("UPDATE board_runs SET status='failed', finished_at=?, error=? WHERE id=?",
                         (now, err, row["id"]))
            conn.execute("UPDATE boards SET last_status='failed', last_error=? WHERE id=?",
                         (err, row["board_id"]))
            _finish_run_if_done(conn, row["id"], now)
        lease = (datetime.fromisoformat(now) + timedelta(seconds=LEASE_SECONDS)).isoformat()
        conn.execute("""UPDATE runs SET status='running' WHERE status='queued' AND id=(
                        SELECT run_id FROM board_runs WHERE id=?)""", (row["id"],))
        conn.execute("""UPDATE board_runs SET status='running', attempt=attempt+1,
                        lease_expires_at=?, started_at=COALESCE(started_at,?) WHERE id=?""",
                     (lease, now, row["id"]))
        task = conn.execute("""SELECT br.id AS task_id, br.attempt AS token, b.id AS board_id,
                    b.provider, b.site, b.employer FROM board_runs br
                    JOIN boards b ON b.id=br.board_id WHERE br.id=?""", (row["id"],)).fetchone()
        conn.execute("COMMIT")
        return dict(task)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _finish_run_if_done(conn: sqlite3.Connection, task_id: int, now: str) -> None:
    run_id = conn.execute("SELECT run_id FROM board_runs WHERE id=?", (task_id,)).fetchone()[0]
    sts = [r[0] for r in conn.execute("SELECT status FROM board_runs WHERE run_id=?", (run_id,))]
    if any(s in ("queued", "running") for s in sts):
        return
    final = ("succeeded" if all(s == "succeeded" for s in sts)
             else "failed" if all(s == "failed" for s in sts) else "partial")
    conn.execute("UPDATE runs SET status=?, finished_at=? WHERE id=?", (final, now, run_id))


def _fetcher(provider: str) -> Callable[..., FetchResult]:
    if provider == "greenhouse":
        return greenhouse.fetch
    raise SourceError("unsupported", f"{provider} connector not available yet")


def process_task(conn: sqlite3.Connection, task: dict[str, Any], deps: Deps) -> None:
    """Network I/O happens outside any transaction; publication is one short transaction."""
    now = deps.now()
    conn.execute("UPDATE boards SET last_attempt_at=? WHERE id=?", (now, task["board_id"]))
    try:
        with deps.http() as client:
            fetch = _fetcher(task["provider"])
            result = fetch(client, task["site"], deps.sleep)
    except SourceError as e:
        _fail_task(conn, task, f"{e.kind}: {e}", deps.now())
        return
    except Exception as e:  # noqa: BLE001 hostile/odd payload must fail this task, never kill the worker
        _fail_task(conn, task, f"malformed: {type(e).__name__}", deps.now())
        return
    try:
        publish_board(conn, task, result, deps.now())
    except StaleLease:
        return  # a newer attempt owns this task; drop the late commit
    except Exception as e:  # noqa: BLE001 publish rolled back; keep prior data, report, keep worker alive
        _fail_task(conn, task, f"publish failed: {type(e).__name__}", deps.now())


def _fail_task(conn: sqlite3.Connection, task: dict[str, Any], error: str, now: str) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _holds_lease(conn, task):
            conn.execute("ROLLBACK")
            return
        conn.execute("UPDATE board_runs SET status='failed', finished_at=?, error=? WHERE id=?",
                     (now, error, task["task_id"]))
        conn.execute("UPDATE boards SET last_status='failed', last_error=? WHERE id=?",
                     (error, task["board_id"]))
        _finish_run_if_done(conn, task["task_id"], now)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _holds_lease(conn: sqlite3.Connection, task: dict[str, Any]) -> bool:
    r = conn.execute("SELECT status, attempt FROM board_runs WHERE id=?",
                     (task["task_id"],)).fetchone()
    return bool(r and r["status"] == "running" and r["attempt"] == task["token"])


# ---------------------------------------------------------------- publication

def publish_board(conn: sqlite3.Connection, task: dict[str, Any], result: FetchResult,
                  now: str) -> dict[str, int]:
    counts = {"new": 0, "changed": 0, "unchanged": 0, "inactive": 0}
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _holds_lease(conn, task):
            raise StaleLease()
        board = conn.execute("SELECT * FROM boards WHERE id=?", (task["board_id"],)).fetchone()
        seen: set[str] = set()
        touched_jobs: set[int] = set()
        for p in result.postings:
            seen.add(p.external_id)
            outcome, job_id = _upsert_posting(conn, board, p, now)
            counts[outcome] += 1
            touched_jobs.add(job_id)
        if result.complete and not result.postings and conn.execute(
                "SELECT 1 FROM source_postings WHERE board_id=? AND active=1", (board["id"],)).fetchone():
            # An empty 200 over a board that had listings is indistinguishable from a bad read.
            result = FetchResult(result.postings, False, "empty read; kept previous listings")
        if result.complete:
            rows = conn.execute("""SELECT id, job_id FROM source_postings
                WHERE board_id=? AND active=1 AND user_maintained=0""", (board["id"],)).fetchall()
            for r in rows:
                ext = conn.execute("SELECT external_id FROM source_postings WHERE id=?",
                                   (r["id"],)).fetchone()[0]
                if ext not in seen:
                    conn.execute("UPDATE source_postings SET active=0 WHERE id=?", (r["id"],))
                    counts["inactive"] += 1
                    touched_jobs.add(r["job_id"])
        _refresh_job_activity(conn, touched_jobs)
        status = "succeeded" if result.complete else "partial"
        conn.execute("UPDATE board_runs SET status=?, finished_at=?, counts=?, error=? WHERE id=?",
                     (status, now, json.dumps(counts), result.note, task["task_id"]))
        if result.complete:
            conn.execute("UPDATE boards SET last_success_at=?, last_status='succeeded',"
                         " last_error=NULL WHERE id=?", (now, board["id"]))
        else:
            conn.execute("UPDATE boards SET last_status='partial', last_error=? WHERE id=?",
                         (result.note, board["id"]))
        _finish_run_if_done(conn, task["task_id"], now)
        conn.execute("COMMIT")
        return counts
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _upsert_posting(conn: sqlite3.Connection, board: sqlite3.Row, p: RawPosting,
                    now: str) -> tuple[str, int]:
    employer = p.employer or board["employer"]
    text, _, sections = textproc.build(p.content, p.is_html)
    return _store_version(conn, board["id"], board["provider"], board["site"], p, employer,
                          text, sections, now, user_maintained=False)


def _store_version(conn: sqlite3.Connection, board_id: int | None, provider: str, site: str,
                   p: RawPosting, employer: str, text: str, sections: list[textproc.Section],
                   now: str, user_maintained: bool) -> tuple[str, int]:
    locs = json.dumps(p.locations)
    content_hash = _h(p.title, employer, locs, text)
    sp = conn.execute("SELECT * FROM source_postings WHERE provider=? AND site=? AND external_id=?",
                      (provider, site, p.external_id)).fetchone()
    if sp is None:
        job_id = conn.execute("INSERT INTO jobs(employer,title,active,created_at) VALUES(?,?,1,?)",
                              (employer, p.title, now)).lastrowid
        sp_id = conn.execute("""INSERT INTO source_postings(job_id,board_id,provider,site,external_id,
            url,active,user_maintained,first_seen,last_seen) VALUES(?,?,?,?,?,?,1,?,?,?)""",
                             (job_id, board_id, provider, site, p.external_id, p.url,
                              int(user_maintained), now, now)).lastrowid
        _insert_version(conn, int(sp_id or 0), 1, p, employer, locs, text, content_hash, sections, now)
        return "new", int(job_id or 0)
    conn.execute("UPDATE source_postings SET active=1, last_seen=?, url=? WHERE id=?",
                 (now, p.url or sp["url"], sp["id"]))
    cur = conn.execute("SELECT version_no, text_hash FROM posting_versions WHERE source_posting_id=?"
                       " AND is_current=1", (sp["id"],)).fetchone()
    if cur and cur["text_hash"] == content_hash:
        return "unchanged", sp["job_id"]
    conn.execute("UPDATE posting_versions SET is_current=0 WHERE source_posting_id=?", (sp["id"],))
    _insert_version(conn, sp["id"], (cur["version_no"] if cur else 0) + 1, p, employer, locs, text,
                    content_hash, sections, now)
    conn.execute("UPDATE jobs SET title=?, employer=? WHERE id=?", (p.title, employer, sp["job_id"]))
    return "changed", sp["job_id"]


def _insert_version(conn: sqlite3.Connection, sp_id: int, version_no: int, p: RawPosting,
                    employer: str, locs: str, text: str, content_hash: str,
                    sections: list[textproc.Section], now: str) -> None:
    vid = conn.execute("""INSERT INTO posting_versions(source_posting_id,version_no,title,employer,
        locations,text,text_hash,published_at,fetched_at,is_current) VALUES(?,?,?,?,?,?,?,?,?,1)""",
                       (sp_id, version_no, p.title, employer, locs, text, content_hash,
                        p.published_at, now)).lastrowid
    sec_ids: dict[int, int] = {}
    for s in sections:
        sid = conn.execute("""INSERT INTO sections(version_id,ordinal,heading,kind,start_off,end_off,
            text) VALUES(?,?,?,?,?,?,?)""", (vid, s.ordinal, s.heading, s.kind, s.start, s.end,
                                              s.text)).lastrowid
        conn.execute("INSERT INTO sections_fts(rowid,text) VALUES(?,?)", (sid, s.text))
        sec_ids[s.ordinal] = int(sid or 0)
    for name, spec in extract.dictionary().items():
        conn.execute("INSERT OR IGNORE INTO skills(name,category) VALUES(?,?)",
                     (name, spec["category"]))
    skill_ids = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM skills")}
    for e in extract.extract(text, sections):
        conn.execute("""INSERT INTO skill_evidence(version_id,skill_id,section_id,level,match_start,
            match_end,quote_start,quote_end,quote,extractor_version) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                     (vid, skill_ids[e.skill], sec_ids[e.section_ordinal], e.level, e.match_start,
                      e.match_end, e.quote_start, e.quote_end, text[e.quote_start:e.quote_end],
                      extract.EXTRACTOR_VERSION))


def _refresh_job_activity(conn: sqlite3.Connection, job_ids: set[int]) -> None:
    for jid in job_ids:
        conn.execute("""UPDATE jobs SET active=EXISTS(SELECT 1 FROM source_postings
            WHERE job_id=? AND active=1) WHERE id=?""", (jid, jid))


# ---------------------------------------------------------------- manual import

def _norm_import(d: dict[str, Any]) -> dict[str, str]:
    n = {k: unicodedata.normalize("NFC", (d.get(k) or "").strip())
         for k in ("employer", "title", "location", "text", "url")}
    for k in ("employer", "title", "text"):
        if not n[k]:
            raise ServiceError(422, "validation", f"Invalid field(s): {k}")
    if n["url"] and not n["url"].startswith("https://"):
        raise ServiceError(422, "validation", "Invalid field(s): url")
    return n


def preview_import(conn: sqlite3.Connection, d: dict[str, Any]) -> dict[str, Any]:
    n = _norm_import(d)
    text, _, sections = textproc.build(n["text"], False)
    ev = extract.extract(text, sections)
    dups = [dict(r) for r in conn.execute(
        """SELECT j.id AS job_id, j.title, j.employer, j.active FROM jobs j
           WHERE lower(j.employer)=lower(?) AND lower(j.title)=lower(?)""",
        (n["employer"], n["title"]))]
    return {"normalized": n, "preview_hash": _h(*[n[k] for k in sorted(n)]),
            "skills": sorted({e.skill for e in ev if e.level != "negated"}),
            "sections": [s.heading for s in sections], "chars": len(text),
            "duplicates": dups, "label": "user-maintained"}


def confirm_import(conn: sqlite3.Connection, d: dict[str, Any], now: str) -> dict[str, Any]:
    op = str(d.get("operation_id") or "")
    if not op:
        raise ServiceError(422, "validation", "Invalid field(s): operation_id")
    prev = preview_import(conn, d)
    if d.get("preview_hash") != prev["preview_hash"]:
        raise ServiceError(409, "stale_preview", "Input changed since preview; preview again")
    n = prev["normalized"]
    ext = _h(n["employer"].lower(), n["title"].lower(), n["location"].lower(), n["text"])[:24]
    p = RawPosting(ext, n["url"], n["title"], n["employer"], [n["location"]] if n["location"] else [],
                   n["text"], False, None)
    text, _, sections = textproc.build(n["text"], False)
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute("SELECT job_id, body_hash FROM imports WHERE operation_id=?",
                                (op,)).fetchone()
        if existing:  # checked inside the write lock: concurrent confirms cannot both insert
            conn.execute("ROLLBACK")
            if existing["body_hash"] != prev["preview_hash"]:
                raise ServiceError(409, "idempotency_conflict",
                                   "operation_id reused with different content")
            return {"job_id": existing["job_id"], "created": False}
        outcome, job_id = _store_version(conn, None, "manual", "manual", p, n["employer"], text,
                                         sections, now, user_maintained=True)
        conn.execute("INSERT INTO imports(operation_id,body_hash,job_id,created_at) VALUES(?,?,?,?)",
                     (op, prev["preview_hash"], job_id, now))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"job_id": job_id, "created": outcome == "new"}


# ---------------------------------------------------------------- read models

def list_jobs(conn: sqlite3.Connection, cursor: int | None, limit: int, q: str | None,
              board_id: int | None, skill: str | None = None) -> dict[str, Any]:
    where: list[str] = ["j.active=1"]
    args: list[Any] = []
    if board_id is not None:
        where.append("EXISTS(SELECT 1 FROM source_postings sp WHERE sp.job_id=j.id AND sp.board_id=?)")
        args.append(board_id)
    for tok in _fts_tokens(q) if q else []:  # each word may match in any section of the job
        where.append("""EXISTS(SELECT 1 FROM source_postings sp JOIN posting_versions v
            ON v.source_posting_id=sp.id AND v.is_current=1 JOIN sections s ON s.version_id=v.id
            WHERE sp.job_id=j.id AND s.id IN (SELECT rowid FROM sections_fts WHERE sections_fts MATCH ?))""")
        args.append(f'"{tok}"')
    if skill:
        where.append("""EXISTS(SELECT 1 FROM source_postings sp JOIN posting_versions v
            ON v.source_posting_id=sp.id AND v.is_current=1 JOIN skill_evidence e ON e.version_id=v.id
            JOIN skills k ON k.id=e.skill_id WHERE sp.job_id=j.id AND k.name=? AND e.level!='negated')""")
        args.append(skill)
    base = " AND ".join(where)
    total = conn.execute(f"SELECT COUNT(*) FROM jobs j WHERE {base}", args).fetchone()[0]
    page_where, page_args = (base, args) if cursor is None else (base + " AND j.id < ?",
                                                                 [*args, cursor])
    rows = conn.execute(f"SELECT j.id,j.employer,j.title FROM jobs j WHERE {page_where}"
                        " ORDER BY j.id DESC LIMIT ?", [*page_args, limit + 1]).fetchall()
    items = [dict(r) for r in rows[:limit]]
    for it in items:
        it["locations"] = _job_locations(conn, it["id"])
    return {"count": total, "items": items,
            "next_cursor": items[-1]["id"] if len(rows) > limit and items else None}


def _fts_tokens(q: str) -> list[str]:
    toks = [t for t in "".join(c if c.isalnum() else " " for c in q).split() if t][:8]
    if not toks:
        raise ServiceError(422, "validation", "Invalid field(s): q")
    return toks


def _job_locations(conn: sqlite3.Connection, job_id: int) -> list[str]:
    r = conn.execute("""SELECT v.locations FROM source_postings sp JOIN posting_versions v
        ON v.source_posting_id=sp.id AND v.is_current=1 WHERE sp.job_id=? ORDER BY sp.id LIMIT 1""",
                     (job_id,)).fetchone()
    return list(json.loads(r[0])) if r else []


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    j = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not j:
        raise ServiceError(404, "not_found", "Job not found")
    v = conn.execute("""SELECT v.*, sp.url, sp.user_maintained, sp.provider FROM source_postings sp
        JOIN posting_versions v ON v.source_posting_id=sp.id AND v.is_current=1
        WHERE sp.job_id=? ORDER BY sp.id LIMIT 1""", (job_id,)).fetchone()
    if not v:
        raise ServiceError(404, "not_found", "Job has no stored text")
    secs = conn.execute("SELECT * FROM sections WHERE version_id=? ORDER BY ordinal",
                        (v["id"],)).fetchall()
    ev = conn.execute("""SELECT e.*, k.name AS skill FROM skill_evidence e JOIN skills k ON k.id=e.skill_id
        WHERE e.version_id=? ORDER BY e.match_start""", (v["id"],)).fetchall()
    sections = []
    for s in secs:
        segs, pos = [], s["start_off"]
        for e in (e for e in ev if e["section_id"] == s["id"] and e["level"] != "negated"):
            if e["match_start"] < pos:
                continue  # overlapping match: keep the first
            if e["match_start"] > pos:
                segs.append({"text": v["text"][pos:e["match_start"]]})
            segs.append({"text": v["text"][e["match_start"]:e["match_end"]],
                         "skill": e["skill"], "level": e["level"], "evidence_id": e["id"]})
            pos = e["match_end"]
        if pos < s["end_off"]:
            segs.append({"text": v["text"][pos:s["end_off"]]})
        sections.append({"id": s["id"], "heading": s["heading"], "kind": s["kind"],
                         "start": s["start_off"], "end": s["end_off"], "segments": segs})
    return {"id": j["id"], "title": v["title"], "employer": v["employer"], "active": bool(j["active"]),
            "url": v["url"] or None, "version_id": v["id"], "version_no": v["version_no"],
            "fetched_at": v["fetched_at"], "published_at": v["published_at"],
            "locations": json.loads(v["locations"]), "user_maintained": bool(v["user_maintained"]),
            "sections": sections,
            "skills": [{"evidence_id": e["id"], "skill": e["skill"], "level": e["level"],
                        "quote": e["quote"], "quote_start": e["quote_start"],
                        "quote_end": e["quote_end"], "section_id": e["section_id"]} for e in ev]}
