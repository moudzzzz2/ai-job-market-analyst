"""Slice 3: geography, role labels, cohorts, snapshots, analytics tools, and the PRD section 13
worked dataset as executable acceptance tests."""
import json

import pytest
from fastapi.testclient import TestClient
from test_slice2 import NOW, add, publish

from jma import analytics, db, geo, labels, services
from jma.adapters import RawPosting
from jma.analytics import AnalyticsError, Filters
from jma.app import create_app
from jma.config import Settings

T = "Junior AI Engineer"
UAE = Filters(countries=["AE"])


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "t.sqlite3"
    c = db.connect(p)
    db.migrate(c, p, tmp_path / "bk")
    return c


def raw(ext, title, text, locs, req=None, employer="X"):
    return RawPosting(ext, "", title, employer, locs, text, False, None,
                      {"requisition_id": req} if req else {})


def load_fixture(conn):
    """PRD section 13. A1/B1 share requisition 41; C1 is UK-only remote; C2 has no description."""
    boards = {
        "gh_atlas": add(conn, "https://boards.greenhouse.io/atlas", "Atlas"),
        "lv_atlas": add(conn, "https://jobs.lever.co/atlas", "Atlas"),
        "ab_cedar": add(conn, "https://jobs.ashbyhq.com/cedar", "Cedar"),
        "gh_palm": add(conn, "https://boards.greenhouse.io/palm", "Palm"),
    }
    a1 = "Python is required. Experience building RAG pipelines is preferred."
    publish(conn, boards["gh_atlas"], [
        raw("A1", T, a1, ["Dubai, UAE"], "41", "Atlas"),
        raw("A2", T, "Python is required. Prior RAG experience is not required.", ["Dubai, UAE"], "42", "Atlas")])
    publish(conn, boards["lv_atlas"], [raw("B1", T, a1, ["Dubai, UAE"], "41", "Atlas")])
    publish(conn, boards["ab_cedar"], [raw("B2", T, "Build RAG pipelines using Python.",
                                           ["UAE", "Saudi Arabia"], "9", "Cedar")])
    publish(conn, boards["gh_palm"], [
        raw("C1", T, "Fine-tuning experience is required.", ["Remote within the UK only"], "7", "Palm"),
        raw("C2", T, "", ["Dubai, UAE"], "8", "Palm")])
    body = {"employer": "Dune", "title": T, "location": "Dubai, UAE",
            "text": "Fine-tuning experience is required. Python is preferred.", "operation_id": "op-m1-0001"}
    pv = services.preview_import(conn, body)
    services.confirm_import(conn, {**body, "preview_hash": pv["preview_hash"]}, NOW)
    return boards


def table(res):
    return {s["skill"]: s for s in res["skills"]}


# ------------------------------------------------------------ geography

@pytest.mark.parametrize("locs,expected", [
    (["Dubai, UAE"], [("physical", "AE")]),
    (["New York, NY"], [("physical", "US")]),
    (["Remote - US"], [("remote_country", "US")]),
    (["Remote within the UK only"], [("remote_country", "GB")]),
    (["Remote"], [("remote_unknown", None)]),
    (["Remote - Worldwide"], [("remote_worldwide", None)]),
    (["London, UK; Dubai, UAE"], [("physical", "GB"), ("physical", "AE")]),
    (["Berlin, DE"], [("physical", "DE")]),
    (["Palo Alto, CA"], [("physical", "US")]),
    (["Austin, TX | Remote, Canada"], [("physical", "US"), ("remote_country", "CA")]),
    (["EMEA"], [("unknown", None)]),
    (["Home Based - Worldwide"], [("remote_worldwide", None)]),
    (["Home based - EMEA"], [("remote_unknown", None)]),
    (["NYC"], [("physical", "US")]),
    (["Washington, D.C."], [("physical", "US")]),
    (["Ontario, CAN"], [("physical", "CA")]),
    (["Hybrid"], [("unknown", None)]),
    ([], [("unknown", None)]),
])
def test_parse_locations(locs, expected):
    assert [(r.kind, r.country) for r in geo.parse_locations(locs)] == expected


