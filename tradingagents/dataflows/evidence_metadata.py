"""Generic evidence metadata: source/as_of and table-empty field states."""

from __future__ import annotations

import re
from typing import Any

from tradingagents.contracts.tools import Provenance, ToolResult
from tradingagents.dataflows.data_quality import EXPLICIT_MISSING_RE
from tradingagents.dataflows.field_parsers import parse_tool_fields


_SOURCE_RE = re.compile(r"(?:数据源|来源|source)\s*[:：]\s*([^\n\r]{1,200})", re.IGNORECASE)
_AS_OF_RE = re.compile(
    r"(?:分析日|数据日期|截至|报告期|as\s+of|date)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_REVISION_RE = re.compile(r"(最终|final|预估|preliminary|provisional)", re.IGNORECASE)
_SOURCE_LEVEL_RE = re.compile(
    r"(?:来源层级|source_level)\s*[:：]\s*(primary|media_report|secondary)",
    re.IGNORECASE,
)
_SOURCE_STATUS_RE = re.compile(
    r"(?:来源状态|source_status|状态|status)\s*[:：]\s*"
    r"(ok|empty|unavailable|invalid|error|partial|scrape_failed)",
    re.IGNORECASE,
)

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
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_FIELD_LINE_RE = re.compile(
    r"^\s*[-*]?\s*([^:：|\n]{1,40}?)\s*[:：]\s*"
    r"(--|—|–|-|n/a|na|none|null|nan|暂无|缺失|未披露|无数据)\s*$",
    re.IGNORECASE,
)
_TABLE_HEADER_WORDS = {
    "字段",
    "项目",
    "指标",
    "名称",
    "field",
    "item",
    "metric",
    "name",
}


def _is_missing_value(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return text in _MISSING_VALUES or text.startswith("数据缺失")


def _field_states_from_text(
    text: str, *, status: str, include_tables: bool = True
) -> list[dict[str, Any]]:
    """Extract field-level missing states from explicit markers and tables."""
    states: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(field: str, reason: str) -> None:
        field = str(field).strip().strip("*` ")
        if not field or field.lower() in _TABLE_HEADER_WORDS or field in seen:
            return
        seen.add(field)
        states.append(
            {
                "field": field,
                "state": "missing",
                "reason": reason,
                "retryable": status == "error",
            }
        )

    for item in EXPLICIT_MISSING_RE.findall(text):
        add(item, "tool reported a missing value")

    if not include_tables:
        return states

    for line in text.splitlines():
        if "|" in line and not _TABLE_SEPARATOR_RE.match(line):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and _is_missing_value(cells[1]):
                add(cells[0], "table cell has no value")
            continue
        match = _FIELD_LINE_RE.match(line)
        if match:
            add(match.group(1), "field has no value")

    return states


def _merge_field_states(
    primary: list[dict[str, Any]],
    secondary: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for state in list(primary) + list(secondary):
        if not isinstance(state, dict):
            continue
        field = str(state.get("field", "")).strip()
        if not field or field in seen:
            continue
        seen.add(field)
        merged.append(state)
    return merged


def parse_metadata(
    content: Any,
    *,
    status: str = "success",
    tool_name: str = "",
) -> dict[str, Any]:
    text = "" if content is None else str(content)
    source_match = _SOURCE_RE.search(text)
    as_of_match = _AS_OF_RE.search(text)
    revision_match = _REVISION_RE.search(text[:2000])
    source_level_match = _SOURCE_LEVEL_RE.search(text)
    source_status_match = _SOURCE_STATUS_RE.search(text)
    dedicated = parse_tool_fields(tool_name, text, status=status)
    # A dedicated parser owns field-level diagnosis for its tool.  The generic
    # table scanner is only a fallback: it treats a blank second cell as the
    # first cell's missing value, which mislabels e.g. lockup dates when the
    # type/quantity columns are empty but the ratio is present.
    generic_states = _field_states_from_text(
        text, status=status, include_tables=not dedicated
    )
    field_states = _merge_field_states(
        dedicated.get("field_states", []), generic_states
    )
    missing = sorted(
        {
            state["field"]
            for state in field_states
            if state.get("state", "missing") == "missing"
        }
    )
    revision = dedicated.get("revision")
    if revision is None and revision_match:
        revision = (
            "provisional"
            if revision_match.group(1).lower().startswith(
                ("预估", "preliminary", "provisional")
            )
            else "final"
        )
    result = {
        "source": dedicated.get("source") or (
            source_match.group(1).strip() if source_match else ""
        ),
        "as_of": dedicated.get("as_of") or (
            as_of_match.group(1) if as_of_match else ""
        ),
        "revision": revision,
        "fallback": dedicated.get("fallback", ""),
        "source_level": (
            source_level_match.group(1).lower() if source_level_match else ""
        ),
        "source_status": (
            source_status_match.group(1).lower() if source_status_match else ""
        ),
        "missing_items": missing,
        "field_states": field_states,
    }
    for key in (
        "anomalies",
        "anomaly_count",
        "suspicious_count",
        "body_statuses",
        "announcement_count",
        "body_extracted_count",
        "body_missing_count",
        "full_text_mode",
    ):
        if key in dedicated:
            result[key] = dedicated[key]
    return result


def tool_result_from_text(
    text: Any,
    *,
    tool_name: str,
    subject: str = "",
    as_of: str = "",
) -> ToolResult:
    """Attach parsed provenance to a text-only vendor result.

    Tools that already hold structured data should build ``Provenance``
    directly.  This adapter is for vendor functions that still return prose:
    the same parser the evidence ledger used runs once at the tool boundary.
    """
    value = "" if text is None else str(text)
    metadata = parse_metadata(value, tool_name=tool_name)
    return ToolResult(
        text=value,
        provenance=Provenance(
            source=metadata.get("source", ""),
            as_of=metadata.get("as_of") or str(as_of or ""),
            revision=metadata.get("revision"),
            fallback=metadata.get("fallback", ""),
            subject=str(subject or ""),
        ),
    )
