"""Evaluation runner: grid, resume, budget, errors and saved-log mode."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from tradingagents.evaluation.runner import (
    EvaluationConfig,
    PriceSource,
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
        {"date": day, "close": base + step * index}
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


def test_graph_config_raises_the_output_limit(tmp_path):
    from tradingagents.evaluation.runner import _graph_config

    graph_config = _graph_config(_config(tmp_path), "run-1")

    assert graph_config["max_tokens"] == 32_768
    assert graph_config["memory_log_path"] == ""
    assert graph_config["structured_memory_path"] == ""
    assert graph_config["checkpoint_enabled"] is False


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
