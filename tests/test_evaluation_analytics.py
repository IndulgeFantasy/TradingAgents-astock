"""Step 4 evaluation: calibrated fields, Brier/ECE, costs, slices, metadata."""

from __future__ import annotations

import json

import pytest

from tradingagents.agents.schemas import (
    PortfolioDecision,
    PortfolioRating,
    PositionAction,
    RelativeRating,
    render_pm_decision,
)
from tradingagents.agents.utils.decision_fields import parse_calibration_fields
from tradingagents.agents.utils.structured_memory import parse_decision_markdown
from tradingagents.evaluation import metrics
from tradingagents.evaluation.runner import (
    EvaluationConfig,
    _view_fields,
    load_saved_decisions,
    run_evaluation,
)


def _record(
    *,
    rating="Buy",
    date="2026-01-05",
    alpha=0.03,
    raw=0.04,
    prob=None,
    confidence=None,
    expected=None,
    vol_bucket=None,
    regime=None,
    summaries=None,
    ticker="600519",
):
    outcomes = {5: {"alpha": alpha, "raw": raw}}
    record = {
        "date": date,
        "ticker": ticker,
        "rating": rating,
        "outcomes": outcomes,
    }
    if prob is not None:
        record["prob_up_20d"] = prob
    if prob is not None or expected is not None:
        record["outcomes"][20] = {"alpha": alpha, "raw": raw}
    if confidence is not None:
        record["confidence_score"] = confidence
    if expected is not None:
        record["expected_return_20d_pct"] = expected
    if vol_bucket is not None:
        record["volatility_bucket"] = vol_bucket
    if regime is not None:
        record["regime"] = regime
    if summaries is not None:
        record["analyst_summaries"] = summaries
    return record


def test_parse_calibration_fields_from_rendered_pm_decision():
    decision = PortfolioDecision(
        rating=PortfolioRating.OVERWEIGHT,
        absolute_rating=PortfolioRating.OVERWEIGHT,
        relative_rating_20d=RelativeRating.OUTPERFORM,
        relative_rating_60d=RelativeRating.OUTPERFORM,
        position_action=PositionAction.ADD,
        position_rating_20d=PortfolioRating.OVERWEIGHT,
        position_rating_60d=PortfolioRating.OVERWEIGHT,
        conflict=False,
        confidence_score=0.62,
        prob_up_20d=0.60,
        prob_up_60d=0.72,
        scenario_base_prob=0.5,
        scenario_bull_prob=0.3,
        scenario_bear_prob=0.2,
        expected_return_20d_pct=-3.5,
        expected_return_60d_pct=8.0,
        invalidation_conditions=["跌破 20 日线", "成交额低于 8000 亿"],
        absolute_thesis="abs",
        relative_thesis="rel",
        executive_summary="exec",
        investment_thesis="thesis",
    )
    markdown = render_pm_decision(decision)
    fields = parse_calibration_fields(markdown)
    assert fields["confidence_score"] == pytest.approx(0.62)
    assert fields["prob_up_20d"] == pytest.approx(0.6)
    assert fields["prob_up_60d"] == pytest.approx(0.72)
    assert fields["scenario_base_prob"] == pytest.approx(0.5)
    assert fields["scenario_bull_prob"] == pytest.approx(0.3)
    assert fields["scenario_bear_prob"] == pytest.approx(0.2)
    assert fields["expected_return_20d_pct"] == pytest.approx(-3.5)
    assert fields["expected_return_60d_pct"] == pytest.approx(8.0)
    assert fields["invalidation_conditions"] == ["跌破 20 日线", "成交额低于 8000 亿"]

    view = _view_fields(markdown)
    assert view["confidence_score"] == pytest.approx(0.62)
    assert view["prob_up_20d"] == pytest.approx(0.6)

    parsed = parse_decision_markdown(markdown)
    assert parsed["calibration"]["confidence_score"] == pytest.approx(0.62)
    assert parsed["calibration"]["prob_up_60d"] == pytest.approx(0.72)


def test_probability_calibration_brier_and_ece():
    records = [
        _record(prob=0.8, alpha=0.05, raw=0.1),
        _record(prob=0.2, alpha=-0.05, raw=-0.05),
    ]
    result = metrics.probability_calibration(records, 20)
    assert result["n"] == 2
    assert result["brier"] == pytest.approx(0.04)
    assert result["ece"] == pytest.approx(0.2)
    assert result["base_rate"] == pytest.approx(0.5)
    assert result["mean_prob"] == pytest.approx(0.5)


