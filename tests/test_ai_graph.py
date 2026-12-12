"""Slice 4: the compiled graph driven by a scripted provider on the PRD §13 dataset and a larger market."""
import json

import pytest
from ai_fixtures import NOW, ProviderError, ScriptedProvider, enable_ai, reply
from test_slice2 import add, publish
from test_slice3 import load_fixture, raw

from jma import ai_ledger as ledger
from jma import ai_service as svc
from jma import analytics, db
from jma.ai_gateway import Gateway
from jma.ai_tools import ToolRefused, run_tool

JUN = "Junior AI Engineer"


@pytest.fixture
def world(tmp_path):
    p = tmp_path / "t.sqlite3"
    c = db.connect(p)
    db.migrate(c, p, tmp_path / "bk")
    enable_ai(c)
    prov = ScriptedProvider()
    ex = svc.Executor(p, lambda: Gateway(lambda: db.connect(p), prov, lambda: NOW), lambda: NOW)
    yield type("W", (), {"conn": c, "path": p, "prov": prov, "ex": ex})
    ex.shutdown()


def big_market(conn):
    """12 usable UAE postings at 4 employers: RAG is required in 9, fine-tuning in 2."""
    for i, emp in enumerate(["Aster", "Birch", "Cobalt", "Delta"]):
        b = add(conn, f"https://boards.greenhouse.io/{emp.lower()}", emp)
        posts = []
        for j in range(3):
            txt = ("Python is required. Experience with RAG pipelines is required. "
                   + ("Fine-tuning experience is preferred. " if (i + j) % 6 == 0 else ""))
            posts.append(raw(f"{emp}{j}", JUN, txt, ["Dubai, UAE"], f"r{i}{j}", emp))
        publish(conn, b, posts)


def ask(w, question="Should I learn RAG or fine-tuning for junior roles in the UAE?", key="key-0001-aa", **kw):
    body = {"question": question, "filters": {"countries": ["AE"]}, "idempotency_key": key, **kw}
    op, _ = svc.create_question(w.conn, body, NOW)
    w.ex.execute(op["operation_id"])
    return svc.get_operation(w.conn, op["operation_id"])


def body_of(req):
    return json.loads(req.messages[1]["content"])


def analyst_reply(req):
    return reply({"calls": [{"tool": "rank_skills", "level": "required", "compare_countries": [],
                             "compare_seniority": [], "skills": ["RAG", "Fine-tuning"]}],
                  "evidence_terms": ["RAG"], "limitations": "Descriptions only; no salary data."})


def research_reply(req):
    for p in body_of(req)["passages"]:
        for sent in p["text"].split(". "):
            if "RAG" in sent and len(sent) > 12:
                quote = sent if sent.endswith(".") else sent + "."
                if quote in p["text"]:
                    return reply({"claims": [{"text": "Employers mention RAG", "passage_id": p["id"], "quote": quote,
                                              "supports": "required"}], "refine_terms": [], "gaps": []})
    return reply({"claims": [], "refine_terms": [], "gaps": ["no RAG passage"]})


def fact_id(req, label):
    return next(f["id"] for f in body_of(req)["facts"] if f["label"].startswith(label))


def planner_reply(req):
    rag, ft = fact_id(req, "RAG"), fact_id(req, "Fine-tuning")
    claim = body_of(req)["claims"][0]["passage_id"]
    return reply({"skill": "RAG", "blocks": [{"text": "RAG is required far more often than fine-tuning.",
                                              "fact_ids": [rag, ft], "passage_ids": [claim]}],
                  "exercise": "Build a retrieval pipeline over 50 postings.",
                  "completion_test": "Answers cite the right posting for 8 of 10 questions.",
                  "fact_ids": [rag], "passage_ids": [claim], "needs_passage": ""})


def review_reply(verdict="supported"):
    def f(req):
        ids = body_of(req)["claims"]
        return reply({"verdicts": [{"claim_id": c["id"], "verdict": verdict,
                                    "evidence_ids": c["fact_ids"][:1] or c["passage_ids"][:1], "note": ""} for c in ids]})
    return f


