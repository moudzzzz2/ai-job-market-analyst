"""Greenhouse Job Board API: GET /v1/boards/{site}/jobs?content=true (single response)."""
from __future__ import annotations

from collections.abc import Callable

import httpx

from . import (
    MAX_CONTENT,
    MAX_POSTINGS,
    SITE_RE,
    FetchResult,
    RawPosting,
    SourceError,
    clean_url,
    clip,
    get_json,
)

HOST = "https://boards-api.greenhouse.io"


def fetch(client: httpx.Client, site: str, sleep: Callable[[float], None],
          region: str = "global") -> FetchResult:
    if not SITE_RE.match(site):
        raise SourceError("malformed", "invalid board name")
    data = get_json(client, f"{HOST}/v1/boards/{site}/jobs?content=true", sleep)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise SourceError("malformed", "missing jobs list")
    postings: list[RawPosting] = []
    seen: set[str] = set()
    jobs = data["jobs"]
    truncated = len(jobs) > MAX_POSTINGS
    for j in jobs[:MAX_POSTINGS]:
        if not isinstance(j, dict) or "id" not in j or not isinstance(j.get("title"), str):
            raise SourceError("malformed", "job without id/title")
        ext = str(j["id"])[:64]
        if ext in seen:  # repeated record in one read: keep the first
            continue
        seen.add(ext)
        locs: list[str] = []
        loc = j.get("location")
        if isinstance(loc, dict) and loc.get("name"):
            locs.append(clip(loc["name"]))
        offices = j.get("offices")
        for o in offices if isinstance(offices, list) else []:
            n = (o.get("location") or o.get("name")) if isinstance(o, dict) else None
            if n and clip(n) not in locs and len(locs) < 20:
                locs.append(clip(n))
        pub = j.get("first_published")
        postings.append(RawPosting(
            external_id=ext,
            url=clean_url(j.get("absolute_url")),
            title=clip(j["title"]),
            employer=clip(j.get("company_name")),
            locations=locs,
            content=clip(j.get("content"), MAX_CONTENT),
            is_html=True,
            published_at=pub if isinstance(pub, str) else None,
            extra={"requisition_id": clip(j.get("requisition_id"), 64)}
            if j.get("requisition_id") else {},
        ))
    meta = data.get("meta")
    total = meta.get("total") if isinstance(meta, dict) else None
    if truncated:
        return FetchResult(postings, False, f"board has {len(jobs)} jobs; capped at {MAX_POSTINGS}")
    if not isinstance(total, int):  # cannot prove the read is complete: never infer closures
        return FetchResult(postings, False, "provider gave no meta.total")
    complete = total == len(jobs)
    return FetchResult(postings, complete,
                       None if complete else f"meta.total={total} but {len(jobs)} jobs")


def fetch_for(provider: str) -> Callable[..., FetchResult]:
    if provider == "greenhouse":
        return fetch
    raise SourceError("unsupported", f"{provider} connector not available yet")
