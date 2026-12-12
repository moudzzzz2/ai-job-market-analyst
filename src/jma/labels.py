"""Rule-based role family and seniority from the title (versioned taxonomy), plus derivation
of per-version geography and labels. Anything the rules cannot place is 'other'/'unspecified'
with low confidence so the optional model enrichment (slice 4) knows what to review."""
from __future__ import annotations

import json
import re
import sqlite3
from functools import lru_cache
from importlib import resources
from typing import Any

from . import geo


@lru_cache(maxsize=1)
def taxonomy() -> dict[str, Any]:
    d: dict[str, Any] = json.loads(resources.files("jma.data").joinpath("roles.v1.json").read_text())
    return d


def version() -> str:
    return str(taxonomy()["version"])


def defs() -> str:
    """Identity of the derivation rules in force; derived rows are kept per definitions so a
    pinned snapshot keeps reading the rules it was taken under."""
    return f"{geo.version()}/{version()}"


@lru_cache(maxsize=1)
def _compiled() -> tuple[list[tuple[str, re.Pattern[str]]], list[tuple[str, re.Pattern[str]]]]:
    t = taxonomy()
    return ([(f, re.compile(p, re.IGNORECASE)) for f, p in t["rules"]],
            [(s, re.compile(p, re.IGNORECASE)) for s, p in t["seniority_rules"]])


def classify_title(title: str) -> tuple[str, str, float]:
    fam_rules, sen_rules = _compiled()
    family, conf = "other", 0.2
    for f, rx in fam_rules:
        if rx.search(title):
            family, conf = f, 0.9
            break
    seniority = "unspecified"
    for s, rx in sen_rules:
        if rx.search(title):
            seniority = s
            break
    return family, seniority, conf


def families() -> list[str]:
    return list(taxonomy()["families"])


def seniorities() -> list[str]:
    return list(taxonomy()["seniority"])


def derive_version(conn: sqlite3.Connection, version_id: int) -> None:
    """(Re)build the derived geography and label rows of one posting version. Idempotent."""
    v = conn.execute("SELECT title, locations, meta FROM posting_versions WHERE id=?",
                     (version_id,)).fetchone()
    locs = list(json.loads(v["locations"]))
    meta = json.loads(v["meta"] or "{}")
    d = defs()
    conn.execute("DELETE FROM job_locations WHERE version_id=? AND defs=?", (version_id, d))
    for r in geo.parse_locations(locs, meta):
        conn.execute("INSERT INTO job_locations(version_id,defs,raw,kind,country) VALUES(?,?,?,?,?)",
                     (version_id, d, r.raw[:300], r.kind, r.country))
    family, seniority, conf = classify_title(v["title"])
    conn.execute("""INSERT OR REPLACE INTO role_labels(version_id,defs,family,seniority,arrangement,
        confidence,taxonomy_version,geo_version) VALUES(?,?,?,?,?,?,?,?)""",
                 (version_id, d, family, seniority, geo.arrangement(locs, meta), conf, version(),
                  geo.version()))


def derive_stale(conn: sqlite3.Connection, batch: int = 500) -> int:
    """Derive rows for versions that have none or were derived by older rules."""
    done = 0
    while True:
        ids = [r[0] for r in conn.execute(
            """SELECT v.id FROM posting_versions v WHERE NOT EXISTS(
               SELECT 1 FROM role_labels l WHERE l.version_id=v.id AND l.defs=?) LIMIT ?""",
            (defs(), batch))]
        if not ids:
            _prune(conn)
            return done
        conn.execute("BEGIN IMMEDIATE")
        try:
            for vid in ids:
                derive_version(conn, vid)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        done += len(ids)


def _prune(conn: sqlite3.Connection) -> None:
    """Remove derived rows of definitions that no snapshot and no current rule set refers to."""
    keep = {defs()}
    for r in conn.execute("SELECT DISTINCT versions FROM snapshots"):
        v = json.loads(r[0])
        keep.add(f"{v['geo']}/{v['roles']}")
    marks = json.dumps(sorted(keep))
    for table in ("job_locations", "role_labels"):
        conn.execute(f"DELETE FROM {table} WHERE defs NOT IN (SELECT value FROM json_each(?))", (marks,))