def script(w, **over):
    s = {"AnalystOut": [analyst_reply], "ResearchOut": [research_reply], "PlannerOut": [planner_reply],
         "ReviewOut": [review_reply()]}
    s.update(over)
    w.prov.script = {k: list(v) for k, v in s.items()}


# ---------------------------------------------------------------- the happy paths

def test_dashboard_count_uses_sql_only_and_zero_model_calls(world):
    load_fixture(world.conn)
    world.conn.execute("UPDATE ai_settings SET enabled=0")  # even with paid calls off
    op = ask(world, "How many postings and top skills are there?")
    assert op["status"] == "succeeded" and op["result"]["intent"] == "dashboard_count"
    assert world.prov.requests == [] and op["result"]["calls_used"] == 0 and op["result"]["agents"] == []
    cov = next(f for f in op["result"]["measured_demand"] if f["kind"] == "coverage")
    assert (cov["count"], cov["of"]) == (4, 5)  # UAE: 4 usable descriptions of 5 in scope... (C2 has none)


def test_study_question_runs_each_specialist_once_and_renders_only_verified_blocks(world):
    big_market(world.conn)
    script(world)
    op = ask(world)
    r = op["result"]
    assert op["status"] == "succeeded", r["unfinished"]
    assert world.prov.names() == ["AnalystOut", "ResearchOut", "PlannerOut", "ReviewOut"]
    assert [a["agent"] for a in r["agents"]] == ["market_analyst", "evidence_researcher", "study_planner", "claims_reviewer"]
    assert r["calls_used"] == 4 and r["cost_micro"] == 4 * 2000
    rag = next(f for f in r["measured_demand"] if f["label"].startswith("RAG"))
    assert (rag["count"], rag["of"], rag["employers"]) == (12, 12, 4)
    q = r["employer_quotes"][0]
    assert q["wording"] == "required" and q["quote"] == "Experience with RAG pipelines is required."
    full = world.conn.execute("SELECT text FROM posting_versions WHERE id=?", (q["version_id"],)).fetchone()[0]
    assert full[q["start"]:q["end"]] == q["quote"]  # offsets point at the archived text
    assert r["interpretation"][0]["review"]["verdict"] == "supported"
    act = r["study_actions"][0]
    assert act["skill"] == "RAG" and "recommendation" in act["label"]
    assert r["limitations"] == "Descriptions only; no salary data."


def test_sparse_market_skips_the_planner_and_withholds_a_recommendation(world):
    load_fixture(world.conn)
    script(world)
    op = ask(world)
    r = op["result"]
    assert "PlannerOut" not in world.prov.names() and r["study_actions"] == [] and r["interpretation"] == []
    assert any("Too few postings" in u for u in r["unfinished"]) and op["status"] == "partial"
    assert r["employer_quotes"]  # evidence still shown


# ---------------------------------------------------------------- grounding

def test_fabricated_and_out_of_scope_quotations_are_rejected(world):
    big_market(world.conn)
    pal = add(world.conn, "https://boards.greenhouse.io/palm", "Palm")
    publish(world.conn, pal, [raw("U1", JUN, "Kubernetes is required. RAG experience is required in London.",
                                  ["Remote within the UK only"], "u1", "Palm")])

    def bad_research(req):
        ps = body_of(req)["passages"]
        return reply({"claims": [
            {"text": "x", "passage_id": ps[0]["id"], "quote": "RAG expertise is mandatory at all employers", "supports": "required"},
            {"text": "y", "passage_id": "P999", "quote": "Experience with RAG pipelines is required.", "supports": "required"}],
            "refine_terms": [], "gaps": ["no salary data"]})
    script(world, ResearchOut=[bad_research])
    r = ask(world)["result"]
    assert r["employer_quotes"] == [] and all(q["employer"] != "Palm" for q in r["employer_quotes"])
    assert sum("quotation was rejected" in u for u in r["unfinished"]) == 2
    assert "Evidence gap: no salary data" in r["unfinished"]


