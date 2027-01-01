"""Step 2/3: structured dual-view schemas, calibrated PM fields, quality guard."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tradingagents.agents.managers.portfolio_manager import create_portfolio_manager
from tradingagents.agents.schemas import (
    PortfolioDecision,
    PortfolioRating,
    PositionAction,
    RelativeRating,
    ResearchPlan,
    TraderAction,
    TraderProposal,
    render_pm_decision,
    render_research_plan,
    render_trader_proposal,
)
from tradingagents.agents.utils.decision_guard import (
    apply_quality_constraints,
    apply_quality_constraints_to_text,
    parse_quality_grades,
    quality_constraint_note,
)
from tradingagents.agents.utils.structured_memory import parse_decision_markdown


def _decision(**overrides) -> PortfolioDecision:
    base = dict(
        rating=PortfolioRating.HOLD,
        absolute_thesis="absolute view",
        relative_thesis="relative view",
        executive_summary="exec",
        investment_thesis="thesis",
    )
    base.update(overrides)
    return PortfolioDecision(**base)


class TestResearchPlanDualView:
    def test_optional_fields_default_absent(self):
        plan = ResearchPlan(
            recommendation=PortfolioRating.HOLD,
            rationale="r",
            strategic_actions="a",
        )
        markdown = render_research_plan(plan)
        assert "**Absolute Rating**" not in markdown
        assert "**Relative Rating (20d)**" not in markdown
        assert "**Thesis**" not in markdown

    def test_optional_fields_render_when_present(self):
        plan = ResearchPlan(
            recommendation=PortfolioRating.OVERWEIGHT,
            rationale="r",
            strategic_actions="a",
            absolute_rating=PortfolioRating.OVERWEIGHT,
            relative_rating_20d=RelativeRating.OUTPERFORM,
            relative_rating_60d=RelativeRating.NEUTRAL,
            thesis="核心论点 [e1]",
        )
        markdown = render_research_plan(plan)
        assert "**Absolute Rating**: Overweight" in markdown
        assert "**Relative Rating (20d)**: Outperform" in markdown
        assert "**Relative Rating (60d)**: Neutral" in markdown
        assert "**Thesis**: 核心论点 [e1]" in markdown


class TestTraderDualHorizon:
    def test_horizon_60d_syncs_legacy_action(self):
        proposal = TraderProposal(
            action=TraderAction.HOLD,
            reasoning="r",
            horizon_20d_action=TraderAction.SELL,
            horizon_60d_action=TraderAction.BUY,
        )
        assert proposal.action == TraderAction.BUY
        markdown = render_trader_proposal(proposal)
        assert "**Horizon 20d Action**: Sell" in markdown
        assert "**Horizon 60d Action**: Buy" in markdown
        assert "**Action**: Buy" in markdown
        assert "FINAL TRANSACTION PROPOSAL: **BUY**" in markdown

    def test_horizons_optional_for_backward_compat(self):
        proposal = TraderProposal(action=TraderAction.HOLD, reasoning="r")
        markdown = render_trader_proposal(proposal)
        assert "Horizon 20d Action" not in markdown
        assert "**Action**: Hold" in markdown


class TestPortfolioDecisionCalibratedFields:
    def test_probabilities_and_metrics_are_normalized_and_rendered(self):
        decision = _decision(
            rating=PortfolioRating.OVERWEIGHT,
            position_action=PositionAction.ADD,
            confidence_score="62",
            prob_up_20d=60,
            prob_up_60d=0.72,
            scenario_base_prob=50,
            scenario_bull_prob=0.3,
            scenario_bear_prob=0.2,
            expected_return_20d_pct="-3.5%",
            expected_return_60d_pct="8.0",
            invalidation_conditions=["收盘跌破 20 日线", "", "成交额低于 8000 亿"],
        )
        assert decision.confidence_score == pytest.approx(0.62)
        assert decision.prob_up_20d == pytest.approx(0.6)
        assert decision.prob_up_60d == pytest.approx(0.72)
        assert decision.scenario_base_prob == pytest.approx(0.5)
        assert decision.expected_return_20d_pct == pytest.approx(-3.5)
        assert decision.invalidation_conditions == [
            "收盘跌破 20 日线",
            "成交额低于 8000 亿",
        ]
        markdown = render_pm_decision(decision)
        assert "**Confidence Score**: 0.62" in markdown
        assert "**Prob Up**: 20d=60%, 60d=72%" in markdown
        assert "**Scenario Probabilities**: base=50%, bull=30%, bear=20%" in markdown
        assert "**Expected Return**: 20d=-3.50%, 60d=+8.00%" in markdown
        assert "**Invalidation Conditions**: 收盘跌破 20 日线；成交额低于 8000 亿" in markdown
        # Memory parsing still reads the legacy rating/horizons cleanly.
        parsed = parse_decision_markdown(markdown)
        assert parsed["rating"] == "Overweight"
        assert parsed["position_ratings"] == {"60d": "Overweight"}

    def test_probabilities_clamp_and_invalid_values_drop(self):
        decision = _decision(
            confidence_score=-1,
            prob_up_20d=150,
            prob_up_60d="n/a",
        )
        assert decision.confidence_score == 0.0
        assert decision.prob_up_20d == 1.0
        assert decision.prob_up_60d is None

    def test_auto_conflict_flag_for_opposite_absolute_and_relative_views(self):
        decision = _decision(
            absolute_rating=PortfolioRating.BUY,
            relative_rating_60d=RelativeRating.UNDERPERFORM,
        )
        assert decision.conflict is True
        assert "系统检测" in decision.conflict_note

    def test_auto_conflict_flag_for_different_20d_60d_ratings(self):
        decision = _decision(
            rating=PortfolioRating.OVERWEIGHT,
            position_rating_20d=PortfolioRating.UNDERWEIGHT,
            position_rating_60d=PortfolioRating.OVERWEIGHT,
        )
        assert decision.conflict is True
        assert "系统检测" in decision.conflict_note

    def test_consistent_views_remain_no_conflict(self):
        decision = _decision(
            rating=PortfolioRating.OVERWEIGHT,
            absolute_rating=PortfolioRating.OVERWEIGHT,
            relative_rating_60d=RelativeRating.OUTPERFORM,
            position_rating_20d=PortfolioRating.OVERWEIGHT,
            position_rating_60d=PortfolioRating.OVERWEIGHT,
            conflict=False,
        )
        assert decision.conflict is False
        assert decision.conflict_note == ""


QUALITY_SUMMARY = """
## 数据质量门控结果
### 硬检查结果
- 技术分析师: [D] 报告主要由失败信息构成 (2 处)
- 情绪分析师: [B] 缺少汇总表格
- 新闻分析师: [C] 3 处数据缺失
- 基本面分析师: [A] 完整 (800 chars)
- 政策分析师: [B] 基本合格
- 游资追踪师: [B] 基本合格
- 解禁监控师: [B] 基本合格
"""


class TestDecisionGuard:
    def test_parse_quality_grades_from_hard_summary(self):
        grades = parse_quality_grades(QUALITY_SUMMARY)
        assert grades["market"] == "D"
        assert grades["social"] == "B"
        assert grades["news"] == "C"
        assert grades["fundamentals"] == "A"

    def test_weak_critical_report_caps_confidence_and_extreme_ratings(self):
        decision = _decision(
            rating=PortfolioRating.BUY,
            position_rating_60d=PortfolioRating.BUY,
            position_action_60d=PositionAction.ADD,
            position_rating_20d=PortfolioRating.SELL,
            position_action_20d=PositionAction.EXIT,
            absolute_rating=PortfolioRating.BUY,
            confidence_score=0.9,
            absolute_confidence="high",
            relative_confidence="medium",
        )
        guarded = apply_quality_constraints(decision, {"data_quality_summary": QUALITY_SUMMARY})
        assert guarded.rating == PortfolioRating.OVERWEIGHT
        assert guarded.position_rating_60d == PortfolioRating.OVERWEIGHT
        assert guarded.position_rating_20d == PortfolioRating.UNDERWEIGHT
        assert guarded.absolute_rating == PortfolioRating.OVERWEIGHT
        assert guarded.position_action_20d == PositionAction.TRIM
        assert guarded.confidence_score == pytest.approx(0.30)
        assert guarded.absolute_confidence == "low"
        assert guarded.relative_confidence == "low"
        assert "系统质量约束" in guarded.conflict_note
        assert "技术分析师=D" in guarded.conflict_note
        markdown = render_pm_decision(guarded)
        assert "**Rating**: Overweight" in markdown
        assert "**Confidence Score**: 0.30" in markdown
        assert "系统质量约束" in markdown

    def test_c_grade_critical_report_caps_confidence_without_downgrading_rating(self):
        caution_summary = (
            "### 硬检查结果\n"
            "- 技术分析师: [C] 3 处数据缺失\n"
            "- 基本面分析师: [A] 完整\n"
            "- 新闻分析师: [B] 基本合格\n"
        )
        decision = _decision(rating=PortfolioRating.BUY, confidence_score=0.8)
        guarded = apply_quality_constraints(
            decision, {"data_quality_summary": caution_summary}
        )
        assert guarded.rating == PortfolioRating.BUY
        assert guarded.confidence_score == pytest.approx(0.5)
        assert guarded.absolute_confidence == "low"
        assert "技术分析师=C" in guarded.conflict_note

    def test_good_or_absent_grades_leave_decision_untouched(self):
        decision = _decision(rating=PortfolioRating.BUY, confidence_score=0.8)
        good_summary = QUALITY_SUMMARY.replace("[D]", "[A]").replace("[C]", "[A]")
        assert apply_quality_constraints(decision, {"data_quality_summary": good_summary}) is decision
        assert decision.rating == PortfolioRating.BUY
        assert decision.confidence_score == pytest.approx(0.8)
        assert quality_constraint_note({}) == ""

    def test_text_fallback_guard_appends_note_once(self):
        text = "**Rating**: Buy\n**Executive Summary**: strong"
        guarded = apply_quality_constraints_to_text(
            text, {"data_quality_summary": QUALITY_SUMMARY}
        )
        assert "**系统质量约束**" in guarded
        assert "技术分析师=D" in guarded
        assert apply_quality_constraints_to_text(guarded, {"data_quality_summary": QUALITY_SUMMARY}) == guarded


def test_pm_node_applies_quality_constraints_to_structured_decision():
    decision = _decision(
        rating=PortfolioRating.BUY,
        absolute_rating=PortfolioRating.BUY,
        relative_rating_60d=RelativeRating.OUTPERFORM,
        position_rating_60d=PortfolioRating.BUY,
        position_action_60d=PositionAction.ADD,
        confidence_score=0.85,
        conflict=False,
    )
    structured = MagicMock()
    structured.invoke.side_effect = lambda prompt: decision
    llm = MagicMock()
    llm.with_structured_output.return_value = structured
    pm = create_portfolio_manager(llm)
    result = pm(
        {
            "company_of_interest": "600519",
            "market_report": "market",
            "data_quality_summary": QUALITY_SUMMARY,
            "investment_plan": "rm",
            "trader_investment_plan": "trader",
            "quality_conflicts": [],
            "risk_debate_state": {
                "history": "h",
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
    markdown = result["final_trade_decision"]
    assert "**Rating**: Overweight" in markdown
    assert "**Confidence Score**: 0.30" in markdown
    assert "系统质量约束" in markdown
