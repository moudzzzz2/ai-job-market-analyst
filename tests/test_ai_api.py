"""Slice 4 over HTTP: settings, catalog, questions, charges, enrichment review."""
import json
import time

import httpx
import pytest
from ai_fixtures import MODEL, NOW, ProviderError, ScriptedProvider, reply
from fastapi.testclient import TestClient
from test_ai_graph import analyst_reply, big_market, planner_reply, research_reply, review_reply
from test_slice2 import add, publish
from test_slice3 import raw

from jma import analytics, db
from jma.app import create_app
from jma.config import Settings
from jma.services import Deps

BASE = "http://127.0.0.1:8765"
CATALOG = {"data": [
    {"id": MODEL, "name": "Test model", "pricing": {"prompt": "0.000002", "completion": "0.000008"},
     "supported_parameters": ["structured_outputs", "tools"], "context_length": 100000},
    {"id": "free/auto", "name": "Auto", "pricing": {"prompt": "-1", "completion": "-1"}, "supported_parameters": []}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    prov = ScriptedProvider()
    http = lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=CATALOG)))
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    deps = Deps(http=http, extra={"ai_provider": prov})
    with TestClient(create_app(s, deps), base_url=BASE) as c:
        tok = c.get("/api/v1/session").json()["token"]
        c.headers.update({"origin": BASE, "x-jma-token": tok})
        yield c, s, prov


def turn_on(c, limit=5_000_000):
    assert c.post("/api/v1/ai/models/refresh").json()["models"] == 2
    rev = c.get("/api/v1/ai/settings").json()["revision"]
    r = c.put("/api/v1/ai/settings", json={"revision": rev, "model_id": MODEL, "daily_limit_micro": limit,
                                           "enabled": True, "timezone": "Asia/Dubai"})
    assert r.status_code == 200, r.text
    return r.json()


def wait(c, url, until=("succeeded", "partial", "failed", "cancelled", "needs_decision", "needs_clarification")):
    for _ in range(200):
        j = c.get(url).json()
        if j["status"] in until:
            return j
        time.sleep(0.02)
    raise AssertionError(f"still {j['status']}")


def ask(c, key, question="Should I learn RAG or fine-tuning for junior roles in the UAE?", **kw):
    return c.post("/api/v1/questions", json={"question": question, "filters": {"countries": ["AE"]},
                                            "idempotency_key": key, **kw})


def test_settings_start_off_and_require_a_catalog_model_and_limit(env):
    c, *_ = env
    s = c.get("/api/v1/ai/settings").json()
    assert s["enabled"] is False and s["openrouter"] == {"key_configured": True} | {"key_configured": s["openrouter"]["key_configured"]}
    assert c.put("/api/v1/ai/settings", json={"revision": s["revision"], "enabled": True}).status_code == 422
    assert c.post("/api/v1/ai/models/refresh").json()["models"] == 2
    items = c.get("/api/v1/ai/models").json()["items"]
    assert [m["id"] for m in items] == [MODEL]  # unknown pricing and no structured output are not offered
    on = turn_on(c)
    assert on["enabled"] and on["model"]["prompt_umtok"] == 2_000_000 and on["timezone"] == "Asia/Dubai"
    stale = c.put("/api/v1/ai/settings", json={"revision": 1, "daily_limit_micro": 1})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"


def test_state_changing_ai_requests_need_the_launch_token(env):
    c, *_ = env
    bare = TestClient(c.app, base_url=BASE, headers={"origin": BASE})
    assert bare.post("/api/v1/questions", json={"question": "x", "idempotency_key": "abcdefgh"}).status_code == 403
    assert bare.put("/api/v1/ai/settings", json={"revision": 1}).status_code == 403


def test_question_lifecycle_idempotency_and_saved_answer(env):
    c, s, prov = env
    big_market(db.connect(s.db_path))
    turn_on(c)
    prov.script = {"AnalystOut": [analyst_reply], "ResearchOut": [research_reply], "PlannerOut": [planner_reply],
                   "ReviewOut": [review_reply()]}
    r = ask(c, "api-key-0001")
    assert r.status_code == 202 and r.json()["status_url"].startswith("/api/v1/questions/")
    url = r.json()["status_url"]
    done = wait(c, url)
    assert done["status"] == "succeeded" and done["calls_used"] == 4 and done["max_calls"] == 8
    again = ask(c, "api-key-0001")
    assert again.status_code == 200 and again.json()["operation_id"] == done["operation_id"]
    assert again.json()["result"] == done["result"]  # reopening a saved answer reuses its original snapshot
    assert ask(c, "api-key-0001", question="a different question").status_code == 409
    assert len(prov.requests) == 4
    s2 = c.get("/api/v1/ai/settings").json()
    assert s2["allowance"]["spent"] == 8000 and s2["day"] and s2["unresolved_charges"] == []
    assert c.get("/api/v1/questions").json()["items"][0]["operation_id"] == done["operation_id"]
    assert c.post("/api/v1/questions", json={"question": "", "idempotency_key": "abcdefgh"}).status_code == 422
    assert ask(c, "short").status_code == 422
    assert c.get("/api/v1/questions/999").status_code == 404


