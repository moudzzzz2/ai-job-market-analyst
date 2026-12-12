"""Gate: extraction quality (spec §15). Scores the extractor against hand labels.
Usage: uv run python scripts/extraction_eval.py <data-dir containing jma.sqlite3> [labels.json]
Text is read read-only from the local dataset; each job's text hash must match the label file, else it
is reported as unscored (never silently scored against different text). Prints JSON.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from jma import extract, textproc

RANK = {"mentioned": 0, "preferred": 1, "required": 2}


def main() -> int:
    data = Path(sys.argv[1])
    labels_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("tests/eval/extraction_labels.json")
    jobs = json.loads(labels_path.read_text())["jobs"]
    conn = sqlite3.connect(f"file:{data / 'jma.sqlite3'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    vocab = set(extract.dictionary())
    tp = fp = fn = 0
    errors: list[dict[str, str]] = []
    confusion: Counter[str] = Counter()
    unscored: list[int] = []
    per_job: list[dict[str, object]] = []
    for j in jobs:
        v = conn.execute("SELECT text FROM posting_versions WHERE id=?", (j["version_id"],)).fetchone()
        if v is None or hashlib.sha256(v["text"].encode()).hexdigest() != j["sha256"]:
            unscored.append(j["n"])
            continue
        secs = [textproc.Section(r["ordinal"], r["heading"], r["kind"], r["start_off"], r["end_off"],
                                 r["text"]) for r in conn.execute(
            "SELECT * FROM sections WHERE version_id=? ORDER BY ordinal", (j["version_id"],))]
        found: dict[str, str] = {}
        for e in extract.extract(v["text"], secs):
            if e.level == "negated":
                continue
            if e.skill not in found or RANK[e.level] > RANK[found[e.skill]]:
                found[e.skill] = e.level
        truth: dict[str, str] = j["labels"]
        assert set(truth) <= vocab, set(truth) - vocab
        jtp = set(found) & set(truth)
        tp += len(jtp)
        for s in sorted(set(found) - set(truth)):
            fp += 1
            errors.append({"job": f"#{j['n']} {j['title'][:40]}", "skill": s, "kind": "false_positive",
                           "extracted_level": found[s]})
        for s in sorted(set(truth) - set(found)):
            fn += 1
            errors.append({"job": f"#{j['n']} {j['title'][:40]}", "skill": s, "kind": "missed",
                           "labelled_level": truth[s]})
        for s in jtp:
            confusion[f"label={truth[s]} extracted={found[s]}"] += 1
        per_job.append({"n": j["n"], "labelled": len(truth), "extracted": len(found), "tp": len(jtp)})
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    out = {"jobs_scored": len(per_job), "jobs_unscored": unscored,
           "labelled_positive_mentions": tp + fn, "extracted_positive_mentions": tp + fp,
           "tp": tp, "fp": fp, "fn": fn, "precision": round(p, 3), "recall": round(r, 3),
           "target_precision": 0.90, "precision_pass": p >= 0.90,
           "level_confusion": dict(sorted(confusion.items())), "errors": errors}
    print(json.dumps(out, indent=2))
    return 0 if out["precision_pass"] and not unscored else 1


if __name__ == "__main__":
    raise SystemExit(main())
