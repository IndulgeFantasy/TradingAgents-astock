"""The playwright profit-forecast vendor must not leak current consensus."""

from __future__ import annotations

from tradingagents.dataflows import playwright_vendor


def test_historical_profit_forecast_returns_notice_only(monkeypatch):
    def fail_client():
        raise AssertionError("historical forecast must not fetch the current page")

    monkeypatch.setattr(playwright_vendor, "_get_client", fail_client)

    text = playwright_vendor.get_profit_forecast_playwright(
        "600519", "2026-01-05"
    )

    assert "未来函数警告" in text
    assert "一致预期" in text
    assert "EPS一致预期" not in text
    assert "Forward PE" not in text
    assert "买入" not in text
    assert "研报评级:" not in text
