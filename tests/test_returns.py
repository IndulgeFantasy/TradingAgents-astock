"""Post-decision returns: next common session open -> horizon close, benchmark calendar."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from tradingagents.graph.returns import fetch_return_observation, fetch_returns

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
    """Bars whose open == close == price (entry open equals that day's price)."""
    return [
        {"date": day, "open": price, "close": price}
        for day, price in zip(dates, prices)
    ]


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


def test_entry_is_next_session_open_and_exit_is_horizon_close():
    stock = _bars(BENCH_DATES, [100, 101, 102, 103, 104, 106, 107, 108])
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        obs = fetch_return_observation("688017", "2026-01-05", 5, today="2026-12-11")

    assert obs is not None
    assert obs.entry_date == "2026-01-06"  # strictly after analysis date
    assert obs.exit_date == "2026-01-13"  # 5 benchmark sessions after entry
    assert obs.raw == pytest.approx(107.0 / 101.0 - 1.0)
    assert obs.benchmark_return == pytest.approx(4060.0 / 4010.0 - 1.0)
    assert obs.alpha == pytest.approx((107.0 / 101.0 - 1.0) - (4060.0 / 4010.0 - 1.0))
    assert obs.actual_days == 5
    payload = obs.as_dict()
    assert payload["price_convention"] == "next_common_open_to_close"
    assert payload["entry"]["price_kind"] == "next_common_open"
    assert payload["entry"]["open"] == pytest.approx(101.0)
    assert payload["exit"]["price_kind"] == "close"


def test_entry_uses_open_not_close_or_analysis_day_price():
    stock = [
        {"date": "2026-01-05", "open": 100.0, "close": 100.0},
        {"date": "2026-01-06", "open": 90.0, "close": 95.0},
    ] + [
        {"date": day, "open": 96.0 + i, "close": 96.0 + i}
        for i, day in enumerate(BENCH_DATES[2:], start=2)
    ]
    # Exit at 01-13 should use close on 01-13, not open.
    stock[-2] = {"date": "2026-01-13", "open": 200.0, "close": 99.0}
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        obs = fetch_return_observation("688017", "2026-01-05", 5, today="2026-12-11")

    assert obs is not None
    assert obs.entry_date == "2026-01-06"
    assert obs.exit_date == "2026-01-13"
    assert obs.raw == pytest.approx(99.0 / 90.0 - 1.0)


def test_suspension_mid_window_does_not_shift_the_exit():
    # Stock has no bar on 01-07; exit still trims to the last stock close in
    # the benchmark window (01-12), so the window is reported as 4 sessions.
    stock = _bars(
        ["2026-01-05", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12"],
        [100, 102, 103, 104, 106],
    )
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        obs = fetch_return_observation("688017", "2026-01-05", 5, today="2026-12-11")

    assert obs is not None
    assert obs.entry_date == "2026-01-07"  # first common session after 01-05
    assert obs.exit_date == "2026-01-12"
    assert obs.actual_days == 3  # 01-07 -> 01-12 in benchmark sessions
    assert obs.truncated is True
    assert obs.raw == pytest.approx(106.0 / 102.0 - 1.0)
    assert obs.alpha == pytest.approx(
        (106.0 / 102.0 - 1.0) - (4050.0 / 4020.0 - 1.0)
    )


def test_suspension_on_next_session_shifts_to_first_common_session():
    stock = _bars(
        ["2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12", "2026-01-13", "2026-01-14"],
        [101, 102, 103, 104, 106, 107],
    )
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        obs = fetch_return_observation("688017", "2026-01-05", 5, today="2026-12-11")

    assert obs is not None
    assert obs.entry_date == "2026-01-07"
    assert obs.exit_date == "2026-01-14"
    assert obs.actual_days == 5
    assert obs.raw == pytest.approx(107.0 / 101.0 - 1.0)
    assert obs.alpha == pytest.approx(
        (107.0 / 101.0 - 1.0) - (4070.0 / 4020.0 - 1.0)
    )


def test_a_later_bar_after_the_exit_is_never_used():
    # Target exit is 01-13, missing; 999 on 01-14 must not leak into the exit.
    stock = _bars(
        ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12", "2026-01-14"],
        [100, 101, 102, 103, 104, 105, 999],
    )
    bench = _bars(BENCH_DATES, BENCH_PRICES)

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        obs = fetch_return_observation("688017", "2026-01-05", 5, today="2026-12-11")

    assert obs is not None
    assert obs.exit_date == "2026-01-12"
    assert obs.actual_days == 4
    assert obs.truncated is True
    assert obs.raw == pytest.approx(105.0 / 101.0 - 1.0)


def test_shorter_benchmark_reports_a_partial_window():
    bench = _bars(BENCH_DATES[:4], BENCH_PRICES[:4])
    stock = _bars(BENCH_DATES[:4], [100, 102, 104, 106])

    with patch(
        "tradingagents.agents.utils.playwright_tools._get_client",
        return_value=_FakeClient(stock, bench),
    ):
        obs = fetch_return_observation("688017", "2026-01-05", 5, today="2026-12-11")

    assert obs is not None
    assert obs.entry_date == "2026-01-06"
    assert obs.exit_date == "2026-01-08"
    assert obs.actual_days == 2
    assert obs.raw == pytest.approx(106.0 / 102.0 - 1.0)
    assert obs.benchmark_return == pytest.approx(4030.0 / 4010.0 - 1.0)


def test_one_session_is_not_enough_to_settle():
    bench = _bars(BENCH_DATES[:2], BENCH_PRICES[:2])
    stock = _bars(["2026-01-06"], [100])

    assert _fetch(stock, bench) == (None, None, None)


def test_entry_gap_longer_than_fifteen_days_is_retried():
    bench = _bars(
        BENCH_DATES
        + ["2026-01-15", "2026-01-16", "2026-01-19", "2026-01-20", "2026-01-21", "2026-01-22"],
        BENCH_PRICES + [4080, 4090, 4100, 4110, 4120, 4130],
    )
    stock = _bars(["2026-01-22", "2026-01-23"], [100, 101])

    assert _fetch(stock, bench) == (None, None, None)


def test_missing_entry_open_is_retried_not_filled_from_close():
    stock = [
        {"date": "2026-01-05", "open": 100.0, "close": 100.0},
        {"date": "2026-01-06", "close": 101.0},
        {"date": "2026-01-07", "open": 102.0, "close": 103.0},
    ]
    bench = _bars(BENCH_DATES, BENCH_PRICES)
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
        prices = BENCH_PRICES if ticker == BENCHMARK else [100, 101, 102, 103, 104, 106, 107, 108]
        return pd.DataFrame(
            {
                "Date": pd.to_datetime(BENCH_DATES[: len(prices)]),
                "Open": prices,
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
    assert observation.entry_date == "2026-01-06"
    assert observation.raw == pytest.approx(107.0 / 101.0 - 1.0)
    assert observation.alpha == pytest.approx(
        (107.0 / 101.0 - 1.0) - (4060.0 / 4010.0 - 1.0)
    )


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
