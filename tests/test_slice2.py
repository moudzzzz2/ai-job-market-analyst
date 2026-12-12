import json

import httpx
import pytest
from provider_fixtures import FakeProviders, ab_job, gh_job, lv_job

from jma import adapters, db, services
from jma.adapters import FetchResult, RawPosting, SourceError, ashby, lever

NOW = "2026-12-01T00:00:00+00:00"


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "t.sqlite3"
    c = db.connect(p)
    db.migrate(c, p, tmp_path / "bk")
    return c


def client_for(fake):
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def drain(conn, deps):
    while (t := services.claim_next(conn, deps.now())) is not None:
        services.process_task(conn, t, deps)


def add(conn, url, employer):
    return services.add_board(conn, url, employer, NOW)["id"]


# ------------------------------------------------------------ Lever

def test_lever_paginates_until_short_page_and_builds_sections():
    fake = FakeProviders()
    fake.lever = [lv_job(i, lists=[{"text": "What We Require", "content": "<li>Kubernetes</li>"}])
                  for i in range(230)]
    res = lever.fetch(client_for(fake), "acme", lambda s: None)
    assert res.complete and len(res.postings) == 230
    assert len(fake.calls) == 3 and "skip=200" in fake.calls[-1]
    p = res.postings[0]
    assert p.extra["workplace_type"] == "onsite" and p.extra["country"] == "AE"
    assert p.url == "https://jobs.lever.co/acme/lv-0" and p.published_at.startswith("2023-11-14")
    assert "What We Require" in p.content


def test_lever_exact_multiple_ends_on_empty_page():
    fake = FakeProviders()
    fake.lever = [lv_job(i) for i in range(100)]
    res = lever.fetch(client_for(fake), "acme", lambda s: None)
    assert len(res.postings) == 100 and len(fake.calls) == 2  # second page is empty


def test_lever_repeated_page_is_an_error():
    fake = FakeProviders()
    fake.lever = [lv_job(i) for i in range(150)]
    fake.lever_repeat = True
    with pytest.raises(SourceError) as e:
        lever.fetch(client_for(fake), "acme", lambda s: None)
    assert "repeated page" in str(e.value)


def test_lever_failure_mid_pagination_publishes_nothing(conn):
    fake = FakeProviders()
    fake.lever = [lv_job(i) for i in range(150)]
    deps = fake.deps()
    b = add(conn, "https://jobs.lever.co/acme", "Acme")
    services.start_refresh(conn, [b], None, deps.now())
    drain(conn, deps)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 150
    fake.lever = [lv_job(i, title="Changed") for i in range(150)]
    fake.lever_page_fail_at = 100
    services.start_refresh(conn, [b], None, deps.now())
    drain(conn, deps)
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE title='Changed'").fetchone()[0] == 0
    assert services.list_boards(conn)[0]["stale"]


def test_lever_eu_host_and_region_stored(conn):
    fake = FakeProviders()
    fake.eu_lever = [lv_job(1)]
    deps = fake.deps()
    b = add(conn, "https://jobs.eu.lever.co/acme", "Acme EU")
    assert conn.execute("SELECT region FROM boards WHERE id=?", (b,)).fetchone()[0] == "eu"
    services.start_refresh(conn, [b], None, deps.now())
    drain(conn, deps)
    assert all("api.eu.lever.co" in u for u in fake.calls)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


@pytest.mark.parametrize("payload", ['{"not": "a list"}', '[{"id": "x"}]', "oops"])
def test_lever_malformed(payload):
    class F(FakeProviders):
        def handler(self, request):
            return httpx.Response(200, content=payload)
    with pytest.raises(SourceError) as e:
        lever.fetch(client_for(F()), "acme", lambda s: None)
    assert e.value.kind == "malformed"


# ------------------------------------------------------------ Ashby

def test_ashby_unlisted_skipped_secondary_locations_and_meta():
    fake = FakeProviders()
    fake.ashby = [ab_job(1, sec=[{"location": "Riyadh"}, {"location": "Dubai"}]),
                  ab_job(2, listed=False), ab_job(1)]  # unlisted + repeated record
    res = ashby.fetch(client_for(fake), "acme", lambda s: None)
    assert [p.external_id for p in res.postings] == ["ab-1"] and res.complete
    p = res.postings[0]
    assert p.locations == ["Dubai", "Riyadh"]
    assert p.extra["country_name"] == "United Arab Emirates" and p.extra["workplace_type"] == "OnSite"
    assert "includeCompensation=false" in fake.calls[0]


