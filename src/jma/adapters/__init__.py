"""Provider adapters. Requests are built only from adapter-controlled HTTPS hosts."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

SITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_BYTES = 25 * 1024 * 1024  # real boards reach ~10 MB+ (Anthropic, 718 jobs); do not lower
TOTAL_DEADLINE = 60.0  # wall-clock cap across reads and retries
MAX_POSTINGS = 5000
MAX_CONTENT = 200_000
MAX_FIELD = 300
TOTAL_FETCH_BUDGET = 300.0  # seconds across all pages of one board read
ID_PARAMS = {"gh_jid", "jid", "job_id", "jobid", "id", "req", "reqid", "requisition"}
RETRY_AFTER_CAP = 60.0
MAX_ATTEMPTS = 3


class SourceError(Exception):
    """kind: throttled | http | malformed | too_large | network | unsupported"""

    def __init__(self, kind: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class RawPosting:
    external_id: str
    url: str
    title: str
    employer: str
    locations: list[str]
    content: str  # raw description (HTML or plain)
    is_html: bool
    published_at: str | None = None
    extra: dict[str, str] = field(default_factory=dict)


@dataclass
class FetchResult:
    postings: list[RawPosting]
    complete: bool  # False => never infer closures from this read
    note: str | None = None


def get_json(client: httpx.Client, url: str, sleep: Callable[[float], None]) -> object:
    """GET with deadline (client timeout), size cap, no redirects, bounded backoff."""
    last: SourceError | None = None
    deadline = time.monotonic() + TOTAL_DEADLINE
    for attempt in range(MAX_ATTEMPTS):
        if time.monotonic() > deadline:
            raise SourceError("network", "deadline exceeded")
        try:
            with client.stream("GET", url, headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as r:
                if r.status_code in (429, 503) or r.status_code >= 500:
                    ra = _retry_after(r.headers.get("retry-after"))
                    last = SourceError("throttled" if r.status_code == 429 else "http",
                                       f"HTTP {r.status_code}", ra)
                elif 300 <= r.status_code < 400:
                    raise SourceError("http", f"unexpected redirect (HTTP {r.status_code})")
                elif r.status_code >= 400:
                    raise SourceError("http", f"HTTP {r.status_code}")
                else:
                    return _read_json(r, deadline)
        except httpx.TimeoutException:
            last = SourceError("network", "timeout")
        except httpx.HTTPError as e:
            last = SourceError("network", type(e).__name__)
        if attempt < MAX_ATTEMPTS - 1 and last is not None:
            delay = last.retry_after if last.retry_after is not None else 0.5 * 2 ** attempt
            sleep(min(delay, RETRY_AFTER_CAP))
            deadline += min(delay, RETRY_AFTER_CAP)  # waiting out a requested delay is not slowness
    assert last is not None
    raise last


def _retry_after(v: str | None) -> float | None:
    try:
        return max(0.0, float(v)) if v is not None else None
    except ValueError:
        return None


def _read_json(r: httpx.Response, deadline: float) -> object:
    declared = r.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        raise SourceError("too_large", "response exceeds size limit")
    buf = bytearray()
    for chunk in r.iter_bytes():
        buf += chunk
        if time.monotonic() > deadline:
            raise SourceError("network", "deadline exceeded")
        if len(buf) > MAX_BYTES:
            raise SourceError("too_large", "response exceeds size limit")
    try:
        import json
        return json.loads(bytes(buf))
    except (ValueError, RecursionError) as e:
        raise SourceError("malformed", "response is not valid JSON") from e


_GH_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io",
             "boards-api.greenhouse.io"}


def parse_board_url(url: str) -> tuple[str, str, str]:
    """Public careers/board URL -> (provider, site, region). Raises ValueError (user message)."""
    u = urlparse(url.strip())
    if u.scheme != "https" or not u.hostname:
        raise ValueError("Paste a public https careers-board link")
    host = u.hostname.lower()
    parts = [p for p in u.path.split("/") if p]
    site: str | None = None
    provider: str | None = None
    region = "global"
    if host in _GH_HOSTS:
        provider = "greenhouse"
        if host == "boards-api.greenhouse.io":
            site = parts[2] if len(parts) >= 3 and parts[:2] == ["v1", "boards"] else None
        else:
            site = parts[0] if parts else None
    elif host in ("jobs.lever.co", "jobs.eu.lever.co"):
        provider, site = "lever", parts[0] if parts else None
        region = "eu" if host == "jobs.eu.lever.co" else "global"
    elif host == "jobs.ashbyhq.com":
        provider, site = "ashby", parts[0] if parts else None
    if provider is None:
        raise ValueError("Unsupported link. Supported: Greenhouse, Lever and Ashby boards; "
                         "use manual import for other careers sites")
    if not site or not SITE_RE.match(site):
        raise ValueError("Could not find the board name in that link")
    return provider, site.lower(), region


def clean_url(u: object, _allowed: tuple[str, ...] = ()) -> str:
    """Keep the employer's original link only if it is a plain https URL; else store nothing.
    Employer-hosted careers pages are legitimate, so the host is not restricted; rendering
    adds rel=noopener and the CSP blocks script schemes."""
    if not isinstance(u, str) or len(u) > 500:
        return ""
    p = urlparse(u)
    return u if p.scheme == "https" and p.hostname and not p.username and not p.password else ""


def clip(v: object, n: int = MAX_FIELD) -> str:
    return v[:n] if isinstance(v, str) else ""


def canonical_url(u: str | None) -> str | None:
    """Stable form for matching the same posting across sources: https, lowercase host,
    no query/fragment/trailing slash."""
    if not u:
        return None
    p = urlparse(u.strip())
    if not p.hostname:
        return None
    # Employer-hosted pages often identify the job only by a query id (e.g. ?gh_jid=123).
    keep = sorted(q for q in p.query.split("&") if q.split("=")[0].lower() in ID_PARAMS)
    return f"https://{p.hostname.lower()}{p.path.rstrip('/')}" + (f"?{'&'.join(keep)}" if keep else "")
