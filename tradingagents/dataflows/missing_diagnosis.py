"""Diagnose one tool result into missing-field states.

Pure text processing; separated from the missing-data task index/retry store so
that the storage module stays focused on persistence.
"""

from __future__ import annotations

import re
from typing import Any

from tradingagents.dataflows.data_quality import (
    ERROR_PREFIX_RE as _ERROR_PREFIX_RE,
    EXPLICIT_MISSING_RE as _EXPLICIT_MISSING_RE,
    FAILURE_PATTERNS as _FAILURE_PATTERNS,
)
from tradingagents.dataflows.evidence import parse_metadata
from tradingagents.dataflows.field_parsers import parse_tool_fields


def _text_preview(text: str, limit: int = 500) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _diagnose_result(
    content: Any,
    *,
    status: str = "success",
    tool_name: str = "",
) -> dict[str, Any] | None:
    text = "" if content is None else str(content)
    dedicated = parse_tool_fields(tool_name, text, status=status)
    markers = sorted({m.strip() for m in _EXPLICIT_MISSING_RE.findall(text) if m.strip()})
    markers.extend(
        item
        for item in dedicated.get("missing_items", [])
        if item and item not in markers
    )
    stripped = text.strip()
    # A successful tool may return a news article whose title starts with
    # ``Error``.  Treat that prefix as a failure only for short, structured
    # error responses; actual ToolMessage errors are covered by ``status`` and
    # the more specific patterns below.
    error_prefix = bool(
        stripped
        and len(stripped) <= 200
        and _ERROR_PREFIX_RE.search(stripped)
    )
    failed = (
        status == "error"
        or error_prefix
        or dedicated.get("failed", False)
        or any(pattern.search(text) for pattern in _FAILURE_PATTERNS)
    )

    dedicated_missing = [
        state
        for state in dedicated.get("field_states", [])
        if isinstance(state, dict) and state.get("state") == "missing"
    ]
    if not markers and not failed and not dedicated_missing:
        return None

    if not markers and failed:
        markers = ["接口返回失败或空数据"]

    severity = "failed" if failed and not _EXPLICIT_MISSING_RE.search(text) else "partial"
    metadata = parse_metadata(text, status=status, tool_name=tool_name)
    field_states = []
    seen_fields: set[str] = set()
    for state in metadata.get("field_states", []):
        if not isinstance(state, dict):
            continue
        field = str(state.get("field", "")).strip()
        if not field or field in seen_fields:
            continue
        seen_fields.add(field)
        retryable = state.get("retryable")
        if retryable is None:
            retryable = severity == "failed"
        field_states.append(
            {
                "field": field,
                "state": str(state.get("state", "missing")),
                "severity": severity,
                "retryable": bool(retryable),
                "reason": state.get("reason") or _text_preview(text, limit=160),
            }
        )
    for item in markers:
        if item in seen_fields:
            continue
        seen_fields.add(item)
        field_states.append(
            {
                "field": item,
                "state": "missing",
                "severity": severity,
                "retryable": severity == "failed",
                "reason": _text_preview(text, limit=160),
            }
        )
    return {
        "severity": severity,
        "missing_items": sorted(set(markers) | set(metadata.get("missing_items", []))),
        "field_states": field_states,
        "source": metadata.get("source", ""),
        "as_of": metadata.get("as_of", ""),
        "revision": metadata.get("revision"),
        "fallback": metadata.get("fallback", ""),
        "message": _text_preview(text) or "工具调用没有返回可用内容",
    }
