"""Gate: query performance (spec §15). Seeds N distinct jobs through the real import path,
snapshots, then times warm queries. Usage: uv run python scripts/benchmark.py [--jobs 10000]
Prints JSON with measured values; targets are compared, never assumed.
"""
from __future__ import annotations

import argparse
import json
import platform
import random
import sqlite3
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from jma import analytics, db, services

TARGETS_MS = {"skill_ranking": 1000, "job_page": 500, "evidence_retrieval": 1000}
TITLES = ["Machine Learning Engineer", "AI Engineer", "Data Scientist", "Data Engineer",
          "Software Engineer", "Site Reliability Engineer", "Data Analyst", "Product Manager"]
LOCS = ["Dubai, United Arab Emirates", "Riyadh, Saudi Arabia", "Berlin, Germany",
        "London, United Kingdom", "New York, NY, United States", "Remote - United States",
        "Doha, Qatar", "Paris, France", "Amsterdam, Netherlands", "Austin, TX, United States"]
SKILLS = ["Python", "TypeScript", "SQL", "PyTorch", "Kubernetes", "AWS", "Docker", "Spark",
          "LangChain", "Postgres", "React", "Go", "Airflow", "Terraform", "TensorFlow"]
FILLER = ("You will work with a small team on a product used by many customers, writing clear "
          "design notes, reviewing changes and improving reliability. We value curiosity, "
          "ownership and plain communication. ")


def posting(rng: random.Random, i: int) -> dict[str, str]:
    """Plain text, the format manual import takes: `Heading:` lines and `- ` bullets."""
    def lis(items: list[str]) -> str:
        return "\n".join(f"- {x}" for x in items)
    parts = [
        ("About the role", FILLER * 2),
        ("What you will do", lis([f"Build and operate service {i}-{k}. {FILLER}" for k in range(3)])),
        ("Requirements", lis([f"Experience with {s} in production." for s in rng.sample(SKILLS, 4)])),
        ("Nice to have", lis([f"Familiarity with {s}." for s in rng.sample(SKILLS, 3)])),
    ] + [(h, FILLER) for h in
         ("Team", "Benefits", "Hiring process", "Location", "Equal opportunity", "About us")]
    return {"employer": f"Employer {i % 400:03d}", "title": f"{rng.choice(TITLES)} {i}",
            "location": rng.choice(LOCS), "text": "\n".join(f"{h}:\n{b}" for h, b in parts)}


def timeit(fn: Callable[[], object], n: int = 30) -> dict[str, float]:
    fn()  # warm
    xs = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - t) * 1000)
    xs.sort()
    return {"runs": n, "p50_ms": round(statistics.median(xs), 1),
            "p95_ms": round(xs[int(0.95 * n + 0.5) - 1], 1), "max_ms": round(xs[-1], 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=10000)
    a = ap.parse_args()
    rng = random.Random(7)
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "jma.sqlite3"
        conn = db.connect(path)
        db.migrate(conn, path, Path(d) / "backups")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        t0 = time.perf_counter()
        for i in range(a.jobs):
            p = posting(rng, i)
            ph = services.preview_import(conn, p)["preview_hash"]
            services.confirm_import(conn, {**p, "operation_id": f"bench-{i}", "preview_hash": ph}, now)
        seed_s = time.perf_counter() - t0
        analytics.ensure_snapshot(conn, now)
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("jobs", "posting_versions", "sections", "skill_evidence")}
        gulf = analytics.Filters(countries=["AE", "SA", "QA"])
        every = analytics.Filters()
        ops = {
            "skill_ranking_regional": timeit(lambda: analytics.rank_skills(conn, gulf, now)),
            "skill_ranking_all": timeit(lambda: analytics.rank_skills(conn, every, now)),
            "job_page": timeit(lambda: services.list_jobs(conn, None, 50, "kubernetes", None)),
            "job_page_cursor": timeit(lambda: services.list_jobs(conn, a.jobs // 2, 50, None, None)),
            "evidence_retrieval": timeit(lambda: analytics.find_evidence(conn, ["kubernetes"], gulf)),
            "evidence_retrieval_all": timeit(lambda: analytics.find_evidence(conn, ["pytorch"], every)),
        }

        # a fast query that returns nothing proves nothing: require data from every timed query
        assert services.list_jobs(conn, None, 50, "kubernetes", None)["items"], "word search returned no jobs"
        assert services.list_jobs(conn, a.jobs // 2, 50, None, None)["items"], "cursor page returned no jobs"
        for tag, f in (("regional", gulf), ("all", every)):
            assert analytics.find_evidence(conn, ["kubernetes" if tag == "regional" else "pytorch"], f), f"no evidence ({tag})"
            assert analytics.rank_skills(conn, f, now), f"no ranking ({tag})"

        def worst(*names: str) -> float:
            return max(ops[n]["p95_ms"] for n in names)
        w = {"skill_ranking": worst("skill_ranking_regional", "skill_ranking_all"),
             "job_page": worst("job_page", "job_page_cursor"),
             "evidence_retrieval": worst("evidence_retrieval", "evidence_retrieval_all")}
        out = {"date": now, "platform": platform.platform(), "machine": platform.machine(),
               "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
               "seed_seconds": round(seed_s, 1), "counts": counts, "operations": ops,
               "worst_p95_ms": w, "targets_ms": TARGETS_MS,
               "pass": {k: w[k] <= TARGETS_MS[k] for k in TARGETS_MS},
               "note": "synthetic postings; warm cache; one process; external model calls excluded"}
        print(json.dumps(out, indent=2))
        return 0 if all(out["pass"].values()) and counts["jobs"] >= a.jobs else 1


if __name__ == "__main__":
    raise SystemExit(main())
