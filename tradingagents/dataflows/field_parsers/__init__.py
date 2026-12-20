"""Tool-specific field parsers.

The public entry point is :func:`parse_tool_fields`; individual parsers live in
small modules grouped by output shape.
"""

from __future__ import annotations

from typing import Any

from .events import _parse_dragon_tiger, _parse_lockup
from .extra import (
    _parse_chip,
    _parse_company_announcements,
    _parse_f10_metrics,
    _parse_levels,
    _parse_limit_up,
    _parse_quarterly,
)
from .flows import _parse_fund_flow
from .market import _parse_kline, _parse_stock_data
from .statements import _parse_statement, _STATEMENT_LABELS


def parse_tool_fields(
    tool_name: str,
    text: Any,
    *,
    status: str = "success",
) -> dict[str, Any]:
    """Return tool-specific metadata, or ``{}`` for tools without a parser."""
    content = "" if text is None else str(text)
    if not content.strip():
        return {}

    if tool_name == "get_stock_kline_full":
        return _parse_kline(content, status)
    if tool_name == "get_stock_data":
        return _parse_stock_data(content, status)
    if tool_name == "get_financial_quarterly":
        return _parse_quarterly(content, status)
    if tool_name == "get_f10_metrics":
        return _parse_f10_metrics(content, status)
    if tool_name == "get_company_announcements":
        return _parse_company_announcements(content, status)
    if tool_name == "get_chip_distribution":
        return _parse_chip(content, status)
    if tool_name == "get_limit_up_pool":
        return _parse_limit_up(content, status)
    if tool_name == "get_stock_levels":
        return _parse_levels(content, status)
    if tool_name in _STATEMENT_LABELS:
        return _parse_statement(tool_name, content, status)
    if tool_name == "get_fund_flow":
        return _parse_fund_flow(content, status)
    if tool_name == "get_dragon_tiger_board":
        return _parse_dragon_tiger(content, status)
    if tool_name == "get_lockup_expiry":
        return _parse_lockup(content, status)
    return {}
