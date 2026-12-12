"""Deterministic alias-dictionary skill extraction with requirement-level tagging.

Ceilings (documented, measured later by the extraction eval): negation and level are decided
per sentence, so one negated sentence suppresses every skill in it; short ambiguous names
(Go, R, C) are not matched; React/Spark/Rust/Git need an initial capital to avoid verbs.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

from .textproc import Section

EXTRACTOR_VERSION = "alias-v2"  # v2: "require" headings; bump on any rule/dictionary change
NEEDS_CAPITAL = {"React", "Spark", "Rust", "Git"}
LEVEL_RANK = {"required": 3, "preferred": 2, "mentioned": 1}

_NEGATED = re.compile(
    r"\b(?:not|no|never|isn'?t|aren'?t|without)\b[^.;]{0,40}?"
    r"\b(?:required|necessary|needed|expected|mandatory|essential|requirement)\b"
    r"|\bno\s+(?:prior\s+|previous\s+)?(?:\w+\s+){0,3}?(?:experience|knowledge|background)\b"
    r"|\bdo(?:es)?\s*n[o']t\s+need\b|\bno need (?:for|to)\b", re.IGNORECASE)
_PREFERRED = re.compile(
    r"\b(?:preferred|nice[- ]to[- ]have|bonus|a plus|is a plus|ideally|desirable|advantage|"
    r"would be (?:great|nice|helpful)|good to have)\b|\bplus\b", re.IGNORECASE)
_REQUIRED = re.compile(
    r"\b(?:required|requires?|must|essential|mandatory|minimum|need(?:ed)? to|"
    r"you (?:have|will have|bring)|proficien\w+|expertise)\b", re.IGNORECASE)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])")


@dataclass(frozen=True)
class Evidence:
    skill: str
    level: str  # required | preferred | mentioned | negated
    section_ordinal: int
    match_start: int
    match_end: int
    quote_start: int
    quote_end: int


@lru_cache(maxsize=1)
def dictionary() -> dict[str, dict[str, object]]:
    raw = json.loads(resources.files("jma.data").joinpath("skills.v1.json").read_text())
    return dict(raw["skills"])


@lru_cache(maxsize=1)
def _regex() -> tuple[re.Pattern[str], dict[str, str]]:
    alias_to_skill: dict[str, str] = {}
    for name, spec in dictionary().items():
        for a in spec["aliases"]:  # type: ignore[attr-defined]
            alias_to_skill[a.lower()] = name
    alts = "|".join(re.escape(a) for a in sorted(alias_to_skill, key=len, reverse=True))
    pat = re.compile(rf"(?<![A-Za-z0-9_])(?:{alts})(?![A-Za-z0-9_])", re.IGNORECASE)
    return pat, alias_to_skill


def classify_level(sentence: str, section_kind: str) -> str:
    if _NEGATED.search(sentence):
        return "negated"
    if _PREFERRED.search(sentence) or section_kind == "preferred":
        return "preferred"
    if _REQUIRED.search(sentence) or section_kind == "requirements":
        return "required"
    return "mentioned"


def _sentences(text: str, base: int) -> list[tuple[int, int]]:
    spans, start = [], 0
    for m in _SENT_SPLIT.finditer(text):
        spans.append((base + start, base + m.start()))
        start = m.end()
    spans.append((base + start, base + len(text)))
    return spans


def extract(full_text: str, sections: list[Section]) -> list[Evidence]:
    pat, alias_to_skill = _regex()
    out: list[Evidence] = []
    for sec in sections:
        # Split per line so sentences never span bullets/blocks.
        pos = sec.start
        for line in sec.text.split("\n"):
            for s0, s1 in _sentences(line, pos):
                sentence = full_text[s0:s1]
                seen: set[str] = set()
                for m in pat.finditer(sentence):
                    skill = alias_to_skill[m.group(0).lower()]
                    if skill in NEEDS_CAPITAL and not m.group(0)[0].isupper():
                        continue
                    if skill in seen:
                        continue
                    seen.add(skill)
                    out.append(Evidence(skill, classify_level(sentence, sec.kind), sec.ordinal,
                                        s0 + m.start(), s0 + m.end(), s0, s1))
            pos += len(line) + 1
    for e in out:  # span validation before acceptance
        assert full_text[e.quote_start:e.quote_end]
        assert e.quote_start <= e.match_start < e.match_end <= e.quote_end
    return out


def best_level(levels: list[str]) -> str | None:
    positive = [lv for lv in levels if lv in LEVEL_RANK]
    return max(positive, key=LEVEL_RANK.__getitem__) if positive else None