def test_provider_country_fills_gaps_only():
    assert [(r.kind, r.country) for r in geo.parse_locations([], {"country": "AE"})] == [("physical", "AE")]
    r = geo.parse_locations(["Remote"], {"country_name": "United Arab Emirates", "workplace_type": "Remote"})
    assert [(x.kind, x.country) for x in r] == [("remote_country", "AE")]
    r = geo.parse_locations(["Dubai, UAE"], {"country": "US"})  # stated text wins
    assert [(x.kind, x.country) for x in r] == [("physical", "AE")]


def test_presets_are_versioned_and_listed():
    p = geo.presets()
    assert geo.version() == "geo-v2" and {"US", "EU", "GCC", "MIDDLE_EAST"} <= set(p)
    assert set(p["GCC"]["countries"]) == {"AE", "SA", "QA", "KW", "BH", "OM"}
    assert len(p["EU"]["countries"]) == 27 and "GB" not in p["EU"]["countries"]


@pytest.mark.parametrize("title,family,sen", [
    ("Junior AI Engineer", "ai_ml_engineer", "junior"),
    ("Senior Machine Learning Engineer", "ai_ml_engineer", "senior"),
    ("Staff Software Engineer", "software_engineer", "staff_principal"),
    ("Data Scientist II", "data_scientist", "mid"),
    ("Research Scientist, Alignment", "ai_research", "unspecified"),
    ("Engineering Manager, Platform", "software_engineer", "lead_manager"),
    ("Account Executive", "other", "unspecified"),
    ("Summer Intern, Data Engineer", "data_engineer", "intern"),
])
def test_classify_title(title, family, sen):
    f, s, conf = labels.classify_title(title)
    assert (f, s) == (family, sen)
    assert (conf > 0.5) == (family != "other")


# ------------------------------------------------------------ section 13 worked dataset

def test_section13_uae_cohort_and_counts(conn):
    load_fixture(conn)
    cov = analytics.coverage(conn, UAE, NOW)
    assert cov["in_scope_jobs"] == 5  # A1/B1 merged, C1 (UK-only remote) excluded
    assert cov["analyzable_jobs"] == 4 and cov["excluded_missing_description"] == 1
    assert cov["employers_analyzable"] == 3 and cov["employers_in_scope"] == 4
    assert cov["sparse"] and cov["withhold_recommendation"]  # four jobs: small-sample rule
    res = analytics.rank_skills(conn, UAE, NOW)
    t = table(res)
    assert res["denominator"] == 4
    py, rag, ft = t["Python"], t["RAG"], t["Fine-tuning"]
    assert (py["any"], py["required"], py["preferred"], py["mentioned"]) == (4, 2, 1, 1)
    assert (rag["any"], rag["preferred"], rag["mentioned"], rag["required"]) == (2, 1, 1, 0)
    assert rag["negated_only"] == 1  # A2's "not required" never counts as a requirement
    assert (ft["any"], ft["required"]) == (1, 1) and ft["employers_required"] == 1
    assert py["employers_any"] == 3 and py["top_employer"] == "Atlas" and py["top_employer_jobs"] == 2
    assert py["share_any"] == 1.0 and py["share_required"] == 0.5


def test_section13_saudi_and_gcc_count_b2_once(conn):
    load_fixture(conn)
    assert analytics.coverage(conn, Filters(countries=["SA"]), NOW)["in_scope_jobs"] == 1
    gcc = analytics.coverage(conn, Filters(presets=["GCC"]), NOW)
    assert gcc["in_scope_jobs"] == 5 and gcc["countries"] == ["AE", "BH", "KW", "OM", "QA", "SA"]
    cmp = analytics.compare_markets(conn, UAE, Filters(countries=["SA"]), NOW)
    assert cmp["overlap_jobs"] == 1 and cmp["a"]["analyzable_jobs"] == 4 and cmp["b"]["analyzable_jobs"] == 1
    assert cmp["definitions_matched"] and "overlap" in cmp["notes"][0]
    rows = {r["skill"]: r for r in cmp["skills"]}
    assert rows["Python"]["a"]["any"] == 4 and rows["Python"]["b"]["any"] == 1
    assert rows["Python"]["share_any_diff_pp"] == 0.0 and rows["RAG"]["share_any_diff_pp"] == 50.0


