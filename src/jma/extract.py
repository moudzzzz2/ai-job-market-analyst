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

EXTRACTOR_VERSION = "alias-v3"  # v3: soft negation, "beyond X", company sections; bump on any rule change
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
# "Helpful, but not required" / "a plus, not a requirement" soften a skill; they do not exclude it.
_SOFT = re.compile(r"\b(?:helpful|preferred|plus|bonus|nice[- ]to[- ]have|desirable|beneficial|welcome"
                   r"|advantage)\b", re.IGNORECASE)
# "beyond basic prompt engineering" names the skill only to say the role needs more than it.
_BEYOND = re.compile(r"\bbeyond\s+(?:(?:just|basic|simple|mere|the)\s+)*(?:[\w+#./-]+\s*(?:,|\band\b|\bor\b)\s*)*$",
                     re.IGNORECASE)
# Company boilerplate ("About Databricks", "About Us", "Who we are") describes the employer, not the role.
_COMPANY_HEAD = re.compile(
    r"^(?:about\s+us|about\s+the\s+company|who\s+we\s+are"
    r"|about\s+(?!the\b|this\b|you|your|role\b|team\b|job\b|what\b|our\b|how\b)(?-i:[A-Z])[\w.&-]*(?:\s+[\w.&-]+){0,2})\s*:?$",
    re.IGNORECASE)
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


def _soft_negation(sentence: str, neg: re.Match[str], at: int | None) -> bool:
    """True when a negation only softens the skill at `at` ("X is helpful, but not required")."""
    soft = [m for m in _SOFT.finditer(sentence[:neg.start()])]
    if not soft:
        return False
    sm = soft[-1]
    if at is None or at < sm.start():
        return True  # the skill precedes the soft word: it is the soft clause's subject
    if at < neg.start():  # skill sits between the soft word and the negation: same clause only
        return not re.search(r"[;,]", sentence[sm.end():at])
    return ";" not in sentence[sm.end():neg.start()]


def classify_level(sentence: str, section_kind: str, at: int | None = None) -> str:
    neg = _NEGATED.search(sentence)
    if neg:
        return "preferred" if _soft_negation(sentence, neg, at) else "negated"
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
        if _COMPANY_HEAD.match(sec.heading.strip()):
            continue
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
                    if skill in seen or _BEYOND.search(sentence[:m.start()]):
                        continue
                    seen.add(skill)
                    out.append(Evidence(skill, classify_level(sentence, sec.kind, m.start()), sec.ordinal,
                                        s0 + m.start(), s0 + m.end(), s0, s1))
            pos += len(line) + 1
    for e in out:  # span validation before acceptance
        assert full_text[e.quote_start:e.quote_end]
        assert e.quote_start <= e.match_start < e.match_end <= e.quote_end
    return out


def best_level(levels: list[str]) -> str | None:
    positive = [lv for lv in levels if lv in LEVEL_RANK]
    return max(positive, key=LEVEL_RANK.__getitem__) if positive else None