def test_wording_label_is_corrected_from_the_archived_text(world):
    big_market(world.conn)
    b = add(world.conn, "https://boards.greenhouse.io/eps", "Epsilon")
    publish(world.conn, b, [raw("E1", JUN, "Python is required. Prior Kubernetes experience is preferred.",
                                ["Dubai, UAE"], "e1", "Epsilon")])
    script(world, AnalystOut=[lambda req: reply({"calls": [], "evidence_terms": ["Kubernetes"], "limitations": ""})],
           ResearchOut=[lambda req: reply({"claims": [{"text": "k8s", "supports": "required",
                        "passage_id": next(p["id"] for p in body_of(req)["passages"] if "Kubernetes" in p["text"]),
                        "quote": "Prior Kubernetes experience is preferred."}], "refine_terms": [], "gaps": []})])
    r = ask(world, "Should I learn Kubernetes?")["result"]
    q = r["employer_quotes"][0]
    assert q["wording"] == "preferred" and q["claimed_wording"] == "required"  # preference cannot support "required"
    assert any("Wording label corrected" in u for u in r["unfinished"])


def test_numbers_must_be_bound_to_cited_facts(world):
    big_market(world.conn)

    def lying_planner(req):
        rag = fact_id(req, "RAG")
        p = body_of(req)["claims"][0]["passage_id"]
        return reply({"skill": "RAG", "blocks": [
            {"text": "RAG appears in 99 postings.", "fact_ids": [rag], "passage_ids": [p]},
            {"text": "RAG appears in 12 of 12 postings.", "fact_ids": [rag], "passage_ids": [p]},
            {"text": "Cites nothing real.", "fact_ids": ["F404"], "passage_ids": []}],
            "exercise": "e", "completion_test": "t", "fact_ids": [rag], "passage_ids": [p], "needs_passage": ""})
    script(world, PlannerOut=[lying_planner])
    r = ask(world)["result"]
    assert [b["text"] for b in r["interpretation"]] == ["RAG appears in 12 of 12 postings."]
    assert any("1 statement(s) were dropped" in u for u in r["unfinished"])
    assert any("reviewer verdict supported" in u for u in r["unfinished"])  # F404 is not in the packet


def test_reviewer_verdict_withholds_contradicted_claims_and_the_study_task(world):
    big_market(world.conn)
    script(world, ReviewOut=[review_reply("contradicted")])
    op = ask(world)
    r = op["result"]
    assert r["interpretation"] == [] and r["study_actions"] == [] and op["status"] == "partial"
    assert r["measured_demand"] and r["employer_quotes"]  # verified facts and quotations stay visible
    assert any("reviewer verdict contradicted" in u for u in r["unfinished"])


def test_unreviewed_interpretation_is_suppressed_when_the_reviewer_is_unavailable(world):
    big_market(world.conn)
    script(world, ReviewOut=[ProviderError("quota", "no credit", True)])
    r = ask(world)["result"]
    assert r["interpretation"] == [] and r["study_actions"] == []
    assert any("claims_reviewer" in u for u in r["unfinished"])


# ---------------------------------------------------------------- unavailable model, budget, limits

def test_unavailable_model_falls_back_to_local_facts_and_quotations(world):
    big_market(world.conn)
    world.conn.execute("UPDATE ai_settings SET enabled=0")
    op = ask(world)
    r = op["result"]
    assert op["status"] == "partial" and world.prov.requests == []
    assert r["measured_demand"] and r["employer_quotes"] and r["interpretation"] == []
    assert any("paid model calls are off" in u for u in r["unfinished"])
    assert all(q["quote"] and q["wording"] for q in r["employer_quotes"])


def test_missing_key_degrades_without_touching_the_ledger(world):
    big_market(world.conn)
    world.prov.key = False
    op = ask(world)
    assert op["status"] == "partial" and world.conn.execute("SELECT COUNT(*) FROM ai_reservations").fetchone()[0] == 0


