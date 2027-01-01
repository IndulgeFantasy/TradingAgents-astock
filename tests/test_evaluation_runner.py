"""Evaluation runner: grid, resume, budget, errors and saved-log mode."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from tradingagents.evaluation.runner import (
    EvaluationConfig,
    PriceSource,
    _dedupe_records,
    _pending_pairs,
    _quality_flags,
    _view_fields,
    evaluate_saved,
    load_saved_decisions,
    run_evaluation,
)


def _bars(start="2025-12-01", count=120, base=100.0, step=1.0):
    days = [
        (date.fromisoformat(start) + timedelta(days=index)).isoformat()
        for index in range(count)
    ]
    return [
        {"date": day, "open": base + step * index, "close": base + step * index}
        for index, day in enumerate(days)
    ]


class _FakeSource(PriceSource):
    def __init__(self):
        self.calls = []

    def get_bars(self, ticker, count):
        self.calls.append(ticker)
        if ticker == "000300":
            return _bars(base=4000.0, step=2.0)
        return _bars(base=100.0, step=1.0)


def test_view_fields_parses_position_horizons():
    text = (
        "**Rating**: Overweight\n\n"
        "**Position Rating (20d)**: Underweight\n\n"
        "**Position Rating (60d)**: Overweight\n\n"
        "**Conflict**: Yes"
    )
    fields = _view_fields(text)
    assert fields["position_rating_20d"] == "Underweight"
    assert fields["position_rating_60d"] == "Overweight"
    assert fields["position_horizons"] == "dual"
    assert fields["conflict"] is True

    legacy = _view_fields("**Rating**: Buy")
    assert legacy["position_rating_20d"] is None
    assert legacy["position_rating_60d"] is None
    assert legacy["position_horizons"] == "legacy"


def test_playwright_price_source_requests_forward_adjusted_bars(tmp_path, monkeypatch):
    from tradingagents.evaluation.runner import PlaywrightPriceSource

    calls = []

    class _Client:
        def stock_kline_full(self, ticker, count, fqt=None):
            calls.append((ticker, count, fqt))
            return {"success": True, "data": _bars()}

    monkeypatch.setattr(
        "tradingagents.agents.utils.playwright_tools._get_client",
        lambda: _Client(),
    )
    source = PlaywrightPriceSource(tmp_path, refresh=True)
    bars = source.get_bars("600519", 250)

    assert bars
    assert calls and all(fqt == 1 for _, _, fqt in calls)


def test_http_price_source_uses_qfq(monkeypatch, tmp_path):
    from tradingagents.dataflows import a_stock
    from tradingagents.evaluation.runner import SinaPriceSource

    calls = []

    def _fake_qfq(ticker, start_date=None, end_date=None, *, prefix=None, datalen=800):
        calls.append((ticker, datalen))
        return a_stock.pd.DataFrame(
            [
                {"Date": "2026-01-02", "Open": 10.0, "Close": 10.5, "High": 10.6, "Low": 9.9, "Volume": 1.0},
                {"Date": "2026-01-05", "Open": 10.5, "Close": 11.0, "High": 11.1, "Low": 10.4, "Volume": 1.0},
            ]
        )

    monkeypatch.setattr(a_stock, "_tencent_qfq_kline", _fake_qfq)
    source = SinaPriceSource(tmp_path, refresh=True)
    bars = source.get_bars("600519", 250)

    assert [bar["close"] for bar in bars] == [10.5, 11.0]
    assert calls == [("600519", 800)]


class _FakeGraph:
    def __init__(self, state):
        self.state = state

    def propagate(self, ticker, day):
        return self.state(ticker, day), "BUY"


def _factory(holder):
    def make(config, run_id):
        holder.append((config.eval_id, run_id))
        return _FakeGraph(
            lambda ticker, day: {
                "final_trade_decision": f"Rating: Buy\n\n{ticker} {day}",
                "run_metrics": {
                    "tokens_total": 1000,
                    "tokens_in": 800,
                    "tokens_out": 200,
                    "llm_calls": 3,
                    "estimated_cost_usd": 0.01,
                    "unpriced_models": [],
                },
            }
        )

    return make


def _config(tmp_path, **overrides):
    base = EvaluationConfig(
        eval_id="test",
        output_dir=tmp_path / "eval",
        dates=("2026-01-05", "2026-01-06"),
        tickers=("600519", "300750"),
        max_dates=2,
        every=1,
        max_runs=None,
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def test_default_token_budget_covers_structured_prompt_usage(tmp_path):
    config = EvaluationConfig(eval_id="defaults", output_dir=tmp_path)
    assert config.token_budget == 700_000
    graph_config = __import__(
        "tradingagents.evaluation.runner", fromlist=["_graph_config"]
    )._graph_config(config, "run-1")
    assert graph_config["analysis_token_budget"] == 700_000


def test_graph_config_raises_the_output_limit(tmp_path):
    from tradingagents.evaluation.runner import _graph_config

    graph_config = _graph_config(_config(tmp_path), "run-1")

    assert graph_config["max_tokens"] == 16_384
    assert graph_config["memory_log_path"] == ""
    assert graph_config["structured_memory_path"] == ""
    assert graph_config["checkpoint_enabled"] is False
    assert graph_config["analysis_timeout"] == 1_800
    assert graph_config["analysis_reserve_seconds"] == 240
    assert graph_config["llm_timeout"] == 300
    assert graph_config["llm_max_retries"] == 1
    assert graph_config["openai_reasoning_effort"] is None


def test_graph_config_passes_reasoning_effort(tmp_path):
    from tradingagents.evaluation.runner import _graph_config

    graph_config = _graph_config(
        _config(tmp_path, reasoning_effort="low"), "run-1"
    )
    assert graph_config["openai_reasoning_effort"] == "low"


def test_pipeline_grid_writes_records_and_report(tmp_path):
    calls = []
    result = run_evaluation(
        _config(tmp_path),
        price_source=_FakeSource(),
        graph_factory=_factory(calls),
    )

    assert len(calls) == 4
    assert result["summary"]["n_records"] == 4
    assert result["summary"]["n_with_outcomes"] == 4
    assert result["results_path"].read_text(encoding="utf-8").count("\n") == 4
    report = result["report_path"].read_text(encoding="utf-8")
    assert "不是可交易回测" in report
    assert "600519" in report
    assert (
        "candidate_edge" in report
        or "negative_edge" in report
        or "no_edge" in report
        or "insufficient" in report
    )


def test_resume_skips_completed_pairs(tmp_path):
    calls = []
    config = _config(tmp_path)
    run_evaluation(config, price_source=_FakeSource(), graph_factory=_factory(calls))
    assert len(calls) == 4

    result = run_evaluation(
        config, price_source=_FakeSource(), graph_factory=_factory(calls)
    )
    assert len(calls) == 4, "resume must not rerun completed date/ticker pairs"
    assert result["summary"]["n_records"] == 4


def test_max_runs_caps_spend(tmp_path):
    calls = []
    result = run_evaluation(
        _config(tmp_path, max_runs=2),
        price_source=_FakeSource(),
        graph_factory=_factory(calls),
    )
    assert len(calls) == 2
    assert result["summary"]["n_records"] == 2


def test_pipeline_error_is_recorded_and_retried_next_run(tmp_path):
    calls = []

    def failing(config, run_id):
        calls.append(run_id)

        class _Failing:
            def propagate(self, ticker, day):
                raise RuntimeError("provider down")

        return _Failing()

    result = run_evaluation(
        _config(tmp_path, max_runs=1),
        price_source=_FakeSource(),
        graph_factory=failing,
    )
    records = result["records"]
    assert len(records) == 1
    assert "provider down" in records[0]["error"]
    assert "Errors" in result["report_path"].read_text(encoding="utf-8")

    # The failed pair is not marked done, so a later run retries it.
    calls.clear()
    run_evaluation(
        _config(tmp_path, max_runs=1),
        price_source=_FakeSource(),
        graph_factory=_factory(calls),
    )
    assert len(calls) == 1


def test_saved_logs_are_loaded_and_scored(tmp_path):
    logs = tmp_path / "logs"
    target = logs / "600519" / "TradingAgentsStrategy_logs"
    target.mkdir(parents=True)
    (target / "full_states_log_2026-01-05.json").write_text(
        json.dumps(
            {
                "trade_date": "2026-01-05",
                "company_of_interest": "600519",
                "final_trade_decision": "Rating: Sell",
                "run_metrics": {"tokens_total": 10, "estimated_cost_usd": 0.0},
            }
        ),
        encoding="utf-8",
    )

    decisions = load_saved_decisions(logs)
    assert len(decisions) == 1
    assert decisions[0]["ticker"] == "600519"
    assert decisions[0]["date"] == "2026-01-05"

    config = EvaluationConfig(
        eval_id="saved",
        output_dir=tmp_path / "saved-eval",
        tickers=("600519",),
        horizons=(5,),
        logs_dir=logs,
    )
    result = evaluate_saved(config, price_source=_FakeSource())

    assert result["summary"]["n_records"] == 1
    assert result["summary"]["n_with_outcomes"] == 1
    report = result["report_path"].read_text(encoding="utf-8")
    assert "saved-logs" in report
    assert "Sell" in report


def _complete_state(ticker, day):
    return {
        "final_trade_decision": f"**Rating**: Buy\n\n{ticker} {day}",
        "analysis_budget": {"limits_hit": [], "partial_reports": []},
        "investment_debate_state": {"count": 2},
        "risk_debate_state": {"count": 3},
        "run_metrics": {
            "tokens_total": 1000,
            "estimated_cost_usd": 0.01,
            "unpriced_models": [],
            "budget_limits_hit": [],
        },
    }


def _partial_state(ticker, day):
    return {
        "final_trade_decision": f"**Rating**: Hold\n\n{ticker} {day}",
        "analysis_budget": {"limits_hit": ["time"], "partial_reports": ["market"]},
        "investment_debate_state": {"count": 1},
        "risk_debate_state": {"count": 0},
        "run_metrics": {
            "tokens_total": 500,
            "unpriced_models": [],
            "budget_limits_hit": ["time"],
        },
    }


def test_quality_flags_mark_truncated_debate_as_partial(tmp_path):
    config = _config(tmp_path)
    flags = _quality_flags(_partial_state("300750", "2026-01-05"), config)
    assert flags["partial"] is True
    assert flags["debate_complete"] is False
    assert flags["risk_complete"] is False
    assert flags["partial_reports"] == ["market"]
    assert flags["budget_limits_hit"] == ["time"]

    complete = _quality_flags(_complete_state("600519", "2026-01-05"), config)
    assert complete["partial"] is False
    assert complete["debate_complete"] is True
    assert complete["risk_complete"] is True


def test_dedupe_prefers_complete_and_keeps_latest_complete():
    partial = {"date": "d", "ticker": "t", "partial": True}
    complete = {"date": "d", "ticker": "t", "partial": False, "rating": "Buy"}
    assert _dedupe_records([partial, complete])[0]["partial"] is False
    assert _dedupe_records([complete, partial])[0]["partial"] is False
    newer = {**complete, "rating": "Sell"}
    assert _dedupe_records([complete, newer])[0]["rating"] == "Sell"


def test_pending_pairs_skip_completed_pairs():
    pairs = _pending_pairs(["d1", "d2"], ["t1", "t2"], {("d1", "t1")})
    assert pairs == [("d1", "t2"), ("d2", "t1"), ("d2", "t2")]


def test_partial_runs_are_excluded_and_retried(tmp_path):
    calls = []

    def mixed_factory(config, run_id):
        class _Graph:
            def propagate(self, ticker, day):
                calls.append((ticker, day))
                if ticker == "300750":
                    return _partial_state(ticker, day), "HOLD"
                return _complete_state(ticker, day), "BUY"

        return _Graph()

    config = _config(
        tmp_path,
        dates=("2026-01-05",),
        tickers=("600519", "300750"),
        max_runs=None,
    )
    first = run_evaluation(
        config, price_source=_FakeSource(), graph_factory=mixed_factory
    )
    assert len(calls) == 2
    assert first["summary"]["n_records"] == 1
    assert first["summary"]["n_all_records"] == 2
    assert first["summary"]["n_partial_records"] == 1
    assert "Partial runs" in first["report_path"].read_text(encoding="utf-8")

    calls.clear()

    def complete_factory(config, run_id):
        class _Graph:
            def propagate(self, ticker, day):
                calls.append((ticker, day))
                return _complete_state(ticker, day), "BUY"

        return _Graph()

    second = run_evaluation(
        config, price_source=_FakeSource(), graph_factory=complete_factory
    )
    assert calls == [("300750", "2026-01-05")]
    assert second["summary"]["n_records"] == 2
    assert second["summary"]["n_partial_records"] == 0


def test_workers_with_custom_factory_falls_back_to_sequential(tmp_path):
    calls = []
    result = run_evaluation(
        _config(tmp_path, workers=4),
        price_source=_FakeSource(),
        graph_factory=_factory(calls),
    )
    assert len(calls) == 4
    assert result["summary"]["n_records"] == 4
