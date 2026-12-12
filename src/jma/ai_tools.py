"""Scoped local tools, the fact registry and the passage registry (PRD §5, §12).

Agents never see SQL or a filter object they can change. Each tool binds the question's pinned
snapshot and filters on the server; whatever scope an agent asks for is ignored (and noted).
Everything a tool returns is registered under a stable ID: `F<n>` for a computed number,
`P<n>` for an archived passage. Agents may only cite these IDs.
"""
from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import analytics
from .analytics import AnalyticsError, Filters


@dataclass
class Fact:
    id: str
    kind: str
    label: str
    numerator: int
    denominator: int
    employers: int
    job_ids: list[int]
    period: str = "current"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def share_pct(self) -> float | None:
        return round(self.numerator / self.denominator * 100, 1) if self.denominator else None

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "count": self.numerator, "of": self.denominator,
                "share_pct": self.share_pct, "employers": self.employers, "period": self.period,
                **({"diff_pp": self.extra["diff_pp"]} if "diff_pp" in self.extra else {})}

    def numbers(self) -> set[str]:
        """Every figure a sentence may quote when it cites this fact."""
        out = {str(self.numerator), str(self.denominator), str(self.employers)}
        for v in (self.share_pct, self.extra.get("diff_pp")):
            if v is not None:
                out |= {f"{v:g}", f"{abs(v):g}", f"{v:.1f}", f"{abs(v):.1f}", str(round(abs(v)))}
        return out


