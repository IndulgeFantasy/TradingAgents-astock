"""Deterministic parser/auditor for the analyst structured-summary envelope.

Each analyst report ends with::

    <!-- analyst_summary -->
    ```json
    {"stance_20d": "...", "stance_60d": "...", "view": "...",
     "confidence": 0.6, "key_evidence_ids": ["e1"], "key_risks": ["..."],
     "invalidation_conditions": ["..."]}
    ```

The prose report stays the primary artifact; this envelope only gives the
Quality Gate and downstream agents a stable, machine-readable summary.  A
missing or malformed envelope is treated as "not provided" (never fatal).
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

SUMMARY_MARKER = "<!-- analyst_summary -->"

_STANCE_MAP = {
    "bullish": "bullish",
    "bull": "bullish",
    "long": "bullish",
    "看多": "bullish",
    "偏多": "bullish",
    "多": "bullish",
    "neutral": "neutral",
    "flat": "neutral",
    "sideways": "neutral",
    "中性": "neutral",
    "震荡": "neutral",
    "bearish": "bearish",
    "bear": "bearish",
    "short": "bearish",
    "看空": "bearish",
    "偏空": "bearish",
    "空": "bearish",
}
_VIEW_MAP = {
    "absolute": "absolute",
    "abs": "absolute",
    "绝对": "absolute",
    "relative": "relative",
    "rel": "relative",
    "相对": "relative",
    "mixed": "mixed",
    "both": "mixed",
    "混合": "mixed",
    "兼顾": "mixed",
}
_JSON_DECODER = json.JSONDecoder()


def _normalize_stance(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip().lower()
    if key in _STANCE_MAP:
        return _STANCE_MAP[key]
    for token, canonical in _STANCE_MAP.items():
        if token and token in key:
            return canonical
    return None


def _normalize_view(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip().lower()
    if key in _VIEW_MAP:
        return _VIEW_MAP[key]
    for token, canonical in _VIEW_MAP.items():
        if token and token in key:
            return canonical
    return None


def _normalize_confidence(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace("%", "")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    if 1.0 < number <= 100.0:
        number = number / 100.0
    if number < 0.0 or number > 1.0:
        return None
    return round(number, 3)


def _normalize_string_list(value: Any, *, max_items: int = 5, max_len: int = 300) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = re.sub(r"\s+", " ", str(item or "")).strip()
        if not text:
            continue
        text = text[:max_len]
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_items:
            break
    return out


def _normalize_evidence_ids(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        raw = str(item or "").strip().strip("[]")
        match = re.search(r"e\d+", raw, re.IGNORECASE)
        if not match:
            continue
        evidence_id = match.group(0).lower()
        if evidence_id in seen:
            continue
        seen.add(evidence_id)
        out.append(evidence_id)
        if len(out) >= 12:
            break
    return out


def parse_analyst_summary(report_text: Any) -> dict[str, Any] | None:
    """Return the normalized summary dict, or ``None`` if absent/invalid."""
    raw = str(report_text or "")
    if not raw.strip():
        return None
    marker_pos = raw.rfind(SUMMARY_MARKER)
    if marker_pos < 0:
        return None
    tail = raw[marker_pos + len(SUMMARY_MARKER):]
    payload: Any = None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", tail, re.DOTALL)
    if fenced:
        try:
            payload = json.loads(fenced.group(1))
        except (ValueError, TypeError):
            payload = None
    if payload is None:
        start = tail.find("{")
        if start >= 0:
            try:
                payload, _ = _JSON_DECODER.raw_decode(tail[start:])
            except ValueError:
                payload = None
    if not isinstance(payload, Mapping):
        return None
    return {
        "stance_20d": _normalize_stance(payload.get("stance_20d")),
        "stance_60d": _normalize_stance(payload.get("stance_60d")),
        "view": _normalize_view(payload.get("view")),
        "confidence": _normalize_confidence(payload.get("confidence")),
        "key_evidence_ids": _normalize_evidence_ids(payload.get("key_evidence_ids")),
        "key_risks": _normalize_string_list(payload.get("key_risks")),
        "invalidation_conditions": _normalize_string_list(
            payload.get("invalidation_conditions")
        ),
    }


def audit_summary_evidence(
    summary: Mapping[str, Any] | None,
    known_ids: set[str] | list[str] | tuple[str, ...],
) -> list[str]:
    """Return cited evidence ids in ``summary`` missing from the ledger."""
    if not summary:
        return []
    known = {str(item).strip().lower() for item in (known_ids or ()) if str(item).strip()}
    cited = [str(item).lower() for item in (summary.get("key_evidence_ids") or [])]
    return [item for item in cited if item not in known]


def format_summary_line(summary: Mapping[str, Any] | None) -> str:
    """Render a parsed summary as one compact line (for digest/prompt context)."""
    if not summary:
        return ""
    parts: list[str] = []
    stances = []
    if summary.get("stance_20d"):
        stances.append(f"20d={summary['stance_20d']}")
    if summary.get("stance_60d"):
        stances.append(f"60d={summary['stance_60d']}")
    if stances:
        parts.append("观点: " + " / ".join(stances))
    if summary.get("view"):
        parts.append(f"视角={summary['view']}")
    confidence = summary.get("confidence")
    if isinstance(confidence, (int, float)):
        parts.append(f"置信度={confidence:.2f}")
    evidence = summary.get("key_evidence_ids") or []
    if evidence:
        parts.append("证据=" + ", ".join(f"[{item}]" for item in evidence))
    risks = summary.get("key_risks") or []
    if risks:
        parts.append("风险=" + "；".join(risks[:3]))
    invalidation = summary.get("invalidation_conditions") or []
    if invalidation:
        parts.append("失效条件=" + "；".join(invalidation[:3]))
    return " | ".join(parts)


__all__ = [
    "SUMMARY_MARKER",
    "audit_summary_evidence",
    "format_summary_line",
    "parse_analyst_summary",
]