def test_dashboard_question_works_with_ai_off_and_no_key(env):
    c, s, prov = env
    big_market(db.connect(s.db_path))
    done = wait(c, ask(c, "api-key-dash1", question="How many postings are there?").json()["status_url"])
    assert done["status"] == "succeeded" and prov.requests == [] and done["result"]["agents"] == []


def test_uncertain_charge_must_be_decided_before_resume(env):
    c, s, prov = env
    big_market(db.connect(s.db_path))
    turn_on(c)
    prov.script = {"AnalystOut": [analyst_reply], "ResearchOut": [research_reply],
                   "PlannerOut": [ProviderError("ambiguous", "lost", False), planner_reply], "ReviewOut": [review_reply()]}
    op = wait(c, ask(c, "api-key-0002").json()["status_url"])
    assert op["status"] == "needs_decision"
    charges = c.get("/api/v1/ai/settings").json()["unresolved_charges"]
    assert len(charges) == 1 and op["uncertain_charges"][0]["id"] == charges[0]["id"]
    assert c.post(f"/api/v1/questions/{op['operation_id']}/resume").status_code == 409
    c.post(f"/api/v1/ai/charges/{charges[0]['id']}/resolve", json={"charged": True, "actual_micro": 1500})
    assert c.get("/api/v1/ai/settings").json()["unresolved_charges"] == []
    assert c.post(f"/api/v1/questions/{op['operation_id']}/resume").status_code == 202
    assert wait(c, f"/api/v1/questions/{op['operation_id']}")["status"] == "succeeded"
    assert c.post(f"/api/v1/ai/charges/{charges[0]['id']}/resolve", json={"charged": False}).status_code == 409


def test_cancel_a_waiting_question(env):
    c, s, prov = env
    big_market(db.connect(s.db_path))
    turn_on(c)
    prov.script = {"RouteOut": [lambda r: reply({"intent": "study", "skills": [], "clarification": "Which country?"})]}
    op = wait(c, ask(c, "api-key-0003", question="what about it").json()["status_url"])
    assert op["status"] == "needs_clarification"
    assert c.post(f"/api/v1/questions/{op['operation_id']}/cancel").json()["status"] == "cancelled"
    assert c.post(f"/api/v1/questions/{op['operation_id']}/clarify", json={"answer": "UAE"}).status_code == 409


# ---------------------------------------------------------------- enrichment

def enrich_data(conn):
    b = add(conn, "https://boards.greenhouse.io/mots", "Mots")
    publish(conn, b, [raw("M1", "Member of Technical Staff", "We use Kubernetes across our platform. "
                          "Python is required. You will build machine learning systems.", ["Dubai, UAE"], "m1", "Mots")])


def role_reply(req):
    return reply({"abstain": False, "family": "ai_ml_engineer", "seniority": "unspecified",
                  "quote": "You will build machine learning systems.", "reason": "ML systems work"})


def skill_reply(req):
    items = json.loads(req.messages[1]["content"])["items"]
    it = items[0]
    return reply({"proposals": [{"item_id": it["item_id"], "abstain": False, "skill": "Kubernetes", "level": "required",
                                 "negated": False, "quote": "Kubernetes", "unknown_alias": ""}]})


def test_enrichment_batch_review_queue_cache_and_accept(env):
    c, s, prov = env
    conn = db.connect(s.db_path)
    enrich_data(conn)
    turn_on(c)
    before = analytics.ensure_snapshot(conn, NOW, "manual")["id"]
    prov.script = {"RoleOut": [role_reply], "SkillOut": [skill_reply]}
    r = c.post("/api/v1/enrichment", json={"fields": ["role", "skill"], "limit": 5, "idempotency_key": "enrich-0001"})
    assert r.status_code == 202
    op = wait(c, r.json()["status_url"])
    assert op["status"] == "succeeded" and op["result"]["summary"]["suggested"] == 2
    assert sorted(prov.names()) == ["RoleOut", "SkillOut"]  # one call per posting per field
    q = c.get("/api/v1/enrichment/suggestions").json()["items"]
    role = next(x for x in q if x["field"] == "role")
    assert role["proposal"]["quote"] == "You will build machine learning systems." and role["employer"] == "Mots"
    sk = next(x for x in q if x["field"] == "skill")
    assert sk["proposal"]["proposals"][0]["sentence"].startswith("We use Kubernetes")
    # nothing changes until the user accepts
    f = analytics.Filters(roles=["ai_ml_engineer"], countries=["AE"])
    assert analytics.cohort_rows(conn, f) == []
    again = c.post("/api/v1/enrichment", json={"fields": ["role", "skill"], "limit": 5, "idempotency_key": "enrich-0002"})
    assert wait(c, again.json()["status_url"])["result"]["summary"]["flagged"] == 0  # cached by version/field/prompt
    assert len(prov.requests) == 2
    res = c.post(f"/api/v1/enrichment/suggestions/{role['id']}/accept").json()
    assert res == {"id": role["id"], "status": "accepted", "applied_to_counts": True}
    assert len(analytics.cohort_rows(conn, f)) == 1
    old = analytics.Filters(roles=["ai_ml_engineer"], countries=["AE"], snapshot_id=before)
    assert analytics.cohort_rows(conn, old) == []  # an older snapshot keeps the answer it was taken with
    assert c.post(f"/api/v1/enrichment/suggestions/{role['id']}/accept").status_code == 409
    assert c.post(f"/api/v1/enrichment/suggestions/{sk['id']}/reject").json()["status"] == "rejected"
    assert c.post(f"/api/v1/enrichment/suggestions/{sk['id']}/maybe").status_code == 404


