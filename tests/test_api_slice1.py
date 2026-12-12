import pytest
from fastapi.testclient import TestClient
from gh_fixtures import FakeGH, drain, gh_job, gh_payload

from jma import db
from jma.app import create_app
from jma.config import Settings

BASE = "http://127.0.0.1:8765"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)  # everything works without a key
    fake = FakeGH(gh_payload([
        gh_job(1, body="<h3>Requirements</h3><ul><li>Python</li><li>Kubernetes</li></ul>"
                       "<h3>Nice to have</h3><p>Terraform</p>", company="Acme"),
        gh_job(2, title="Sales Rep", body="<p>Sell things. Café ☕ in 日本.</p>")]))
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    deps = fake.deps()
    with TestClient(create_app(s, deps), base_url=BASE) as c:
        tok = c.get("/api/v1/session").json()["token"]
        c.headers.update({"origin": BASE, "x-jma-token": tok})
        yield c, s, deps, fake


def conn_of(s):
    return db.connect(s.db_path)


def test_starter_boards_seeded_and_listed(env):
    c, *_ = env
    items = c.get("/api/v1/boards").json()["items"]
    assert {b["site"] for b in items} >= {"canonical", "anthropic"}
    assert all(b["last_success_at"] is None and b["active_jobs"] == 0 for b in items)


