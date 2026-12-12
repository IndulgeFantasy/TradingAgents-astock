"""Point-in-time benchmark context for the market analyst."""

from __future__ import annotations

from datetime import date, timedelta

from tradingagents.agents.utils.technical_indicators_tools import (
    get_benchmark_context,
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
