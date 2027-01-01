"""Helpers for displaying A-share stock identifiers in the web UI."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from tradingagents.analysis_stages import ANALYST_REPORT_KEYS  # noqa: F401 - re-exported for tests
from tradingagents.utils.stock_names import (
    _REPORT_DICT_KEYS,
    _REPORT_TEXT_KEYS,
    _clean_extracted_name,
    _explicit_stock_name_from_state,
    _extract_stock_name_from_text,
    _extract_stock_name_from_state,
    _is_plausible_stock_name,
    _iter_text_values,
    clean_stock_name as _clean_stock_name,
)


def _normalize_display_code(ticker: str) -> str:
    code = str(ticker or "").strip().upper()
    for suffix in (".SH", ".SZ", ".BJ"):
        if code.endswith(suffix):
            code = code[: -len(suffix)]
            break
    for prefix in ("SH", "SZ", "BJ"):
        if code.startswith(prefix):
            code = code[len(prefix) :]
            break
    return code


@lru_cache(maxsize=1024)
def _resolve_display_code(ticker: str) -> str:
    code = _normalize_display_code(ticker)
    if re.match(r"^[036]\d{5}$", code):
        return code

    if any("一" <= ch <= "鿿" for ch in code):
        try:
            from tradingagents.dataflows.a_stock import resolve_ticker

            return resolve_ticker(code)
        except Exception:
            return code

    return code


@lru_cache(maxsize=1024)
def resolve_stock_name(ticker: str) -> str | None:
    """Return the A-share name for a ticker code when local market data can resolve it."""
    code = _resolve_display_code(ticker)
    if not re.match(r"^[036]\d{5}$", code):
        return None

    try:
        from tradingagents.dataflows.a_stock import _build_name_code_map

        _, code_to_name = _build_name_code_map()
    except Exception:
        return None

    name = _clean_stock_name(code_to_name.get(code, ""))
    return name or None


def stock_display_label(ticker: str, final_state: dict | None = None) -> str:
    """Format a stock as 'code name', falling back to the code when the name is unknown."""
    code = _resolve_display_code(ticker)
    name = resolve_stock_name(code)

    if not name and final_state:
        name = _extract_stock_name_from_state(code, final_state)

    if name:
        name = _clean_stock_name(name)

    if name and name != code:
        return f"{code} {name}"
    return code


def stock_display_parts(ticker: str, final_state: dict | None = None) -> tuple[str, str | None]:
    """Return the resolved display code and optional stock name."""
    code = _resolve_display_code(ticker)
    label = stock_display_label(code, final_state)
    if label == code:
        return code, None
    return code, label.removeprefix(code).strip() or None


def normalize_stock_mentions(text: str, ticker: str, final_state: dict | None = None) -> str:
    """Render code/name mentions in report text as the unified 'code name' label.

    Only authoritative local market data or explicit identity fields in state
    may supply the display name.  Never infer a name from free-form report
    prose here: a single sentence like ``与 600360 的...`` would otherwise be
    treated as the stock name and injected into every mention in every report.
    """
    if not text:
        return text

    code = _resolve_display_code(ticker)
    name = resolve_stock_name(code)
    if not name and final_state:
        name = _explicit_stock_name_from_state(code, final_state)
    if name:
        name = _clean_stock_name(name)
    if not name or name == code:
        return text

    label = f"{code} {name}"
    name_pattern = re.escape(name)
    code_pattern = re.escape(code)

    normalized = re.sub(rf"(?<!\d){code_pattern}\s*{name_pattern}", label, text)

    def replace_code(match: re.Match[str]) -> str:
        following = normalized[match.end() : match.end() + len(name) + 8]
        if re.match(rf"\s*{name_pattern}", following):
            return match.group(0)
        return label

    normalized = re.sub(rf"(?<!\d){code_pattern}(?!\d)", replace_code, normalized)

    def replace_name(match: re.Match[str]) -> str:
        prefix = normalized[max(0, match.start() - len(code) - 8) : match.start()]
        if re.search(rf"{code_pattern}\s*$", prefix):
            return match.group(0)
        return label

    return re.sub(name_pattern, replace_name, normalized)


def _normalize_report_value(value: Any, ticker: str, final_state: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return normalize_stock_mentions(value, ticker, final_state)
    if isinstance(value, dict):
        return {
            key: _normalize_report_value(item, ticker, final_state)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _normalize_report_value(item, ticker, final_state)
            for item in value
        ]
    return value


def normalize_report_state_mentions(final_state: dict[str, Any], ticker: str) -> dict[str, Any]:
    """Normalize generated report fields in-place before saving/displaying them."""
    for key in _REPORT_TEXT_KEYS:
        if key in final_state:
            final_state[key] = _normalize_report_value(final_state[key], ticker, final_state)

    for key in _REPORT_DICT_KEYS:
        if key in final_state:
            final_state[key] = _normalize_report_value(final_state[key], ticker, final_state)

    return final_state
