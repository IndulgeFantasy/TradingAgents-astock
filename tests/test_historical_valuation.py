"""Point-in-time PE/PB from published financials and unadjusted close."""

from __future__ import annotations

from tradingagents.agents.utils import playwright_tools
from tradingagents.agents.utils.playwright_tools import (
    _find_statement_column,
    _raw_close_as_of,
    _render_sina_valuation,
    _ttm_eps,
    _ttm_net_profit,
    get_historical_valuation,
)


def _rows():
    return [
        {"date": "2026-06-30", "ni": 110.0, "eps": 11.0, "equity": 220.0},
        {"date": "2026-03-31", "ni": 55.0, "eps": 5.5, "equity": 210.0},
        {"date": "2025-12-31", "ni": 100.0, "eps": 10.0, "equity": 200.0},
        {"date": "2025-06-30", "ni": 50.0, "eps": 5.0, "equity": 190.0},
    ]


def test_ttm_net_profit_uses_prior_annual_and_same_period():
    rows = _rows()
    value, method = _ttm_net_profit(rows)
    assert method == "ttm"
    assert value == 160.0  # 100 + 110 - 50

    annual_value, annual_method = _ttm_net_profit(rows[2:])
    assert annual_method == "annual"
    assert annual_value == 100.0


def test_ttm_net_profit_fails_closed_without_prior_period():
    value, method = _ttm_net_profit(
        [{"date": "2026-06-30", "ni": 110.0, "eps": 11.0, "equity": 220.0}]
    )
    assert value is None
    assert method == "missing_prior_period"


def test_ttm_eps_uses_cumulative_quarterly_eps():
    by_period = {
        "2025Q4": {"period": "2025Q4", "EPS": 10.0},
        "2025Q1": {"period": "2025Q1", "EPS": 2.0},
        "2026Q1": {"period": "2026Q1", "EPS": 3.0},
    }
    value, method = _ttm_eps(by_period, by_period["2026Q1"])
    assert method == "ttm"
    assert value == 11.0  # 10 + 3 - 2


def test_render_sina_valuation_uses_raw_close_and_ttm(monkeypatch):
    monkeypatch.setattr(playwright_tools, "_sina_valuation_rows", lambda *_: _rows())
    raw_bars = [
        {"date": "2026-06-30", "close": 300.0},
        {"date": "2026-03-31", "close": 280.0},
        {"date": "2025-12-31", "close": 250.0},
    ]
    text = _render_sina_valuation(
        "600519", "2026-08-24", 320.0, "2026-08-24", raw_bars
    )
    assert text is not None
    assert "2026-06-30" in text
    assert "PE(TTM): 20.00" in text
    assert "PB: 14.55" in text
    assert "2026-06-30 | 300.00" in text


def test_find_statement_column_prefers_attributable_equity():
    import pandas as pd

    frame = pd.DataFrame(
        columns=["所有者权益(或股东权益)合计", "归属于母公司股东权益合计"]
    )
    column = _find_statement_column(
        frame,
        (
            "归属于母公司所有者权益合计",
            "归属于母公司股东权益合计",
            "所有者权益(或股东权益)合计",
        ),
    )
    assert column == "归属于母公司股东权益合计"


def test_raw_close_falls_back_to_tencent_bfq(monkeypatch):
    import pandas as pd

    class _FailingClient:
        def stock_kline_full(self, code, days, fqt=None):
            return {"success": False, "error": "timeout"}

    monkeypatch.setattr(
        playwright_tools, "_get_client", lambda: _FailingClient()
    )
    monkeypatch.setattr(
        "tradingagents.dataflows.a_stock._tencent_raw_kline",
        lambda code, datalen=800: pd.DataFrame(
            [
                {"Date": "2026-08-20", "Close": 10.0},
                {"Date": "2026-08-24", "Close": 12.0},
            ]
        ),
    )

    raw = _raw_close_as_of("601336", "2026-08-24")
    assert raw is not None
    close, day, bars = raw
    assert close == 12.0
    assert day == "2026-08-24"
    assert len(bars) == 2


def test_historical_valuation_fails_closed_without_raw_price(monkeypatch):
    monkeypatch.setattr(playwright_tools, "_raw_close_as_of", lambda *_: None)
    text = get_historical_valuation.invoke(
        {"code": "600519", "curr_date": "2026-08-24"}
    )
    assert "无法取得" in text
    assert "不要用当前快照或前复权价替代" in text