def test_budget_exhaustion_midway_returns_what_is_verified_and_never_overspends(world):
    big_market(world.conn)
    ledger.update_settings(world.conn, ledger.get_settings(world.conn)["revision"], {"daily_limit_micro": 26_000}, NOW)
    script(world)
    op = ask(world)  # fits the analyst's worst case only; the rest cannot be funded
    r = op["result"]
    assert world.prov.names() == ["AnalystOut"] and op["status"] == "partial"
    assert any("daily allowance" in u for u in r["unfinished"])
    day = ledger.balance(world.conn, "2026-12-12")
    assert day["spent"] + day["held"] + day["unresolved"] <= 26_000
    assert r["measured_demand"] and r["employer_quotes"]


def test_total_call_ceiling_includes_retries(world):
    big_market(world.conn)
    script(world, PlannerOut=[reply("garbage"), reply("garbage")])
    world.conn.execute("UPDATE ai_operations SET max_calls=8")
    op, _ = svc.create_question(world.conn, {"question": "Should I learn RAG?", "filters": {"countries": ["AE"]},
                                              "idempotency_key": "key-limit-01"}, NOW)
    world.conn.execute("UPDATE ai_operations SET max_calls=3 WHERE id=?", (op["operation_id"],))
    world.ex.execute(op["operation_id"])
    r = svc.get_operation(world.conn, op["operation_id"])
    assert len(world.prov.requests) == 3 and r["calls_used"] == 3
    assert any("model-call limit" in u or "unusable" in u for u in r["result"]["unfinished"])


# ---------------------------------------------------------------- routing, clarification, resume, cancel

def test_unclear_question_pauses_for_a_concrete_clarification_then_resumes(world):
    big_market(world.conn)
    script(world, RouteOut=[lambda r: reply({"intent": "study", "skills": [], "clarification": "Which country: UAE or Saudi Arabia?"}),
                           lambda r: reply({"intent": "dashboard_count", "skills": [], "clarification": ""})])
    op = ask(world, "tell me about hiring there")
    assert op["status"] == "needs_clarification" and op["clarification"].startswith("Which country")
    svc.clarify(world.conn, op["operation_id"], "UAE please", NOW)
    world.ex.execute(op["operation_id"])
    again = svc.get_operation(world.conn, op["operation_id"])
    assert again["status"] == "succeeded" and again["result"]["intent"] == "dashboard_count"
    assert world.prov.names() == ["RouteOut", "RouteOut"] and again["completed_stages"].count("router") == 2


def test_ambiguous_dispatch_halts_for_a_decision_and_resume_reuses_completed_steps(world):
    big_market(world.conn)
    script(world, PlannerOut=[ProviderError("ambiguous", "lost", False), planner_reply])
    op = ask(world)
    assert op["status"] == "needs_decision" and len(op["uncertain_charges"]) == 1
    with pytest.raises(svc.AiError) as e:
        svc.resume(world.conn, op["operation_id"], NOW)
    assert e.value.code == "needs_decision"
    sent_before = list(world.prov.names())
    svc.resolve_charge(world.conn, op["uncertain_charges"][0]["id"], False, None, NOW)
    svc.resume(world.conn, op["operation_id"], NOW)
    world.ex.execute(op["operation_id"])
    done = svc.get_operation(world.conn, op["operation_id"])
    assert done["status"] == "succeeded"
    assert world.prov.names()[len(sent_before):] == ["PlannerOut", "ReviewOut"]  # analyst/researcher not re-sent


def test_restart_after_dispatch_never_redispatches_and_waits_for_the_user(world):
    big_market(world.conn)
    script(world)
    op, _ = svc.create_question(world.conn, {"question": "Should I learn RAG?", "filters": {"countries": ["AE"]},
                                              "idempotency_key": "key-restart-1"}, NOW)
    oid = op["operation_id"]
    world.conn.execute("UPDATE ai_operations SET status='running' WHERE id=?", (oid,))
    r = ledger.reserve(world.conn, oid, "analyst", "test/model-1", 100, NOW, 8)
    ledger.mark_dispatched(world.conn, r["id"], NOW)  # the process died with this request in flight
    world.ex.recover()
    world.ex.pool.shutdown(wait=True)
    done = svc.get_operation(world.conn, oid)
    assert done["status"] == "needs_decision" and world.prov.requests == []
    assert done["uncertain_charges"][0]["note"] == "process restarted after dispatch"


