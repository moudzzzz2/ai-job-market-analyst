"""The typed LangGraph that answers a question (PRD §5, §12).

Nodes: route, clarify, direct_sql, job_question, analyst, trend_analyst, researcher, planner,
reviewer, validate. Every completed tool or specialist step is checkpointed in `ai_steps`; a
resumed run replays stored outputs and never re-sends a paid call. The graph's own state holds
only IDs and small structures; facts and passages live in the registries and are re-attached from
checkpoints. Whatever a model says is checked against local data before it is shown.
"""
from __future__ import annotations

import json
import operator
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from . import ai_ledger as ledger
from . import analytics
from .ai_agents import (
    ROUTER,
    SPECIALISTS,
    AnalystIn,
    PlannerIn,
    PlannerOut,
    ResearchIn,
    ResearchOut,
    ReviewIn,
    ReviewOut,
    RouteIn,
    TrendIn,
    TrendOut,
    heuristic_intent,
    known_skill_names,
    mentioned_skills,
)
from .ai_gateway import Call, Gateway, GatewayError
from .ai_tools import Scope, ToolRefused, run_tool

HALTING = {"ambiguous", "needs_decision"}
STEP_ONLY = {"refusal", "malformed", "input_too_large"}
REASONS = {
    "ai_disabled": "paid model calls are off", "no_key": "no OpenRouter key is configured",
    "unknown_pricing": "the selected model has no known price", "budget_exhausted": "the daily allowance is used up",
    "call_limit": "this question reached its model-call limit", "quota": "OpenRouter credit is exhausted",
    "auth": "OpenRouter rejected the key", "rate": "OpenRouter is rate limiting", "connect": "OpenRouter is unreachable",
    "unsupported": "the model does not support structured answers", "refusal": "the model declined",
    "malformed": "the model's answer was unusable", "input_too_large": "the evidence packet was too large"}
NUM = re.compile(r"\d+(?:\.\d+)?")


LINKISH = re.compile(r"https?://|www\.|\S+@\S+|\b[\w-]+\.(?:com|net|org|io|dev|ai|xyz|ru|cn)\b", re.IGNORECASE)


def safe_text(text: str, limit: int) -> str:
    """Model-written prose is shown as plain text; links, addresses and runaway length are removed."""
    t = " ".join(str(text).split())
    return "" if LINKISH.search(t) else t[:limit]


class Halt(Exception):
    def __init__(self, status: str, message: str = "") -> None:
        super().__init__(message)
        self.status, self.message = status, message


class QState(TypedDict, total=False):
    request_id: int
    snapshot_id: int
    filters: dict[str, Any]
    intent: str
    clarification: str
    outputs: dict[str, Any]
    facts: list[dict[str, Any]]
    passages: list[dict[str, Any]]
    calls_left: int
    reservation_ids: list[int]
    status: str
    unfinished: Annotated[list[str], operator.add]
    result: dict[str, Any]


