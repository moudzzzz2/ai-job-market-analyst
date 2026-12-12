"""All business operations. HTTP handlers, the worker and tests call these same functions."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

import httpx

from . import adapters, analytics, extract, labels, textproc
from .adapters import FetchResult, RawPosting, SourceError, ashby, greenhouse, lever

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
        provider, site, region = adapters.parse_board_url(url)
    except ValueError as e:
        raise ServiceError(422, "validation", str(e)) from e
    row = conn.execute("SELECT id FROM boards WHERE provider=? AND site=?",
                       (provider, site)).fetchone()
    if row:
        return {"id": row["id"], "created": False}
    name = (employer or "").strip() or site.replace("-", " ").replace("_", " ").title()
    cur = conn.execute("INSERT INTO boards(provider,site,employer,origin,added_at,region)"
                       " VALUES(?,?,?,?,?,?)", (provider, site, name, "user", now, region))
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
                    b.provider, b.site, b.employer, b.region FROM board_runs br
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
    fetchers = {"greenhouse": greenhouse.fetch, "lever": lever.fetch, "ashby": ashby.fetch}
    if provider not in fetchers:
        raise SourceError("unsupported", f"{provider} connector not available")
    return fetchers[provider]


def process_task(conn: sqlite3.Connection, task: dict[str, Any], deps: Deps) -> None:
    """Network I/O happens outside any transaction; publication is one short transaction."""
    now = deps.now()
    conn.execute("UPDATE boards SET last_attempt_at=? WHERE id=?", (now, task["board_id"]))
    try:
        with deps.http() as client:
            fetch = _fetcher(task["provider"])
            result = fetch(client, task["site"], deps.sleep, region=task.get("region", "global"))
    except SourceError as e:
        _fail_task(conn, task, f"{e.kind}: {e}", deps.now())
        _snapshot_if_run_done(conn, task, deps)
        return
    except Exception as e:  # noqa: BLE001 hostile/odd payload must fail this task, never kill the worker
        _fail_task(conn, task, f"malformed: {type(e).__name__}", deps.now())
        _snapshot_if_run_done(conn, task, deps)
        return
    try:
        publish_board(conn, task, result, deps.now())
    except StaleLease:
        return  # a newer attempt owns this task; drop the late commit
    except Exception as e:  # noqa: BLE001 publish rolled back; keep prior data, report, keep worker alive
        _fail_task(conn, task, f"publish failed: {type(e).__name__}", deps.now())
    _snapshot_if_run_done(conn, task, deps)


def _snapshot_if_run_done(conn: sqlite3.Connection, task: dict[str, Any], deps: Deps) -> None:
    try:
        analytics.snapshot_after_run(conn, task["task_id"], deps.now())
    except Exception:
        import logging
        logging.getLogger("jma").exception("snapshot after run failed")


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
    counts = {"new": 0, "merged": 0, "changed": 0, "unchanged": 0, "inactive": 0}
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


def _norm(s: str) -> str:
    return " ".join(unicodedata.normalize("NFC", s).lower().split())


def _find_merge_target(conn: sqlite3.Connection, employer: str, url_c: str | None,
                       req: str | None, provider: str, site: str) -> tuple[int, str] | None:
    """Strong identity only: same canonical posting URL, or same employer-scoped requisition.
    Only across *different* sources: a board reusing one requisition for several openings
    (observed live on Stripe and Canonical) must never be collapsed into one job."""
    same_source = """AND NOT EXISTS(SELECT 1 FROM source_postings o WHERE o.job_id=j.id
                     AND o.provider=? AND o.site=?)"""
    if url_c:  # employer must also agree: the URL is provider-supplied and untrusted
        r = conn.execute(f"""SELECT j.id FROM jobs j JOIN source_postings sp ON sp.job_id=j.id
            WHERE sp.canonical_url=? AND lower(j.employer)=? AND j.merged_into IS NULL
            {same_source} LIMIT 1""", (url_c, _norm(employer), provider, site)).fetchone()
        if r:
            return int(r[0]), "canonical_url"
    if req:
        r = conn.execute(f"""SELECT j.id FROM jobs j JOIN source_postings sp ON sp.job_id=j.id
            WHERE sp.requisition_id=? AND lower(j.employer)=? AND j.merged_into IS NULL
            {same_source} LIMIT 1""", (req, _norm(employer), provider, site)).fetchone()
        if r:
            return int(r[0]), "requisition_id"
    return None


def _flag_weak_matches(conn: sqlite3.Connection, job_id: int, employer: str, title: str,
                       locs: list[str], provider: str, site: str, now: str) -> None:
    """Same employer + title + a shared location on a *different source*: ask, do not merge."""
    mine = {_norm(x) for x in locs if x}
    if not mine:
        return
    rows = conn.execute("""SELECT j.id, v.locations, sp.provider, sp.site FROM jobs j
        JOIN source_postings sp ON sp.job_id=j.id
        JOIN posting_versions v ON v.source_posting_id=sp.id AND v.is_current=1
        WHERE j.id != ? AND j.merged_into IS NULL AND lower(j.employer)=? AND lower(j.title)=?""",
                        (job_id, _norm(employer), _norm(title))).fetchall()
    for r in rows:
        if (r["provider"], r["site"]) == (provider, site):
            continue  # same board: separate openings are normal
        if mine & {_norm(x) for x in json.loads(r["locations"])}:
            a, b = sorted((job_id, r["id"]))
            conn.execute("INSERT OR IGNORE INTO merge_candidates(job_a,job_b,reason,created_at)"
                         " VALUES(?,?,?,?)", (a, b, "same employer, title and location", now))


def _store_version(conn: sqlite3.Connection, board_id: int | None, provider: str, site: str,
                   p: RawPosting, employer: str, text: str, sections: list[textproc.Section],
                   now: str, user_maintained: bool) -> tuple[str, int]:
    locs = json.dumps(p.locations)
    content_hash = _h(p.title, employer, locs, text)  # meta kept out: provider extras alone are not a new version
    url_c = adapters.canonical_url(p.url)
    req = p.extra.get("requisition_id") or None
    sp = conn.execute("SELECT * FROM source_postings WHERE provider=? AND site=? AND external_id=?",
                      (provider, site, p.external_id)).fetchone()
    if sp is None:
        target = _find_merge_target(conn, employer, url_c, req, provider, site)
        if target:
            job_id, why = target
        else:
            job_id = int(conn.execute(
                "INSERT INTO jobs(employer,title,active,created_at) VALUES(?,?,1,?)",
                (employer, p.title, now)).lastrowid or 0)
            why = ""
        sp_id = int(conn.execute("""INSERT INTO source_postings(job_id,board_id,provider,site,
            external_id,url,canonical_url,requisition_id,active,user_maintained,first_seen,last_seen)
            VALUES(?,?,?,?,?,?,?,?,1,?,?,?)""",
                                 (job_id, board_id, provider, site, p.external_id, p.url, url_c,
                                  req, int(user_maintained), now, now)).lastrowid or 0)
        _insert_version(conn, sp_id, 1, p, employer, locs, text, content_hash, sections, now)
        if target:
            conn.execute("""INSERT INTO job_merges(at,action,source_posting_id,from_job_id,to_job_id,
                reason,actor) VALUES(?,?,?,?,?,?,?)""", (now, "merge", sp_id, None, job_id, why, "auto"))
            conn.execute("UPDATE jobs SET active=1 WHERE id=?", (job_id,))
        else:
            _flag_weak_matches(conn, job_id, employer, p.title, p.locations, provider, site, now)
        return ("merged" if target else "new"), job_id
    conn.execute("""UPDATE source_postings SET active=1, last_seen=?, url=?,
        canonical_url=COALESCE(?, canonical_url), requisition_id=COALESCE(?, requisition_id) WHERE id=?""",
                 (now, p.url or sp["url"], url_c, req, sp["id"]))
    cur = conn.execute("SELECT version_no, text_hash FROM posting_versions WHERE source_posting_id=?"
                       " AND is_current=1", (sp["id"],)).fetchone()
    if cur and cur["text_hash"] == content_hash:
        return "unchanged", sp["job_id"]
    conn.execute("UPDATE posting_versions SET is_current=0 WHERE source_posting_id=?", (sp["id"],))
    _insert_version(conn, sp["id"], (cur["version_no"] if cur else 0) + 1, p, employer, locs, text,
                    content_hash, sections, now)
    if conn.execute("SELECT COUNT(*) FROM source_postings WHERE job_id=?",
                    (sp["job_id"],)).fetchone()[0] == 1:  # a shared job keeps its own title
        conn.execute("UPDATE jobs SET title=?, employer=? WHERE id=?",
                     (p.title, employer, sp["job_id"]))
    return "changed", sp["job_id"]


def _insert_version(conn: sqlite3.Connection, sp_id: int, version_no: int, p: RawPosting,
                    employer: str, locs: str, text: str, content_hash: str,
                    sections: list[textproc.Section], now: str) -> None:
    vid = conn.execute("""INSERT INTO posting_versions(source_posting_id,version_no,title,employer,
        locations,text,text_hash,published_at,fetched_at,is_current,meta,extractor_version)
        VALUES(?,?,?,?,?,?,?,?,?,1,?,?)""",
                       (sp_id, version_no, p.title, employer, locs, text, content_hash,
                        p.published_at, now, json.dumps(p.extra, sort_keys=True),
                        extract.EXTRACTOR_VERSION)).lastrowid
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
    labels.derive_version(conn, int(vid or 0))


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
           WHERE lower(j.employer)=lower(?) AND lower(j.title)=lower(?) AND j.merged_into IS NULL""",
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
            tgt = conn.execute("SELECT merged_into FROM jobs WHERE id=?", (existing["job_id"],)).fetchone()
            return {"job_id": (tgt["merged_into"] if tgt and tgt["merged_into"] else existing["job_id"]),
                    "created": False}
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
              board_id: int | None, skill: str | None = None,
              cohort_ids: list[int] | None = None) -> dict[str, Any]:
    where: list[str] = []
    args: list[Any] = []
    if cohort_ids is None:
        where += ["j.active=1", "j.merged_into IS NULL"]
    else:  # an analytics filter or pinned snapshot already decided membership
        where.append("j.id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(cohort_ids))
    if board_id is not None:
        where.append("EXISTS(SELECT 1 FROM source_postings sp WHERE sp.job_id=j.id AND sp.board_id=?)")
        args.append(board_id)
    for tok in _fts_tokens(q) if q else []:  # each word may match in any section of the job
        # uncorrelated: the FTS match runs once, not once per job row (was O(jobs x matches))
        where.append("""j.id IN (SELECT sp.job_id FROM sections_fts f JOIN sections s ON s.id=f.rowid
            JOIN posting_versions v ON v.id=s.version_id AND v.is_current=1
            JOIN source_postings sp ON sp.id=v.source_posting_id WHERE sections_fts MATCH ?)""")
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
        ON v.source_posting_id=sp.id AND v.is_current=1 WHERE sp.job_id=?
        ORDER BY sp.active DESC, sp.id LIMIT 1""", (job_id,)).fetchone()
    return list(json.loads(r[0])) if r else []


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    j = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not j:
        raise ServiceError(404, "not_found", "Job not found")
    if j["merged_into"] is not None:
        raise ServiceError(404, "merged", f"This listing was merged into job {j['merged_into']}")
    v = conn.execute("""SELECT v.*, sp.url, sp.user_maintained, sp.provider FROM source_postings sp
        JOIN posting_versions v ON v.source_posting_id=sp.id AND v.is_current=1
        WHERE sp.job_id=? ORDER BY sp.active DESC, sp.id LIMIT 1""", (job_id,)).fetchone()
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
            "meta": json.loads(v["meta"]), "sources": _sources(conn, job_id),
            "sections": sections,
            "skills": [{"evidence_id": e["id"], "skill": e["skill"], "level": e["level"],
                        "quote": e["quote"], "quote_start": e["quote_start"],
                        "quote_end": e["quote_end"], "section_id": e["section_id"]} for e in ev]}


def _sources(conn: sqlite3.Connection, job_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("""SELECT sp.id, sp.provider, sp.site, sp.url, sp.active, sp.user_maintained,
        sp.first_seen, sp.last_seen, sp.requisition_id FROM source_postings sp WHERE sp.job_id=?
        ORDER BY sp.id""", (job_id,)).fetchall()
    return [{**dict(r), "active": bool(r["active"]), "user_maintained": bool(r["user_maintained"])}
            for r in rows]


# ---------------------------------------------------------------- duplicate review

def list_merge_candidates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("""SELECT m.id, m.reason, m.created_at, ja.id AS a_id, ja.title AS a_title,
        ja.employer AS employer, jb.id AS b_id, jb.title AS b_title FROM merge_candidates m
        JOIN jobs ja ON ja.id=m.job_a JOIN jobs jb ON jb.id=m.job_b
        WHERE m.status='open' AND ja.merged_into IS NULL AND jb.merged_into IS NULL
        ORDER BY m.id LIMIT 200""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["a_sources"], d["b_sources"] = _sources(conn, r["a_id"]), _sources(conn, r["b_id"])
        d["a_locations"], d["b_locations"] = (_job_locations(conn, r["a_id"]),
                                              _job_locations(conn, r["b_id"]))
        out.append(d)
    return out


def decide_merge(conn: sqlite3.Connection, cand_id: int, action: str, now: str) -> dict[str, Any]:
    if action not in ("merge", "dismiss"):
        raise ServiceError(422, "validation", "Invalid field(s): action")
    conn.execute("BEGIN IMMEDIATE")
    try:
        c = conn.execute("SELECT * FROM merge_candidates WHERE id=?", (cand_id,)).fetchone()
        if not c:
            raise ServiceError(404, "not_found", "Candidate not found")
        if c["status"] != "open":
            raise ServiceError(409, "already_decided", f"Candidate already {c['status']}")
        if action == "dismiss":
            conn.execute("UPDATE merge_candidates SET status='dismissed', decided_at=? WHERE id=?",
                         (now, cand_id))
        else:
            keep, gone = c["job_a"], c["job_b"]
            for sp in conn.execute("SELECT id FROM source_postings WHERE job_id=?", (gone,)).fetchall():
                conn.execute("UPDATE source_postings SET job_id=? WHERE id=?", (keep, sp["id"]))
                conn.execute("""INSERT INTO job_merges(at,action,source_posting_id,from_job_id,to_job_id,
                    reason,actor) VALUES(?,?,?,?,?,?,?)""",
                             (now, "merge", sp["id"], gone, keep, c["reason"], "user"))
            conn.execute("UPDATE jobs SET merged_into=?, active=0 WHERE id=?", (keep, gone))
            _refresh_job_activity(conn, {keep})
            conn.execute("UPDATE merge_candidates SET status='accepted', decided_at=? WHERE id=?",
                         (now, cand_id))
            conn.execute("""UPDATE merge_candidates SET status='dismissed', decided_at=?
                WHERE status='open' AND (job_a=? OR job_b=?) AND id!=?""", (now, gone, gone, cand_id))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"id": cand_id, "status": "accepted" if action == "merge" else "dismissed"}