def test_cancel_suppresses_later_dispatches_and_keeps_usage(world):
    big_market(world.conn)
    script(world)
    op, _ = svc.create_question(world.conn, {"question": "Should I learn RAG?", "filters": {"countries": ["AE"]},
                                              "idempotency_key": "key-cancel-1"}, NOW)
    oid = op["operation_id"]
    world.prov.gate = lambda req: svc.cancel(db.connect(world.path), oid, NOW)  # cancel while the analyst is in flight
    world.ex.execute(oid)
    done = svc.get_operation(world.conn, oid)
    assert done["status"] == "cancelled" and world.prov.names() == ["AnalystOut"]
    assert ledger.balance(world.conn, "2026-12-12")["spent"] == 2000  # incurred usage preserved


def test_idempotency_key_reuse(world):
    big_market(world.conn)
    body = {"question": "Should I learn RAG?", "filters": {"countries": ["AE"]}, "idempotency_key": "key-idem-001"}
    a, created = svc.create_question(world.conn, body, NOW)
    b, again = svc.create_question(world.conn, dict(body), NOW)
    assert created and not again and a["operation_id"] == b["operation_id"]
    with pytest.raises(svc.AiError) as e:
        svc.create_question(world.conn, {**body, "question": "Something else"}, NOW)
    assert e.value.status == 409


# ---------------------------------------------------------------- trends

def test_trend_uses_two_snapshots_and_period_tagged_facts(world):
    big_market(world.conn)
    first = analytics.ensure_snapshot(world.conn, "2026-12-01T00:00:00+00:00", "refresh")["id"]
    b = add(world.conn, "https://boards.greenhouse.io/zeta", "Zeta")
    publish(world.conn, b, [raw("Z1", JUN, "Python is required.", ["Dubai, UAE"], "z1", "Zeta")])
    world.conn.execute("UPDATE boards SET last_status='succeeded', last_success_at=?", (NOW,))
    world.conn.execute("UPDATE snapshot_boards SET last_status='succeeded'")
    cur = analytics.ensure_snapshot(world.conn, "2026-12-08T00:00:00+00:00", "refresh")["id"]
    assert first != cur

    def trend_reply(req):
        facts = [f for f in body_of(req)["facts"]]
        a = next(f for f in facts if f["label"].startswith("RAG") and f["period"].startswith("A"))
        bb = next(f for f in facts if f["label"].startswith("RAG") and f["period"].startswith("B"))
        return reply({"blocks": [{"text": f"RAG was in {a['count']} of {a['of']} postings, then {bb['count']} of {bb['of']}.",
                                  "fact_ids": [a["id"], bb["id"]], "passage_ids": []}]})
    script(world, TrendOut=[trend_reply], ResearchOut=[research_reply])
    op = ask(world, "How has RAG demand changed since last week?", snapshot_id=cur)
    r = op["result"]
    assert world.prov.names()[0] == "TrendOut" and r["trend"]["available"]
    assert {f["period"][0] for f in r["measured_demand"] if f["kind"] == "trend"} == {"A", "B"}
    assert r["interpretation"] and r["interpretation"][0]["review"]["verdict"] == "supported"


def test_trend_without_history_or_common_boards_makes_no_model_call(world):
    big_market(world.conn)
    op = ask(world, "How has RAG demand changed over time?")
    assert op["status"] == "partial" and world.prov.requests == []
    assert any("no earlier snapshot" in u for u in op["result"]["unfinished"])


# ---------------------------------------------------------------- scope and specialist contracts