def test_section13_uk_remote_only_matches_uk_not_uae(conn):
    load_fixture(conn)
    uk = analytics.cohort_rows(conn, Filters(countries=["GB"]))
    assert [r["employer"] for r in uk] == ["Palm"]
    assert analytics.cohort_rows(conn, Filters(countries=["GB"], remote="exclude")) == []
    assert len(analytics.cohort_rows(conn, Filters(remote="only"))) == 1
    assert analytics.cohort_rows(conn, Filters(remote="unknown_eligibility")) == []


def test_section13_study_question_gets_sample_warning_not_ranking_claim(conn):
    load_fixture(conn)
    res = analytics.rank_skills(conn, Filters(countries=["AE"], seniority=["junior"], roles=["ai_ml_engineer"]), NOW)
    assert res["ranked_recommendation_withheld"] and res["coverage"]["sparse_thresholds"] == {
        "min_jobs": 10, "min_employers": 3}
    assert res["skills"]  # counts and examples stay visible


def test_broad_fixture_is_not_sparse_and_supports_planning(conn):
    b = [add(conn, f"https://boards.greenhouse.io/co{i}", f"Co{i}") for i in range(4)]
    for i, bid in enumerate(b):
        publish(conn, bid, [raw(f"J{i}{k}", T, "Python is required. Docker is preferred.", ["Dubai, UAE"],
                                f"{k}", f"Co{i}") for k in range(3)])
    res = analytics.rank_skills(conn, UAE, NOW)
    assert res["denominator"] == 12 and not res["ranked_recommendation_withheld"]
    assert table(res)["Python"]["employers_any"] == 4


def test_section13_snapshot_reproduces_first_answer(conn):
    boards = load_fixture(conn)
    s1 = analytics.ensure_snapshot(conn, "2026-12-01T00:00:00+00:00", "refresh")["id"]
    pin = UAE.model_copy(update={"snapshot_id": s1})
    answer1 = analytics.rank_skills(conn, pin, NOW)
    ev1 = analytics.find_evidence(conn, ["fine-tuning"], pin)
    quote1 = ev1["passages"][0]
    assert quote1["employer"] == "Dune" and "Fine-tuning experience is required" in quote1["text"]
    # remove A1 in a complete read, interrupt the fetch holding B1, then edit M1's description
    publish(conn, boards["gh_atlas"], [raw("A2", T, "Python is required. Prior RAG experience is not required.",
                                           ["Dubai, UAE"], "42", "Atlas")])
    publish(conn, boards["lv_atlas"], [], complete=False)
    shared = conn.execute("SELECT job_id FROM source_postings WHERE external_id='B1'").fetchone()[0]
    assert conn.execute("SELECT active FROM jobs WHERE id=?", (shared,)).fetchone()[0] == 1
    m1 = conn.execute("SELECT external_id, job_id FROM source_postings WHERE provider='manual'").fetchone()
    new_text = "Fine-tuning experience is optional. Python is required."
    conn.execute("BEGIN IMMEDIATE")
    services._store_version(conn, None, "manual", "manual",
                            RawPosting(m1["external_id"], "", T, "Dune", ["Dubai, UAE"], new_text, False, None),
                            "Dune", new_text, textproc_sections(new_text), NOW, user_maintained=True)
    conn.execute("COMMIT")
    # live view moved on, the saved answer did not
    live = table(analytics.rank_skills(conn, UAE, NOW))
    assert live["Fine-tuning"]["required"] == 0 and live["Python"]["required"] == 3
    assert analytics.rank_skills(conn, pin, NOW) == answer1
    assert analytics.find_evidence(conn, ["fine-tuning"], pin) == ev1
    archived = analytics.get_job_version(conn, m1["job_id"], quote1["version_id"])
    assert archived["is_current"] is False and "Fine-tuning experience is required" in archived["text"]
    assert quote1["text"][:20] in archived["text"]
    assert archived["text"][quote1["start_off"]:quote1["end_off"]] == quote1["text"][:quote1["end_off"] - quote1["start_off"]]


def textproc_sections(text):
    from jma import textproc
    return textproc.build(text, False)[2]


