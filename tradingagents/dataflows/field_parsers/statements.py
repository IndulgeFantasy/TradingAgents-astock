"""Balance sheet / cash flow / income statement parsers."""

from __future__ import annotations

import csv
import io
import re
from typing import Any

from .common import *  # noqa: F401,F403


_STATEMENT_LABELS = {
    "get_balance_sheet": ("资产负债表", "Balance Sheet"),
    "get_cashflow": ("现金流量表", "Cash Flow"),
    "get_income_statement": ("利润表", "Income Statement"),
}

_STATEMENT_REQUIRED = {
    "get_balance_sheet": ("资产总计", "负债合计", "所有者权益", "货币资金"),
    "get_cashflow": (
        "经营活动产生的现金流量净额",
        "现金及现金等价物净增加额",
    ),
    "get_income_statement": ("营业收入", "净利润", "归属于母公司所有者的净利润"),
}

def _statement_required(tool_name: str) -> tuple[str, ...]:
    return _STATEMENT_REQUIRED.get(tool_name, ())

def _parse_sina_statement(tool_name: str, text: str) -> dict[str, Any]:
    header_line = next(
        (
            line
            for line in text.splitlines()
            if line.lstrip("\ufeff").startswith(("报告期,", "报告日,"))
        ),
        "",
    )
    if not header_line:
        return {}
    lines = text.splitlines()
    start = lines.index(header_line)
    try:
        reader = list(csv.reader(io.StringIO("\n".join(lines[start:]))))
    except csv.Error:
        return {}

    header = reader[0]
    rows = [row for row in reader[1:] if row and len(row) == len(header)]
    periods = [str(row[0]).strip()[:10] for row in rows if row and row[0].strip()]
    states: list[dict[str, Any]] = []
    for required in _statement_required(tool_name):
        indexes = [
            index
            for index, column in enumerate(header)
            if index > 0 and required in str(column)
        ]
        if not indexes:
            states.append(
                _state(required, "missing", "报表未返回该科目", True)
            )
            continue
        values = [
            row[index]
            for row in rows
            for index in indexes
            if index < len(row)
        ]
        if not values or all(_is_missing(value) for value in values):
            states.append(
                _state(required, "missing", "各报告期该科目均为空", True)
            )

    return _result(
        source="新浪财经",
        as_of=max(periods) if periods else _as_of_line(text),
        revision=_revision_line(text) or "final",
        states=states,
    )

def _parse_playwright_statement(tool_name: str, text: str) -> dict[str, Any]:
    period_match = re.search(r"报告期\s*[:：]\s*(.+)", text)
    periods = []
    if period_match:
        periods = _DATE_RE.findall(period_match.group(1))
    states: list[dict[str, Any]] = []
    for required in _statement_required(tool_name):
        line = next(
            (
                item
                for item in text.splitlines()
                if ":" in item and required in item.split(":", 1)[0]
            ),
            "",
        )
        if not line:
            states.append(_state(required, "missing", "报表未返回该科目", True))
            continue
        values = [value.strip() for value in line.split(":", 1)[1].split(",")]
        if all(_is_missing(value) for value in values):
            states.append(_state(required, "missing", "各报告期该科目均为空", True))

    fallback = ""
    source = "同花顺F10"
    if "playwright fallback" in text:
        fallback = "新浪财经未返回，已使用同花顺F10 兜底"
    return _result(
        source=source,
        as_of=max(periods) if periods else _as_of_line(text),
        revision=_revision_line(text) or "final",
        fallback=fallback,
        states=states,
    )

def _parse_statement(tool_name: str, text: str, status: str) -> dict[str, Any]:
    labels = _STATEMENT_LABELS.get(tool_name)
    if labels is None:
        return {}
    if "A-stock" not in text:
        return {}
    if not any(label in text for label in labels):
        return {}
    if _is_failure(text, status):
        states = [
            _state(field, "missing", "财报接口返回失败或空数据", True)
            for field in _statement_required(tool_name)
        ]
        return _result(
            source=_source_line(text),
            as_of=_as_of_line(text),
            states=states,
            failed=True,
        )
    parsed = _parse_sina_statement(tool_name, text)
    if parsed:
        return parsed
    return _parse_playwright_statement(tool_name, text)