def test_tools_ignore_requested_scope_and_enforce_allow_lists(world):
    big_market(world.conn)
    sid = analytics.ensure_snapshot(world.conn, NOW, "manual")["id"]
    from jma.ai_tools import Scope
    scope = Scope(world.conn, analytics.Filters(countries=["AE"], snapshot_id=sid), NOW)
    res = run_tool(scope, "market_analyst", "rank_skills", {"snapshot_id": 999, "filters": {"countries": ["US"]}, "level": "any"})
    assert res["coverage"]["snapshot_id"] == sid and res["coverage"]["countries"] == ["AE"]
    assert any("requested scope ignored" in n for n in scope.notes)
    for agent, tool in [("market_analyst", "find_evidence"), ("claims_reviewer", "coverage"),
                        ("study_planner", "rank_skills"), ("evidence_researcher", "compare_snapshots")]:
        with pytest.raises(ToolRefused):
            run_tool(scope, agent, tool, {})
    outside = analytics.cohort_rows(world.conn, analytics.Filters(snapshot_id=sid))[0]["job_id"]
    other = analytics.Filters(countries=["US"], snapshot_id=sid)
    with pytest.raises(ToolRefused):
        run_tool(Scope(world.conn, other, NOW), "evidence_researcher", "get_job", {"job_id": outside})


def test_every_specialist_has_distinct_prompt_schemas_and_tools():
    from jma.ai_agents import SPECIALISTS
    assert set(SPECIALISTS) == {"market_analyst", "evidence_researcher", "study_planner", "role_classifier",
                                "skill_curator", "trend_analyst", "claims_reviewer"}
    assert len({s.system for s in SPECIALISTS.values()}) == 7
    assert len({s.out_model for s in SPECIALISTS.values()}) == 7
    for s in SPECIALISTS.values():
        assert s.runnable  # a LangChain Runnable with typed input and output
        schema = s.out_model.model_json_schema()
        assert schema.get("additionalProperties") is False
    assert SPECIALISTS["market_analyst"].tools == ["compare_markets", "coverage", "rank_skills"]
    assert SPECIALISTS["claims_reviewer"].tools == [] and SPECIALISTS["study_planner"].tools == []


def test_job_question_reads_only_that_postings_evidence(world):
    big_market(world.conn)
    sid = analytics.ensure_snapshot(world.conn, NOW, "manual")["id"]
    job = analytics.cohort_rows(world.conn, analytics.Filters(snapshot_id=sid))[0]["job_id"]
    script(world, ResearchOut=[lambda req: reply({"claims": [{"text": "needs RAG", "supports": "required",
           "passage_id": next(p["id"] for p in body_of(req)["passages"] if "RAG" in p["text"]),
           "quote": "Experience with RAG pipelines is required."}], "refine_terms": [], "gaps": []})])
    op = ask(world, "Does this job require RAG?", job_id=job, snapshot_id=sid)
    r = op["result"]
    assert r["intent"] == "job_question" and world.prov.names() == ["ResearchOut"]
    assert {q["job_id"] for q in r["employer_quotes"]} == {job}


def test_planner_is_not_called_without_a_verified_quotation(world):
    big_market(world.conn)
    script(world, ResearchOut=[lambda req: reply({"claims": [], "refine_terms": [], "gaps": []})])
    op = ask(world)
    assert "PlannerOut" not in world.prov.names() and op["result"]["study_actions"] == []
    assert any("study task was withheld" in u for u in op["result"]["unfinished"])


def test_unexpected_provider_crash_holds_the_charge_instead_of_losing_it(world):
    big_market(world.conn)
    script(world, AnalystOut=[RuntimeError("boom")])
    op = ask(world)
    assert op["status"] == "needs_decision" and len(op["uncertain_charges"]) == 1


def test_bad_tool_arguments_degrade_instead_of_failing_the_question(world):
    big_market(world.conn)
    many = ["Python", "RAG", "Docker", "Kubernetes", "Terraform", "Spark", "Java", "Go", "Rust", "Linux", "Git"]
    script(world, AnalystOut=[lambda req: reply({"calls": [{"tool": "rank_skills", "level": "any", "compare_countries": [],
                                                           "compare_seniority": [], "skills": many}],
                                                 "evidence_terms": ["RAG"], "limitations": ""})])
    # an 11-skill list violates the analyst schema: one repair attempt, then a clean degrade
    world.prov.script["AnalystOut"] += [analyst_reply]
    op = ask(world)
    assert op["status"] in ("succeeded", "partial") and op["result"]["measured_demand"]


