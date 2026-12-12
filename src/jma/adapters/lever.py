"""Lever Postings API: GET {host}/v0/postings/{site}?mode=json&limit=100&skip=N.

Pages until a short page. A repeated page or a mid-way failure raises, so the task fails
and the previous published snapshot stays untouched (partial reads are never published).
"""
from __future__ import annotations

import html
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

from . import (
    MAX_CONTENT,
    MAX_POSTINGS,
    SITE_RE,
    TOTAL_FETCH_BUDGET,
    FetchResult,
    RawPosting,
    SourceError,
    clean_url,
    clip,
    get_json,
)

HOSTS = {"global": "https://api.lever.co", "eu": "https://api.eu.lever.co"}
PAGE = 100
MAX_PAGES = MAX_POSTINGS // PAGE + 1


def _content(j: dict[str, object]) -> str:
    parts = [str(j.get("description") or "")]
    lists = j.get("lists")
    for lst in lists if isinstance(lists, list) else []:
        if isinstance(lst, dict):
            parts.append(f"<h3>{html.escape(str(lst.get('text') or ''))}</h3>"
                         f"<ul>{lst.get('content') or ''}</ul>")
    parts.append(str(j.get("additional") or ""))
    return "".join(parts)


def _posting(j: object, site: str) -> RawPosting:
    if not isinstance(j, dict) or not j.get("id") or not isinstance(j.get("text"), str):
        raise SourceError("malformed", "posting without id/text")
    cats = j.get("categories") if isinstance(j.get("categories"), dict) else {}
    assert isinstance(cats, dict)
    names: list[object] = [cats.get("location")]
    all_locs = cats.get("allLocations")
    if isinstance(all_locs, list):
        names.extend(all_locs)
    locs: list[str] = []
    for n in names:
        if isinstance(n, str) and n and clip(n) not in locs and len(locs) < 20:
            locs.append(clip(n))
    created = j.get("createdAt")
    pub = (datetime.fromtimestamp(created / 1000, UTC).isoformat()
           if isinstance(created, int) and 0 < created < 4e12 else None)
    meta = {k: clip(v, 64) for k, v in (("workplace_type", j.get("workplaceType")),
                                        ("country", j.get("country")),
                                        ("team", cats.get("team"))) if isinstance(v, str) and v}
    return RawPosting(
        external_id=str(j["id"])[:64],
        url=clean_url(j.get("hostedUrl")),
        title=clip(j["text"]), employer="", locations=locs,
        content=clip(_content(j), MAX_CONTENT), is_html=True, published_at=pub, extra=meta)


def fetch(client: httpx.Client, site: str, sleep: Callable[[float], None],
          region: str = "global") -> FetchResult:
    if not SITE_RE.match(site) or region not in HOSTS:
        raise SourceError("malformed", "invalid board name or region")
    postings: list[RawPosting] = []
    seen: set[str] = set()
    budget = time.monotonic() + TOTAL_FETCH_BUDGET
    for page in range(MAX_PAGES):
        if time.monotonic() > budget:
            raise SourceError("network", "total read budget exceeded")
        data = get_json(client, f"{HOSTS[region]}/v0/postings/{site}?mode=json&limit={PAGE}"
                                f"&skip={page * PAGE}", sleep)
        if not isinstance(data, list):
            raise SourceError("malformed", "expected a list of postings")
        batch = [_posting(j, site) for j in data]
        fresh = [p for p in batch if p.external_id not in seen]
        if batch and not fresh:
            raise SourceError("malformed", "repeated page; pagination is not advancing")
        for p in fresh:
            seen.add(p.external_id)
            postings.append(p)
        if len(data) < PAGE:
            return FetchResult(postings, True)
    return FetchResult(postings, False, f"stopped at {MAX_POSTINGS} postings")