def test_trend_uses_common_complete_boards_and_reports_coverage_separately(conn):
    boards = load_fixture(conn)
    s1 = analytics.ensure_snapshot(conn, "2026-12-01T00:00:00+00:00", "refresh")["id"]
    publish(conn, boards["gh_atlas"], [raw("A1", T, "Python is required. Rust is required.", ["Dubai, UAE"], "41", "Atlas"),
                                       raw("A2", T, "Python is required. Docker is preferred.", ["Dubai, UAE"], "42", "Atlas")])
    publish(conn, boards["lv_atlas"], [], complete=False)
    s2 = analytics.ensure_snapshot(conn, "2026-12-08T00:00:00+00:00", "refresh")["id"]
    tr = analytics.compare_snapshots(conn, s1, s2, UAE, NOW)
    assert tr["available"] and tr["snapshots"]["a"]["id"] == s1
    assert {e["employer"] for e in tr["excluded_boards"]} == {"Atlas"}  # the lever board, read partially
    assert tr["excluded_boards"][0]["reason"] == "not read completely in both"
    assert tr["denominators"] == {"a": 3, "b": 3}  # A1/A2 (B1 merged in), B2; Lever-only counts excluded
    rust = next(r for r in tr["skills"] if r["skill"] == "Rust")
    assert rust["a_any"] == 0 and rust["b_any"] >= 1 and rust["diff_pp"] > 0
    # a board that disappears cannot produce a trend
    conn.execute("UPDATE boards SET tracked=0")
    s3 = analytics.ensure_snapshot(conn, "2026-12-09T00:00:00+00:00", "refresh")["id"]
    gone = analytics.compare_snapshots(conn, s2, s3, UAE, NOW)
    assert not gone["available"] and gone["reason"] == "no_common_boards"
    assert gone["coverage"]["a"]["snapshot_id"] == s2  # both coverage reports are shown instead
    with pytest.raises(AnalyticsError):
        analytics.compare_snapshots(conn, s1, s1, UAE, NOW)


def test_trend_refuses_when_definitions_differ(conn):
    load_fixture(conn)
    a = analytics.ensure_snapshot(conn, "2026-12-01T00:00:00+00:00", "refresh")["id"]
    conn.execute("UPDATE boards SET last_status='succeeded'")
    b = analytics.ensure_snapshot(conn, "2026-12-02T00:00:00+00:00", "refresh")["id"]
    conn.execute("UPDATE snapshots SET versions=? WHERE id=?",
                 (json.dumps({"geo": "geo-v0", "roles": "roles-v1", "extractor": "x"}), a))
    r = analytics.compare_snapshots(conn, a, b, UAE, NOW)
    assert not r["available"] and r["reason"] == "definitions_differ"


def test_identical_content_is_stored_once_and_manual_snapshots_dedupe(conn):
    load_fixture(conn)
    s1 = analytics.ensure_snapshot(conn, NOW, "refresh")
    again = analytics.ensure_snapshot(conn, NOW, "manual")
    assert again["id"] == s1["id"]  # nothing changed: no new manual snapshot
    s2 = analytics.ensure_snapshot(conn, NOW, "refresh")  # a refresh always records a point in time
    assert s2["id"] != s1["id"]
    rows = conn.execute("SELECT COUNT(DISTINCT snapshot_id) FROM snapshot_jobs").fetchone()[0]
    assert rows == 1  # content shared, not copied


def test_snapshot_taken_automatically_after_each_run(conn):
    from provider_fixtures import FakeProviders, gh_job
    fake = FakeProviders()
    fake.gh = [gh_job(1)]
    deps = fake.deps()
    b = add(conn, "https://boards.greenhouse.io/acme", "Acme")
    services.start_refresh(conn, [b], None, deps.now())
    while (t := services.claim_next(conn, deps.now())) is not None:
        services.process_task(conn, t, deps)
    snaps = analytics.list_snapshots(conn)
    assert len(snaps) == 1 and snaps[0]["kind"] == "refresh" and snaps[0]["job_count"] == 1


# ------------------------------------------------------------ overrides