class FactRegistry:
    def __init__(self) -> None:
        self.items: dict[str, Fact] = {}

    def add(self, kind: str, label: str, numerator: int, denominator: int, employers: int,
            job_ids: list[int] | None = None, period: str = "current", **extra: Any) -> str:
        for f in self.items.values():
            if (f.kind, f.label, f.period) == (kind, label, period):
                return f.id
        fid = f"F{len(self.items) + 1}"
        self.items[fid] = Fact(fid, kind, label, numerator, denominator, employers,
                               list(job_ids or [])[:200], period, extra)
        return fid

    def dump(self) -> list[dict[str, Any]]:
        return [asdict(f) for f in self.items.values()]

    def load(self, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            self.items.setdefault(r["id"], Fact(**r))


class PassageRegistry:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def add(self, row: dict[str, Any], period: str = "current") -> str:
        for pid, p in self.items.items():
            if (p["job_id"], p["version_id"], p["start"], p["end"], p["period"]) == (
                    row["job_id"], row["version_id"], row["start_off"], row["end_off"], period):
                return pid
        pid = f"P{len(self.items) + 1}"
        self.items[pid] = {"id": pid, "job_id": row["job_id"], "version_id": row["version_id"],
                           "employer": row["employer"], "title": row["title"], "heading": row["heading"],
                           "start": row["start_off"], "end": row["end_off"], "text": row["text"],
                           "level": row.get("level"), "period": period}
        return pid

    def dump(self) -> list[dict[str, Any]]:
        return list(self.items.values())

    def load(self, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            self.items.setdefault(r["id"], r)


# ------------------------------------------------------------------ tool arguments

class _Args(BaseModel):
    model_config = ConfigDict(extra="ignore")  # an agent's own scope fields are dropped, then noted


class NoArgs(_Args):
    pass


class RankArgs(_Args):
    level: Literal["required", "preferred", "any"] = "any"
    limit: int = Field(8, ge=1, le=15)
    skills: list[str] = Field(default_factory=list, max_length=10)  # always reported, even at zero


class CompareArgs(_Args):
    countries: list[str] = Field(default_factory=list, max_length=20)
    presets: list[str] = Field(default_factory=list, max_length=5)
    seniority: list[str] = Field(default_factory=list, max_length=7)
    roles: list[str] = Field(default_factory=list, max_length=11)
    skills: list[str] = Field(default_factory=list, max_length=10)


class EvidenceArgs(_Args):
    terms: list[str] = Field(min_length=1, max_length=8)
    limit: int = Field(8, ge=1, le=12)


class JobArgs(_Args):
    job_id: int = Field(ge=1)


class TrendArgs(_Args):
    pass


SCOPE_KEYS = {"snapshot_id", "filters", "snapshot", "a_snapshot", "b_snapshot"}
TOOL_ARGS: dict[str, type[_Args]] = {
    "coverage": NoArgs, "rank_skills": RankArgs, "compare_markets": CompareArgs,
    "find_evidence": EvidenceArgs, "get_job": JobArgs, "compare_snapshots": TrendArgs}
# What each specialist may call (PRD §5). Anything else is refused before it runs.
ALLOWED: dict[str, set[str]] = {
    "market_analyst": {"coverage", "rank_skills", "compare_markets"},
    "evidence_researcher": {"find_evidence", "get_job"},
    "study_planner": set(), "claims_reviewer": set(),
    "trend_analyst": {"compare_snapshots"},
    "role_classifier": set(), "skill_curator": set()}


class ToolRefused(Exception):
    pass


@dataclass
class Scope:
    """The server-side binding for one question."""
    conn: sqlite3.Connection
    filters: Filters  # snapshot_id is always set
    now: str
    facts: FactRegistry = field(default_factory=FactRegistry)
    passages: PassageRegistry = field(default_factory=PassageRegistry)
    trend_snapshots: tuple[int, int] | None = None
    notes: list[str] = field(default_factory=list)
    _cohort: set[int] | None = None

    def cohort_jobs(self) -> set[int]:
        if self._cohort is None:
            self._cohort = {int(r["job_id"]) for r in analytics.cohort_rows(self.conn, self.filters)}
        return self._cohort

    # --- tools -------------------------------------------------------------------------
    def coverage(self, _: NoArgs) -> dict[str, Any]:
        c = analytics.coverage(self.conn, self.filters, self.now)
        fid = self.facts.add("coverage", "Postings with a usable description in this market",
                             c["analyzable_jobs"], c["in_scope_jobs"], c["employers_analyzable"])
        return {"coverage": c, "fact_ids": [fid]}

    def rank_skills(self, a: RankArgs) -> dict[str, Any]:
        r = analytics.rank_skills(self.conn, self.filters, self.now, a.level, 500 if a.skills else a.limit)
        denom = r["denominator"]
        by = {s["skill"]: s for s in r["skills"]}
        rows = [by.get(n) or {"skill": n, "any": 0, "required": 0, "preferred": 0, "employers_any": 0,
                              "employers_required": 0, "employers_preferred": 0} for n in a.skills]
        rows += [s for s in r["skills"] if s["skill"] not in a.skills][:a.limit]
        ids = []
        for s in rows:
            n = s["any"] if a.level == "any" else s[a.level]
            emp = s["employers_" + {"required": "required", "preferred": "preferred"}.get(a.level, "any")]
            ids.append(self.facts.add("skill", f"{s['skill']} ({a.level})", n, denom, emp,
                                      s.get("job_ids", [])))
        return {"coverage": r["coverage"], "fact_ids": ids,
                "withheld": r["ranked_recommendation_withheld"]}

    def compare_markets(self, a: CompareArgs) -> dict[str, Any]:
        upd = {k: v for k, v in a.model_dump(exclude={"skills"}).items() if v}
        if not upd:
            raise ToolRefused("compare_markets needs at least one differing dimension")
        try:
            other = Filters(**{**self.filters.model_dump(), **upd})
        except ValueError as e:
            raise ToolRefused(f"invalid comparison cohort: {e}") from None
        r = analytics.compare_markets(self.conn, self.filters, other, self.now, a.skills or None, 8)
        ids: list[str] = []
        for row in r["skills"]:
            for side, cov in (("a", r["a"]), ("b", r["b"])):
                s = row[side]
                tag = "market A" if side == "a" else "market B: " + ", ".join(f"{k}={'/'.join(v)}" for k, v in upd.items())
                ids.append(self.facts.add("skill", f"{row['skill']} ({tag})", s["any"],
                                          cov["analyzable_jobs"], s["employers_any"], period=tag))
        return {"a": r["a"], "b": r["b"], "overlap_jobs": r["overlap_jobs"], "notes": r["notes"],
                "fact_ids": ids}

    def find_evidence(self, a: EvidenceArgs) -> dict[str, Any]:
        r = analytics.find_evidence(self.conn, a.terms, self.filters, a.limit)
        ids = [self.passages.add(p) for p in r["passages"]]
        return {"passage_ids": ids, "employers": r["employers"]}

    def get_job(self, a: JobArgs) -> dict[str, Any]:
        if a.job_id not in self.cohort_jobs():
            raise ToolRefused("that job is not in this question's market")
        row = next(r for r in analytics.cohort_rows(self.conn, self.filters) if int(r["job_id"]) == a.job_id)
        v = analytics.get_job_version(self.conn, a.job_id, int(row["version_id"]))
        ids = []
        for sk in v["skills"]:
            sec = next((s for s in v["sections"] if s["id"] == sk["section_id"]), None)
            ids.append(self.passages.add({
                "job_id": a.job_id, "version_id": v["version_id"], "employer": v["employer"],
                "title": v["title"], "heading": sec["heading"] if sec else "", "start_off": sk["quote_start"],
                "end_off": sk["quote_end"], "text": sk["quote"], "level": sk["level"]}))
        return {"passage_ids": ids, "job": {k: v[k] for k in ("job_id", "version_id", "title", "employer")}}

    def compare_snapshots(self, _: TrendArgs) -> dict[str, Any]:
        if not self.trend_snapshots:
            raise ToolRefused("no earlier snapshot to compare with")
        a_id, b_id = self.trend_snapshots
        base = self.filters.model_copy(update={"snapshot_id": None})
        r = analytics.compare_snapshots(self.conn, a_id, b_id, base, self.now, 8)
        if not r["available"]:
            return {"available": False, "reason": r.get("reason"), "message": r.get("message"),
                    "coverage": r["coverage"], "excluded_boards": r["excluded_boards"], "fact_ids": []}
        pa = f"A ({r['snapshots']['a']['created_at'][:10]})"
        pb = f"B ({r['snapshots']['b']['created_at'][:10]})"
        ids = []
        for s in r["skills"]:
            ids.append(self.facts.add("trend", f"{s['skill']} in {pa}", s["a_any"], r["denominators"]["a"], 0,
                                      period=pa, diff_pp=s["diff_pp"]))
            ids.append(self.facts.add("trend", f"{s['skill']} in {pb}", s["b_any"], r["denominators"]["b"], 0,
                                      period=pb, diff_pp=s["diff_pp"]))
        return {"available": True, "fact_ids": ids, "common_boards": r["common_boards"],
                "excluded_boards": r["excluded_boards"], "denominators": r["denominators"],
                "periods": [pa, pb]}


def run_tool(scope: Scope, agent: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """The only way an agent reaches data: allow-listed, typed, and re-scoped by the server."""
    if tool not in ALLOWED.get(agent, set()):
        raise ToolRefused(f"{agent} may not call {tool}")
    if SCOPE_KEYS & set(args):
        scope.notes.append(f"{agent}.{tool}: requested scope ignored; the question's scope was used")
    try:
        out: dict[str, Any] = getattr(scope, tool)(
            TOOL_ARGS[tool](**{k: v for k, v in args.items() if k not in SCOPE_KEYS}))
        return out
    except AnalyticsError as e:
        raise ToolRefused(e.message) from None
    except ValidationError:
        raise ToolRefused(f"{tool}: invalid arguments") from None


def langchain_tools(scope: Scope, agent: str) -> list[StructuredTool]:
    """The same allow-list as LangChain tools (typed schema, name, description) for each specialist."""
    docs = {"coverage": "Jobs, employers, description coverage and freshness for the market.",
            "rank_skills": "Whole-market skill counts at a requirement level.",
            "compare_markets": "Two markets with separate denominators; the second differs in the given dimensions.",
            "find_evidence": "Search archived posting passages inside the market.",
            "get_job": "Open one posting in the market and list its evidence passages.",
            "compare_snapshots": "Compare two dated snapshots on boards read completely in both."}

    def make(name: str) -> StructuredTool:
        def fn(**kw: Any) -> dict[str, Any]:
            return run_tool(scope, agent, name, kw)
        return StructuredTool.from_function(func=fn, name=name, description=docs[name],
                                            args_schema=TOOL_ARGS[name])
    return [make(n) for n in sorted(ALLOWED.get(agent, set()))]
