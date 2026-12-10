"""Evidence citation parsing and numeric citation auditing."""

from __future__ import annotations

import re
from typing import Any, Iterable


_CITATION_RE = re.compile(r"\[(e[1-9]\d*)\]", re.IGNORECASE)
_NUMBER_RE = re.compile(
    r"(?<![\w.-])(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:%|％|倍|亿|万)?(?![\w.-])"
)


def citation_ids(text: str) -> list[str]:
    return list(dict.fromkeys(match.group(1).lower() for match in _CITATION_RE.finditer(text or "")))


def _looks_like_date_or_time(text: str, start: int, end: int, token: str) -> bool:
    prev = text[start - 1] if start > 0 else ""
    nxt = text[end] if end < len(text) else ""
    tail = text[end: end + 3]
    if prev in "-/.:" or nxt in "-/.:":
        return True
    if token.isdigit() and len(token) == 4 and 1900 <= int(token) <= 2100:
        if prev == "年" or "年" in tail:
            return True
    return False


def audit_report_citations(
    text: str,
    *,
    known_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Check whether numeric claims are followed/preceded by a known evidence id."""
    known = {str(item).lower() for item in (known_ids or ())}
    numbers = 0
    cited = 0
    uncited: list[str] = []
    for match in _NUMBER_RE.finditer(text or ""):
        token = match.group(0)
        if _looks_like_date_or_time(text, match.start(), match.end(), token):
            continue
        numbers += 1
        after = text[match.end(): min(len(text), match.end() + 70)]
        ids = [item.lower() for item in _CITATION_RE.findall(after)]
        valid = any(item in known for item in ids) if known else bool(ids)
        if valid:
            cited += 1
        elif len(uncited) < 5:
            snippet = re.sub(r"\s+", " ", text[max(0, match.start() - 30): match.end() + 30]).strip()
            uncited.append(snippet[:160])
    return {
        "numbers": numbers,
        "cited_numbers": cited,
        "uncited_numbers": numbers - cited,
        "coverage": (cited / numbers) if numbers else 1.0,
        "uncited_samples": uncited,
    }
