"""Shared data-quality / failure detection patterns.

`quality_gate` does substring counting/stripping on analyst reports, while
`missing_data` matches tool results with regular expressions.  The two have
different APIs on purpose, but they must agree on the underlying vocabulary.
Keep the vocabulary here.
"""

from __future__ import annotations

import re


# Substring markers used by quality_gate._hard_check_report.
FAILURE_MARKERS: tuple[str, ...] = (
    "无法获取",
    "获取异常",
    "I cannot retrieve",
    "I don't have access",
    "unable to fetch",
    "工具调用失败",
)


# Regex patterns used by missing_data._diagnose_result.
FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bError (?:retrieving|fetching)\b", re.IGNORECASE),
    # 新闻工具的明确空结果：必须以整段输出开头，避免把正文里引用的接口提示当失败。
    re.compile(r"^\s*No (?:global )?news found\b", re.IGNORECASE),
    re.compile(r"^\s*Invalid ticker for `get_news`:", re.IGNORECASE),
    re.compile(r"\bNo data found\b", re.IGNORECASE),
    re.compile(r"\bNo \w+ data found\b", re.IGNORECASE),
    re.compile(r"\bNo .+? data found\b", re.IGNORECASE),
    re.compile(r"\bNo data from\b", re.IGNORECASE),
    re.compile(r"\bNo realtime data\b", re.IGNORECASE),
    re.compile(r"\bNo OHLCV data\b", re.IGNORECASE),
    re.compile(r"\bAPI error\b", re.IGNORECASE),
    re.compile(r"查询失败"),
    re.compile(r"获取异常"),
    re.compile(r"获取失败"),
    re.compile(r"获取为空"),
    re.compile(r"工具调用失败"),
    re.compile(r"无法获取"),
    re.compile(r"无法连接"),
    re.compile(r"接口返回失败"),
    re.compile(r"数据源不可用"),
    re.compile(r"playwright_service 不可用"),
    # Playwright service route deadlines / bounded pool saturation.  These
    # are retryable data gaps and must enter missing_data_tasks just like the
    # older "获取失败" wrappers.
    re.compile(
        r"\bTimeoutError:\s*(?:timed out|client timed out|route timeout)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\broute timeout after\b", re.IGNORECASE),
    re.compile(r"\bPlaywright\s+\w+\s+pool busy\b", re.IGNORECASE),
)

EXPLICIT_MISSING_RE = re.compile(r"\[数据缺失:\s*([^\]]+?)\s*\]")

ERROR_PREFIX_RE = re.compile(
    r"^Error\s*(?:[:：]|(?:retrieving|fetching|loading|reading|requesting|"
    r"calling|connecting|getting|accessing)\b)",
    re.IGNORECASE,
)

# Canonical parentheses appended to zero-result answers so the wording and the
# "verified zero vs unavailable" distinction are consistent across tools.
VERIFIED_ZERO_SUFFIX = "（数据源可达，已核实 0 条，不按数据缺失处理）"
EMPTY_RESULT_SUFFIX = "（本轮未返回可用记录）"