def test_confidence_buckets_and_expected_return_error():
    records = [
        _record(confidence=0.30, alpha=0.04, raw=0.04, expected=5.0),
        _record(confidence=0.50, alpha=-0.01, raw=-0.01, expected=3.0),
        _record(confidence=0.80, alpha=0.04, raw=0.04, expected=2.0),
    ]
    buckets = metrics.confidence_buckets(records, 5)
    assert buckets["low"]["n"] == 1
    assert buckets["low"]["direction_hit_rate"] == pytest.approx(1.0)
    assert buckets["medium"]["direction_hit_rate"] == pytest.approx(0.0)
    assert buckets["high"]["direction_hit_rate"] == pytest.approx(1.0)
    assert buckets["monotonic"] is False

    expected = metrics.expected_return_error(records, 20)
    # raw returns 4%, -1%, 4% -> errors +1, +4, -2 percentage points
    assert expected["n"] == 3
    assert expected["mean_error_pct"] == pytest.approx(1.0)
    assert expected["mae_pct"] == pytest.approx(7.0 / 3, abs=1e-3)


def test_cost_sensitivity_and_portfolio_proxy():
    records = [
        _record(date="2026-01-05", alpha=0.03, raw=0.04),
        _record(date="2026-01-06", rating="Sell", alpha=-0.04, raw=0.01),
    ]
    zero = metrics.cost_sensitivity(records, 5, costs_bps=(0, 50))
    assert zero["0"]["mean"] == pytest.approx((0.03 + 0.04) / 2)
    assert zero["50"]["mean"] == pytest.approx((0.03 + 0.04) / 2 - 0.005)

    proxy = metrics.portfolio_proxy(records, 5, cost_bps=0)
    assert proxy["n_dates"] == 2
    assert proxy["n_signals"] == 2
    # day1: +3% relative; day2: Sell * alpha(-4%) = +4% relative
    assert proxy["relative"]["cumulative_return"] == pytest.approx(1.03 * 1.04 - 1.0)
    assert proxy["relative"]["win_rate_dates"] == pytest.approx(1.0)


def test_regime_and_volatility_slices_and_analyst_attribution():
    records = [
        _record(
            date="2026-01-05",
            regime={"trend": "up", "risk_appetite": "risk_on"},
            vol_bucket="low",
            summaries={
                "market": {"stance_20d": "bullish"},
                "news": {"stance_20d": "bearish"},
            },
        ),
        _record(
            date="2026-01-06",
            rating="Sell",
            alpha=-0.02,
            raw=-0.01,
            regime={"trend": "down", "risk_appetite": "risk_off"},
            vol_bucket="high",
            summaries={
                "market": {"stance_20d": "bearish"},
                "news": {"stance_20d": "bullish"},
            },
        ),
    ]
    regime = metrics.regime_slice(records, 5)
    assert regime["up/risk_on"]["n"] == 1
    assert regime["down/risk_off"]["n"] == 1
    volatility = metrics.slice_summary(
        records, 5, lambda record: record.get("volatility_bucket")
    )
    assert volatility["low"]["n"] == 1 and volatility["high"]["n"] == 1

    attribution = metrics.analyst_stance_attribution(records, 5)
    assert attribution["market"]["n"] == 2
    assert attribution["market"]["direction"]["mean"] == pytest.approx(1.0)
    assert attribution["news"]["direction"]["mean"] == pytest.approx(0.0)


def test_summary_includes_new_sections():
    records = [
        _record(
            prob=0.7,
            confidence=0.7,
            expected=2.0,
            vol_bucket="low",
            regime={"trend": "up", "risk_appetite": "risk_on"},
            summaries={"market": {"stance_20d": "bullish"}},
        )
    ]
    summary = metrics.summarize(records, horizons=(5, 20))
    assert summary["calibration"]["20"]["prob_up"]["n"] == 1
    assert summary["cost_sensitivity"]["20"]["0"]["n"] == 1
    assert summary["portfolio_proxy"]["20"]["0"]["n_dates"] == 1
    assert summary["slices"]["regime"]["20"]["up/risk_on"]["n"] == 1
    assert summary["slices"]["volatility"]["20"]["low"]["n"] == 1
    assert summary["analyst_attribution"]["20"]["market"]["n"] == 1