def test_ashby_malformed_and_html_fallback():
    class F(FakeProviders):
        def handler(self, request):
            return httpx.Response(200, content=json.dumps({"jobs": [{"id": "1"}]}))
    with pytest.raises(SourceError):
        ashby.fetch(client_for(F()), "acme", lambda s: None)
    fake = FakeProviders()
    j = ab_job(1)
    del j["descriptionHtml"]
    j["descriptionPlain"] = "Python is required."
    fake.ashby = [j]
    p = ashby.fetch(client_for(fake), "acme", lambda s: None).postings[0]
    assert not p.is_html and p.content == "Python is required."


def test_unknown_provider_fails_the_task_cleanly(conn):
    conn.execute("INSERT INTO boards(provider,site,employer,added_at) VALUES('workday','x','X',?)", (NOW,))
    deps = FakeProviders().deps()
    services.start_refresh(conn, None, None, deps.now())
    drain(conn, deps)
    r = services.get_run(conn, 1)
    assert r["status"] == "failed" and "unsupported" in r["boards"][0]["error"]


def test_all_three_providers_through_one_refresh(conn):
    fake = FakeProviders()
    fake.gh = [gh_job(1)]
    fake.lever = [lv_job(1, title="Lever AI")]
    fake.ashby = [ab_job(1, title="Ashby AI")]
    deps = fake.deps()
    ids = [add(conn, "https://boards.greenhouse.io/g", "G"), add(conn, "https://jobs.lever.co/l", "L"),
           add(conn, "https://jobs.ashbyhq.com/a", "A")]
    services.start_refresh(conn, ids, None, deps.now())
    drain(conn, deps)
    run = services.get_run(conn, 1)
    assert run["status"] == "succeeded"
    assert {b["employer"]: b["counts"]["new"] for b in run["boards"]} == {"G": 1, "L": 1, "A": 1}
    assert {r[0] for r in conn.execute("SELECT title FROM jobs")} == {"AI Engineer", "Lever AI", "Ashby AI"}


# ------------------------------------------------------------ dedup (PRD worked fixture)

def publish(conn, board_id, postings, complete=True, now=NOW):
    services.start_refresh(conn, [board_id], None, now)
    task = services.claim_next(conn, now)
    return services.publish_board(conn, task, FetchResult(postings, complete), now)


def post(ext, title, req=None, url="", employer="Atlas", loc="Dubai", text="Python is required."):
    return RawPosting(ext, url, title, employer, [loc] if loc else [], text, False,
                      None, {"requisition_id": req} if req else {})


