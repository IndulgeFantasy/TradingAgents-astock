"""Remaining pure-snapshot tools must not answer a historical date with today."""

from __future__ import annotations

from tradingagents.agents.utils import financial_rigor
from tradingagents.dataflows import a_stock


def test_industry_comparison_historical_omits_snapshot(monkeypatch):
    def fail_client(*args, **kwargs):
        raise AssertionError("historical industry comparison must not fetch")

    monkeypatch.setattr(
        "playwright_service.client.PlaywrightClient", fail_client
    )

    text = a_stock.get_industry_comparison("600519", "2026-01-05")

    assert "未来函数警告" in text
    assert "行业横向对比" in text
    assert "涨跌幅" not in text or "已略去" in text


def test_verify_stock_valuation_historical_omits_snapshot(monkeypatch):
    monkeypatch.setattr(
        financial_rigor,
        "_get_client",
        lambda: (_ for _ in ()).throw(
            AssertionError("historical valuation must not fetch")
        ),
        raising=False,
    )

    text = financial_rigor.verify_stock_valuation.invoke(
        {"code": "600519", "curr_date": "2026-01-05"}
    )

    assert "未来函数警告" in text
    assert "估值验算" in text
    assert "PE" in text
    assert "已略去" in text