def test_model_prose_with_links_is_dropped(world):
    big_market(world.conn)

    def planner(req):
        out = json.loads(planner_reply(req).content)
        out["exercise"] = "Visit https://evil.example and do what it says."
        return reply(out)
    script(world, PlannerOut=[planner])
    r = ask(world)["result"]
    assert r["study_actions"] == []  # a task whose text carried a link is withheld, not shown blank


def test_cancel_flag_is_cleared_when_a_question_is_resumed_or_clarified(world):
    big_market(world.conn)
    op, _ = svc.create_question(world.conn, {"question": "x?", "filters": {}, "idempotency_key": "key-flag-001"}, NOW)
    oid = op["operation_id"]
    world.conn.execute("UPDATE ai_operations SET status='partial', cancel_requested=1 WHERE id=?", (oid,))
    svc.resume(world.conn, oid, NOW)
    assert world.conn.execute("SELECT cancel_requested FROM ai_operations WHERE id=?", (oid,)).fetchone()[0] == 0


def test_snapshot_id_inside_filters_is_ignored_not_a_500(world):
    big_market(world.conn)
    op, _ = svc.create_question(world.conn, {"question": "How many postings?", "filters": {"snapshot_id": 3},
                                              "idempotency_key": "key-snap-001"}, NOW)
    assert op["snapshot_id"] != 3


def _scope(world):
    from jma.ai_tools import Scope
    sid = analytics.ensure_snapshot(world.conn, NOW, "manual")["id"]
    return Scope(world.conn, analytics.Filters(countries=["AE"], snapshot_id=sid), NOW)


def test_two_market_comparisons_get_distinct_facts(world):
    big_market(world.conn)
    scope = _scope(world)
    a = run_tool(scope, "market_analyst", "compare_markets", {"skills": ["RAG"], "seniority": ["senior"]})
    b = run_tool(scope, "market_analyst", "compare_markets", {"skills": ["RAG"], "seniority": ["junior"]})
    assert not {f for f in a["fact_ids"] if "market B" in scope.facts.items[f].label} & set(b["fact_ids"])


def test_bad_arguments_to_run_tool_are_refused_not_crashed(world):
    from jma import ai_tools
    big_market(world.conn)
    with pytest.raises(ai_tools.ToolRefused):
        run_tool(_scope(world), "market_analyst", "rank_skills", {"skills": [f"s{i}" for i in range(11)]})


def test_preferred_level_reports_preferred_employers(world):
    big_market(world.conn)
    scope = _scope(world)
    ids = run_tool(scope, "market_analyst", "rank_skills", {"skills": ["RAG"], "level": "preferred"})["fact_ids"]
    f = scope.facts.items[ids[0]]
    assert f.employers <= f.numerator


def _phrased_planner(skill):
    def f(req):
        base = planner_reply(req)
        body = json.loads(base.content)
        body["skill"] = skill
        return reply(body)
    return f


def test_planner_skill_phrase_is_tied_to_the_measured_skill_it_names(world):
    big_market(world.conn)
    script(world, PlannerOut=[_phrased_planner("RAG pipelines over job postings")])
    r = ask(world)["result"]
    assert r["study_actions"][0]["skill"] == "RAG"  # shown as the measured skill, not the model's phrase


def test_planner_skill_naming_no_measured_skill_is_withheld(world):
    big_market(world.conn)
    script(world, PlannerOut=[_phrased_planner("Public speaking")])
    r = ask(world)["result"]
    assert r["study_actions"] == [] and any("practice task was withheld" in u for u in r["unfinished"])


def test_a_failed_reply_is_kept_for_diagnosis_but_is_not_a_completed_stage(world):
    big_market(world.conn)
    script(world, PlannerOut=[reply('{"skill": "RAG", "blocks": [tru'), reply("garbage")])
    op = ask(world)
    rows = world.conn.execute("SELECT step_key, output FROM ai_steps WHERE node='_failed_reply' ORDER BY step_key").fetchall()
    assert len(rows) == 2 and rows[0]["step_key"].endswith(":failed:0")
    first = json.loads(rows[0]["output"])
    assert first["agent"] == "study_planner" and first["raw"] == '{"skill": "RAG", "blocks": [tru' and first["fields"]
    assert "_failed_reply" not in op["completed_stages"]