def test_add_board_validation_and_dedupe(env):
    c, *_ = env
    r = c.post("/api/v1/boards", json={"url": "https://boards.greenhouse.io/newco", "employer": "NewCo"})
    assert r.status_code == 201 and r.json()["created"]
    again = c.post("/api/v1/boards", json={"url": "https://job-boards.greenhouse.io/newco/jobs/9"})
    assert again.json()["created"] is False
    bad = c.post("/api/v1/boards", json={"url": "https://evil.example/x"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation"


def test_refresh_flow_join_and_idempotency(env):
    c, s, deps, _ = env
    bid = c.post("/api/v1/boards", json={"url": "https://boards.greenhouse.io/acme"}).json()["id"]
    r1 = c.post("/api/v1/refresh", json={"board_ids": [bid]}, headers={"Idempotency-Key": "k1"})
    assert r1.status_code == 202 and r1.json()["status_url"].endswith(str(r1.json()["run_id"]))
    # repeated click joins the active run
    r2 = c.post("/api/v1/refresh", json={"board_ids": [bid]})
    assert r2.json()["run_id"] == r1.json()["run_id"] and r2.json()["joined_existing"]
    # same key, same body -> original; same key, different body -> 409
    assert c.post("/api/v1/refresh", json={"board_ids": [bid]},
                  headers={"Idempotency-Key": "k1"}).json()["run_id"] == r1.json()["run_id"]
    other = next(b["id"] for b in c.get("/api/v1/boards").json()["items"] if b["id"] != bid)
    assert c.post("/api/v1/refresh", json={"board_ids": [other]},
                  headers={"Idempotency-Key": "k1"}).status_code == 409
    assert c.get(r1.json()["status_url"]).json()["status"] == "queued"
    cn = conn_of(s)
    drain(cn, deps)
    run = c.get(r1.json()["status_url"]).json()
    assert run["status"] == "succeeded" and run["boards"][0]["counts"]["new"] == 2
    acme = next(b for b in c.get("/api/v1/boards").json()["items"] if b["id"] == bid)
    assert acme["last_success_at"] and acme["active_jobs"] == 2 and not acme["stale"]


def test_job_list_search_cursor_and_detail_highlights(env):
    c, s, deps, _ = env
    bid = c.post("/api/v1/boards", json={"url": "https://boards.greenhouse.io/acme"}).json()["id"]
    c.post("/api/v1/refresh", json={"board_ids": [bid]})
    drain(conn_of(s), deps)

    lst = c.get("/api/v1/jobs").json()
    assert lst["count"] == 2 and len(lst["items"]) == 2
    page1 = c.get("/api/v1/jobs?limit=1").json()
    assert page1["next_cursor"] and page1["count"] == 2
    page2 = c.get(f"/api/v1/jobs?limit=1&cursor={page1['next_cursor']}").json()
    assert page2["items"][0]["id"] != page1["items"][0]["id"] and page2["next_cursor"] is None

    assert [j["title"] for j in c.get("/api/v1/jobs?q=kubernetes").json()["items"]] == ["AI Engineer"]
    assert c.get("/api/v1/jobs?q=%22%29%28").status_code == 422  # no tokens: clean error, no FTS crash
    assert c.get("/api/v1/jobs?skill=Terraform").json()["count"] == 1

    ai = next(j for j in lst["items"] if j["title"] == "AI Engineer")
    d = c.get(f"/api/v1/jobs/{ai['id']}").json()
    levels = {(k["skill"], k["level"]) for k in d["skills"]}
    assert levels == {("Python", "required"), ("Kubernetes", "required"), ("Terraform", "preferred")}
    marked = [seg for sec in d["sections"] for seg in sec["segments"] if "skill" in seg]
    assert {m["text"].lower() for m in marked} == {"python", "kubernetes", "terraform"}
    assert d["fetched_at"] and d["url"] == "https://job-boards.greenhouse.io/acme/jobs/1" and not d["user_maintained"]
    # quotes are exact slices of the archived text
    cn = conn_of(s)
    text = cn.execute("SELECT text FROM posting_versions WHERE id=?", (d["version_id"],)).fetchone()[0]
    assert all(text[k["quote_start"]:k["quote_end"]] == k["quote"] for k in d["skills"])
    assert c.get("/api/v1/jobs/999999").status_code == 404


def test_manual_import_preview_confirm_idempotent_no_key(env):
    c, s, *_ = env
    body = {"employer": "Dune", "title": "AI Engineer", "location": "Dubai",
            "text": "Requirements:\n- Fine-tuning experience is required.\nPython is preferred.",
            "url": ""}
    pv = c.post("/api/v1/imports/preview", json=body).json()
    assert pv["label"] == "user-maintained" and pv["duplicates"] == []
    assert set(pv["skills"]) == {"Fine-tuning", "Python"}
    conf = {**body, "operation_id": "op-12345678", "preview_hash": pv["preview_hash"]}
    r1 = c.post("/api/v1/imports", json=conf)
    r2 = c.post("/api/v1/imports", json=conf)
    assert r1.status_code == 201 and r2.status_code == 200
    assert r1.json()["job_id"] == r2.json()["job_id"]
    assert c.post("/api/v1/imports", json={**conf, "text": "changed text"}).status_code == 409
    assert c.post("/api/v1/imports", json={**conf, "preview_hash": "bogus", "operation_id": "op-other-1"}
                  ).status_code == 409
    again = c.post("/api/v1/imports/preview", json=body).json()
    assert again["duplicates"] and again["duplicates"][0]["job_id"] == r1.json()["job_id"]
    d = c.get(f"/api/v1/jobs/{r1.json()['job_id']}").json()
    assert d["user_maintained"] and d["locations"] == ["Dubai"]
    cn = conn_of(s)
    assert cn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    # same content under a new operation id does not create a second job
    r3 = c.post("/api/v1/imports", json={**conf, "operation_id": "op-87654321"})
    assert r3.json() == {"job_id": r1.json()["job_id"], "created": False}


def test_manual_job_survives_board_closure(env):
    c, s, deps, fake = env
    body = {"employer": "Dune", "title": "T", "location": "", "text": "Python required.", "url": ""}
    pv = c.post("/api/v1/imports/preview", json=body).json()
    c.post("/api/v1/imports", json={**body, "operation_id": "op-keep-001", "preview_hash": pv["preview_hash"]})
    bid = c.post("/api/v1/boards", json={"url": "https://boards.greenhouse.io/acme"}).json()["id"]
    c.post("/api/v1/refresh", json={"board_ids": [bid]})
    drain(conn_of(s), deps)
    fake.payload = gh_payload([gh_job(3, title="Other")])  # complete read without jobs 1 and 2
    c.post("/api/v1/refresh", json={"board_ids": [bid]})
    drain(conn_of(s), deps)
    titles = sorted(j["title"] for j in c.get("/api/v1/jobs").json()["items"])
    assert titles == ["Other", "T"]  # board jobs 1,2 closed; the manual entry T stays active


def test_error_bodies_validation(env):
    c, *_ = env
    r = c.post("/api/v1/imports/preview", json={"employer": "", "title": "x", "text": "y"})
    assert r.status_code == 422 and r.json()["error"]["request_id"]
    assert c.post("/api/v1/refresh", json={"board_ids": [9999]}).status_code == 422


def test_search_words_may_match_in_different_sections(env):
    c, s, deps, _ = env
    bid = c.post("/api/v1/boards", json={"url": "https://boards.greenhouse.io/acme"}).json()["id"]
    c.post("/api/v1/refresh", json={"board_ids": [bid]})
    drain(conn_of(s), deps)
    # job 1 has Python under Requirements and Terraform under Nice to have
    assert c.get("/api/v1/jobs?q=python terraform").json()["count"] == 1
    assert c.get("/api/v1/jobs?q=python sales").json()["count"] == 0


def test_bulleted_plain_text_lines_are_not_headings(env):
    c, *_ = env
    body = {"employer": "E", "title": "T2", "location": "",
            "text": "Requirements:\n- Python experience\n- 3+ years of AWS skills\n- Strong SQL", "url": ""}
    assert set(c.post("/api/v1/imports/preview", json=body).json()["skills"]) == {"Python", "AWS", "SQL"}


def test_input_bounds_do_not_500(env):
    c, *_ = env
    assert c.get(f"/api/v1/jobs?cursor={2**70}").status_code == 422
    assert c.post("/api/v1/refresh", json={"board_ids": list(range(1000))}).status_code == 422


def test_location_change_is_a_different_manual_listing(env):
    c, *_ = env
    base = {"employer": "E", "title": "T3", "text": "Python required.", "url": ""}
    ids = []
    for i, loc in enumerate(("Dubai", "Riyadh")):
        b = {**base, "location": loc}
        pv = c.post("/api/v1/imports/preview", json=b).json()
        ids.append(c.post("/api/v1/imports", json={**b, "operation_id": f"op-loc-000{i}",
                                                   "preview_hash": pv["preview_hash"]}).json()["job_id"])
    assert ids[0] != ids[1]
