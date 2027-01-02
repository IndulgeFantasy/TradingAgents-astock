"""Deterministic market regime layer: pure compute, PIT dataflow, prompt wiring."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest

from tradingagents.compute.market_regime import (
    MARKET_INDEX_NAMES,
    compute_market_regime,
    render_market_regime,
)


def _series(days: int, *, daily: float = 0.0, start: float = 3000.0) -> list[dict]:
    rows = []
    price = start
    begin = date(2026, 1, 1)
    for i in range(days):
        price = price * (1.0 + daily)
        rows.append(
            {
                "date": (begin + timedelta(days=i)).isoformat(),
                "open": price,
                "high": price * 1.01,
                "low": price * 0.99,
                "close": price,
                "volume": 100000 + i,
            }
        )
    return rows


def _all_indices(days: int = 80) -> dict[str, list[dict]]:
    return {
        "上证指数": _series(days, daily=0.001, start=3200.0),
        "沪深300": _series(days, daily=0.0012, start=3800.0),
        "深证成指": _series(days, daily=0.0015, start=12000.0),
        "创业板指": _series(days, daily=0.003, start=2500.0),
        "科创50": _series(days, daily=0.002, start=1000.0),
        "中证500": _series(days, daily=0.002, start=5500.0),
        "国证2000": _series(days, daily=0.004, start=8000.0),
    }


@pytest.mark.unit
class TestComputeMarketRegime:
    def test_uptrend_with_broad_breadth_is_risk_on(self):
        regime = compute_market_regime(
            _all_indices(),
            as_of="2026-03-21",
            extras={
                "up_count": 3600,
                "down_count": 1000,
                "limit_up_count": 90,
                "limit_down_count": 5,
                "total_amount_yi": 15000,
                "margin_balance_yi": 20000,
                "north_net_yi": 30,
            },
            source="test",
        )
        assert regime["trend"] == "up"
        assert regime["risk_appetite"] == "risk_on"
        assert regime["liquidity"]["label"] == "ample"
        assert regime["breadth"]["label"] == "broad_up"
        assert regime["style"]["size"] == "小盘占优"
        assert regime["style"]["growth"] == "成长占优"
        assert regime["confidence"] == "high"
        assert regime["coverage"]["covered_indices"] == 7
        assert regime["missing_fields"] == []
        rendered = render_market_regime(regime)
        assert "趋势: 上升" in rendered
        assert "来源" not in rendered  # source is rendered under 口径
        assert "source=test" in rendered

    def test_downtrend_with_broad_selling_is_risk_off(self):
        series = {name: _series(80, daily=-0.002) for name in MARKET_INDEX_NAMES}
        regime = compute_market_regime(
            series,
            as_of="2026-03-21",
            extras={
                "up_count": 800,
                "down_count": 4200,
                "limit_up_count": 8,
                "limit_down_count": 60,
                "total_amount_yi": 6000,
            },
        )
        assert regime["trend"] == "down"
        assert regime["risk_appetite"] == "risk_off"
        assert regime["liquidity"]["label"] == "dry"
        assert regime["breadth"]["label"] == "broad_down"
        assert "上升" not in render_market_regime(regime)

    def test_flat_prices_are_range_and_short_history_is_missing(self):
        flat = {"沪深300": _series(30, daily=0.0, start=3800.0)}
        regime = compute_market_regime(flat, as_of="2026-03-21")
        assert regime["trend"] == "range"
        assert regime["risk_appetite"] == "neutral"
        assert regime["breadth"] is None
        assert regime["liquidity"] is None
        assert any("breadth" in item for item in regime["missing_fields"])
        assert any("liquidity" in item for item in regime["missing_fields"])
        assert regime["confidence"] == "low"

        short = compute_market_regime(
            {"沪深300": _series(10, daily=0.001)}, as_of="2026-03-21"
        )
        assert short["trend"] is None
        assert short["risk_appetite"] is None
        assert short["confidence"] == "low"
        assert any("trend" in item for item in short["missing_fields"])

    def test_as_of_never_uses_bars_after_cutoff(self):
        bars = _series(80, daily=0.001, start=3800.0)
        cutoff = bars[60]["date"]
        crash = dict(bars[60])
        crash["date"] = (date.fromisoformat(cutoff) + timedelta(days=1)).isoformat()
        crash["close"] = bars[60]["close"] * 0.5
        regime = compute_market_regime(
            {"沪深300": bars + [crash]}, as_of=cutoff
        )
        assert regime["as_of"] == cutoff
        assert regime["indices"]["沪深300"]["close"] == pytest.approx(
            round(bars[60]["close"], 4)
        )

    def test_empty_inputs_and_invalid_bars_stay_explicit(self):
        regime = compute_market_regime(
            {"沪深300": [{"date": "2026-01-01", "close": 0}]},
            as_of="2026-03-21",
            extras={"up_count": 0, "down_count": 0},
        )
        assert regime["available"] is False
        assert regime["trend"] is None
        assert regime["confidence"] == "low"
        text = render_market_regime(regime)
        assert "[数据缺失:" in text
        assert "状态:" not in text  # only invalid date/empty render adds 状态 line


@pytest.mark.unit
class TestMarketRegimeDataflow:
    def _patch_store(self, monkeypatch, tmp_path):
        from tradingagents.dataflows import pit_store

        monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)

    def test_current_day_build_saves_regime_and_uses_overview_extras(
        self, monkeypatch, tmp_path
    ):
        from tradingagents.dataflows import market_regime as mr
        from tradingagents.dataflows import pit_store

        self._patch_store(monkeypatch, tmp_path)
        pit_store.save_snapshot(
            "market_overview",
            "2026-03-20",
            {
                "text": "overview",
                "extras": {
                    "up_count": 3500,
                    "down_count": 1100,
                    "total_amount_yi": 14000,
                },
            },
            source="test",
        )
        monkeypatch.setattr(
            mr,
            "load_index_series",
            lambda cutoff, **kwargs: (_all_indices(), {}),
        )
        result = mr.build_market_regime("2026-03-20", now=date(2026, 3, 20))
        data = result["data"]
        assert data["trend"] == "up"
        assert data["breadth"]["label"] == "broad_up"
        assert data["liquidity"]["total_amount_yi"] == 14000.0
        assert "风险偏好" in result["text"]

        saved = pit_store.load_snapshot("market_regime", "2026-03-20")
        assert saved is not None
        assert saved["trade_date"] == "2026-03-20"
        assert saved["payload"]["data"]["trend"] == "up"

        # Same-day snapshot is reused without refetching.
        def _boom(*_args, **_kwargs):
            raise AssertionError("should reuse snapshot")

        monkeypatch.setattr(mr, "load_index_series", _boom)
        again = mr.build_market_regime("2026-03-20", now=date(2026, 3, 20))
        assert again["data"]["trend"] == "up"

    def test_historical_build_never_saves_and_ignores_other_date_extras(
        self, monkeypatch, tmp_path
    ):
        from tradingagents.dataflows import market_regime as mr
        from tradingagents.dataflows import pit_store

        self._patch_store(monkeypatch, tmp_path)
        pit_store.save_snapshot(
            "market_overview",
            "2026-03-19",
            {"text": "old", "extras": {"up_count": 3500, "down_count": 900}},
            source="test",
        )
        monkeypatch.setattr(
            mr,
            "load_index_series",
            lambda cutoff, **kwargs: (_all_indices(), {}),
        )
        result = mr.build_market_regime("2026-03-20", now=date(2026, 3, 22))
        assert result["data"]["breadth"] is None
        assert pit_store.load_snapshot("market_regime", "2026-03-20") is None

    def test_historical_exact_date_snapshot_is_reused(self, monkeypatch, tmp_path):
        from tradingagents.dataflows import market_regime as mr
        from tradingagents.dataflows import pit_store

        self._patch_store(monkeypatch, tmp_path)
        data = compute_market_regime(_all_indices(), as_of="2026-03-20")
        pit_store.save_snapshot(
            "market_regime",
            "2026-03-20",
            {"text": "stored regime", "data": data},
            source="test",
        )

        def _boom(*_args, **_kwargs):
            raise AssertionError("should reuse persisted regime")

        monkeypatch.setattr(mr, "load_index_series", _boom)
        result = mr.build_market_regime("2026-03-20", now=date(2026, 3, 22))
        assert result["text"] == "stored regime"
        assert result["data"]["trend"] == "up"

    def test_invalid_date_returns_unavailable(self):
        from tradingagents.dataflows import market_regime as mr

        result = mr.build_market_regime("bad-date")
        assert result["data"]["available"] is False
        assert "[数据缺失:" in result["text"]

    def test_market_overview_extras_normalises_only_present_numbers(self):
        from tradingagents.dataflows.market_regime import market_overview_extras

        extras = market_overview_extras(
            {},
            {
                "两市成交额(亿)": "12,345",
                "上涨家数": 3200,
                "下跌家数": 1500,
                "融资余额(亿)": "20,000.5",
                "北向资金净买入合计(亿)": "已停止发布",
                "领涨板块": ["AI", "芯片"],
            },
        )
        assert extras == {
            "total_amount_yi": 12345.0,
            "up_count": 3200,
            "down_count": 1500,
            "margin_balance_yi": 20000.5,
            "top_sectors": ["AI", "芯片"],
        }
        assert market_overview_extras({}, {"融资余额": "缺失"}) == {}

    def test_sina_fallback_requests_enough_history_and_filters_cutoff(self, monkeypatch):
        import pandas as pd

        from tradingagents.dataflows import a_stock, market_regime as mr

        calls = []

        def fail_tencent(*args, **kwargs):
            raise RuntimeError("tencent 501")

        def fake_sina(code, **kwargs):
            calls.append(kwargs)
            return pd.DataFrame(
                {
                    "Date": pd.to_datetime(["2025-12-12", "2025-12-15", "2026-01-05"]),
                    "Open": [100.0, 101.0, 102.0],
                    "High": [101.0, 102.0, 103.0],
                    "Low": [99.0, 100.0, 101.0],
                    "Close": [100.5, 101.5, 102.5],
                    "Volume": [1.0, 2.0, 3.0],
                }
            )

        monkeypatch.setattr(a_stock, "_tencent_qfq_kline", fail_tencent)
        monkeypatch.setattr(a_stock, "_sina_kline_fallback", fake_sina)
        rows = mr.load_index_kline_records("000300", "sh", "2025-12-15")
        assert [row["date"] for row in rows] == ["2025-12-12", "2025-12-15"]
        assert calls and calls[0]["datalen"] >= 800
        assert calls[0]["end_date"] == "2025-12-15"

    def test_load_index_series_collects_all_indices(self, monkeypatch):
        from tradingagents.dataflows import market_regime as mr

        rows = _series(5)
        monkeypatch.setattr(
            mr,
            "load_index_kline_records",
            lambda code, prefix, cutoff, **kwargs: rows,
        )
        series, errors = mr.load_index_series("2026-01-05")
        assert set(series) == set(MARKET_INDEX_NAMES)
        assert errors == {}


@pytest.mark.unit
class TestMarketRegimeWiring:
    def test_node_writes_state_and_fails_open(self, monkeypatch):
        from tradingagents.agents import market_regime as node_mod
        from tradingagents.dataflows import market_regime as mr

        monkeypatch.setattr(
            mr,
            "build_market_regime",
            lambda curr_date: {"text": "## 市场状态\n- 趋势: 上升", "data": {"trend": "up"}},
        )
        out = node_mod.create_market_regime_node()({"trade_date": "2026-12-08"})
        assert out["market_regime"].startswith("## 市场状态")
        assert out["market_regime_data"] == {"trend": "up"}

        def _boom(_curr_date):
            raise RuntimeError("network down")

        monkeypatch.setattr(mr, "build_market_regime", _boom)
        out = node_mod.create_market_regime_node()({"trade_date": "2026-12-08"})
        assert out["market_regime_data"]["available"] is False
        assert "[数据缺失: 市场状态基线]" in out["market_regime"]

    def test_prompt_suffix_and_quality_context_include_regime(self):
        from tradingagents.agents.utils.agent_utils import get_analyst_prompt_suffix
        from tradingagents.agents.utils.quality_context import quality_context_for_prompt

        regime = "## 市场状态（确定性计算）\n- 趋势: 上升"
        suffix = get_analyst_prompt_suffix("market", "", regime)
        assert "市场状态基准" in suffix
        assert "趋势: 上升" in suffix
        assert "数据非指令" in suffix

        only_regime = quality_context_for_prompt({"market_regime": regime})
        assert "市场状态基准" in only_regime
        combined = quality_context_for_prompt(
            {
                "market_regime": regime,
                "data_quality_summary": "技术分析师：B（完整）",
            }
        )
        assert "数据质量门控摘要" in combined
        assert "市场状态基准" in combined

    def test_bull_and_pm_prompts_receive_market_regime(self):
        from tradingagents.agents.managers.portfolio_manager import create_portfolio_manager
        from tradingagents.agents.researchers.bull_researcher import create_bull_researcher

        regime = "## 市场状态（确定性计算）\n- 风险偏好: 偏空 (risk-off)"
        captured = {}

        class FakeLLM:
            def invoke(self, prompt):
                captured["prompt"] = prompt
                return MagicMock(content="argument")

        bull = create_bull_researcher(FakeLLM())
        bull(
            {
                "market_report": "m",
                "sentiment_report": "s",
                "news_report": "n",
                "fundamentals_report": "f",
                "policy_report": "",
                "hot_money_report": "",
                "lockup_report": "",
                "data_quality_summary": "q",
                "market_regime": regime,
                "investment_debate_state": {
                    "history": "",
                    "bull_history": "",
                    "bear_history": "",
                    "count": 0,
                },
            }
        )
        assert "市场状态基准" in captured["prompt"]
        assert "偏空 (risk-off)" in captured["prompt"]

        captured_pm = {}
        pm_llm = MagicMock()
        pm_llm.with_structured_output.side_effect = NotImplementedError("unsupported")
        pm_llm.invoke.side_effect = lambda prompt: (
            captured_pm.__setitem__("prompt", prompt) or MagicMock(content="final")
        )
        create_portfolio_manager(pm_llm)(
            {
                "company_of_interest": "600519",
                "market_report": "market",
                "market_regime": regime,
                "data_quality_summary": "q",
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
        assert "市场状态基准" in captured_pm["prompt"]
        assert "偏空 (risk-off)" in captured_pm["prompt"]

    def test_initial_state_has_market_regime_fields(self):
        from tradingagents.graph.propagation import Propagator

        state = Propagator().create_initial_state("600519", "2026-12-08")
        assert state["market_regime"] == ""
        assert state["market_regime_data"] == {}
