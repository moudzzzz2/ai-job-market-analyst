"""Location normalization: free-text location strings to countries and remote eligibility.

Ceilings (measured by the extraction/geo evals, not assumed): a small versioned dictionary of
countries, major cities and US states; 2-letter tokens that are both a US state and a country
code (CA, DE, IN ...) are ignored unless a city or country name confirms them; regions such as
EMEA or APAC are never expanded into countries.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

# row kinds: physical country | remote within a country | remote anywhere | remote, eligibility
# not stated | unparseable
PHYSICAL, REMOTE_COUNTRY, REMOTE_WORLDWIDE, REMOTE_UNKNOWN, UNKNOWN = (
    "physical", "remote_country", "remote_worldwide", "remote_unknown", "unknown")

_REMOTE = re.compile(r"\bremote(?:ly)?\b|work from home|\bwfh\b|\bdistributed\b|\bhome[- ]based\b", re.IGNORECASE)
_WORLDWIDE = re.compile(r"\bworldwide\b|\banywhere\b|\bglobal(?:ly)?\b|\bany location\b", re.IGNORECASE)
_HYBRID = re.compile(r"\bhybrid\b", re.IGNORECASE)
_ONSITE = re.compile(r"\bon[- ]?site\b|\bin[- ]office\b", re.IGNORECASE)
_SPLIT = re.compile(r"\s*[;|]\s*")
_OR = re.compile(r"\s+or\s+", re.IGNORECASE)
_TOKEN2 = re.compile(r"(?<![A-Za-z])([A-Z]{2})(?![A-Za-z])")


@dataclass(frozen=True)
class Loc:
    raw: str
    kind: str
    country: str | None = None


@lru_cache(maxsize=1)
def data() -> dict[str, Any]:
    d: dict[str, Any] = json.loads(resources.files("jma.data").joinpath("geo.v1.json").read_text())
    return d


def version() -> str:
    return str(data()["version"])


def presets() -> dict[str, dict[str, Any]]:
    p: dict[str, dict[str, Any]] = data()["presets"]
    return p


def country_codes() -> set[str]:
    return set(data()["countries"].keys())


@lru_cache(maxsize=1)
def _names() -> tuple[re.Pattern[str], dict[str, str]]:
    m: dict[str, str] = {}
    for code, names in data()["countries"].items():
        for n in names:
            m[n.lower()] = code
    for code, names in data()["cities"].items():
        for n in names:
            m[n.lower()] = code
    for code, name in data()["us_states"].items():
        m[name.lower()] = "US"
    m.pop("new york state", None)
    alts = "|".join(re.escape(n) for n in sorted(m, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z]){alts}(?![A-Za-z])", re.IGNORECASE), m


@lru_cache(maxsize=1)
def _regions() -> re.Pattern[str]:
    alts = "|".join(re.escape(r) for r in data()["regions"])
    return re.compile(rf"(?<![A-Za-z])(?:{alts})(?![A-Za-z])", re.IGNORECASE)


def country_from_name(name: str) -> str | None:
    """'United Arab Emirates' or 'AE' to an ISO code; None when unknown."""
    n = name.strip()
    if n.upper() in country_codes():
        return n.upper()
    return _names()[1].get(n.lower())


def _countries_in(seg: str) -> list[str]:
    found: list[tuple[int, str]] = []
    rx, m = _names()
    for hit in rx.finditer(seg):
        found.append((hit.start(), m[hit.group(0).lower()]))
    states = data()["us_states"]
    codes = country_codes()
    for hit in _TOKEN2.finditer(seg):
        tok = hit.group(1)
        in_state, in_country = tok in states, tok in codes or tok == "UK"
        if in_state and in_country:
            continue  # ambiguous (CA, DE, IN ...): needs a name to confirm
        if in_state:
            found.append((hit.start(), "US"))
        elif tok == "UK":
            found.append((hit.start(), "GB"))
        elif in_country:
            found.append((hit.start(), tok))
    out: list[str] = []
    for _, c in sorted(found):
        if c not in out:
            out.append(c)
    return out


def parse_locations(locations: list[str], meta: dict[str, str] | None = None) -> list[Loc]:
    """Pure function: location strings (+ provider metadata) to normalized rows."""
    meta = meta or {}
    rows: list[Loc] = []
    for raw in locations:
        segs: list[str] = []
        for part in (s for s in _SPLIT.split(raw) if s.strip()):
            # "Remote - US or Canada" is one remote place with two eligible countries
            segs.extend([part] if _REMOTE.search(part) else _OR.split(part))
        for seg in (s for s in segs if s.strip()):
            countries = _countries_in(seg)
            if _REMOTE.search(seg):
                if _WORLDWIDE.search(seg) and not countries:
                    rows.append(Loc(seg, REMOTE_WORLDWIDE))
                elif countries:
                    rows.extend(Loc(seg, REMOTE_COUNTRY, c) for c in countries)
                else:
                    rows.append(Loc(seg, REMOTE_UNKNOWN))
            elif countries:
                rows.extend(Loc(seg, PHYSICAL, c) for c in countries)
            else:
                rows.append(Loc(seg, UNKNOWN))
    if not any(r.country or r.kind == REMOTE_WORLDWIDE for r in rows):
        c = country_from_name(meta.get("country") or meta.get("country_name") or "")
        if c:  # provider-declared country fills a gap only; it never overrides stated text
            remote = (meta.get("workplace_type") or "").lower() == "remote" or any(
                r.kind == REMOTE_UNKNOWN for r in rows)
            rows = [r for r in rows if r.kind not in (UNKNOWN, REMOTE_UNKNOWN)]
            rows.append(Loc("(provider country)", REMOTE_COUNTRY if remote else PHYSICAL, c))
    if not rows:
        rows.append(Loc("", UNKNOWN))
    seen: set[tuple[str, str | None]] = set()
    unique: list[Loc] = []
    for r in rows:
        if (r.kind, r.country) not in seen:
            seen.add((r.kind, r.country))
            unique.append(r)
    return unique


def arrangement(locations: list[str], meta: dict[str, str] | None = None) -> str:
    """onsite | hybrid | remote | unknown, from provider metadata first, then location text."""
    w = ((meta or {}).get("workplace_type") or "").lower().replace("-", "").replace(" ", "")
    if w in ("onsite", "hybrid", "remote"):
        return w
    blob = " ".join(locations)
    if _HYBRID.search(blob):
        return "hybrid"
    if _REMOTE.search(blob):
        return "remote"
    return "onsite" if _ONSITE.search(blob) else "unknown"


def region_only(text: str) -> bool:
    return bool(_regions().search(text))
