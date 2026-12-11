"""Post-decision returns use the benchmark calendar, not per-series row offsets."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from tradingagents.graph.returns import fetch_returns

BENCHMARK = "000300"
BENCH_DATES = [
    "2026-01-05",
    "2026-01-06",
    "2026-01-07",
    "2026-01-08",
    "2026-01-09",
    "2026-01-12",
    "2026-01-13",
    "2026-01-14",
]
BENCH_PRICES = [4000.0, 4010.0, 4020.0, 4030.0, 4040.0, 4050.0, 4060.0, 4070.0]


def _bars(dates, prices):
    return [{"date": day, "close": price} for day, price in zip(dates, prices)]


class _FakeClient:
    def __init__(self, stock, bench):
        self._stock = stock
        self._bench = bench
        self.calls = []

    def stock_kline_full(self, code, days, fqt=None):
        self.calls.append((code, days, fqt))
        if code == BENCHMARK:
            return {"success": True, "data": self._bench}
        return {"success": True, "data": self._stock}


def _fetch(stock, bench, trade_date="2026-01-05"):
    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        return fetch_returns("688017", trade_date, 5)


def test_normal_week_uses_benchmark_sessions():
    stock = _bars(BENCH_DATES, [100, 101, 102, 103, 104, 106, 107, 108])
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    raw, alpha, days = _fetch(stock, bench)

    assert days == 5
    assert raw == pytest.approx(0.06)
    assert alpha == pytest.approx(0.06 - 0.0125)


def test_suspension_mid_window_does_not_shift_the_exit():
    # The stock has no bar on 01-07; its exit is still the benchmark's
    # 01-12 session, with the last traded close carried to the exit.
    stock_dates = ["2026-01-05", "2026-01-06", "2026-01-08", "2026-01-09", "2026-01-12"]
    stock = _bars(stock_dates, [100, 101, 103, 104, 106])
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    raw, alpha, days = _fetch(stock, bench)

    assert days == 5, "the old row-offset logic would report 4"
    assert raw == pytest.approx(0.06)
    assert alpha == pytest.approx(0.06 - 0.0125)


def test_suspension_at_entry_shifts_both_series_to_the_first_common_session():
    stock = _bars(
        ["2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12", "2026-01-13"],
        [101, 102, 103, 104, 106, 107],
    )
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    raw, alpha, days = _fetch(stock, bench)

    assert days == 5
    assert raw == pytest.approx((107 - 101) / 101)
    assert alpha == pytest.approx((107 - 101) / 101 - (4060 - 4010) / 4010)


def test_a_later_bar_after_the_exit_is_never_used():
    # 01-12 is missing; the 999 close on 01-13 must not leak into the exit.
    stock = _bars(
        ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-13"],
        [100, 101, 102, 103, 104, 999],
    )
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    raw, alpha, days = _fetch(stock, bench)

    assert days == 4
    assert raw == pytest.approx(0.04)
    assert alpha == pytest.approx(0.04 - 0.01)


def test_shorter_benchmark_reports_a_partial_window():
    bench = _bars(BENCH_DATES[:3], BENCH_PRICES[:3])
    stock = _bars(BENCH_DATES[:3], [100, 102, 104])

    raw, alpha, days = _fetch(stock, bench)

    assert days == 2
    assert raw == pytest.approx(0.04)
    assert alpha == pytest.approx(0.04 - (4020 - 4000) / 4000)


def test_one_close_is_not_enough_to_settle():
    bench = _bars(BENCH_DATES[:2], BENCH_PRICES[:2])
    stock = _bars(BENCH_DATES[:1], [100])

    assert _fetch(stock, bench) == (None, None, None)


def test_entry_gap_longer_than_fifteen_days_is_retried():
    bench = _bars(BENCH_DATES, BENCH_PRICES)
    stock = _bars(["2026-02-02", "2026-02-03"], [100, 101])

    assert _fetch(stock, bench) == (None, None, None)


def test_returns_request_forward_adjusted_bars():
    """Long windows otherwise make the service re-fetch with fqt=0."""
    stock = _bars(BENCH_DATES, [100, 101, 102, 103, 104, 106, 107, 108])
    bench = _bars(BENCH_DATES, BENCH_PRICES)
    client = _FakeClient(stock, bench)

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=client,
    ):
        fetch_returns("688017", "2026-01-05", 5)

    assert client.calls
    assert all(fqt == 1 for _, _, fqt in client.calls)


def test_falls_back_to_tencent_qfq_when_playwright_fails(monkeypatch):
    import pandas as pd

    from tradingagents.dataflows import a_stock
    from tradingagents.graph import returns

    class FailingClient:
        def stock_kline_full(self, code, days, fqt=None):
            return {"success": False, "error": "down"}

    def fake_qfq(ticker, **kwargs):
        prices = BENCH_PRICES if ticker == BENCHMARK else [100, 101, 102, 103, 104, 106]
        return pd.DataFrame(
            {
                "Date": pd.to_datetime(BENCH_DATES[: len(prices)]),
                "Close": prices,
            }
        )

    monkeypatch.setattr(
        "tradingagents.agents.utils.playwright_tools._get_client",
        lambda: FailingClient(),
    )
    monkeypatch.setattr(a_stock, "_tencent_qfq_kline", fake_qfq)

    observation = returns.fetch_return_observation(
        "688017", "2026-01-05", 5, today="2026-12-11"
    )

    assert observation is not None
    assert observation.source == "tencent/qfq"
    assert observation.raw == pytest.approx(0.06)
    assert observation.alpha == pytest.approx(0.06 - 0.0125)


def test_fetch_failure_returns_none(monkeypatch):
    import pandas as pd

    from tradingagents.dataflows import a_stock

    monkeypatch.setattr(
        "tradingagents.agents.utils.playwright_tools._get_client",
        lambda: type(
            "Failing",
            (),
            {
                "stock_kline_full": lambda self, code, days, fqt=None: {
                    "success": False,
                    "error": "down",
                }
            },
        )(),
    )
    monkeypatch.setattr(
        a_stock, "_tencent_qfq_kline", lambda *args, **kwargs: pd.DataFrame()
    )
    assert fetch_returns("688017", "2026-01-05", 5) == (None, None, None)


def test_non_six_digit_ticker_is_rejected():
    assert fetch_returns("00700", "2026-01-05", 5) == (None, None, None)