def split_source(conn: sqlite3.Connection, job_id: int, source_posting_id: int,
                 now: str) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        sp = conn.execute("SELECT * FROM source_postings WHERE id=? AND job_id=?",
                          (source_posting_id, job_id)).fetchone()
        if not sp:
            raise ServiceError(404, "not_found", "Source not found on this job")
        if conn.execute("SELECT COUNT(*) FROM source_postings WHERE job_id=?",
                        (job_id,)).fetchone()[0] < 2:
            raise ServiceError(409, "not_splittable", "A job needs at least two sources to split")
        v = conn.execute("SELECT title, employer FROM posting_versions WHERE source_posting_id=?"
                         " AND is_current=1", (source_posting_id,)).fetchone()
        new_id = int(conn.execute("INSERT INTO jobs(employer,title,active,created_at) VALUES(?,?,1,?)",
                                  (v["employer"], v["title"], now)).lastrowid or 0)
        conn.execute("UPDATE source_postings SET job_id=? WHERE id=?", (new_id, source_posting_id))
        conn.execute("""INSERT INTO job_merges(at,action,source_posting_id,from_job_id,to_job_id,
            reason,actor) VALUES(?,?,?,?,?,?,?)""",
                     (now, "split", source_posting_id, job_id, new_id, "user split", "user"))
        a, b = sorted((job_id, new_id))  # never auto-suggest the same pair again
        conn.execute("""INSERT OR IGNORE INTO merge_candidates(job_a,job_b,reason,status,created_at,
            decided_at) VALUES(?,?,?,?,?,?)""", (a, b, "split by user", "dismissed", now, now))
        _refresh_job_activity(conn, {job_id, new_id})
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"job_id": new_id}


