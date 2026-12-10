"""Shared helpers for tool-specific field parsers."""

from __future__ import annotations

import re
from typing import Any


_MISSING_VALUES = {
    "",
    "--",
    "-",
    "—",
    "–",
    "n/a",
    "na",
    "none",
    "null",
    "nan",
    "暂无",
    "缺失",
    "未披露",
    "无数据",
}

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

def _is_missing(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return text in _MISSING_VALUES

def _state(
    field: str,
    state: str,
    reason: str,
    retryable: bool,
) -> dict[str, Any]:
    return {
        "field": field,
        "state": state,
        "reason": reason,
        "retryable": bool(retryable),
    }

def _result(
    *,
    source: str = "",
    as_of: str = "",
    revision: str | None = None,
    fallback: str = "",
    states: list[dict[str, Any]] | None = None,
    failed: bool = False,
) -> dict[str, Any]:
    states = states or []
    return {
        "source": source,
        "as_of": as_of,
        "revision": revision,
        "fallback": fallback,
        "field_states": states,
        "missing_items": [
            state["field"] for state in states if state.get("state") == "missing"
        ],
        "failed": failed,
    }

def _first_date(text: str) -> str:
    match = _DATE_RE.search(text)
    return match.group(1) if match else ""

def _source_line(text: str) -> str:
    match = re.search(
        r"(?:数据源|来源|source)\s*[:：]\s*([^\n\r]{1,200})",
        text,
        re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""

def _as_of_line(text: str) -> str:
    patterns = (
        r"(?:数据日期|分析日|截至|报告期|as\s+of)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})",
        r"(?:Data retrieved on|Retrieved)\s*[:：]\s*(\d{4}-\d{2}-\d{2})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return ""

def _revision_line(text: str) -> str | None:
    lowered = text.lower()
    if any(word in text for word in ("业绩快报", "业绩预告", "预估", "预披露")):
        return "provisional"
    if "preliminary" in lowered or "provisional" in lowered:
        return "provisional"
    if "最终" in text or re.search(r"\bfinal\b", lowered):
        return "final"
    return None

def _is_failure(text: str, status: str) -> bool:
    if status == "error":
        return True
    return bool(
        re.search(
            r"(查询失败|获取异常|获取失败|接口返回失败|数据源不可用|"
            r"Error (?:retrieving|fetching)|No .+? data found)",
            text,
            re.IGNORECASE,
        )
    )


__all__ = [
    "_MISSING_VALUES",
    "_DATE_RE",
    "_is_missing",
    "_state",
    "_result",
    "_first_date",
    "_source_line",
    "_as_of_line",
    "_revision_line",
    "_is_failure",
]
