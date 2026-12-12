"""Cohorts, snapshots and the read-only analytics tools (coverage, rank_skills, compare_markets,
find_evidence, get_job_version, compare_snapshots). One cohort builder feeds all of them, so a
count and the jobs behind it can never disagree.

Denominator: distinct active, non-merged jobs matching the filters whose description has at
least MIN_DESC_CHARS non-blank characters (``analyzable``). Each job contributes once per skill,
at its strongest non-negated level. Everything is deterministic SQL: zero model calls.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from . import extract, geo, labels

MIN_DESC_CHARS = 20
SPARSE_MIN_JOBS = 10  # product defaults, to be tested (PRD section 4)
SPARSE_MIN_EMPLOYERS = 3
STALE_DAYS = 7
BIG = 2**62
ARRANGEMENTS = ("onsite", "hybrid", "remote", "unknown")
RemoteMode = Literal["any", "only", "exclude", "unknown_eligibility"]
LEVEL_LABELS = {"required": "Explicitly required", "preferred": "Preferred / nice to have",
                "mentioned": "Mentioned, no requirement level", "any": "Any positive mention"}


class AnalyticsError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Filters(BaseModel):
    roles: list[str] = Field(default_factory=list, max_length=20)
    countries: list[str] = Field(default_factory=list, max_length=100)
    presets: list[str] = Field(default_factory=list, max_length=10)
    seniority: list[str] = Field(default_factory=list, max_length=10)
    arrangement: list[str] = Field(default_factory=list, max_length=4)
    remote: RemoteMode = "any"
    snapshot_id: int | None = Field(default=None, ge=1, le=BIG)

    @field_validator("roles")
    @classmethod
    def _roles(cls, v: list[str]) -> list[str]:
        bad = set(v) - set(labels.families())
        if bad:
            raise ValueError(f"unknown role family: {sorted(bad)}")
        return v

    @field_validator("seniority")
    @classmethod
    def _sen(cls, v: list[str]) -> list[str]:
        bad = set(v) - set(labels.seniorities())
        if bad:
            raise ValueError(f"unknown seniority: {sorted(bad)}")
        return v

    @field_validator("arrangement")
    @classmethod
    def _arr(cls, v: list[str]) -> list[str]:
        bad = set(v) - set(ARRANGEMENTS)
        if bad:
            raise ValueError(f"unknown arrangement: {sorted(bad)}")
        return v

    @field_validator("countries")
    @classmethod
    def _countries(cls, v: list[str]) -> list[str]:
        up = [c.upper() for c in v]
        bad = set(up) - geo.country_codes()
        if bad:
            raise ValueError(f"unknown country code: {sorted(bad)}")
        return up

    @field_validator("presets")
    @classmethod
    def _presets(cls, v: list[str]) -> list[str]:
        up = [p.upper() for p in v]
        bad = set(up) - set(geo.presets())
        if bad:
            raise ValueError(f"unknown preset: {sorted(bad)}")
        return up

    def resolved_countries(self) -> list[str]:
        out = set(self.countries)
        for p in self.presets:
            out |= set(geo.presets()[p]["countries"])
        return sorted(out)

    def active_dims(self) -> list[str]:
        d = [n for n in ("roles", "seniority", "arrangement") if getattr(self, n)]
        if self.countries or self.presets:
            d.append("geography")
        if self.remote != "any":
            d.append("remote")
        return d


def parse_filters(params: Any, prefix: str = "") -> Filters:
    """Build Filters from query parameters (repeatable or comma-separated lists)."""
    def lst(name: str) -> list[str]:
        out: list[str] = []
        for raw in params.getlist(prefix + name) if hasattr(params, "getlist") else []:
            out += [x.strip() for x in raw.split(",") if x.strip()]
        return out
    data: dict[str, Any] = {k: lst(k) for k in ("roles", "countries", "presets", "seniority",
                                                "arrangement")}
    if params.get(prefix + "remote"):
        data["remote"] = params.get(prefix + "remote")
    if params.get(prefix + "snapshot_id"):
        data["snapshot_id"] = params.get(prefix + "snapshot_id")
    try:
        return Filters(**data)
    except ValueError as e:
        raise AnalyticsError(422, "validation", f"Invalid filter: {e}") from e


# ---------------------------------------------------------------- the one cohort builder

def _ovr(field: str) -> str:
    return (f"(SELECT o.value FROM job_overrides o WHERE o.job_id=b.job_id AND o.field='{field}' "
            "AND o.id<=:oseq ORDER BY o.id DESC LIMIT 1)")


def _snapshot(conn: sqlite3.Connection, snapshot_id: int) -> sqlite3.Row:
    s = conn.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
    if not s:
        raise AnalyticsError(404, "not_found", "Snapshot not found")
    row: sqlite3.Row = s
    return row


def cohort_sql(conn: sqlite3.Connection, f: Filters,
               restrict_boards: list[int] | None = None) -> tuple[str, dict[str, Any]]:
    """SQL + params yielding job_id, version_id, employer, title, analyzable, family, seniority."""
    p: dict[str, Any] = {"minc": MIN_DESC_CHARS, "oseq": BIG, "defs": labels.defs()}
    if f.snapshot_id is not None:
        snap = _snapshot(conn, f.snapshot_id)
        v = json.loads(snap["versions"])
        p.update(cid=snap["content_id"], oseq=snap["override_seq"], defs=f"{v['geo']}/{v['roles']}")
        base = "SELECT job_id, version_id, boards FROM snapshot_jobs WHERE snapshot_id=:cid"
    else:
        if restrict_boards is not None:
            raise AnalyticsError(422, "validation", "Board restriction needs a snapshot")
        base = """SELECT j.id AS job_id,
            (SELECT v.id FROM source_postings sp JOIN posting_versions v
               ON v.source_posting_id=sp.id AND v.is_current=1 WHERE sp.job_id=j.id
               ORDER BY sp.active DESC, sp.id LIMIT 1) AS version_id, '[]' AS boards
            FROM jobs j WHERE j.active=1 AND j.merged_into IS NULL"""
    fam, sen = f"COALESCE({_ovr('role_family')}, rl.family)", f"COALESCE({_ovr('seniority')}, rl.seniority)"
    where: list[str] = ["b.version_id IS NOT NULL"]
    if f.roles:
        where.append(f"{fam} IN (SELECT value FROM json_each(:roles))")
        p["roles"] = json.dumps(f.roles)
    if f.seniority:
        where.append(f"{sen} IN (SELECT value FROM json_each(:sen))")
        p["sen"] = json.dumps(f.seniority)
    if f.arrangement:
        where.append("rl.arrangement IN (SELECT value FROM json_each(:arr))")
        p["arr"] = json.dumps(f.arrangement)
    if restrict_boards is not None:
        where.append("EXISTS(SELECT 1 FROM json_each(b.boards) jb WHERE jb.value IN "
                     "(SELECT value FROM json_each(:rb)))")
        p["rb"] = json.dumps(restrict_boards)
    where.extend(_geo_clause(f, p))
    sql = f"""SELECT b.job_id AS job_id, b.version_id AS version_id, v.employer AS employer,
        v.title AS title, (length(trim(v.text)) >= :minc) AS analyzable, {fam} AS family,
        {sen} AS seniority FROM ({base}) b
        JOIN posting_versions v ON v.id=b.version_id
        JOIN role_labels rl ON rl.version_id=b.version_id AND rl.defs=:defs
        WHERE {' AND '.join(where)}"""
    return sql, p


def _geo_clause(f: Filters, p: dict[str, Any]) -> list[str]:
    C = f.resolved_countries()
    ov = _ovr("countries")
    jl = "EXISTS(SELECT 1 FROM job_locations jl WHERE jl.version_id=b.version_id AND jl.defs=:defs AND ({}))"
    if f.remote == "unknown_eligibility":
        return [jl.format("jl.kind='remote_unknown'") + f" AND {ov} IS NULL"]
    phys_ok = f.remote != "only"
    rem_ok = f.remote != "exclude"
    if C:
        p["ctry"] = json.dumps(C)
        in_c = "jl.country IN (SELECT value FROM json_each(:ctry))"
        parts = []
        if phys_ok:
            parts.append(f"(jl.kind='physical' AND {in_c})")
        if rem_ok:
            parts.append(f"(jl.kind='remote_country' AND {in_c}) OR jl.kind='remote_worldwide'")
        own = jl.format(" OR ".join(parts)) if parts else "0"
        ov_match = ("EXISTS(SELECT 1 FROM json_each(" + ov + ") WHERE value IN "
                    "(SELECT value FROM json_each(:ctry)))") if phys_ok else "0"
        return [f"CASE WHEN {ov} IS NOT NULL THEN {ov_match} ELSE {own} END"]
    if f.remote == "only":
        return [jl.format("jl.kind IN ('remote_country','remote_worldwide','remote_unknown')")
                + f" AND {ov} IS NULL"]
    if f.remote == "exclude":
        return [f"({ov} IS NOT NULL OR " + jl.format("jl.kind IN ('physical','unknown')") + ")"]
    return []


def cohort_rows(conn: sqlite3.Connection, f: Filters, limit: int | None = None,
                offset: int = 0) -> list[dict[str, Any]]:
    sql, p = cohort_sql(conn, f)
    tail = " ORDER BY job_id DESC" + (" LIMIT :lim OFFSET :off" if limit is not None else "")
    if limit is not None:
        p.update(lim=limit, off=offset)
    return [dict(r) for r in conn.execute(f"SELECT * FROM ({sql}){tail}", p)]


# ---------------------------------------------------------------- materialized cohorts

@contextmanager
def materialized(conn: sqlite3.Connection, f: Filters, name: str = "cohort",
                 restrict_boards: list[int] | None = None) -> Iterator[str]:
    """Evaluate the cohort once into an indexed TEMP table; every tool then reads that table."""
    sql, p = cohort_sql(conn, f, restrict_boards)
    conn.execute(f"DROP TABLE IF EXISTS temp.{name}")
    conn.execute(f"CREATE TEMP TABLE {name} AS {sql}", p)
    conn.execute(f"CREATE INDEX temp.{name}_v ON {name}(version_id)")
    try:
        yield name
    finally:
        conn.execute(f"DROP TABLE IF EXISTS temp.{name}")


# ---------------------------------------------------------------- coverage

def _stale_cut(now: str) -> str:
    return (datetime.fromisoformat(now) - timedelta(days=STALE_DAYS)).isoformat()


def coverage(conn: sqlite3.Connection, f: Filters, now: str) -> dict[str, Any]:
    with materialized(conn, f) as t:
        return _coverage(conn, f, now, t)


def _coverage(conn: sqlite3.Connection, f: Filters, now: str, t: str) -> dict[str, Any]:
    r = conn.execute(f"""SELECT COUNT(*) n, COALESCE(SUM(analyzable),0) a,
        COUNT(DISTINCT employer) e, COUNT(DISTINCT CASE WHEN analyzable THEN employer END) ea
        FROM {t}""").fetchone()
    in_scope, analyzable = int(r["n"]), int(r["a"])
    dates = conn.execute(f"""SELECT MIN(v.published_at) pmin, MAX(v.published_at) pmax,
        MIN(v.fetched_at) fmin, MAX(v.fetched_at) fmax
        FROM {t} c JOIN posting_versions v ON v.id=c.version_id""").fetchone()
    first_seen = conn.execute(f"""SELECT MIN(sp.first_seen) a, MAX(sp.first_seen) b
        FROM {t} c JOIN source_postings sp ON sp.job_id=c.job_id""").fetchone()
    if f.snapshot_id is not None:
        snap = _snapshot(conn, f.snapshot_id)
        brows = conn.execute("SELECT * FROM snapshot_boards WHERE snapshot_id=?",
                             (f.snapshot_id,)).fetchall()
        as_of = snap["created_at"]
    else:
        brows = conn.execute("SELECT * FROM boards WHERE tracked=1").fetchall()
        as_of = now
    cut = _stale_cut(as_of)
    stale = [{"board_id": b["board_id" if f.snapshot_id else "id"], "employer": b["employer"],
              "status": b["last_status"], "last_success_at": b["last_success_at"]}
             for b in brows if b["last_success_at"] is None or b["last_status"] in ("failed", "partial")
             or b["last_success_at"] < cut]
    succ = [b["last_success_at"] for b in brows if b["last_success_at"]]
    out: dict[str, Any] = {
        "filters": f.model_dump(), "geo_version": geo.version(), "taxonomy_version": labels.version(),
        "countries": f.resolved_countries(),
        "snapshot_id": f.snapshot_id, "as_of": as_of,
        "in_scope_jobs": in_scope, "analyzable_jobs": analyzable,
        "excluded_missing_description": in_scope - analyzable,
        "employers_in_scope": int(r["e"]), "employers_analyzable": int(r["ea"]),
        "published_range": [dates["pmin"], dates["pmax"]],
        "first_observed_range": [first_seen["a"], first_seen["b"]],
        "version_fetched_range": [dates["fmin"], dates["fmax"]],
        "refreshed_range": [min(succ), max(succ)] if succ else [None, None],
        "stale_boards": stale,
        "sparse": analyzable < SPARSE_MIN_JOBS or int(r["ea"]) < SPARSE_MIN_EMPLOYERS,
        "sparse_thresholds": {"min_jobs": SPARSE_MIN_JOBS, "min_employers": SPARSE_MIN_EMPLOYERS},
    }
    out["withhold_recommendation"] = out["sparse"]
    if f.countries or f.presets:
        out["unlocated_jobs"] = _unlocated(conn, f)  # excluded from any country filter, not hidden
        out["remote_eligible_only_jobs"] = _remote_only(conn, f, t)
    if in_scope == 0:
        out["empty"] = {"closest_filters": _closest(conn, f), "import_hint": True,
                        "boards_tracked": len(brows), "boards_stale": len(stale)}
    return out


def _remote_only(conn: sqlite3.Connection, f: Filters, t: str) -> int:
    """Cohort jobs in the selected countries only through remote eligibility, never on-site there."""
    p: dict[str, Any] = {"ctry": json.dumps(f.resolved_countries()), "defs": cohort_sql(conn, f)[1]["defs"]}
    return int(conn.execute(f"""SELECT COUNT(*) FROM {t} c WHERE NOT EXISTS(
        SELECT 1 FROM job_locations jl WHERE jl.version_id=c.version_id AND jl.defs=:defs
          AND jl.kind='physical' AND jl.country IN (SELECT value FROM json_each(:ctry)))""", p).fetchone()[0])


def _unlocated(conn: sqlite3.Connection, f: Filters) -> int:
    """Jobs that match every non-geography filter but carry no resolvable country."""
    g = f.model_copy(update={"countries": [], "presets": [], "remote": "any"})
    sql, p = cohort_sql(conn, g)
    return int(conn.execute(f"""WITH cohort AS ({sql}) SELECT COUNT(*) FROM cohort c WHERE NOT EXISTS(
        SELECT 1 FROM job_locations jl WHERE jl.version_id=c.version_id AND jl.defs=:defs
          AND (jl.country IS NOT NULL OR jl.kind='remote_worldwide'))
        AND (SELECT o.value FROM job_overrides o WHERE o.job_id=c.job_id AND o.field='countries'
             AND o.id<=:oseq ORDER BY o.id DESC LIMIT 1) IS NULL""", p).fetchone()[0])


def _closest(conn: sqlite3.Connection, f: Filters) -> list[dict[str, Any]]:
    out = []
    for dim in f.active_dims():
        g = f.model_copy(deep=True)
        if dim == "geography":
            g.countries, g.presets = [], []
        elif dim == "remote":
            g.remote = "any"
        else:
            setattr(g, dim, [])
        sql, p = cohort_sql(conn, g)
        n = conn.execute(f"SELECT COUNT(*) FROM ({sql})", p).fetchone()[0]
        if n:
            out.append({"drop": dim, "jobs": int(n)})
    return sorted(out, key=lambda x: -x["jobs"])


# ---------------------------------------------------------------- skills

_LVL = {3: "required", 2: "preferred", 1: "mentioned", 0: "negated"}
_BEST = """SELECT c.job_id, c.version_id, c.employer, c.title, k.name AS skill,
    MAX(CASE e.level WHEN 'required' THEN 3 WHEN 'preferred' THEN 2 WHEN 'mentioned' THEN 1
        ELSE 0 END) AS lvl
    FROM {t} c JOIN skill_evidence e ON e.version_id=c.version_id
    JOIN skills k ON k.id=e.skill_id WHERE c.analyzable=1 GROUP BY c.job_id, k.name"""


def _skill_table(conn: sqlite3.Connection, t: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(f"""WITH best AS ({_BEST.format(t=t)})
        SELECT skill, employer, lvl, COUNT(*) n FROM best GROUP BY skill, employer, lvl""")
    tbl: dict[str, dict[str, Any]] = {}
    for r in rows:
        s = tbl.setdefault(r["skill"], {"required": 0, "preferred": 0, "mentioned": 0,
                                        "negated_only": 0, "_emp_any": {}, "_emp_req": set(),
                                        "_emp_pref": set()})
        lvl = _LVL[r["lvl"]]
        s["negated_only" if lvl == "negated" else lvl] += r["n"]
        if lvl != "negated":
            s["_emp_any"][r["employer"]] = s["_emp_any"].get(r["employer"], 0) + r["n"]
        if lvl == "required":
            s["_emp_req"].add(r["employer"])
        if lvl == "preferred":
            s["_emp_pref"].add(r["employer"])
    for s in tbl.values():
        s["any"] = s["required"] + s["preferred"] + s["mentioned"]
    return tbl


def _skill_row(name: str, s: dict[str, Any], denom: int) -> dict[str, Any]:
    emp = s["_emp_any"]
    top = max(emp.items(), key=lambda kv: (kv[1], kv[0])) if emp else (None, 0)
    return {"skill": name, "required": s["required"], "preferred": s["preferred"],
            "mentioned": s["mentioned"], "any": s["any"], "negated_only": s["negated_only"],
            "share_required": round(s["required"] / denom, 4) if denom else None,
            "share_any": round(s["any"] / denom, 4) if denom else None,
            "employers_any": len(emp), "employers_required": len(s["_emp_req"]),
            "employers_preferred": len(s["_emp_pref"]),
            "top_employer": top[0], "top_employer_jobs": top[1]}


def _jobs_for(conn: sqlite3.Connection, t: str, skills: list[str], level: str, per_skill: int,
              offset: int = 0) -> dict[str, list[dict[str, Any]]]:
    want = {"required": (3,), "preferred": (2,), "mentioned": (1,), "any": (1, 2, 3)}.get(level)
    if want is None:
        raise AnalyticsError(422, "validation", "Invalid field(s): level")
    out: dict[str, list[dict[str, Any]]] = {s: [] for s in skills}
    rows = conn.execute(f"""WITH best AS ({_BEST.format(t=t)})
        SELECT skill, job_id, version_id, employer, title, lvl FROM best
        WHERE skill IN (SELECT value FROM json_each(:sk)) AND lvl IN (SELECT value FROM json_each(:w))
        ORDER BY skill, job_id DESC""", {"sk": json.dumps(skills), "w": json.dumps(list(want))})
    seen: dict[str, int] = {}
    for r in rows:
        n = seen.get(r["skill"], 0)
        seen[r["skill"]] = n + 1
        if offset <= n < offset + per_skill:
            out[r["skill"]].append({k: r[k] for k in ("job_id", "version_id", "employer", "title", "lvl")})
    return out


def rank_skills(conn: sqlite3.Connection, f: Filters, now: str, level: str = "any",
                limit: int = 25, with_jobs: bool = True) -> dict[str, Any]:
    if level not in ("required", "preferred", "any"):
        raise AnalyticsError(422, "validation", "Invalid field(s): level")
    with materialized(conn, f) as t:
        cov = _coverage(conn, f, now, t)
        table = _skill_table(conn, t)
        denom = cov["analyzable_jobs"]
        rows = [_skill_row(k, v, denom) for k, v in table.items() if v["any"] > 0]
        rows.sort(key=lambda r: (-r[level], -r["employers_any"], r["skill"]))
        rows = rows[:limit]
        if with_jobs and rows:
            jobs = _jobs_for(conn, t, [r["skill"] for r in rows], level, 20)
            for r in rows:
                r["job_ids"] = [j["job_id"] for j in jobs[r["skill"]]]
    return {"coverage": cov, "level": level, "labels": LEVEL_LABELS, "denominator": denom,
            "skills": rows, "ranked_recommendation_withheld": cov["withhold_recommendation"]}


def skill_jobs(conn: sqlite3.Connection, f: Filters, skill: str, level: str = "any",
               limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """The exact jobs behind a count (click-through): same cohort, same best-level rule."""
    with materialized(conn, f) as t:
        return _jobs_for(conn, t, [skill], level, limit, offset)[skill]


def compare_markets(conn: sqlite3.Connection, a: Filters, b: Filters, now: str,
                    skills: list[str] | None = None, top: int = 15) -> dict[str, Any]:
    if a.snapshot_id != b.snapshot_id:
        raise AnalyticsError(422, "validation", "Both markets must use the same snapshot")
    with materialized(conn, a, "cohort_a") as ta_, materialized(conn, b, "cohort_b") as tb_:
        ca, cb = _coverage(conn, a, now, ta_), _coverage(conn, b, now, tb_)
        overlap = conn.execute(f"SELECT COUNT(*) FROM {ta_} x JOIN {tb_} y ON x.job_id=y.job_id").fetchone()[0]
        ta, tb = _skill_table(conn, ta_), _skill_table(conn, tb_)
    names = skills or [n for n, _ in sorted(
        ((n, ta.get(n, {"any": 0})["any"] + tb.get(n, {"any": 0})["any"]) for n in {*ta, *tb}),
        key=lambda kv: (-kv[1], kv[0]))[:top]]
    empty = {"required": 0, "preferred": 0, "mentioned": 0, "negated_only": 0, "any": 0,
             "_emp_any": {}, "_emp_req": set(), "_emp_pref": set()}
    rows = []
    for n in names:
        ra = _skill_row(n, ta.get(n, empty), ca["analyzable_jobs"])
        rb = _skill_row(n, tb.get(n, empty), cb["analyzable_jobs"])
        diff = None if ra["share_any"] is None or rb["share_any"] is None else round(
            (rb["share_any"] - ra["share_any"]) * 100, 1)
        rows.append({"skill": n, "a": ra, "b": rb, "share_any_diff_pp": diff})
    differing = [d for d in ("roles", "seniority", "arrangement", "remote")
                 if getattr(a, d) != getattr(b, d)]
    notes = ["Regional samples can overlap; each market keeps its own denominator."]
    if differing:
        notes.append(f"Markets differ in more than geography: {', '.join(differing)}.")
    return {"a": ca, "b": cb, "overlap_jobs": int(overlap), "skills": rows, "notes": notes,
            "definitions_matched": not differing}


# ---------------------------------------------------------------- evidence retrieval

def _fts_query(terms: list[str]) -> str:
    phrases: list[str] = []
    aliases: dict[str, list[str]] = {}
    for name, spec in extract.dictionary().items():
        group = [name, *list(spec["aliases"])]  # type: ignore[call-overload]
        for a in group:
            aliases.setdefault(a.lower(), group)
    for t in terms[:10]:
        t = t.strip().lower()[:60]
        if not t:
            continue
        for cand in aliases.get(t, [t]):
            words = "".join(ch if ch.isalnum() else " " for ch in cand).split()
            if words and len(" ".join(words)) > 1:  # "c++" would collapse to the bare letter "c"
                ph = '"' + " ".join(words).lower() + '"'
                if ph not in phrases:
                    phrases.append(ph)
    if not phrases:
        raise AnalyticsError(422, "validation", "Invalid field(s): terms")
    return " OR ".join(phrases)


def find_evidence(conn: sqlite3.Connection, terms: list[str], f: Filters,
                  limit: int = 10) -> dict[str, Any]:
    """FTS5-ranked passages from the selected cohort, from distinct employers first."""
    q = _fts_query(terms)
    with materialized(conn, f) as t:
        rows = conn.execute(f"""SELECT s.id AS passage_id, c.job_id, c.version_id,
            c.employer, c.title, s.heading, s.kind, s.start_off, s.end_off, s.text,
            bm25(sections_fts) AS rank FROM sections_fts JOIN sections s ON s.id=sections_fts.rowid
            JOIN {t} c ON c.version_id=s.version_id WHERE c.analyzable=1 AND sections_fts MATCH :q
            ORDER BY rank, s.id LIMIT 400""", {"q": q}).fetchall()
    chosen: list[sqlite3.Row] = []
    seen: set[str] = set()
    for r in rows:  # pass 1: best passage per employer
        if r["employer"] not in seen:
            seen.add(r["employer"])
            chosen.append(r)
    ids = {r["passage_id"] for r in chosen}
    chosen += [r for r in rows if r["passage_id"] not in ids]  # pass 2: fill
    return {"query": q, "filters": f.model_dump(), "snapshot_id": f.snapshot_id,
            "employers": len(seen),
            "passages": [{**{k: r[k] for k in ("passage_id", "job_id", "version_id", "employer",
                                               "title", "heading", "kind", "start_off", "end_off")},
                          "text": r["text"][:1200]} for r in chosen[:limit]]}


def get_job_version(conn: sqlite3.Connection, job_id: int, version_id: int) -> dict[str, Any]:
    """An archived version exactly as collected, plus the source's current link."""
    v = conn.execute("""SELECT v.*, sp.url, sp.active AS source_active, sp.provider, sp.site
        FROM posting_versions v JOIN source_postings sp ON sp.id=v.source_posting_id
        WHERE v.id=? AND sp.job_id=?""", (version_id, job_id)).fetchone()
    if not v:
        raise AnalyticsError(404, "not_found", "Version not found for this job")
    secs = [dict(r) for r in conn.execute(
        "SELECT id, ordinal, heading, kind, start_off, end_off, text FROM sections "
        "WHERE version_id=? ORDER BY ordinal", (version_id,))]
    ev = [dict(r) for r in conn.execute("""SELECT e.id, k.name AS skill, e.level, e.section_id,
        e.quote_start, e.quote_end, e.quote FROM skill_evidence e JOIN skills k ON k.id=e.skill_id
        WHERE e.version_id=? ORDER BY e.quote_start""", (version_id,))]
    return {"job_id": job_id, "version_id": version_id, "title": v["title"], "employer": v["employer"],
            "locations": json.loads(v["locations"]), "text": v["text"], "fetched_at": v["fetched_at"],
            "published_at": v["published_at"], "is_current": bool(v["is_current"]),
            "current_url": v["url"] or None, "source": f"{v['provider']}/{v['site']}",
            "sections": secs, "skills": ev}


