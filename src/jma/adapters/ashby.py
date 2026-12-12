"""Ashby public job board: GET /posting-api/job-board/{site} (single response)."""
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

HOST = "https://api.ashbyhq.com"


def fetch(client: httpx.Client, site: str, sleep: Callable[[float], None],
          region: str = "global") -> FetchResult:
    if not SITE_RE.match(site):
        raise SourceError("malformed", "invalid board name")
    data = get_json(client, f"{HOST}/posting-api/job-board/{site}?includeCompensation=false", sleep)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise SourceError("malformed", "missing jobs list")
    jobs = data["jobs"]
    postings: list[RawPosting] = []
    seen: set[str] = set()
    for j in jobs[:MAX_POSTINGS]:
        if not isinstance(j, dict) or not j.get("id") or not isinstance(j.get("title"), str):
            raise SourceError("malformed", "job without id/title")
        if j.get("isListed") is False:  # unlisted postings are not public openings
            continue
        ext = str(j["id"])[:64]
        if ext in seen:
            continue
        seen.add(ext)
        names: list[object] = [j.get("location")]
        sec = j.get("secondaryLocations")
        if isinstance(sec, list):
            names.extend(s.get("location") if isinstance(s, dict) else s for s in sec)
        locs: list[str] = []
        for n in names:
            if isinstance(n, str) and n and clip(n) not in locs and len(locs) < 20:
                locs.append(clip(n))
        addr = j.get("address")
        postal = addr.get("postalAddress") if isinstance(addr, dict) else None
        country = postal.get("addressCountry") if isinstance(postal, dict) else None
        pub = j.get("publishedAt")
        meta = {k: clip(v, 64) for k, v in (
            ("workplace_type", j.get("workplaceType")), ("country_name", country),
            ("department", j.get("department")), ("team", j.get("team")),
            ("is_remote", "true" if j.get("isRemote") is True else None))
            if isinstance(v, str) and v}
        text = j.get("descriptionHtml")
        postings.append(RawPosting(
            external_id=ext, url=clean_url(j.get("jobUrl")),
            title=clip(j["title"]), employer="", locations=locs,
            content=clip(text if isinstance(text, str) else j.get("descriptionPlain"), MAX_CONTENT),
            is_html=isinstance(text, str), published_at=pub if isinstance(pub, str) else None,
            extra=meta))
    if len(jobs) > MAX_POSTINGS:
        return FetchResult(postings, False, f"board has {len(jobs)} jobs; capped at {MAX_POSTINGS}")
    return FetchResult(postings, True)
