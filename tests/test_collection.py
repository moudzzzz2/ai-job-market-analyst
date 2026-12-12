import json

import httpx
import pytest
from gh_fixtures import FakeGH, drain, gh_job, gh_payload

from jma import adapters, db, services
from jma.adapters import SourceError, greenhouse


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "t.sqlite3"
    c = db.connect(p)
    db.migrate(c, p, tmp_path / "bk")
    return c


def client_for(fake):
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def board(conn, site="acme", employer="Acme"):
    b = services.add_board(conn, f"https://boards.greenhouse.io/{site}", employer, "2026-12-01T00:00:00+00:00")
    return b["id"]


def refresh(conn, deps, ids=None):
    out = services.start_refresh(conn, ids, None, deps.now())
    drain(conn, deps)
    return services.get_run(conn, out["run_id"])


# ------------------------------------------------------------ adapter contract

def test_parse_board_urls():
    assert adapters.parse_board_url("https://boards.greenhouse.io/Canonical") == ("greenhouse", "canonical", "global")
    assert adapters.parse_board_url("https://job-boards.greenhouse.io/x/jobs/1") == ("greenhouse", "x", "global")
    assert adapters.parse_board_url("https://boards-api.greenhouse.io/v1/boards/foo/jobs") == ("greenhouse", "foo", "global")
    assert adapters.parse_board_url("https://jobs.lever.co/acme")[0] == "lever"
    for bad in ("http://boards.greenhouse.io/x", "https://evil.example/x", "https://boards.greenhouse.io/",
                "https://boards.greenhouse.io/a b", "ftp://x"):
        with pytest.raises(ValueError):
            adapters.parse_board_url(bad)


def test_greenhouse_parse_and_unescape():
    fake = FakeGH(gh_payload([gh_job(1), gh_job(1), gh_job(2, loc="Riyadh")]))
    res = greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert [p.external_id for p in res.postings] == ["1", "2"] and res.complete


def test_total_mismatch_is_incomplete():
    fake = FakeGH(gh_payload([gh_job(1)], total=5))
    res = greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert not res.complete and "meta.total" in res.note


@pytest.mark.parametrize("body", ["not json", json.dumps({"nope": 1}),
                                  json.dumps({"jobs": [{"id": 1}]})])
def test_malformed_payload(body):
    fake = FakeGH()
    fake.responses = [(200, {}, body)]
    with pytest.raises(SourceError) as e:
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert e.value.kind == "malformed"


def test_429_honors_retry_after_then_succeeds():
    fake = FakeGH(gh_payload([gh_job(1)]))
    fake.responses = [(429, {"retry-after": "7"}, "")]
    sleeps = []
    res = greenhouse.fetch(client_for(fake), "acme", sleeps.append)
    assert sleeps == [7.0] and len(res.postings) == 1 and fake.calls == 2


def test_persistent_429_is_bounded():
    fake = FakeGH()
    fake.responses = [(429, {}, "")] * 5
    with pytest.raises(SourceError) as e:
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert e.value.kind == "throttled" and fake.calls == adapters.MAX_ATTEMPTS


def test_redirect_and_404_and_bad_site_rejected():
    fake = FakeGH()
    fake.responses = [(302, {"location": "https://evil.example/"}, "")]
    with pytest.raises(SourceError) as e:
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert "redirect" in str(e.value)
    fake.responses = [(404, {}, "")]
    with pytest.raises(SourceError):
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    with pytest.raises(SourceError):
        greenhouse.fetch(client_for(fake), "../etc", lambda s: None)


def test_oversize_rejected(monkeypatch):
    monkeypatch.setattr(adapters, "MAX_BYTES", 10)
    fake = FakeGH()
    fake.responses = [(200, {}, "x" * 100)]
    with pytest.raises(SourceError) as e:
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert e.value.kind == "too_large"


# ------------------------------------------------------------ publication semantics

def counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("jobs", "source_postings", "posting_versions", "skill_evidence", "sections")}


def test_repeat_refresh_creates_nothing_new(conn):
    fake = FakeGH(gh_payload([gh_job(1), gh_job(2, body="<p>Docker is preferred.</p>")]))
    deps = fake.deps()
    b = board(conn)
    r1 = refresh(conn, deps, [b])
    assert r1["status"] == "succeeded" and r1["boards"][0]["counts"]["new"] == 2
    snap = counts(conn)
    r2 = refresh(conn, deps, [b])
    assert r2["boards"][0]["counts"] == {"new": 0, "merged": 0, "changed": 0, "unchanged": 2, "inactive": 0}
    assert counts(conn) == snap


def test_changed_posting_gets_new_version_old_kept(conn):
    fake = FakeGH(gh_payload([gh_job(1)]))
    deps = fake.deps()
    b = board(conn)
    refresh(conn, deps, [b])
    fake.payload = gh_payload([gh_job(1, body="<p>Rust is required.</p>")])
    r = refresh(conn, deps, [b])
    assert r["boards"][0]["counts"]["changed"] == 1
    vs = conn.execute("SELECT version_no,is_current,text FROM posting_versions ORDER BY version_no").fetchall()
    assert [(v[0], v[1]) for v in vs] == [(1, 0), (2, 1)] and "Python" in vs[0][2]


def test_closure_only_on_complete_read(conn):
    fake = FakeGH(gh_payload([gh_job(1), gh_job(2)]))
    deps = fake.deps()
    b = board(conn)
    refresh(conn, deps, [b])
    # partial read (meta.total says 5): prior listings stay active, board marked stale
    fake.payload = gh_payload([gh_job(1)], total=5)
    r = refresh(conn, deps, [b])
    assert r["status"] == "partial"
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 2
    assert services.list_boards(conn)[0]["stale"]
    # complete read without job 2 closes it
    fake.payload = gh_payload([gh_job(1)])
    r = refresh(conn, deps, [b])
    assert r["boards"][0]["counts"]["inactive"] == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 1
    assert not services.list_boards(conn)[0]["stale"]