@dataclass
class Run:
    op_id: int
    conn: sqlite3.Connection
    gateway: Gateway
    scope: Scope
    request: dict[str, Any]
    question: str
    max_calls: int
    now: Callable[[], str]
    clar_n: int = 0
    allow_repair: bool = True
    down: str = ""
    pending: list[str] = field(default_factory=list)
    draft: list[dict[str, Any]] = field(default_factory=list)
    claims: list[dict[str, Any]] = field(default_factory=list)
    skill_hint: str = ""
    terms: list[str] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    trend: dict[str, Any] | None = None
    limitations: str = ""

    # --- persistence -------------------------------------------------------------------
    def stored(self, key: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT output FROM ai_steps WHERE operation_id=? AND step_key=?",
                              (self.op_id, key)).fetchone()
        return json.loads(r["output"]) if r else None

    def save(self, key: str, node: str, out: dict[str, Any]) -> None:
        self.conn.execute("INSERT OR REPLACE INTO ai_steps VALUES(?,?,?,?,?)",
                          (self.op_id, key, node, json.dumps(out), self.now()))

    def event(self, node: str, tool: str | None = None, call: Call | None = None, ms: int = 0,
              citations: list[str] | None = None) -> None:
        self.conn.execute(
            "INSERT INTO ai_events(operation_id,node,tool,model_id,tokens_in,tokens_out,cost_micro,"
            "cost_status,elapsed_ms,citations,at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (self.op_id, node, tool, call.model_id if call else None, call.tokens_in if call else None,
             call.tokens_out if call else None, call.cost_micro if call else None,
             call.cost_status if call else None, call.elapsed_ms if call else ms,
             json.dumps(citations or []), self.now()))

    def check_cancel(self) -> None:
        r = self.conn.execute("SELECT cancel_requested FROM ai_operations WHERE id=?", (self.op_id,)).fetchone()
        if r and r["cancel_requested"]:
            raise Halt("cancelled", "Cancelled; completed steps and recorded usage are kept")

    def note(self, text: str) -> None:
        if text not in self.pending:
            self.pending.append(text)

    def drain(self) -> list[str]:
        out, self.pending = self.pending, []
        return out

    # --- local tools -------------------------------------------------------------------
    def local(self, key: str, node: str, agent: str, tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
        cached = self.stored(key)
        if cached is not None:
            self.scope.facts.load(cached["facts"])
            self.scope.passages.load(cached["passages"])
            return cached["result"]  # type: ignore[no-any-return]
        self.check_cancel()
        t = time.monotonic()
        try:
            res = run_tool(self.scope, agent, tool, args)
        except ToolRefused as e:
            self.note(f"{tool}: {e}")
            self.save(key, node, {"result": None, "facts": self.scope.facts.dump(),
                                  "passages": self.scope.passages.dump()})
            return None
        self.save(key, node, {"result": res, "facts": self.scope.facts.dump(), "passages": self.scope.passages.dump()})
        self.event(node, tool=tool, ms=int((time.monotonic() - t) * 1000),
                   citations=[*res.get("fact_ids", []), *res.get("passage_ids", [])])
        return res

    # --- specialists -------------------------------------------------------------------
    def usable(self) -> bool:
        return not self.down

    def agent(self, name: str, key: str, payload: Any) -> Any:
        spec = ROUTER if name == "router" else SPECIALISTS[name]
        cached = self.stored(key)
        if cached is not None:
            return spec.out_model.model_validate(cached["out"]) if cached.get("out") is not None else None
        if self.down:
            self.note(f"{name} skipped: {REASONS.get(self.down, self.down)}")
            return None
        for attempt in range(2 if self.allow_repair else 1):
            self.check_cancel()
            try:
                call = spec.runnable(self.gateway, self.op_id, key, self.max_calls).invoke(payload)
            except GatewayError as e:
                if e.call is not None:
                    self.event(name, call=e.call)
                if e.kind == "malformed" and e.call is not None and e.call.meta.get("raw") is not None:
                    self.save(f"{key}:failed:{attempt}", "_failed_reply", {"agent": name, **e.call.meta})
                if e.kind == "malformed" and attempt == 0:
                    continue  # one repair attempt; it consumes another call from the allowance
                if e.kind in HALTING:
                    raise Halt("needs_decision", e.message) from None
                if e.kind not in STEP_ONLY:
                    self.down = e.kind
                self.note(f"{name}: {REASONS.get(e.kind, e.message)}")
                return None
            self.event(name, call=call)
            self.save(key, name, {"out": call.parsed.model_dump(), "cost_micro": call.cost_micro})
            return call.parsed
        return None

    def state_bits(self) -> dict[str, Any]:
        used = ledger.calls_used(self.conn, self.op_id)
        rids = [r[0] for r in self.conn.execute("SELECT id FROM ai_reservations WHERE operation_id=? ORDER BY id",
                                                 (self.op_id,))]
        return {"facts": self.scope.facts.dump(), "passages": self.scope.passages.dump(),
                "calls_left": max(0, self.max_calls - used), "reservation_ids": rids, "unfinished": self.drain()}


def R(config: RunnableConfig) -> Run:
    run: Run = config["configurable"]["run"]
    return run


# ------------------------------------------------------------------ validation of model output

def level_at(conn: sqlite3.Connection, version_id: int, start: int, end: int) -> str | None:
    rows = conn.execute("SELECT level FROM skill_evidence WHERE version_id=? AND quote_start<? AND quote_end>?",
                        (version_id, end, start)).fetchall()
    rank = {"required": 3, "preferred": 2, "mentioned": 1}
    best = max((r["level"] for r in rows), key=lambda lv: rank.get(lv, 0), default=None)
    return str(best) if best else None


def verify_quote(run: Run, passage_id: str, quote: str) -> tuple[dict[str, Any] | None, str]:
    """Provenance: the quote must sit inside a cited passage, inside the archived text of the
    version that is in this question's market, at the offsets we report."""
    p = run.scope.passages.items.get(passage_id)
    if not p:
        return None, "unknown passage"
    quote = quote.strip()
    idx = p["text"].find(quote) if quote else -1
    if idx < 0 or len(quote) < 8:
        return None, "quote is not in the passage"
    start = p["start"] + idx
    end = start + len(quote)
    row = run.conn.execute("SELECT text FROM posting_versions WHERE id=?", (p["version_id"],)).fetchone()
    if not row or row["text"][start:end] != quote:
        return None, "quote does not match the archived posting at those offsets"
    cohort = {int(r["job_id"]): int(r["version_id"]) for r in analytics.cohort_rows(run.scope.conn, run.scope.filters)}
    if cohort.get(p["job_id"]) != p["version_id"]:
        return None, "posting is outside this question's market"
    return {"passage_id": passage_id, "job_id": p["job_id"], "version_id": p["version_id"],
            "employer": p["employer"], "title": p["title"], "heading": p["heading"], "quote": quote,
            "start": start, "end": end, "period": p["period"],
            "wording": level_at(run.conn, p["version_id"], start, end) or "unspecified"}, ""


def bound_numbers(text: str, fact_ids: list[str], run: Run) -> bool:
    allowed: set[str] = set()
    for fid in fact_ids:
        f = run.scope.facts.items.get(fid)
        if f:
            allowed |= f.numbers()
    return all(n in allowed for n in NUM.findall(text))


# ------------------------------------------------------------------ nodes

def n_route(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    intent = run.request.get("intent") or heuristic_intent(run.question, run.request.get("job_id"))
    clar = ""
    if intent == "unsupported":
        out = run.agent("router", f"route:{run.clar_n}", RouteIn(question=run.question, known_skills=known_skill_names()))
        if out:
            intent, clar = out.intent, out.clarification.strip()
            run.skill_hint = ", ".join(out.skills[:5])
    if intent == "unsupported" and not clar:
        run.note("The question could not be mapped to a supported intent; showing the market overview instead.")
    return {"intent": intent, "clarification": clar, **run.state_bits()}


def n_clarify(state: QState, config: RunnableConfig) -> dict[str, Any]:
    return {"status": "needs_clarification"}


def n_direct(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    run.local("direct:cov", "direct_sql", "market_analyst", "coverage", {})
    run.local("direct:rank", "direct_sql", "market_analyst", "rank_skills",
              {"level": "any", "limit": 10, "skills": mentioned_skills(run.question)[:10]})
    return run.state_bits()


def _terms(run: Run, preferred: list[str]) -> list[str]:
    named = mentioned_skills(run.question)
    if run.skill_hint and not named:
        named = [t.strip() for t in run.skill_hint.split(",") if t.strip()]
    out = [*preferred, *named]
    if not out:
        skills = [f for f in run.scope.facts.items.values() if f.kind == "skill" and f.numerator > 0]
        out = [f.label.split(" (")[0] for f in skills[:3]]
    seen: list[str] = []
    for t in out:
        if t and t not in seen:
            seen.append(t)
    return seen[:6]


def n_analyst(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    named = mentioned_skills(run.question)[:10]
    cov = run.local("an:cov", "market_analyst", "market_analyst", "coverage", {})
    plan = run.agent("market_analyst", "analyst", AnalystIn(
        question=run.question, intent=state["intent"], tools=["coverage", "rank_skills", "compare_markets"],
        coverage={k: (cov or {}).get("coverage", {}).get(k) for k in ("analyzable_jobs", "in_scope_jobs",
                  "employers_analyzable", "sparse", "countries")}))
    terms: list[str] = []
    if plan:
        terms = plan.evidence_terms
        for i, c in enumerate(plan.calls):
            if c.tool == "coverage":
                continue
            args: dict[str, Any] = {"level": c.level, "skills": c.skills or named}
            if c.tool == "compare_markets":
                args = {"countries": c.compare_countries, "seniority": c.compare_seniority, "skills": c.skills or named}
            run.local(f"an:call{i}", "market_analyst", "market_analyst", c.tool, args)
        if plan.limitations:
            run.limitations = plan.limitations
    if not plan or not any(f.kind == "skill" for f in run.scope.facts.items.values()):
        run.local("an:rank", "market_analyst", "market_analyst", "rank_skills",
                  {"level": "any", "limit": 8, "skills": named})
        if state["intent"] == "market_compare" and not (plan and any(c.tool == "compare_markets" for c in plan.calls)):
            run.note("The comparison between two markets could not be completed.")
    run.terms = terms
    return {"outputs": {"analyst": plan.model_dump() if plan else None}, **run.state_bits()}


def _sentence_quote(text: str, terms: list[str]) -> str:
    """First sentence (never spanning a line break) that names a term, capped at 300 characters."""
    pats = [re.compile(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", re.IGNORECASE) for t in terms if t]
    for line in text.split("\n"):
        for sent in re.split(r"(?<=[.!?])\s+", line):
            sent = sent.strip()
            if len(sent) >= 12 and any(p.search(sent) for p in pats):
                return sent if len(sent) <= 300 else sent[:300].rsplit(" ", 1)[0]
    return ""


def _view(run: Run, ids: list[str] | None = None) -> list[dict[str, Any]]:
    items = run.scope.passages.items
    return [{"id": p["id"], "employer": p["employer"], "heading": p["heading"], "period": p["period"],
             "level": p.get("level"), "text": p["text"][:500]} for p in items.values() if ids is None or p["id"] in ids]


def n_researcher(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    terms = _terms(run, run.terms)
    found = run.local("res:find1", "evidence_researcher", "evidence_researcher", "find_evidence",
                      {"terms": terms, "limit": 8}) if terms else None
    ids = (found or {}).get("passage_ids", [])
    facts = [f.view() for f in run.scope.facts.items.values()][:24]
    out: ResearchOut | None = None
    if ids:
        out = run.agent("evidence_researcher", "res:call1", ResearchIn(
            question=run.question, facts=facts, passages=_view(run, ids), can_refine=True))
        if out and out.refine_terms and not run.stored("res:find2"):
            more = run.local("res:find2", "evidence_researcher", "evidence_researcher", "find_evidence",
                             {"terms": out.refine_terms, "limit": 6})
            if more and set(more["passage_ids"]) - set(ids):
                out2 = run.agent("evidence_researcher", "res:call2", ResearchIn(
                    question=run.question, facts=facts, passages=_view(run, more["passage_ids"]), can_refine=False))
                if out2:
                    out = ResearchOut(claims=(out.claims + out2.claims)[:8], refine_terms=[], gaps=out.gaps + out2.gaps)
    claims = _accept_claims(run, out, ids, terms)
    run.claims = claims
    if not claims:
        run.note("No employer quotation could be verified for this question.")
    if out:
        for g in out.gaps[:4]:
            run.note(f"Evidence gap: {safe_text(g, 160)}")
    return {"outputs": {"claims": claims}, **run.state_bits()}


def _accept_claims(run: Run, out: ResearchOut | None, ids: list[str], terms: list[str]) -> list[dict[str, Any]]:
    raw: list[tuple[str, str, str, str]] = []
    if out:
        raw = [(c.passage_id, c.quote, c.text, c.supports) for c in out.claims]
    elif ids:  # deterministic fallback: first sentence that names a term, one per employer
        seen: set[str] = set()
        for pid in ids:
            p = run.scope.passages.items[pid]
            q = _sentence_quote(p["text"], terms)
            if q and p["employer"] not in seen:
                seen.add(p["employer"])
                raw.append((pid, q, "", "context"))
    accepted: list[dict[str, Any]] = []
    for pid, quote, text, supports in raw:
        v, why = verify_quote(run, pid, quote)
        if v is None:
            run.note(f"A quotation was rejected: {why}")
            continue
        if supports in ("required", "preferred") and v["wording"] != supports:
            v["claimed_wording"] = supports  # the model's label disagreed with the posting's wording
            run.note(f"Wording label corrected for {v['employer']}: posting says {v['wording']}")
        v["supports"] = safe_text(text, 200)
        accepted.append(v)
    return accepted


def n_job(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    jid = run.request.get("job_id")
    res = run.local("job:get", "evidence_researcher", "evidence_researcher", "get_job", {"job_id": jid})
    if res is None:
        return {"intent": state["intent"], **run.state_bits()}
    ids = res["passage_ids"]
    out = run.agent("evidence_researcher", "job:call", ResearchIn(
        question=run.question, facts=[], passages=_view(run, ids), can_refine=False)) if ids else None
    run.claims = _accept_claims(run, out, ids, mentioned_skills(run.question))
    if not ids:
        run.note("This posting has no recorded skill evidence.")
    return {"outputs": {"claims": run.claims}, **run.state_bits()}


def n_planner(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    cov = next((f for f in run.scope.facts.items.values() if f.kind == "coverage"), None)
    sparse = bool(cov and (cov.numerator < analytics.SPARSE_MIN_JOBS or cov.employers < analytics.SPARSE_MIN_EMPLOYERS))
    if sparse:
        run.note("Too few postings or employers for a recommendation; counts and quotations are shown instead.")
        return run.state_bits()
    if not run.claims:
        run.note("No verified employer quotation was found, so a study task was withheld.")
        return run.state_bits()
    facts = [f.view() for f in run.scope.facts.items.values()][:24]
    claims = [{"passage_id": c["passage_id"], "employer": c["employer"], "quote": c["quote"], "wording": c["wording"]}
              for c in run.claims]
    out: PlannerOut | None = run.agent("study_planner", "plan:1", PlannerIn(
        question=run.question, facts=facts, claims=claims, can_request_passage=True))
    if out and out.needs_passage.strip() and not run.stored("plan:find"):
        more = run.local("plan:find", "study_planner", "evidence_researcher", "find_evidence",
                         {"terms": [out.needs_passage.strip()], "limit": 4})
        if more and more["passage_ids"]:
            extra = _accept_claims(run, None, more["passage_ids"], [out.needs_passage.strip()])
            claims += [{"passage_id": c["passage_id"], "employer": c["employer"], "quote": c["quote"],
                        "wording": c["wording"]} for c in extra]
            run.claims += extra
            out = run.agent("study_planner", "plan:2", PlannerIn(
                question=run.question, facts=facts, claims=claims, can_request_passage=False)) or out
    if out:
        run.draft = [b.model_dump() for b in out.blocks]
        run.plan = out.model_dump()
    return {"outputs": {"plan": run.plan}, **run.state_bits()}


def n_trend(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    res = run.local("trend:cmp", "trend_analyst", "trend_analyst", "compare_snapshots", {})
    run.trend = res
    if not res:
        run.note("There is no earlier snapshot to compare with, so no trend can be measured yet.")
    elif not res.get("available"):
        run.note(f"No trend: {res.get('message') or res.get('reason')}")
    else:
        out: TrendOut | None = run.agent("trend_analyst", "trend:call", TrendIn(
            question=run.question, trend={k: res[k] for k in ("periods", "denominators", "excluded_boards")},
            facts=[f.view() for f in run.scope.facts.items.values()]))
        if out:
            run.draft = [b.model_dump() for b in out.blocks]
        run.terms = [f.label.split(" in ")[0] for f in list(run.scope.facts.items.values())[:6:2]]
    return {"outputs": {"trend_available": bool(res and res.get("available"))}, **run.state_bits()}


def n_review(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    if not run.draft:
        return run.state_bits()
    claims = [{"id": f"C{i + 1}", "text": b["text"], "fact_ids": b["fact_ids"], "passage_ids": b["passage_ids"]}
              for i, b in enumerate(run.draft)]
    packet_f = [f.view() for f in run.scope.facts.items.values()][:30]
    packet_p = [{**v, "quote": next((c["quote"] for c in run.claims if c["passage_id"] == v["id"]), "")}
                for v in _view(run)][:12]
    out: ReviewOut | None = run.agent("claims_reviewer", "review", ReviewIn(claims=claims, facts=packet_f, passages=packet_p))
    verdicts = {v.claim_id: v for v in out.verdicts} if out else {}
    packet_ids = set(run.scope.facts.items) | set(run.scope.passages.items)
    kept = []
    for i, b in enumerate(run.draft):
        v = verdicts.get(f"C{i + 1}")
        if not v:
            run.note("An interpretation was withheld because it was not reviewed.")
        elif v.verdict != "supported" or not set(v.evidence_ids) <= packet_ids or not v.evidence_ids:
            run.note(f"An interpretation was withheld: reviewer verdict {v.verdict}.")
        else:
            kept.append({**b, "review": {"verdict": v.verdict, "evidence_ids": v.evidence_ids}})
    run.draft = kept
    return run.state_bits()


def n_validate(state: QState, config: RunnableConfig) -> dict[str, Any]:
    run = R(config)
    scope, facts = run.scope, run.scope.facts.items
    blocks, dropped = [], 0
    for b in run.draft:
        fids = [f for f in b["fact_ids"] if f in facts]
        cited = {c["passage_id"] for c in run.claims}
        ok = (fids and len(fids) == len(b["fact_ids"]) and set(b["passage_ids"]) <= cited
              and bound_numbers(b["text"], fids, run))
        text = safe_text(b["text"], 400)
        if ok and text:
            blocks.append({**b, "text": text})
        else:
            dropped += 1
    if dropped:
        run.note(f"{dropped} statement(s) were dropped: unknown references or numbers not bound to a cited fact.")
    plan = run.plan
    action = None
    if plan and blocks and state["intent"] == "study":
        fids = [f for f in plan["fact_ids"] if f in facts]
        pids = [p for p in plan["passage_ids"] if p in {c["passage_id"] for c in run.claims}]
        sk = safe_text(plan["skill"], 60)
        exercise, test = safe_text(plan["exercise"], 500), safe_text(plan["completion_test"], 300)
        # Real models write a phrase ("RAG pipelines over job postings"), not a bare skill name: tie the task to a
        # cited measured skill whose name appears in it as a whole word, and show that measured name.
        tied = next((n for f in fids if (n := re.split(r"\s*\(", facts[f].label)[0].strip())
                     and re.search(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", sk, re.IGNORECASE)), None)
        if fids and exercise and test and sk and tied:
            action = {"skill": tied, "exercise": exercise, "completion_test": test,
                      "label": "Suggested practice (a recommendation, not employer wording)",
                      "fact_ids": fids, "passage_ids": pids}
        else:
            run.note("The suggested practice task was withheld: it was incomplete, unsafe or not tied to a cited measured fact.")
    elif plan and state["intent"] == "study":
        run.note("The suggested practice task was withheld: no reviewed supporting statement.")
    unf = [*state.get("unfinished", []), *run.drain()]
    ev = [dict(r) for r in run.conn.execute(
        "SELECT node, tool, model_id, tokens_in, tokens_out, cost_micro, cost_status, elapsed_ms, citations, at "
        "FROM ai_events WHERE operation_id=? ORDER BY id", (run.op_id,))]
    agents: dict[str, dict[str, Any]] = {}
    for e in ev:
        if e["model_id"]:
            a = agents.setdefault(e["node"], {"agent": e["node"], "calls": 0, "cost_micro": 0, "model_id": e["model_id"]})
            a["calls"] += 1
            a["cost_micro"] += e["cost_micro"] or 0
    cov = next((f for f in facts.values() if f.kind == "coverage"), None)
    result = {
        "intent": state["intent"], "snapshot_id": scope.filters.snapshot_id, "filters": scope.filters.model_dump(),
        "measured_demand": [{**f.view(), "kind": f.kind, "job_ids": f.job_ids[:20]} for f in facts.values()],
        "employer_quotes": run.claims, "interpretation": blocks, "study_actions": [action] if action else [],
        "coverage_note": {"analyzable": cov.numerator, "in_scope": cov.denominator, "employers": cov.employers} if cov else None,
        "limitations": safe_text(run.limitations, 300), "scope_notes": scope.notes, "unfinished": unf,
        "trend": run.trend if state["intent"] == "trend" else None,
        "agents": list(agents.values()), "calls_used": ledger.calls_used(run.conn, run.op_id),
        "cost_micro": sum(a["cost_micro"] for a in agents.values()), "trace": ev}
    return {"result": result, "status": "partial" if unf else "succeeded", "unfinished": []}


# ------------------------------------------------------------------ graph

def _after_route(state: QState) -> str:
    if state.get("clarification"):
        return "clarify"
    return {"dashboard_count": "direct_sql", "unsupported": "direct_sql", "job_question": "job_question",
            "trend": "trend_analyst"}.get(state["intent"], "analyst")


def _after_researcher(state: QState) -> str:
    return {"study": "planner", "trend": "reviewer"}.get(state["intent"], "validate")


def _after_trend(state: QState) -> str:
    return "researcher" if state.get("outputs", {}).get("trend_available") else "validate"


def build_graph() -> CompiledStateGraph[Any, Any, Any, Any]:
    g: StateGraph[Any, Any, Any, Any] = StateGraph(QState)
    for name, fn in (("route", n_route), ("clarify", n_clarify), ("direct_sql", n_direct), ("job_question", n_job),
                     ("analyst", n_analyst), ("trend_analyst", n_trend), ("researcher", n_researcher),
                     ("planner", n_planner), ("reviewer", n_review), ("validate", n_validate)):
        g.add_node(name, fn)
    g.add_edge(START, "route")
    g.add_conditional_edges("route", _after_route, ["clarify", "direct_sql", "job_question", "trend_analyst", "analyst"])
    g.add_edge("clarify", END)
    g.add_edge("direct_sql", "validate")
    g.add_edge("job_question", "validate")
    g.add_edge("analyst", "researcher")
    g.add_conditional_edges("trend_analyst", _after_trend, ["researcher", "validate"])
    g.add_conditional_edges("researcher", _after_researcher, ["planner", "reviewer", "validate"])
    g.add_edge("planner", "reviewer")
    g.add_edge("reviewer", "validate")
    g.add_edge("validate", END)
    return g.compile()
