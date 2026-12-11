"""Playwright fund flow must filter its dated series for a historical run."""

from __future__ import annotations

from tradingagents.dataflows import playwright_vendor


class _FakeClient:
    def fund_flow(self, ticker):
        return {
            "success": True,
            "data": {
                "stock_name": "测试股份",
                "fund_flow": [
                    {"date": "2025-12-31", "main_force_net": 100.0, "volume": 10.0},
                    {"date": "2026-02-01", "main_force_net": 200.0, "volume": 20.0},
                ],
                "dde_retail_quantity": [
                    {"date": "2025-12-31", "dde_retail_qty": -1.0},
                    {"date": "2026-02-01", "dde_retail_qty": 2.0},
                ],
                "concepts": [{"category": "股票特征", "label": "白酒"}],
            },
        }


def test_historical_fund_flow_filters_future_rows(monkeypatch):
    monkeypatch.setattr(playwright_vendor, "_get_client", lambda: _FakeClient())

    text = playwright_vendor.get_fund_flow_playwright("600519", "2026-01-05")

    assert "2025-12-31" in text
    assert "2026-02-01" not in text
    assert "白酒" not in text
    assert "未来函数警告" in text