def test_failed_fetch_keeps_prior_data(conn):
    fake = FakeGH(gh_payload([gh_job(1)]))
    deps = fake.deps()
    b = board(conn)
    refresh(conn, deps, [b])
    fake.responses = [(500, {}, "")] * 3
    r = refresh(conn, deps, [b])
    assert r["status"] == "failed" and "http" in r["boards"][0]["error"]
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 1
    bd = services.list_boards(conn)[0]
    assert bd["stale"] and bd["last_success_at"] is not None and bd["active_jobs"] == 1


def test_stale_worker_commit_dropped(conn):
    fake = FakeGH(gh_payload([gh_job(1)]))
    deps = fake.deps()
    b = board(conn)
    services.start_refresh(conn, [b], None, deps.now())
    a = services.claim_next(conn, "2026-12-01T00:00:00+00:00")  # worker A, token 1
    # A stalls; lease expires; worker B claims (token 2) and finishes
    bt = services.claim_next(conn, "2026-12-01T01:00:00+00:00")
    assert a["token"] == 1 and bt["token"] == 2
    services.process_task(conn, bt, deps)
    after_b = counts(conn)
    res = greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    with pytest.raises(services.StaleLease):
        services.publish_board(conn, a, res, deps.now())
    services.process_task(conn, a, deps)  # late A: silently dropped
    assert counts(conn) == after_b


def test_interrupted_publish_rolls_back(conn, monkeypatch):
    fake = FakeGH(gh_payload([gh_job(1), gh_job(2)]))
    deps = fake.deps()
    b = board(conn)
    services.start_refresh(conn, [b], None, deps.now())
    task = services.claim_next(conn, deps.now())
    real = services._upsert_posting
    n = {"i": 0}

    def boom(*a, **k):
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("disk full")
        return real(*a, **k)

    monkeypatch.setattr(services, "_upsert_posting", boom)
    services.process_task(conn, task, deps)  # must not raise: the worker has to survive
    assert counts(conn)["jobs"] == 0  # nothing partially published
    run = services.get_run(conn, task["task_id"])
    assert run["status"] == "failed" and "publish failed" in run["boards"][0]["error"]


def test_empty_or_unproven_read_never_closes_listings(conn):
    fake = FakeGH(gh_payload([gh_job(1), gh_job(2)]))
    deps = fake.deps()
    b = board(conn)
    refresh(conn, deps, [b])
    fake.payload = gh_payload([])  # empty 200
    r = refresh(conn, deps, [b])
    assert r["status"] == "partial" and "empty read" in r["boards"][0]["error"]
    fake.payload = {"jobs": [gh_job(1)]}  # no meta.total: completeness unprovable
    r = refresh(conn, deps, [b])
    assert r["status"] == "partial"
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 2


@pytest.mark.parametrize("mutate", [
    lambda j: j.update(offices=5),
    lambda j: j.update(first_published={"x": 1}),
    lambda j: j.update(title="bad \ud83d surrogate"),
])
def test_hostile_payload_fails_task_but_worker_lives(conn, mutate):
    job = gh_job(1)
    mutate(job)
    fake = FakeGH(gh_payload([job]))
    deps = fake.deps()
    b = board(conn)
    r = refresh(conn, deps, [b])  # must return: no exception escapes process_task
    assert r["status"] in ("succeeded", "failed")
    # queue is still usable afterwards
    fake.payload = gh_payload([gh_job(2)])
    assert refresh(conn, deps, [b])["status"] == "succeeded"


def test_deeply_nested_json_is_malformed_not_a_crash():
    fake = FakeGH()
    fake.responses = [(200, {}, "[" * 200000)]
    with pytest.raises(SourceError) as e:
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert e.value.kind == "malformed"


def test_total_deadline_stops_slow_drip(monkeypatch):
    fake = FakeGH(gh_payload([gh_job(1)]))
    t = {"now": 0.0}
    monkeypatch.setattr(adapters.time, "monotonic", lambda: t.__setitem__("now", t["now"] + 40) or t["now"])
    with pytest.raises(SourceError) as e:
        greenhouse.fetch(client_for(fake), "acme", lambda s: None)
    assert "deadline" in str(e.value)


def test_field_caps_and_url_rules(conn):
    j = gh_job(1, title="T" * 5000)
    j["absolute_url"] = "javascript:alert(1)"
    j["offices"] = [{"name": f"O{i}"} for i in range(100)]
    res = greenhouse.fetch(client_for(FakeGH(gh_payload([j]))), "acme", lambda s: None)
    p = res.postings[0]
    assert len(p.title) == adapters.MAX_FIELD and p.url == "" and len(p.locations) <= 20


def test_queue_not_stalled_by_worn_out_task(conn):
    fake = FakeGH(gh_payload([gh_job(1)]))
    deps = fake.deps()
    b1, b2 = board(conn, "one", "One"), board(conn, "two", "Two")
    services.start_refresh(conn, [b1, b2], None, deps.now())
    conn.execute("UPDATE board_runs SET attempt=?, status='running', lease_expires_at='2000-01-01' "
                 "WHERE board_id=?", (services.MAX_ATTEMPTS, b1))
    t = services.claim_next(conn, deps.now())
    assert t is not None and t["board_id"] == b2  # skipped the worn-out one in the same call
    assert next(x for x in services.list_boards(conn) if x["id"] == b1)["last_status"] == "failed"