def test_overrides_are_append_only_and_snapshots_ignore_later_ones(conn):
    load_fixture(conn)
    s1 = analytics.ensure_snapshot(conn, NOW, "refresh")["id"]
    job = analytics.cohort_rows(conn, Filters(countries=["SA"]))[0]
    analytics.set_override(conn, job["job_id"], "role_family", "data_scientist", NOW)
    analytics.set_override(conn, job["job_id"], "countries", ["QA"], NOW)
    assert analytics.cohort_rows(conn, Filters(roles=["data_scientist"]))[0]["job_id"] == job["job_id"]
    assert analytics.cohort_rows(conn, Filters(countries=["SA"])) == []  # override replaces stated location
    assert [r["job_id"] for r in analytics.cohort_rows(conn, Filters(countries=["QA"]))] == [job["job_id"]]
    pinned = Filters(countries=["SA"], snapshot_id=s1)
    assert [r["job_id"] for r in analytics.cohort_rows(conn, pinned)] == [job["job_id"]]
    analytics.set_override(conn, job["job_id"], "role_family", None, NOW)  # clear
    assert analytics.cohort_rows(conn, Filters(roles=["data_scientist"])) == []
    lab = analytics.effective_labels(conn, job["job_id"], job["version_id"])
    assert lab["role_family"] == "ai_ml_engineer" and lab["overridden"] == ["countries"]
    for bad in [("role_family", "wizard"), ("seniority", "boss"), ("countries", ["ZZ"]), ("nope", "x")]:
        with pytest.raises(AnalyticsError):
            analytics.set_override(conn, job["job_id"], bad[0], bad[1], NOW)


# ------------------------------------------------------------ evidence retrieval

def test_find_evidence_prefers_distinct_employers_and_stays_in_cohort(conn):
    load_fixture(conn)
    res = analytics.find_evidence(conn, ["python"], UAE, limit=10)
    emps = [p["employer"] for p in res["passages"]]
    assert emps[:3] == sorted(set(emps[:3]), key=emps.index) and set(emps[:3]) == {"Atlas", "Cedar", "Dune"}
    assert all(p["employer"] != "Palm" for p in res["passages"])  # C1 sits outside the UAE cohort
    uk = analytics.find_evidence(conn, ["fine-tuning", "fine tune"], Filters(countries=["GB"]))
    assert [p["employer"] for p in uk["passages"]] == ["Palm"]
    assert uk["query"] == '"fine tuning" OR "fine tune" OR "fine tuned" OR "finetuning"'  # alias group, exact
    with pytest.raises(AnalyticsError):
        analytics.find_evidence(conn, ["", "  "], UAE)


def test_evidence_query_is_injection_safe(conn):
    load_fixture(conn)
    res = analytics.find_evidence(conn, ['" OR 1 NEAR( * ) NOT "', "python*", "col:umn"], UAE)
    assert res["query"] == '"or 1 near not" OR "python" OR "col umn"'  # operators reduced to plain words
    assert isinstance(res["passages"], list)


def test_empty_cohort_offers_closest_filters(conn):
    load_fixture(conn)
    f = Filters(countries=["AE"], seniority=["senior"], roles=["ai_ml_engineer"])
    cov = analytics.coverage(conn, f, NOW)
    assert cov["in_scope_jobs"] == 0 and cov["empty"]["import_hint"]
    assert {c["drop"] for c in cov["empty"]["closest_filters"]} == {"seniority"}


