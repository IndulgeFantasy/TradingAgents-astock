"""Indicators use the shared qfq series and report a missing current bar honestly."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from tradingagents.dataflows import a_stock
from tradingagents.dataflows import qfq_daily
from tradingagents.dataflows.qfq_daily import QfqSeries


def _series(end: str, days: int = 260):
    last = date.fromisoformat(end)
    bars = []
    for index in range(days):
        day = last - timedelta(days=days - index - 1)
        close = 10 + index * 0.01
        bars.append(
            {
                "date": day.isoformat(),
                "open": close - 0.02,
                "high": close + 0.05,
                "low": close - 0.05,
                "close": close,
                "volume": 1000 + index,
                "turnover": 1.0,
                "pctChg": 0.1,
                "amplitude": 1.0,
            }
        )
    return QfqSeries(
        code="600050",
        bars=bars,
        source="playwright/eastmoney",
        basis="qfq",
        as_of=bars[-1]["date"],
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        revision="final",
    )


def test_indicator_returns_current_day_value(monkeypatch):
    series = _series("2026-12-11")
    monkeypatch.setattr(qfq_daily, "get_qfq_daily", lambda *a, **k: series)

    text = a_stock.get_indicators("600050", "rsi", "2026-12-11", 10)

    assert "2026-12-11: N/A" not in text
    assert "2026-12-11:" in text
    assert "数据源: playwright/eastmoney | 前复权" in text


def test_missing_current_bar_names_the_latest_available_date(monkeypatch):
    series = _series("2026-12-10")
    monkeypatch.setattr(qfq_daily, "get_qfq_daily", lambda *a, **k: series)

    text = a_stock.get_indicators("600050", "rsi", "2026-12-11", 10)

    assert "数据源尚无 2026-12-11 日K（最新 2026-12-10）" in text
    assert "Not a trading day" not in text


def test_provider_failure_is_explicit_and_has_no_raw_fallback(monkeypatch):
    monkeypatch.setattr(qfq_daily, "get_qfq_daily", lambda *a, **k: None)
    monkeypatch.setattr(
        a_stock,
        "_load_ohlcv_astock",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("indicators must not fall back to mootdx raw bars")
        ),
    )

    text = a_stock.get_indicators("600050", "rsi", "2026-12-11", 10)

    assert "K线源不可用" in text
    assert "未复权兜底数据" in text
