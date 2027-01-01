"""Structured analyst-summary envelope: prompt instruction, parser, audit, digest."""

from __future__ import annotations

import pytest

from tradingagents.agents.utils.analyst_summary import (
    SUMMARY_MARKER,
    audit_summary_evidence,
    format_summary_line,
    parse_analyst_summary,
)
from tradingagents.agents.utils.agent_utils import get_analyst_prompt_suffix
from tradingagents.agents.utils.quality_context import (
    analyst_reports_digest,
    analyst_summaries_brief,
    quality_context_for_prompt,
)

VALID_REPORT = f"""
# 技术分析报告
正文引用 [e3] 与 [e7]。

{SUMMARY_MARKER}
```json
{{
  "stance_20d": "看多",
  "stance_60d": "bullish",
  "view": "相对",
  "confidence": 62,
  "key_evidence_ids": ["[e3]", "e7", "e3"],
  "key_risks": ["量能不足", "大盘系统性风险"],
  "invalidation_conditions": ["收盘跌破 20 日均线", "成交额连续 3 日低于 8000 亿"]
}}
```
"""


def test_parse_valid_envelope_normalizes_values():
    summary = parse_analyst_summary(VALID_REPORT)
    assert summary is not None
    assert summary["stance_20d"] == "bullish"
    assert summary["stance_60d"] == "bullish"
    assert summary["view"] == "relative"
    assert summary["confidence"] == pytest.approx(0.62)
    assert summary["key_evidence_ids"] == ["e3", "e7"]
    assert summary["key_risks"] == ["量能不足", "大盘系统性风险"]
    assert summary["invalidation_conditions"] == [
        "收盘跌破 20 日均线",
        "成交额连续 3 日低于 8000 亿",
    ]


def test_parse_bare_json_without_code_fence():
    text = f"report\n{SUMMARY_MARKER}\n{{\"stance_20d\": \"bearish\", \"confidence\": 0.4}}"
    summary = parse_analyst_summary(text)
    assert summary is not None
    assert summary["stance_20d"] == "bearish"
    assert summary["stance_60d"] is None
    assert summary["confidence"] == pytest.approx(0.4)


def test_missing_marker_or_malformed_json_returns_none():
    assert parse_analyst_summary("no marker here") is None
    assert parse_analyst_summary(f"{SUMMARY_MARKER}\n```json\nnot json\n```") is None
    assert parse_analyst_summary("") is None


def test_audit_summary_evidence_flags_unknown_ids():
    summary = parse_analyst_summary(VALID_REPORT)
    assert audit_summary_evidence(summary, {"e3", "e7", "e9"}) == []
    assert audit_summary_evidence(summary, {"e3"}) == ["e7"]


def test_format_summary_line_is_compact_and_complete():
    line = format_summary_line(parse_analyst_summary(VALID_REPORT))
    assert "20d=bullish" in line
    assert "60d=bullish" in line
    assert "视角=relative" in line
    assert "置信度=0.62" in line
    assert "[e3]" in line and "[e7]" in line
    assert "失效条件=" in line


def test_analyst_prompt_suffix_requests_structured_summary():
    suffix = get_analyst_prompt_suffix("market")
    assert SUMMARY_MARKER in suffix
    assert "结构化小结要求" in suffix
    assert "key_evidence_ids" in suffix


def test_digest_and_quality_context_include_structured_summaries():
    state = {
        "market_report": "# 技术分析报告\n正文",
        "fundamentals_report": VALID_REPORT,
        "data_quality_summary": "硬检查",
    }
    digest = analyst_reports_digest(state)
    assert "结构化小结" in digest
    assert "20d=bullish" in digest
    assert "基本面报告正文" not in digest
    assert "技术分析师" not in digest  # market report is excluded from digest

    brief = analyst_summaries_brief(state)
    assert "基本面分析师" in brief
    assert "20d=bullish" in brief

    state["market_report"] = VALID_REPORT
    brief = analyst_summaries_brief(state)
    assert "技术分析师" in brief

    context = quality_context_for_prompt(state)
    assert "分析师结构化小结" in context
    assert "20d=bullish" in context