# ---------------------------------------------------------------- connection test

_test_slot = threading.Semaphore(2)


def test_connection(url: str, deps: Deps) -> dict[str, Any]:
    """Fetch a board without saving anything, so the user sees what a refresh would collect."""
    if not _test_slot.acquire(blocking=False):
        raise ServiceError(429, "busy", "Two connection tests are already running; try again shortly")
    try:
        return _test_connection(url, deps)
    finally:
        _test_slot.release()


def _test_connection(url: str, deps: Deps) -> dict[str, Any]:
    try:
        provider, site, region = adapters.parse_board_url(url)
    except ValueError as e:
        raise ServiceError(422, "validation", str(e)) from e
    try:
        with deps.http() as client:
            res = _fetcher(provider)(client, site, deps.sleep, region=region)
    except SourceError as e:
        return {"ok": False, "provider": provider, "site": site, "region": region,
                "error": f"{e.kind}: {e}"}
    return {"ok": True, "provider": provider, "site": site, "region": region,
            "postings": len(res.postings), "complete": res.complete, "note": res.note,
            "sample_titles": [p.title for p in res.postings[:3]],
            "employer_guess": next((p.employer for p in res.postings if p.employer), None)}


# ---------------------------------------------------------------- derived-data rebuild

def backfill_canonical_urls(conn: sqlite3.Connection) -> int:
    """Rows written before canonical_url existed carry a lowercased raw URL; recompute them with
    the one canonical form so dedup also matches older data. Idempotent."""
    n = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for r in conn.execute("SELECT id, url, canonical_url FROM source_postings WHERE url != ''").fetchall():
            c = adapters.canonical_url(r["url"])
            if c != r["canonical_url"]:
                conn.execute("UPDATE source_postings SET canonical_url=? WHERE id=?", (c, r["id"]))
                n += 1
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return n