def test_zero_model_calls_and_no_key_needed(conn, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    load_fixture(conn)
    assert analytics.rank_skills(conn, UAE, NOW)["denominator"] == 4


# ------------------------------------------------------------ API

BASE = "http://127.0.0.1:8765"


@pytest.fixture
def api(tmp_path):
    s = Settings(data_dir=tmp_path / "d", worker_enabled=False)
    with TestClient(create_app(s), base_url=BASE) as c:
        tok = c.get("/api/v1/session").json()["token"]
        c.headers.update({"origin": BASE, "x-jma-token": tok})
        conn = db.connect(s.db_path)
        load_fixture(conn)
        yield c, conn


def test_api_analytics_endpoints(api):
    c, _ = api
    g = c.get("/api/v1/geo").json()
    assert g["version"] == "geo-v2" and "GCC" in g["presets"] and "ai_ml_engineer" in g["role_taxonomy"]["families"]
    cov = c.get("/api/v1/coverage", params={"countries": "AE"}).json()
    assert cov["in_scope_jobs"] == 5 and cov["analyzable_jobs"] == 4
    sk = c.get("/api/v1/skills", params={"countries": "AE", "level": "required"}).json()
    assert sk["skills"][0]["skill"] == "Python" and sk["skills"][0]["job_ids"]
    jobs = c.get("/api/v1/skills/jobs", params={"countries": "AE", "skill": "Fine-tuning", "level": "required"}).json()
    assert [j["employer"] for j in jobs["items"]] == ["Dune"]
    listing = c.get("/api/v1/jobs", params={"presets": "GCC", "limit": 50}).json()
    assert listing["count"] == 5
    cmp = c.get("/api/v1/compare", params={"a_countries": "AE", "b_countries": "SA"}).json()
    assert cmp["overlap_jobs"] == 1
    ev = c.get("/api/v1/evidence", params={"terms": "rag", "countries": "AE"}).json()
    assert ev["passages"] and all(p["employer"] != "Palm" for p in ev["passages"])
    snap = c.post("/api/v1/snapshots").json()
    assert snap["job_count"] == 6 and c.get("/api/v1/snapshots").json()["items"][0]["id"] == snap["id"]
    pinned = c.get("/api/v1/coverage", params={"countries": "AE", "snapshot_id": snap["id"]}).json()
    assert pinned["in_scope_jobs"] == 5 and pinned["snapshot_id"] == snap["id"]


def test_api_validation_and_overrides(api):
    c, _ = api
    for params in [{"countries": "ZZ"}, {"roles": "wizard"}, {"remote": "sideways"},
                   {"presets": "MARS"}, {"snapshot_id": "999"}]:
        r = c.get("/api/v1/coverage", params=params)
        assert r.status_code in (404, 422), params
    assert c.get("/api/v1/skills", params={"level": "bogus"}).status_code == 422
    assert c.get("/api/v1/trends", params={"a": 1, "b": 1}).status_code in (404, 422)
    jid = c.get("/api/v1/jobs", params={"countries": "SA"}).json()["items"][0]["id"]
    r = c.patch(f"/api/v1/jobs/{jid}/overrides", json={"seniority": "senior"})
    assert r.status_code == 200 and r.json()["seniority"] == "senior" and r.json()["overridden"] == ["seniority"]
    assert c.get(f"/api/v1/jobs/{jid}").json()["labels"]["seniority"] == "senior"
    assert c.patch(f"/api/v1/jobs/{jid}/overrides", json={"seniority": "boss"}).status_code == 422
    assert c.patch(f"/api/v1/jobs/{jid}/overrides", json={"seniority": None}).json()["seniority"] == "junior"
    # state-changing calls still need the per-launch token
    c2 = TestClient(c.app, base_url=BASE, headers={"origin": BASE})
    assert c2.patch(f"/api/v1/jobs/{jid}/overrides", json={"seniority": "senior"}).status_code in (401, 403)
    assert c2.post("/api/v1/snapshots").status_code in (401, 403)


def test_unlocated_jobs_are_reported_not_hidden(conn):
    b = add(conn, "https://boards.greenhouse.io/acme", "Acme")
    publish(conn, b, [raw("U1", T, "Python is required.", ["Hybrid"], None, "Acme"),
                      raw("U2", T, "Python is required.", ["Dubai, UAE"], None, "Acme")])
    cov = analytics.coverage(conn, UAE, NOW)
    assert cov["in_scope_jobs"] == 1 and cov["unlocated_jobs"] == 1


def test_remote_eligible_jobs_are_counted_separately(conn):
    b = add(conn, "https://boards.greenhouse.io/acme", "Acme")
    publish(conn, b, [raw("R1", T, "Python is required.", ["Remote - Worldwide"], None, "Acme"),
                      raw("R2", T, "Python is required.", ["Dubai, UAE"], None, "Acme")])
    cov = analytics.coverage(conn, UAE, NOW)
    assert cov["in_scope_jobs"] == 2 and cov["remote_eligible_only_jobs"] == 1
    assert analytics.coverage(conn, Filters(countries=["AE"], remote="exclude"), NOW)["in_scope_jobs"] == 1


def test_override_patch_is_atomic_and_idempotent(conn):
    load_fixture(conn)
    job = analytics.cohort_rows(conn, Filters(countries=["SA"]))[0]["job_id"]
    with pytest.raises(AnalyticsError):
        analytics.set_overrides(conn, job, {"role_family": "design", "countries": ["XX"]}, NOW)
    assert conn.execute("SELECT COUNT(*) FROM job_overrides").fetchone()[0] == 0  # nothing half-applied
    analytics.set_overrides(conn, job, {"role_family": "design"}, NOW)
    analytics.set_overrides(conn, job, {"role_family": "design", "seniority": None}, NOW)
    assert conn.execute("SELECT COUNT(*) FROM job_overrides").fetchone()[0] == 1  # repeats add no rows


@pytest.mark.parametrize("locs,expected", [
    (["Remote - US or Canada"], [("remote_country", "US"), ("remote_country", "CA")]),
    (["Remote within the UK or Ireland"], [("remote_country", "GB"), ("remote_country", "IE")]),
    (["Dubai or London"], [("physical", "AE"), ("physical", "GB")]),
])
def test_remote_or_keeps_every_country_remote(locs, expected):
    assert [(r.kind, r.country) for r in geo.parse_locations(locs)] == expected


def test_remote_or_is_not_onsite_in_second_country(conn):
    b = add(conn, "https://boards.greenhouse.io/acme", "Acme")
    publish(conn, b, [raw("R1", T, "Python is required.", ["Remote - US or Canada"], None, "Acme")])
    assert analytics.cohort_rows(conn, Filters(countries=["CA"], remote="exclude")) == []
    assert len(analytics.cohort_rows(conn, Filters(countries=["CA"], remote="only"))) == 1


def test_cleared_country_override_is_unlocated_again(conn):
    b = add(conn, "https://boards.greenhouse.io/acme", "Acme")
    publish(conn, b, [raw("H1", T, "Python is required.", ["Hybrid"], None, "Acme")])
    job = analytics.cohort_rows(conn, Filters())[0]["job_id"]
    analytics.set_overrides(conn, job, {"countries": ["QA"]}, NOW)
    assert analytics.coverage(conn, Filters(countries=["QA"]), NOW)["unlocated_jobs"] == 0
    analytics.set_overrides(conn, job, {"countries": None}, NOW)
    assert analytics.coverage(conn, Filters(countries=["QA"]), NOW)["unlocated_jobs"] == 1


def test_pinned_snapshot_survives_a_definitions_change(conn, monkeypatch):
    load_fixture(conn)
    s1 = analytics.ensure_snapshot(conn, NOW, "refresh")["id"]
    pin = Filters(roles=["ai_ml_engineer"], countries=["AE"], snapshot_id=s1)
    before = [r["job_id"] for r in analytics.cohort_rows(conn, pin)]
    monkeypatch.setattr(labels, "version", lambda: "roles-v2")  # a taxonomy bump
    monkeypatch.setattr(labels, "classify_title", lambda t: ("other", "unspecified", 0.2))
    labels.derive_stale(conn)
    assert analytics.cohort_rows(conn, Filters(roles=["ai_ml_engineer"], countries=["AE"])) == []  # live: new rules
    assert [r["job_id"] for r in analytics.cohort_rows(conn, pin)] == before  # pinned: rules it was taken under
    n = conn.execute("SELECT COUNT(DISTINCT defs) FROM role_labels").fetchone()[0]
    assert n == 2  # old rows kept only because a snapshot references them


def test_pinned_job_list_matches_pinned_coverage_after_merge(conn):
    load_fixture(conn)
    s1 = analytics.ensure_snapshot(conn, NOW, "refresh")["id"]
    ids = [r["job_id"] for r in analytics.cohort_rows(conn, Filters(snapshot_id=s1))]
    conn.execute("UPDATE jobs SET merged_into=? WHERE id=?", (ids[0], ids[1]))
    listing = services.list_jobs(conn, None, 100, None, None, None, ids)
    assert listing["count"] == len(ids)


def test_fts_drops_single_letter_candidates(conn):
    assert analytics._fts_query(["c++", "python"]) == '"python"' or '"python"' in analytics._fts_query(["c++", "python"])
    assert '"c"' not in analytics._fts_query(["c++", "python"])
