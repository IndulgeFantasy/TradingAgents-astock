"""Quality-gate and analyst-report context shared by downstream agents."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tradingagents.agents.managers.portfolio_manager import create_portfolio_manager
from tradingagents.agents.managers.research_manager import create_research_manager
from tradingagents.agents.risk_mgmt.aggressive_debator import create_aggressive_debator
from tradingagents.agents.risk_mgmt.conservative_debator import create_conservative_debator
from tradingagents.agents.risk_mgmt.neutral_debator import create_neutral_debator
from tradingagents.agents.schemas import (
    PortfolioRating,
    ResearchPlan,
)
from tradingagents.agents.trader.trader import create_trader
from tradingagents.agents.utils.quality_context import (
    analyst_reports_digest,
    quality_context_for_prompt,
)


@pytest.mark.unit
class TestQualityContext:
    def test_empty_summary_returns_empty(self):
        assert quality_context_for_prompt({}) == ""
        assert quality_context_for_prompt({"data_quality_summary": "  "}) == ""

    def test_includes_summary_and_reliability_rule(self):
        text = quality_context_for_prompt(
            {"data_quality_summary": "技术分析师：C（2 处数据缺失）"}
        )
        assert "数据质量门控摘要" in text
        assert "技术分析师：C（2 处数据缺失）" in text
        assert "C/D/F" in text

    def test_long_summary_is_clipped_with_marker(self):
        summary = "A" * 100 + "B" * 6000 + "C" * 100
        text = quality_context_for_prompt(
            {"data_quality_summary": summary}, max_chars=500
        )
        assert "数据质量摘要中略" in text
        assert text.index("A" * 10) < text.index("数据质量摘要中略") < text.index("C" * 10)
        assert len(text) < 1500


@pytest.mark.unit
class TestAnalystReportsDigest:
    def test_empty_when_no_other_reports(self):
        assert analyst_reports_digest({"market_report": "only market"}) == ""

    def test_excludes_market_and_includes_other_reports(self):
        state = {
            "market_report": "M" * 2000,
            "sentiment_report": "情绪报告内容",
            "news_report": "新闻报告内容",
            "fundamentals_report": "基本面报告内容",
        }
        digest = analyst_reports_digest(state)
        assert "情绪报告内容" in digest
        assert "新闻报告内容" in digest
        assert "基本面报告内容" in digest
        assert "M" * 50 not in digest
        assert "market_report" not in digest

    def test_long_report_is_truncated_with_marker(self):
        state = {"fundamentals_report": "X" * 5000}
        digest = analyst_reports_digest(
            state, max_chars_per_report=300, max_total_chars=1000
        )
        assert "报告节选，原文共 5000 字符" in digest
        assert digest.count("X") <= 300


def _free_text_llm(captured: dict):
    llm = MagicMock()
    llm.with_structured_output.side_effect = NotImplementedError("unsupported")
    llm.invoke.side_effect = lambda prompt: (
        captured.__setitem__("prompt", prompt) or MagicMock(content="结论")
    )
    return llm


@pytest.mark.unit
class TestQualityContextWiring:
    def test_trader_prompt_contains_quality_context(self):
        captured = {}
        trader = create_trader(_free_text_llm(captured))
        result = trader(
            {
                "company_of_interest": "600519",
                "investment_plan": "plan",
                "data_quality_summary": "质量门控摘要：新闻分析师 C 级",
            }
        )
        content = captured["prompt"][1]["content"]
        assert "质量门控摘要：新闻分析师 C 级" in content
        assert "C/D/F" in content
        assert result["trader_investment_plan"] == "结论"

    def test_research_manager_prompt_contains_quality_context(self):
        captured = {}
        plan = ResearchPlan(
            recommendation=PortfolioRating.HOLD,
            rationale="r",
            strategic_actions="a",
        )
        structured = MagicMock()
        structured.invoke.side_effect = lambda prompt: (
            captured.__setitem__("prompt", prompt) or plan
        )
        llm = MagicMock()
        llm.with_structured_output.return_value = structured
        rm = create_research_manager(llm)
        rm(
            {
                "company_of_interest": "600519",
                "data_quality_summary": "质量门控摘要：技术分析师 D 级",
                "investment_debate_state": {
                    "history": "h",
                    "bull_history": "",
                    "bear_history": "",
                    "count": 1,
                },
            }
        )
        assert "质量门控摘要：技术分析师 D 级" in captured["prompt"]
        assert "C/D/F" in captured["prompt"]

    @pytest.mark.parametrize(
        "factory",
        [create_aggressive_debator, create_conservative_debator, create_neutral_debator],
    )
    def test_risk_debators_include_quality_context(self, factory):
        captured = {}
        state = {
            "market_report": "m",
            "sentiment_report": "s",
            "news_report": "n",
            "fundamentals_report": "f",
            "policy_report": "",
            "hot_money_report": "",
            "lockup_report": "",
            "data_quality_summary": "质量门控摘要：解禁监控师 C 级",
            "trader_investment_plan": "t",
            "risk_debate_state": {
                "history": "",
                "aggressive_history": "",
                "conservative_history": "",
                "neutral_history": "",
                "count": 0,
            },
        }
        factory(_free_text_llm(captured))(
            state
        )
        assert "质量门控摘要：解禁监控师 C 级" in captured["prompt"]
        assert "C/D/F" in captured["prompt"]

    def test_portfolio_manager_gets_quality_and_other_reports_digest(self):
        captured = {}
        pm = create_portfolio_manager(_free_text_llm(captured))
        result = pm(
            {
                "company_of_interest": "600519",
                "market_report": "市场报告",
                "fundamentals_report": "基本面关键结论：ROE 连续三年 > 15%",
                "news_report": "新闻关键结论：政策落地",
                "data_quality_summary": "质量门控摘要：基本面分析师 B 级",
                "investment_plan": "RM 计划",
                "trader_investment_plan": "交易提案",
                "quality_conflicts": [],
                "risk_debate_state": {
                    "history": "风险辩论",
                    "aggressive_history": "",
                    "conservative_history": "",
                    "neutral_history": "",
                    "current_aggressive_response": "",
                    "current_conservative_response": "",
                    "current_neutral_response": "",
                    "count": 1,
                },
            }
        )
        prompt = captured["prompt"]
        assert "质量门控摘要：基本面分析师 B 级" in prompt
        assert "C/D/F" in prompt
        assert "基本面关键结论：ROE 连续三年 > 15%" in prompt
        assert "新闻关键结论：政策落地" in prompt
        # Market report is already injected in full; not duplicated in the digest.
        assert "市场报告" in prompt
        assert result["final_trade_decision"] == "结论"
