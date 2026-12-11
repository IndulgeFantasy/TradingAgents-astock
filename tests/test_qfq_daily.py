"""Shared qfq daily series: cache, point-in-time filter and fallback."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import qfq_daily
from tradingagents.dataflows.qfq_daily import QfqSeries, get_qfq_daily


def _bars(days=5, end="2026-12-11", turnover=True):
    last = date.fromisoformat(end)
    result = []
    for index in range(days):
        day = last - timedelta(days=days - index - 1)
        result.append(
            {
                "date": day.isoformat(),
                "open": 10.0 + index,
                "high": 10.5 + index,
                "low": 9.5 + index,
                "close": 10.2 + index,
                "volume": 1000 + index,
                "turnover": 1.0 + index if turnover else None,
                "pctChg": 1.0,
                "amplitude": 2.0,
            }
        )
    return result


def _series(bars, source="playwright/eastmoney"):
    return QfqSeries(
        code="600050",
        bars=bars,
        source=source,
        basis="qfq",
        as_of=bars[-1]["date"],
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        revision="preliminary",
    )


@pytest.fixture(autouse=True)
def temp_cache(tmp_path, monkeypatch):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    monkeypatch.setattr(qfq_daily, "_LOCKS", {})
    yield
    data_config.set_config(old)


def test_first_call_fetches_and_second_uses_cache(monkeypatch):
    calls = []
    monkeypatch.setattr(
        qfq_daily,
        "_from_playwright",
        lambda code, days: calls.append(code) or _series(_bars(5)),
    )

    first = get_qfq_daily("600050", "2026-12-11", min_bars=3)
    second = get_qfq_daily("600050", "2026-12-11", min_bars=3)

    assert first is not None and second is not None
    assert calls == ["600050"]
    assert first.source == "playwright/eastmoney"


def test_more_bars_forces_a_refetch(monkeypatch):
    calls = []
    monkeypatch.setattr(
        qfq_daily,
        "_from_playwright",
        lambda code, days: calls.append(days) or _series(_bars(5)),
    )
    get_qfq_daily("600050", "2026-12-11", min_bars=3)
    get_qfq_daily("600050", "2026-12-11", min_bars=6)
    assert len(calls) == 2


def test_curr_date_filters_future_bars(monkeypatch):
    monkeypatch.setattr(
        qfq_daily,
        "_from_playwright",
        lambda code, days: _series(_bars(5, end="2026-12-11")),
    )
    series = get_qfq_daily("600050", "2026-12-10", min_bars=3)
    assert series is not None
    assert series.as_of == "2026-12-10"
    assert all(bar["date"] <= "2026-12-10" for bar in series.bars)


def test_playwright_failure_falls_back_to_tencent(monkeypatch):
    monkeypatch.setattr(
        qfq_daily, "_from_playwright", lambda code, days: None
    )
    monkeypatch.setattr(
        qfq_daily,
        "_from_tencent",
        lambda code, days: _series(_bars(5, turnover=False), source="tencent/qfq"),
    )
    series = get_qfq_daily("600050", "2026-12-11", min_bars=3)
    assert series is not None
    assert series.source == "tencent/qfq"
    assert all(bar.get("turnover") is None for bar in series.bars)


def test_both_sources_failing_returns_none(monkeypatch):
    monkeypatch.setattr(
        qfq_daily, "_from_playwright", lambda code, days: None
    )
    monkeypatch.setattr(
        qfq_daily, "_from_tencent", lambda code, days: None
    )
    assert get_qfq_daily("600050", "2026-12-11", min_bars=3) is None


def test_require_turnover_retries_playwright_after_tencent_cache(monkeypatch):
    monkeypatch.setattr(
        qfq_daily, "_from_playwright", lambda code, days: None
    )
    monkeypatch.setattr(
        qfq_daily,
        "_from_tencent",
        lambda code, days: _series(_bars(5, turnover=False), source="tencent/qfq"),
    )
    first = get_qfq_daily("600050", "2026-12-11", min_bars=3)
    assert first is not None and first.source == "tencent/qfq"

    monkeypatch.setattr(
        qfq_daily,
        "_from_playwright",
        lambda code, days: _series(_bars(5, turnover=True)),
    )
    second = get_qfq_daily(
        "600050", "2026-12-11", min_bars=3, require_turnover=True
    )
    assert second is not None
    assert second.source == "playwright/eastmoney"
    assert any(bar.get("turnover") is not None for bar in second.bars)


def test_contract_version_invalidates_cache(monkeypatch):
    calls = []
    monkeypatch.setattr(
        qfq_daily,
        "_from_playwright",
        lambda code, days: calls.append(days) or _series(_bars(5)),
    )
    get_qfq_daily("600050", "2026-12-11", min_bars=3)
    monkeypatch.setattr(qfq_daily, "QFQ_CONTRACT_VERSION", 999)
    get_qfq_daily("600050", "2026-12-11", min_bars=3)
    assert len(calls) == 2