def test_runner_records_metadata_and_report_sections(tmp_path):
    from datetime import date, timedelta

    bars = [
        {
            "date": (date(2025, 12, 1) + timedelta(days=i)).isoformat(),
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.0 + i,
        }
        for i in range(120)
    ]
    bench = [
        {
            "date": (date(2025, 12, 1) + timedelta(days=i)).isoformat(),
            "open": 4000.0 + 2 * i,
            "high": 4001.0 + 2 * i,
            "low": 3999.0 + 2 * i,
            "close": 4000.0 + 2 * i,
        }
        for i in range(120)
    ]

    class Source:
        def get_bars(self, ticker, count):
            return bench if ticker == "000300" else bars

    decision = render_pm_decision(
        PortfolioDecision(
            rating=PortfolioRating.OVERWEIGHT,
            absolute_rating=PortfolioRating.OVERWEIGHT,
            relative_rating_20d=RelativeRating.OUTPERFORM,
            relative_rating_60d=RelativeRating.OUTPERFORM,
            position_action=PositionAction.ADD,
            position_rating_20d=PortfolioRating.OVERWEIGHT,
            position_rating_60d=PortfolioRating.OVERWEIGHT,
            confidence_score=0.62,
            prob_up_20d=0.6,
            expected_return_20d_pct=3.0,
            invalidation_conditions=["跌破 20 日线"],
            absolute_thesis="abs",
            relative_thesis="rel",
            executive_summary="exec",
            investment_thesis="thesis",
        )
    )
    summary_report = (
        "# 基本面报告\n\n正文\n\n<!-- analyst_summary -->\n```json\n"
        '{"stance_20d": "bullish", "stance_60d": "bullish", "view": "relative", '
        '"confidence": 0.7, "key_evidence_ids": ["e1"]}\n```'
    )

    class Graph:
        def propagate(self, ticker, day):
            return (
                {
                    "final_trade_decision": decision,
                    "market_regime_data": {
                        "trend": "up",
                        "risk_appetite": "risk_on",
                        "volatility": "medium",
                        "confidence": "high",
                    },
                    "data_quality_summary": (
                        "### 硬检查结果\n"
                        "- 技术分析师: [A] 完整\n"
                        "- 基本面分析师: [B] 基本合格\n"
                        "- 新闻分析师: [A] 完整\n"
                    ),
                    "fundamentals_report": summary_report,
                    "analysis_budget": {"limits_hit": [], "partial_reports": []},
                    "investment_debate_state": {"count": 2},
                    "risk_debate_state": {"count": 3},
                    "run_metrics": {"tokens_total": 10, "unpriced_models": []},
                },
                "OVERWEIGHT",
            )

    config = EvaluationConfig(
        eval_id="analytics",
        output_dir=tmp_path / "eval",
        dates=("2026-01-05",),
        tickers=("600519",),
        horizons=(5, 20),
        oos_start="2026-01-01",
    )
    result = run_evaluation(
        config, price_source=Source(), graph_factory=lambda cfg, run_id: Graph()
    )
    record = result["records"][0]
    assert record["price_convention"] == "next_common_open_to_close"
    assert record["schema_version"] == 2
    assert record["split"] == "oos"
    assert record["regime"]["trend"] == "up"
    assert record["quality_grades"]["fundamentals"] == "B"
    assert record["analyst_summaries"]["fundamentals"]["stance_20d"] == "bullish"
    assert record["entry_date"] is not None and record["entry_date"] > "2026-01-05"
    assert record["confidence_score"] == pytest.approx(0.62)
    assert result["summary"]["price_convention"] == "next_common_open_to_close"
    assert "In-sample vs OOS split" in result["report_path"].read_text(encoding="utf-8")
    report_text = result["report_path"].read_text(encoding="utf-8")
    assert "Calibration & confidence" in report_text
    assert "Analyst stance attribution" in report_text
    assert "Cost sensitivity & portfolio proxy" in report_text


def test_saved_logs_metadata_and_oos_split(tmp_path):
    logs = tmp_path / "logs"
    target = logs / "600519" / "TradingAgentsStrategy_logs"
    target.mkdir(parents=True)
    (target / "full_states_log_2026-01-05.json").write_text(
        json.dumps(
            {
                "trade_date": "2026-01-05",
                "company_of_interest": "600519",
                "final_trade_decision": "**Rating**: Buy\n\n**Confidence Score**: 0.70",
                "market_regime": "- 趋势: 上升\n- 风险偏好: 偏多 (risk-on)",
                "data_quality_summary": "### 硬检查结果\n- 技术分析师: [C] 3 处数据缺失",
                "run_metrics": {"tokens_total": 1, "estimated_cost_usd": 0.0},
            }
        ),
        encoding="utf-8",
    )
    decisions = load_saved_decisions(logs)
    loaded = decisions[0]
    assert loaded["schema_version"] == 2
    assert loaded["regime"]["trend"] == "up"
    assert loaded["quality_grades"]["market"] == "C"
    assert loaded["confidence_score"] == pytest.approx(0.7)
