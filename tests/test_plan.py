"""Deterministic research-plan preview."""

from __future__ import annotations

from tradingagents.analysis_stages import ANALYST_STAGE_IDS
from tradingagents.plan import build_research_plan, format_plan_text


def test_plan_lists_all_analysts_and_budget():
    plan = build_research_plan(
        ticker="600519",
        trade_date="2026-12-09",
        analysts=ANALYST_STAGE_IDS,
        config={
            "market_lookback_days": 30,
            "max_analyst_tool_rounds": 8,
            "analysis_timeout": 600,
            "analysis_token_budget": 500_000,
            "analysis_cost_budget_usd": 2.5,
            "max_debate_rounds": 2,
            "max_risk_discuss_rounds": 3,
            "llm_provider": "openai",
            "quick_think_llm": "quick",
            "deep_think_llm": "deep",
            "output_language": "Chinese",
        },
    )

    assert plan["ticker"] == "600519"
    assert plan["trade_date"] == "2026-12-09"
    assert [row["id"] for row in plan["analysts"]] == list(ANALYST_STAGE_IDS)
    assert plan["budget"]["analysis_timeout_seconds"] == 600
    assert plan["budget"]["max_analyst_tool_rounds"] == 8
    assert plan["budget"]["analysis_token_budget"] == 500_000
    assert plan["budget"]["analysis_cost_budget_usd"] == 2.5
    assert plan["models"]["quick"] == "quick"
    assert plan["questions"] == []
    assert plan["requires_confirmation"] is False


def test_plan_surfaces_weekend_partial_and_default_lookback():
    plan = build_research_plan(
        ticker="宁德时代",
        trade_date="2026-12-12",
        analysts=["market"],
        config={},
    )

    questions = "\n".join(plan["questions"])
    assert "不是 6 位 A 股代码" in questions
    assert "周末" in questions
    assert "只运行 1/7 个分析师" in questions
    assert "回溯窗口" in questions
    assert plan["requires_confirmation"] is True


def test_format_plan_text_contains_key_facts():
    plan = build_research_plan(
        ticker="600519",
        trade_date="2026-12-09",
        analysts=ANALYST_STAGE_IDS,
        config={"market_lookback_days": 20, "analysis_timeout": 300},
    )
    text = format_plan_text(plan)
    assert "研究计划" in text
    assert "600519" in text
    assert "技术分析" in text
    assert "300 秒" in text
