"""HTML/plain text -> normalized text + section map.

Offset convention (used everywhere, documented in README): offsets are Unicode code-point
indexes into the stored NFC-normalized `text`, half-open [start, end). Python `str` slicing
matches; the browser must not slice by UTF-16 units, so the API ships pre-split segments.
"""
from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "br", "tr", "section", "article", "table"}
BOLD_TAGS = {"strong", "b"}


@dataclass
class Block:
    kind: str  # "h" | "p" | "li"
    text: str
    start: int = 0
    end: int = 0


@dataclass
class Section:
    ordinal: int
    heading: str
    kind: str  # requirements | preferred | responsibilities | other
    start: int
    end: int
    text: str


def _clean(s: str) -> str:
    s = unicodedata.normalize("NFC", s.replace("\xa0", " "))
    return re.sub(r"[ \t\r\f\v]+", " ", s).strip()


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str, bool]] = []
        self._buf: list[str] = []
        self._kind = "p"
        self._bold = 0
        self._bold_chars = 0
        self._skip = 0

    def _flush(self) -> None:
        text = _clean("".join(self._buf).replace("\n", " "))
        if text:
            bold_only = self._bold_chars >= len(text.replace(" ", "")) > 0
            self.blocks.append((self._kind, text, bold_only))
        self._buf, self._kind, self._bold_chars = [], "p", 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in HEADING_TAGS:
            self._flush()
            self._kind = "h"
        elif tag in BLOCK_TAGS:
            self._flush()
            if tag == "li":
                self._kind = "li"
        elif tag in BOLD_TAGS:
            self._bold += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in HEADING_TAGS or tag in BLOCK_TAGS:
            self._flush()
        elif tag in BOLD_TAGS:
            self._bold = max(0, self._bold - 1)

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self._buf.append(data)
        if self._bold:
            self._bold_chars += len(data.replace(" ", "").replace("\n", ""))


_HEAD_PREFERRED = re.compile(r"nice to have|preferred|bonus|desirable|good to have|\bplus\b", re.IGNORECASE)
_HEAD_REQ = re.compile(
    r"\brequire|qualification|looking for|you.?ll bring|who you are|must have|you have|"
    r"what you.?ll need|need to have|skills you.?ll need|"
    r"about you|skills|experience|what you bring", re.IGNORECASE)
_HEAD_RESP = re.compile(
    r"responsibilit|what you.?ll do|what you will do|the role|your role|day.to.day|"
    r"what you.?ll be doing|you will", re.IGNORECASE)


def classify_heading(heading: str) -> str:
    if _HEAD_PREFERRED.search(heading):
        return "preferred"
    if _HEAD_REQ.search(heading):
        return "requirements"
    if _HEAD_RESP.search(heading):
        return "responsibilities"
    return "other"


def _plain_blocks(text: str) -> list[tuple[str, str, bool]]:
    out = []
    for line in text.splitlines():
        line = _clean(line)
        if not line:
            continue
        bullet = re.match(r"^[-*•]\s+", line)
        is_head = not bullet and len(line) <= 70 and not line.endswith(".") and (
            line.endswith(":") or (len(line.split()) <= 4 and classify_heading(line) != "other"))
        out.append(("h" if is_head else "li" if bullet else "p",
                    line[bullet.end():] if bullet else line.rstrip(":") if is_head else line,
                    False))
    return out


def to_blocks(raw: str, is_html: bool) -> list[Block]:
    if is_html:
        if "&lt;" in raw[:4000] and "<p" not in raw[:4000]:
            raw = html.unescape(raw)  # Greenhouse ships entity-escaped HTML
        p = _Parser()
        p.feed(raw)
        p._flush()
        parsed = p.blocks
    else:
        parsed = _plain_blocks(raw)
    blocks: list[Block] = []
    pos = 0
    for kind, text, bold_only in parsed:
        if kind == "p" and bold_only and len(text) <= 80:
            kind = "h"
        if kind == "h":
            text = text.rstrip(":").strip()
        blocks.append(Block(kind, text, pos, pos + len(text)))
        pos += len(text) + 1  # joined with "\n"
    return blocks


def build(raw: str, is_html: bool) -> tuple[str, list[Block], list[Section]]:
    blocks = to_blocks(raw, is_html)
    text = "\n".join(b.text for b in blocks)
    sections: list[Section] = []
    heading, kind, first, last = "Overview", "other", None, None

    def close() -> None:
        if first is not None and last is not None:
            sections.append(Section(len(sections), heading, kind, first, last,
                                    text[first:last]))

    for b in blocks:
        if b.kind == "h":
            close()
            heading, kind, first, last = b.text, classify_heading(b.text), None, None
        else:
            first = b.start if first is None else first
            last = b.end
    close()
    return text, blocks, sections