# ---------------------------------------------------------------- overrides

OVERRIDE_FIELDS = ("role_family", "seniority", "countries")


def _validated(field: str, value: Any) -> str | None:
    if field not in OVERRIDE_FIELDS:
        raise AnalyticsError(422, "validation", "Invalid field(s): override")
    if value is None:
        return None
    if field == "role_family" and value not in labels.families():
        raise AnalyticsError(422, "validation", "Invalid field(s): role_family")
    if field == "seniority" and value not in labels.seniorities():
        raise AnalyticsError(422, "validation", "Invalid field(s): seniority")
    if field == "countries":
        if (not isinstance(value, list) or not value or len(value) > 20
                or any(not isinstance(c, str) or c.upper() not in geo.country_codes() for c in value)):
            raise AnalyticsError(422, "validation", "Invalid field(s): countries")
        return json.dumps(sorted({c.upper() for c in value}))
    return str(value)


def set_overrides(conn: sqlite3.Connection, job_id: int, changes: dict[str, Any], now: str) -> None:
    """All-or-nothing, append-only (latest row wins, None clears). Unchanged values add no row."""
    clean = {f: _validated(f, v) for f, v in changes.items()}  # validate everything first
    conn.execute("BEGIN IMMEDIATE")
    try:
        j = conn.execute("SELECT active, merged_into FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not j or j["merged_into"] is not None:
            raise AnalyticsError(404, "not_found", "Job not found")
        for field, value in clean.items():
            cur = conn.execute("SELECT value FROM job_overrides WHERE job_id=? AND field=? "
                               "ORDER BY id DESC LIMIT 1", (job_id, field)).fetchone()
            if (cur["value"] if cur else None) == value:
                continue
            conn.execute("INSERT INTO job_overrides(job_id,field,value,created_at) VALUES(?,?,?,?)",
                         (job_id, field, value, now))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def set_override(conn: sqlite3.Connection, job_id: int, field: str, value: Any, now: str) -> None:
    set_overrides(conn, job_id, {field: value}, now)


def effective_labels(conn: sqlite3.Connection, job_id: int, version_id: int) -> dict[str, Any]:
    rl = conn.execute("SELECT * FROM role_labels WHERE version_id=? AND defs=?",
                      (version_id, labels.defs())).fetchone()
    ov: dict[str, Any] = {}
    for r in conn.execute("""SELECT field, value FROM job_overrides WHERE id IN (
        SELECT MAX(id) FROM job_overrides WHERE job_id=? GROUP BY field)""", (job_id,)):
        if r["value"] is not None:
            ov[r["field"]] = json.loads(r["value"]) if r["field"] == "countries" else r["value"]
    locs = [dict(x) for x in conn.execute(
        "SELECT raw, kind, country FROM job_locations WHERE version_id=? AND defs=?",
        (version_id, labels.defs()))]
    return {"role_family": ov.get("role_family") or (rl["family"] if rl else None),
            "seniority": ov.get("seniority") or (rl["seniority"] if rl else None),
            "arrangement": rl["arrangement"] if rl else None,
            "confidence": rl["confidence"] if rl else None,
            "countries_override": ov.get("countries"), "locations": locs,
            "overridden": sorted(ov), "taxonomy_version": rl["taxonomy_version"] if rl else None,
            "geo_version": rl["geo_version"] if rl else None}


# ---------------------------------------------------------------- snapshots and trends

def _versions() -> dict[str, str]:
    return {"geo": geo.version(), "roles": labels.version(), "extractor": extract.EXTRACTOR_VERSION}


def ensure_snapshot(conn: sqlite3.Connection, now: str, kind: str = "manual",
                    run_id: int | None = None) -> dict[str, Any]:
    """Freeze the active (job, version, boards) set. Identical content is stored once and shared."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute("""SELECT j.id AS job_id,
            (SELECT v.id FROM source_postings sp JOIN posting_versions v
               ON v.source_posting_id=sp.id AND v.is_current=1 WHERE sp.job_id=j.id
               ORDER BY sp.active DESC, sp.id LIMIT 1) AS version_id
            FROM jobs j WHERE j.active=1 AND j.merged_into IS NULL ORDER BY j.id""").fetchall()
        rows = [r for r in rows if r["version_id"] is not None]
        boards: dict[int, list[int]] = {}
        for r in conn.execute("""SELECT sp.job_id, sp.board_id FROM source_postings sp
            JOIN jobs j ON j.id=sp.job_id WHERE sp.active=1 AND sp.board_id IS NOT NULL
              AND j.active=1 AND j.merged_into IS NULL ORDER BY sp.job_id, sp.board_id"""):
            boards.setdefault(r["job_id"], [])
            if r["board_id"] not in boards[r["job_id"]]:
                boards[r["job_id"]].append(r["board_id"])
        payload = [(r["job_id"], r["version_id"], json.dumps(boards.get(r["job_id"], []))) for r in rows]
        h = hashlib.sha256(json.dumps(payload).encode()).hexdigest()
        oseq = conn.execute("SELECT COALESCE(MAX(id),0) FROM job_overrides").fetchone()[0]
        last = conn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if (kind == "manual" and last and last["state_hash"] == h and last["override_seq"] == oseq
                and last["versions"] == json.dumps(_versions())):
            conn.execute("COMMIT")
            return snapshot_info(conn, last["id"])
        same = conn.execute("SELECT content_id FROM snapshots WHERE state_hash=? AND versions=? "
                            "ORDER BY id LIMIT 1", (h, json.dumps(_versions()))).fetchone()
        sid = int(conn.execute("""INSERT INTO snapshots(created_at,kind,run_id,content_id,state_hash,
            override_seq,versions,job_count) VALUES(?,?,?,0,?,?,?,?)""",
                               (now, kind, run_id, h, oseq, json.dumps(_versions()),
                                len(payload))).lastrowid or 0)
        content = same["content_id"] if same else sid
        conn.execute("UPDATE snapshots SET content_id=? WHERE id=?", (content, sid))
        if not same:
            conn.executemany("INSERT INTO snapshot_jobs(snapshot_id,job_id,version_id,boards) "
                             "VALUES(?,?,?,?)", [(sid, *x) for x in payload])
        conn.execute("""INSERT INTO snapshot_boards(snapshot_id,board_id,employer,provider,site,
            last_success_at,last_status,active_jobs)
            SELECT ?, b.id, b.employer, b.provider, b.site, b.last_success_at, b.last_status,
              (SELECT COUNT(DISTINCT sp.job_id) FROM source_postings sp JOIN jobs j ON j.id=sp.job_id
               WHERE sp.board_id=b.id AND sp.active=1 AND j.active=1) FROM boards b WHERE b.tracked=1""",
                     (sid,))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return snapshot_info(conn, sid)


def snapshot_info(conn: sqlite3.Connection, sid: int) -> dict[str, Any]:
    s = _snapshot(conn, sid)
    return {"id": s["id"], "created_at": s["created_at"], "kind": s["kind"], "run_id": s["run_id"],
            "job_count": s["job_count"], "versions": json.loads(s["versions"])}


def list_snapshots(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    return [snapshot_info(conn, r[0]) for r in conn.execute(
        "SELECT id FROM snapshots ORDER BY id DESC LIMIT ?", (limit,))]


def snapshot_after_run(conn: sqlite3.Connection, task_id: int, now: str) -> None:
    """Called outside any transaction once a task is done; snapshots a run exactly once."""
    r = conn.execute("""SELECT r.id, r.status FROM board_runs br JOIN runs r ON r.id=br.run_id
        WHERE br.id=?""", (task_id,)).fetchone()
    if not r or r["status"] not in ("succeeded", "partial", "failed"):
        return
    if conn.execute("SELECT 1 FROM snapshots WHERE run_id=?", (r["id"],)).fetchone():
        return
    ensure_snapshot(conn, now, "refresh", r["id"])


def compare_snapshots(conn: sqlite3.Connection, a_id: int, b_id: int, f: Filters, now: str,
                      top: int = 15) -> dict[str, Any]:
    """Trend between two snapshots, restricted to boards read successfully in both."""
    if a_id == b_id:
        raise AnalyticsError(422, "validation", "Choose two different snapshots")
    if f.snapshot_id is not None:
        raise AnalyticsError(422, "validation", "snapshot_id is not a trend filter")
    sa, sb = _snapshot(conn, a_id), _snapshot(conn, b_id)
    if sa["created_at"] > sb["created_at"]:
        sa, sb, a_id, b_id = sb, sa, b_id, a_id
    fa, fb = f.model_copy(update={"snapshot_id": a_id}), f.model_copy(update={"snapshot_id": b_id})
    cov = {"a": coverage(conn, fa, now), "b": coverage(conn, fb, now)}
    ba = {r["board_id"]: r for r in conn.execute("SELECT * FROM snapshot_boards WHERE snapshot_id=?", (a_id,))}
    bb = {r["board_id"]: r for r in conn.execute("SELECT * FROM snapshot_boards WHERE snapshot_id=?", (b_id,))}
    common, excluded = [], []
    for bid in sorted({*ba, *bb}):
        x, y = ba.get(bid), bb.get(bid)
        name = (x or y)["employer"]  # type: ignore[index]
        if x is None or y is None:
            excluded.append({"board_id": bid, "employer": name,
                             "reason": "added later" if x is None else "no longer tracked"})
        elif x["last_status"] != "succeeded" or y["last_status"] != "succeeded":
            excluded.append({"board_id": bid, "employer": name, "reason": "not read completely in both"})
        else:
            common.append(bid)
    out: dict[str, Any] = {"snapshots": {"a": snapshot_info(conn, a_id), "b": snapshot_info(conn, b_id)},
                           "coverage": cov, "common_boards": common, "excluded_boards": excluded,
                           "source_coverage_change": {"boards_a": len(ba), "boards_b": len(bb)},
                           "available": False}
    if json.loads(sa["versions"]) != json.loads(sb["versions"]):
        out["reason"] = "definitions_differ"
        out["message"] = "Geography, role or extraction definitions differ between the snapshots."
        return out
    if not common:
        out.update(reason="no_common_boards", message="No board was read completely in both snapshots.")
        return out
    with materialized(conn, fa, "cohort_a", common) as ta_, materialized(conn, fb, "cohort_b", common) as tb_:
        na = conn.execute(f"SELECT COALESCE(SUM(analyzable),0) FROM {ta_}").fetchone()[0]
        nb = conn.execute(f"SELECT COALESCE(SUM(analyzable),0) FROM {tb_}").fetchone()[0]
        out["denominators"] = {"a": int(na), "b": int(nb)}
        if not na or not nb:
            out.update(reason="empty_denominator",
                       message="One snapshot has no analyzable jobs in the common boards.")
            return out
        ta, tb = _skill_table(conn, ta_), _skill_table(conn, tb_)
    names = [n for n, _ in sorted(((n, ta.get(n, {"any": 0})["any"] + tb.get(n, {"any": 0})["any"])
                                   for n in {*ta, *tb}), key=lambda kv: (-kv[1], kv[0]))[:top]]
    rows = []
    for n in names:
        xa, xb = ta.get(n, {"any": 0, "required": 0}), tb.get(n, {"any": 0, "required": 0})
        sa_, sb_ = xa["any"] / na, xb["any"] / nb
        rows.append({"skill": n, "a_any": xa["any"], "b_any": xb["any"], "a_required": xa["required"],
                     "b_required": xb["required"], "share_a": round(sa_, 4), "share_b": round(sb_, 4),
                     "diff_pp": round((sb_ - sa_) * 100, 1)})
    out.update(available=True, skills=rows)
    return out
