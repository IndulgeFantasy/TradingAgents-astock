"""Shared A-share stock name extraction from report state.

Used by the Web display layer and by notification formatting.  Only explicit
identity fields or ``CODE NAME`` / ``NAME(CODE)`` patterns in report text are
accepted; the plausibility filters reject narrative sentence fragments such as
``与 600360 的高贝塔属性…``.
"""

from __future__ import annotations

import re
from typing import Any

from tradingagents.analysis_stages import ANALYST_REPORT_KEYS

_REPORT_TEXT_KEYS = (
    *ANALYST_REPORT_KEYS,
    "data_quality_summary",
    "trader_investment_plan",
    "trader_investment_decision",
    "investment_plan",
    "final_trade_decision",
)

_REPORT_DICT_KEYS = (
    "investment_debate_state",
    "risk_debate_state",
)


def clean_stock_name(name: str) -> str:
    return "".join(ch for ch in str(name) if ch.isprintable()).strip()


def _looks_like_stock_name(value: str) -> bool:
    return bool(value and any("一" <= ch <= "鿿" for ch in str(value)))


_STOCK_NAME_GRAMMAR_CHARS = frozenset(
    "的了着过吗呢吧啊与及或而但且被把由于将已并也都就还再又很更最是为对在等这那其该所之"
)


def is_plausible_stock_name(value: str, code: str) -> bool:
    if not value or value == code or not _looks_like_stock_name(value):
        return False
    if len(value) > 10:
        return False
    if any(ch in _STOCK_NAME_GRAMMAR_CHARS for ch in value):
        return False
    non_name_markers = (
        "技术面",
        "技术分析",
        "市场情绪",
        "新闻舆情",
        "基本面",
        "政策分析",
        "游资追踪",
        "风险评估",
        "投资建议",
        "交易决策",
        "最终决策",
        "分析报告",
        "报告",
        "当前",
        "最新",
    )
    return not any(marker in value for marker in non_name_markers)


def _iter_text_values(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_text_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_text_values(item)


def _clean_extracted_name(name: str) -> str:
    cleaned = clean_stock_name(name)
    cleaned = cleaned.strip("`_[]【】")
    cleaned = re.sub(r"[*_`]+$", "", cleaned).strip()
    for marker in (
        "给出",
        "当前",
        "技术",
        "市场",
        "新闻",
        "基本面",
        "政策",
        "风险",
        "投资",
        "交易",
        "最终",
        "报告",
        "评级",
    ):
        if marker in cleaned:
            cleaned = cleaned.split(marker, 1)[0]
    return cleaned.strip("，。；：:、（）()")


def extract_stock_name_from_text(code: str, text: str) -> str | None:
    code_pattern = re.escape(code)
    patterns = (
        rf"(?<!\d){code_pattern}\s*[（(]\s*([^\s，。；：:、（）()|]{{2,16}})\s*[）)]",
        rf"(?:标的\s*[：:]\s*)?(?<!\d){code_pattern}\s+([^\s，。；：:、（）()|]{{2,16}})",
        rf"([^\s，。；：:、（）()|]{{2,16}})\s*[（(]\s*{code_pattern}\s*[）)]",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            name = _clean_extracted_name(match.group(1))
            if is_plausible_stock_name(name, code):
                return name
    return None


def _explicit_stock_name_from_state(code: str, final_state: dict) -> str | None:
    for key in ("stock_name", "company_name", "stock_input", "raw_ticker", "input_ticker"):
        name = _clean_extracted_name(str(final_state.get(key, "")))
        if is_plausible_stock_name(name, code):
            return name

    company = _clean_extracted_name(str(final_state.get("company_of_interest", "")))
    if is_plausible_stock_name(company, code):
        return company
    return None


def extract_stock_name_from_state(code: str, final_state: dict) -> str | None:
    name = _explicit_stock_name_from_state(code, final_state)
    if name:
        return name

    for key in (*_REPORT_TEXT_KEYS, *_REPORT_DICT_KEYS):
        if key not in final_state:
            continue
        for text in _iter_text_values(final_state[key]):
            name = extract_stock_name_from_text(code, text)
            if name:
                return name
    return None


# Backwards-compatible private aliases used by web.stock_display/tests.
_extract_stock_name_from_text = extract_stock_name_from_text
_extract_stock_name_from_state = extract_stock_name_from_state
_is_plausible_stock_name = is_plausible_stock_name


def normalize_stock_code(value: Any) -> str:
    code = str(value or "").strip().upper()
    for suffix in (".SH", ".SZ", ".BJ"):
        if code.endswith(suffix):
            code = code[: -len(suffix)]
            break
    for prefix in ("SH", "SZ", "BJ"):
        if code.startswith(prefix):
            code = code[len(prefix) :]
            break
    return code


def extract_stock_name(ticker: str, final_state: dict | None) -> str:
    """Best-effort name from explicit state fields or report text; '' if unknown."""
    code = normalize_stock_code(ticker)
    if not code or not isinstance(final_state, dict):
        return ""
    try:
        return extract_stock_name_from_state(code, final_state) or ""
    except Exception:
        return ""