def reextract_stale(conn: sqlite3.Connection, batch: int = 200) -> int:
    """Re-derive section kinds and skill evidence from stored text for versions produced by an
    older extractor. Posting text, versions and FTS rows are untouched; one transaction per batch."""
    done = 0
    while True:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM posting_versions WHERE extractor_version != ? LIMIT ?",
            (extract.EXTRACTOR_VERSION, batch))]
        if not ids:
            return done
        conn.execute("BEGIN IMMEDIATE")
        try:
            skill_ids = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM skills")}
            for name, spec in extract.dictionary().items():
                if name not in skill_ids:
                    skill_ids[name] = int(conn.execute(
                        "INSERT INTO skills(name,category) VALUES(?,?)",
                        (name, spec["category"])).lastrowid or 0)
            for vid in ids:
                text = conn.execute("SELECT text FROM posting_versions WHERE id=?", (vid,)).fetchone()[0]
                rows = conn.execute("SELECT * FROM sections WHERE version_id=? ORDER BY ordinal",
                                    (vid,)).fetchall()
                secs = []
                for s in rows:
                    kind = textproc.classify_heading(s["heading"])
                    conn.execute("UPDATE sections SET kind=? WHERE id=?", (kind, s["id"]))
                    secs.append(textproc.Section(s["ordinal"], s["heading"], kind, s["start_off"],
                                                 s["end_off"], s["text"]))
                sec_ids = {s["ordinal"]: s["id"] for s in rows}
                conn.execute("DELETE FROM skill_evidence WHERE version_id=?", (vid,))
                for e in extract.extract(text, secs):
                    conn.execute("""INSERT INTO skill_evidence(version_id,skill_id,section_id,level,
                        match_start,match_end,quote_start,quote_end,quote,extractor_version)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",
                                 (vid, skill_ids[e.skill], sec_ids[e.section_ordinal], e.level,
                                  e.match_start, e.match_end, e.quote_start, e.quote_end,
                                  text[e.quote_start:e.quote_end], extract.EXTRACTOR_VERSION))
                conn.execute("UPDATE posting_versions SET extractor_version=? WHERE id=?",
                             (extract.EXTRACTOR_VERSION, vid))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        done += len(ids)