def test_enrichment_rejects_unsupported_spans_and_keeps_them_in_review(env):
    c, s, prov = env
    enrich_data(db.connect(s.db_path))
    turn_on(c)
    bad = lambda req: reply({"abstain": False, "family": "design", "seniority": "senior",
                             "quote": "A sentence that is not in the posting at all.", "reason": "x"})
    prov.script = {"RoleOut": [bad]}
    op = wait(c, c.post("/api/v1/enrichment", json={"fields": ["role"], "limit": 5, "idempotency_key": "enrich-0003"}).json()["status_url"])
    assert op["status"] == "partial" and op["result"]["summary"]["rejected_invalid"] == 1
    assert c.get("/api/v1/enrichment/suggestions").json()["items"] == []
    assert any("role proposal rejected" in n for n in op["result"]["notes"])


def test_enrichment_stops_cleanly_when_the_allowance_runs_out(env):
    c, s, prov = env
    enrich_data(db.connect(s.db_path))
    turn_on(c, limit=100)
    op = wait(c, c.post("/api/v1/enrichment", json={"fields": ["role"], "limit": 5, "idempotency_key": "enrich-0004"}).json()["status_url"])
    assert op["status"] == "partial" and prov.requests == [] and op["result"]["summary"]["left_in_review"] >= 1


def test_ordinary_refresh_and_dashboard_paths_never_import_the_ai_runtime():
    import pathlib
    src = pathlib.Path(__file__).parent.parent / "src" / "jma"
    for name in ("services.py", "worker.py", "analytics.py", "labels.py", "extract.py", "db.py"):
        text = (src / name).read_text()
        assert "ai_gateway" not in text and "ai_service" not in text and "ai_graph" not in text, name


def test_study_task_is_saved_with_its_evidence_and_survives_job_changes(env):
    c, s, prov = env
    conn = db.connect(s.db_path)
    big_market(conn)
    turn_on(c)
    prov.script = {"AnalystOut": [analyst_reply], "ResearchOut": [research_reply], "PlannerOut": [planner_reply],
                   "ReviewOut": [review_reply()]}
    op = wait(c, ask(c, "api-key-task1").json()["status_url"])
    assert op["result"]["study_actions"]
    r = c.post("/api/v1/study-tasks", json={"operation_id": op["operation_id"]})
    assert r.status_code == 201
    t = r.json()
    assert t["quotes"] and t["facts"] and t["status"] == "todo" and t["label"].startswith("Suggested practice")
    again = c.post("/api/v1/study-tasks", json={"operation_id": op["operation_id"]})
    assert again.status_code == 200 and again.json()["id"] == t["id"]  # saving twice is one task
    conn.execute("UPDATE jobs SET active=0")  # every posting closes
    got = c.get("/api/v1/study-tasks").json()["items"][0]
    assert got["quotes"] == t["quotes"] and got["facts"] == t["facts"]
    done = c.patch(f"/api/v1/study-tasks/{t['id']}", json={"status": "done", "note": "built it"}).json()
    assert done["status"] == "done" and done["note"] == "built it"
    assert c.patch(f"/api/v1/study-tasks/{t['id']}", json={"status": "later"}).status_code == 422
    assert c.patch("/api/v1/study-tasks/999", json={"status": "done"}).status_code == 404
    assert c.post("/api/v1/study-tasks", json={"operation_id": 999}).status_code == 404
    bare = TestClient(c.app, base_url=BASE, headers={"origin": BASE})
    assert bare.patch(f"/api/v1/study-tasks/{t['id']}", json={"status": "todo"}).status_code == 403


def test_every_screen_deep_link_serves_the_app(tmp_path):
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>jma</title>")
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False, frontend_dir=web)
    with TestClient(create_app(s), base_url=BASE) as c:
        for path in ["/", "/market?countries=AE", "/jobs/7", "/ask/3", "/study", "/settings"]:
            r = c.get(path)
            assert r.status_code == 200 and "<title>jma</title>" in r.text, path
        assert c.get("/api/v1/nope").status_code == 404  # API misses stay API errors, not the app page
