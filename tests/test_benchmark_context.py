"""Point-in-time benchmark context for the market analyst."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest
from stockstats import wrap

from tradingagents.agents.utils.technical_indicators_tools import (
    get_benchmark_context,
    wilder_rsi,
)
from tradingagents.dataflows.qfq_daily import QfqSeries


def _series(code: str, *, step: float) -> QfqSeries:
    bars = []
    cursor = date(2025, 6, 2)
    price = 100.0
    while len(bars) < 300:
        if cursor.weekday() < 5:
            bars.append(
                {
                    "date": cursor.isoformat(),
                    "open": price,
                    "high": price * 1.01,
                    "low": price * 0.99,
                    "close": price,
                    "volume": 1_000,
                }
            )
            price *= 1.0 + step
        cursor += timedelta(days=1)
    return QfqSeries(
        code=code,
        bars=bars,
        source="test",
        basis="qfq",
        as_of=bars[-1]["date"],
        fetched_at="2026-08-24T00:00:00",
        revision="1",
    )


def test_benchmark_context_reports_relative_strength(monkeypatch):
    series = {
        "000300": _series("000300", step=0.001),
        "600519": _series("600519", step=0.002),
    }
    monkeypatch.setattr(
        "tradingagents.dataflows.qfq_daily.get_qfq_daily",
        lambda code, curr_date, min_bars=260, **kwargs: series.get(code),
    )

    text = get_benchmark_context.invoke(
        {"symbol": "600519", "curr_date": "2026-08-24"}
    )

    assert "沪深300" in text
    assert "相对收益" in text
    assert "60日" in text
    assert "提示" in text
    assert "+" in text


def test_benchmark_context_fails_closed_without_index(monkeypatch):
    monkeypatch.setattr(
        "tradingagents.dataflows.qfq_daily.get_qfq_daily",
        lambda code, curr_date, min_bars=260, **kwargs: None,
    )

    text = get_benchmark_context.invoke(
        {"symbol": "600519", "curr_date": "2026-08-24"}
    )

    assert "不可用" in text
    assert "不要用当前指数快照替代" in text


def test_wilder_rsi_matches_stockstats_and_differs_from_simple_rsi():
    # 260 bars up, then 14 bars down and one small bounce: Wilder keeps
    # earlier gains in its smoothed average, while a simple 14-day average
    # collapses toward zero.
    closes = [100.0 + i * 0.2 for i in range(260)]
    closes += [closes[-1] - i * 0.8 for i in range(1, 15)]
    closes.append(closes[-1] + 0.8)
    values = pd.Series(closes)

    expected = float(wrap(pd.DataFrame({"close": values}))["rsi"].iloc[-1])
    actual = wilder_rsi(values)
    assert actual == pytest.approx(expected, abs=1e-9)

    delta = values.diff()
    gain = delta.clip(lower=0).rolling(14).mean().iloc[-1]
    loss = (-delta.clip(upper=0)).rolling(14).mean().iloc[-1]
    simple = 100.0 - 100.0 / (1.0 + gain / loss)
    assert actual > simple + 5.0