def test_shared_requisition_merges_across_sources_and_closes_one_copy(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    b = add(conn, "https://jobs.lever.co/atlas", "Atlas")
    publish(conn, a, [post("A1", "AI Engineer", "41"), post("A2", "AI Engineer", "42")])
    c = publish(conn, b, [post("B1", "AI Engineer (Dubai)", "41")])
    assert c["merged"] == 1 and c["new"] == 0
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 2  # 41 shared, 42
    shared = conn.execute("SELECT job_id FROM source_postings WHERE external_id='B1'").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM source_postings WHERE job_id=?", (shared,)).fetchone()[0] == 2
    log = conn.execute("SELECT action, reason, actor FROM job_merges").fetchall()
    assert [tuple(r) for r in log] == [("merge", "requisition_id", "auto")]
    # complete read of board A without A1: job stays active through B1; A1 is a historical source
    publish(conn, a, [post("A2", "AI Engineer", "42")])
    assert conn.execute("SELECT active FROM jobs WHERE id=?", (shared,)).fetchone()[0] == 1
    assert [bool(r[0]) for r in conn.execute(
        "SELECT active FROM source_postings WHERE job_id=? ORDER BY id", (shared,))] == [False, True]
    # board B closes its copy too: now the job is inactive, both sources kept
    publish(conn, b, [post("B9", "Other", "99")])
    assert conn.execute("SELECT active FROM jobs WHERE id=?", (shared,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_postings WHERE job_id=?", (shared,)).fetchone()[0] == 2


def test_partial_read_keeps_shared_job_active(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    b = add(conn, "https://jobs.lever.co/atlas", "Atlas")
    publish(conn, a, [post("A1", "AI Engineer", "41")])
    publish(conn, b, [post("B1", "AI Engineer", "41")])
    publish(conn, a, [], complete=False)  # interrupted read of A
    publish(conn, b, [], complete=False)  # interrupted read of B
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 1


def test_canonical_url_merges_even_without_requisition(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    m = add(conn, "https://jobs.ashbyhq.com/atlas", "Atlas")
    publish(conn, a, [post("A1", "Engineer", url="https://jobs.example.com/careers/42/?utm=x")])
    c = publish(conn, m, [post("M1", "Engineer", url="https://JOBS.example.com/careers/42")])
    assert c["merged"] == 1
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_same_board_duplicates_stay_separate_and_unflagged(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    publish(conn, a, [post("A1", "Engineer", "1"), post("A2", "Engineer", "2")])  # two openings
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM merge_candidates").fetchone()[0] == 0


def test_weak_match_is_flagged_not_merged_then_reviewed(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    b = add(conn, "https://jobs.lever.co/atlas", "Atlas")
    publish(conn, a, [post("A1", "AI Engineer")])
    publish(conn, b, [post("B1", "AI Engineer")])  # no req / url: only title+location agree
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    cands = services.list_merge_candidates(conn)
    assert len(cands) == 1 and cands[0]["reason"].startswith("same employer")
    keep, gone = cands[0]["a_id"], cands[0]["b_id"]
    assert services.decide_merge(conn, cands[0]["id"], "merge", NOW)["status"] == "accepted"
    assert conn.execute("SELECT merged_into, active FROM jobs WHERE id=?", (gone,)).fetchone()[:] == (keep, 0)
    assert conn.execute("SELECT COUNT(*) FROM source_postings WHERE job_id=?", (keep,)).fetchone()[0] == 2
    assert services.list_jobs(conn, None, 10, None, None)["count"] == 1
    with pytest.raises(services.ServiceError) as e:
        services.get_job(conn, gone)
    assert e.value.code == "merged"
    with pytest.raises(services.ServiceError):
        services.decide_merge(conn, cands[0]["id"], "dismiss", NOW)  # already decided
    # split restores two jobs, is logged, and is never re-suggested
    sp = conn.execute("SELECT id FROM source_postings WHERE external_id='B1'").fetchone()[0]
    new = services.split_source(conn, keep, sp, NOW)["job_id"]
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE merged_into IS NULL AND active=1").fetchone()[0] == 2
    assert [r[0] for r in conn.execute("SELECT action FROM job_merges ORDER BY id")] == ["merge", "split"]
    publish(conn, b, [post("B1", "AI Engineer")])  # refresh again: nothing re-flagged
    assert services.list_merge_candidates(conn) == []
    assert new != keep


def test_dismissed_candidate_is_not_reflagged(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    b = add(conn, "https://jobs.lever.co/atlas", "Atlas")
    publish(conn, a, [post("A1", "AI Engineer")])
    publish(conn, b, [post("B1", "AI Engineer")])
    services.decide_merge(conn, services.list_merge_candidates(conn)[0]["id"], "dismiss", NOW)
    publish(conn, b, [post("B1", "AI Engineer", text="Python is required. More text.")])
    assert services.list_merge_candidates(conn) == []


def test_split_needs_two_sources(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    publish(conn, a, [post("A1", "AI Engineer")])
    sp = conn.execute("SELECT id, job_id FROM source_postings").fetchone()
    with pytest.raises(services.ServiceError) as e:
        services.split_source(conn, sp["job_id"], sp["id"], NOW)
    assert e.value.status == 409


def test_canonical_url_helper():
    assert adapters.canonical_url("HTTP://Jobs.X.com/a/b/?q=1#f") == "https://jobs.x.com/a/b"
    assert adapters.canonical_url("") is None and adapters.canonical_url("not a url") is None


# ------------------------------------------------------------ connection test

def test_connection_test_saves_nothing(conn):
    fake = FakeProviders()
    fake.lever = [lv_job(1, title="Lever AI"), lv_job(2)]
    deps = fake.deps()
    r = services.test_connection("https://jobs.lever.co/acme", deps)
    assert r["ok"] and r["postings"] == 2 and r["sample_titles"][0] == "Lever AI" and r["complete"]
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    class Dead(FakeProviders):
        def handler(self, request):
            return httpx.Response(403)
    bad = services.test_connection("https://jobs.lever.co/acme", Dead().deps())
    assert not bad["ok"] and "403" in bad["error"]
    with pytest.raises(services.ServiceError):
        services.test_connection("https://evil.example/x", deps)


def test_board_reusing_a_requisition_never_collapses_openings(conn):
    """Regression for a live bug: Stripe/Canonical reuse requisition ids across openings."""
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    publish(conn, a, [post(f"A{i}", f"Role {i}", "7", loc=f"City {i}") for i in range(5)])
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 5
    assert conn.execute("SELECT COUNT(*) FROM job_merges").fetchone()[0] == 0
    publish(conn, a, [post(f"A{i}", f"Role {i}", "7", loc=f"City {i}") for i in range(5)])  # refresh
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1").fetchone()[0] == 5


def test_employer_hosted_urls_distinguished_by_query_id(conn):
    assert adapters.canonical_url("https://stripe.com/jobs/search?gh_jid=11&utm=x") != \
        adapters.canonical_url("https://stripe.com/jobs/search?gh_jid=22")
    assert adapters.canonical_url("https://stripe.com/jobs/search?gh_jid=11&utm=x") == \
        "https://stripe.com/jobs/search?gh_jid=11"
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    publish(conn, a, [post(f"S{i}", f"Role {i}", url=f"https://atlas.com/jobs/search?gh_jid={i}",
                           loc=f"C{i}") for i in range(3)])
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM source_postings WHERE url LIKE 'https://atlas.com%'"
                        ).fetchone()[0] == 3


def test_clean_url_rules():
    assert adapters.clean_url("https://careers.example.com/x?gh_jid=1") .startswith("https://careers")
    for bad in ("javascript:alert(1)", "http://example.com/x", "data:text/html,x", "", None, "https://" + "a" * 600):
        assert adapters.clean_url(bad) == ""


def test_reextract_rebuilds_evidence_when_extractor_changes(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    html = "<h3>What We Require</h3><ul><li>Kubernetes</li></ul>"
    publish(conn, a, [RawPosting("A1", "", "Eng", "Atlas", [], html, True, None, {})])
    vid = conn.execute("SELECT id FROM posting_versions").fetchone()[0]
    before = conn.execute("SELECT level FROM skill_evidence WHERE version_id=?", (vid,)).fetchall()
    assert [r[0] for r in before] == ["required"]
    # simulate data produced by an older extractor with a wrong heading class and stale evidence
    conn.execute("UPDATE sections SET kind='other'")
    conn.execute("UPDATE skill_evidence SET level='mentioned'")
    conn.execute("UPDATE posting_versions SET extractor_version='alias-v0'")
    assert services.reextract_stale(conn) == 1
    assert [r[0] for r in conn.execute("SELECT level FROM skill_evidence")] == ["required"]
    assert conn.execute("SELECT kind FROM sections WHERE heading='What We Require'").fetchone()[0] == "requirements"
    assert services.reextract_stale(conn) == 0  # idempotent
    assert conn.execute("SELECT COUNT(*) FROM posting_versions").fetchone()[0] == 1  # text untouched


def test_url_match_requires_same_employer(conn):
    """A hostile board claiming another employer's URL must not merge into that job."""
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    b = add(conn, "https://jobs.lever.co/evil", "Evil")
    publish(conn, a, [post("A1", "Engineer", url="https://atlas.com/jobs/1")])
    c = publish(conn, b, [post("E1", "Engineer", employer="Evil", url="https://atlas.com/jobs/1")])
    assert c["merged"] == 0 and conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2


def test_clean_url_rejects_userinfo():
    assert adapters.clean_url("https://user:pw@example.com/x") == ""


def test_backfill_recomputes_canonical_urls(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    publish(conn, a, [post("A1", "Engineer", url="https://Atlas.com/Jobs/1/?utm=x")])
    conn.execute("UPDATE source_postings SET canonical_url=lower(url)")
    assert services.backfill_canonical_urls(conn) == 1
    assert conn.execute("SELECT canonical_url FROM source_postings").fetchone()[0] == "https://atlas.com/Jobs/1"
    assert services.backfill_canonical_urls(conn) == 0


def test_lever_total_budget(monkeypatch):
    fake = FakeProviders()
    fake.lever = [lv_job(i) for i in range(250)]
    monkeypatch.setattr(lever, "TOTAL_FETCH_BUDGET", -1.0)
    with pytest.raises(SourceError) as e:
        lever.fetch(client_for(fake), "acme", lambda s: None)
    assert "budget" in str(e.value)


def test_refresh_repairs_canonical_fields_and_hash_ignores_meta(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    publish(conn, a, [post("A1", "Engineer", "5", url="https://atlas.com/j?gh_jid=5")])
    conn.execute("UPDATE source_postings SET canonical_url=NULL, requisition_id=NULL")
    c = publish(conn, a, [post("A1", "Engineer", "5", url="https://atlas.com/j?gh_jid=5")])
    assert c["unchanged"] == 1  # stored hash unaffected by extras
    assert tuple(conn.execute("SELECT canonical_url, requisition_id FROM source_postings").fetchone()) == (
        "https://atlas.com/j?gh_jid=5", "5")


def test_shared_job_title_not_overwritten_by_one_source(conn):
    a = add(conn, "https://boards.greenhouse.io/atlas", "Atlas")
    b = add(conn, "https://jobs.lever.co/atlas", "Atlas")
    publish(conn, a, [post("A1", "AI Engineer", "41")])
    publish(conn, b, [post("B1", "AI Engineer", "41")])
    publish(conn, b, [post("B1", "AI Engineer (Dubai office)", "41")])
    assert conn.execute("SELECT title FROM jobs").fetchone()[0] == "AI Engineer"
