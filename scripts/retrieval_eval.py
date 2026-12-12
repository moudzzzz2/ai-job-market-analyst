"""Retrieval quality of the evidence search (the RAG step), measured against the stored postings.

Usage: uv run python scripts/retrieval_eval.py <data-dir> [--top 15] [--k 8]
Works on a COPY of <data-dir>/jma.sqlite3. No model is called, nothing is spent. Prints JSON.

Relevance here is lexical: a passage is relevant to a skill when it contains one of the skill's aliases as
a whole word. That is the property the answer's quote checks rely on; it does not measure whether a passage is
the most useful one for a study plan (that needs human judgement).
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from jma import analytics, db, extract

LABELS = Path(__file__).resolve().parent.parent / "tests" / "eval" / "extraction_labels.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir")
    ap.add_argument("--top", type=int, default=15, help="number of most-demanded skills to query")
    ap.add_argument("--k", type=int, default=8, help="passages per query (the agent asks for 8)")
    a = ap.parse_args()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "jma.sqlite3"
        shutil.copy(Path(a.data_dir) / "jma.sqlite3", path)
        conn = db.connect(path)
        db.migrate(conn, path, Path(d) / "backups")
        analytics.ensure_snapshot(conn, now)
        every = analytics.Filters()
        ranked = analytics.rank_skills(conn, every, now)
        rows = ranked["skills"] if isinstance(ranked, dict) and "skills" in ranked else ranked
        names = [r["skill"] for r in rows][: a.top]
        spec = extract.dictionary()
        per, lat, unqueryable = [], [], []
        for name in names:
            aliases = [name, *spec[name]["aliases"]]  # type: ignore[index]
            pat = re.compile(rf"(?<![A-Za-z0-9_])(?:{'|'.join(re.escape(x) for x in aliases)})(?![A-Za-z0-9_])", re.IGNORECASE)
            t = time.perf_counter()
            try:
                res = analytics.find_evidence(conn, [name], every, limit=a.k)
            except analytics.AnalyticsError:
                unqueryable.append(name)  # e.g. "C++" collapses to the bare letter c and is refused
                continue
            lat.append((time.perf_counter() - t) * 1000)
            ps = res["passages"]
            rel = sum(1 for p in ps if pat.search(p["text"]))
            ok = 0
            for p in ps:  # offset integrity: the stored span must reproduce the passage in the archived text
                txt = conn.execute("SELECT text FROM posting_versions WHERE id=?", (p["version_id"],)).fetchone()[0]
                ok += txt[p["start_off"]:p["end_off"]].startswith(p["text"][:200])
            per.append({"skill": name, "returned": len(ps), "relevant": rel,
                        "precision": round(rel / len(ps), 3) if ps else None,
                        "employers": len({p["employer"] for p in ps}), "offsets_ok": ok})
        # recall against hand labels: does a wide window (the 400 best passages) reach the labelled job?
        lab = json.loads(LABELS.read_text())["jobs"]
        hit = tot = 0
        miss: list[str] = []
        for j in lab:
            for skill in j["labels"]:
                if skill not in spec:
                    continue
                tot += 1
                try:
                    found = analytics.find_evidence(conn, [skill], every, limit=400)
                except analytics.AnalyticsError:
                    miss.append(f"{skill}@job{j['n']} (unqueryable)")
                    continue
                if any(p["job_id"] == j["job_id"] for p in found["passages"]):
                    hit += 1
                else:
                    miss.append(f"{skill}@job{j['n']}")
        scored = [p for p in per if p["precision"] is not None]
        out = {
            "queries": len(per), "k": a.k, "per_skill": per,
            "mean_precision_at_k": round(statistics.mean(p["precision"] for p in scored), 3) if scored else None,
            "min_precision": min((p["precision"] for p in scored), default=None),
            "mean_distinct_employers": round(statistics.mean(p["employers"] for p in per), 2),
            "empty_queries": [p["skill"] for p in per if not p["returned"]], "unqueryable": unqueryable,
            "offset_integrity": f"{sum(p['offsets_ok'] for p in per)}/{sum(p['returned'] for p in per)}",
            "latency_ms": {"p50": round(statistics.median(lat), 1), "max": round(max(lat), 1)},
            "label_recall_400_window": {"found": hit, "of": tot, "rate": round(hit / tot, 3) if tot else None,
                                        "missed": miss[:40]},
            "note": "lexical relevance only; recall window is the 400 best-ranked passages over the whole dataset, so "
                    "very common skills can miss labelled jobs by rank, not by absence",
        }
        print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
