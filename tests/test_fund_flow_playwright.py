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


class _AmountClient:
    def fund_flow(self, ticker):
        return {
            "success": True,
            "data": {
                "stock_name": "华微电子",
                "fund_flow": [
                    {
                        "date": "2026-12-14",
                        "main_force_net": -9147267.07,
                        "amount": 773482734.0,
                        "volume": None,
                        "close": None,
                    },
                    {
                        "date": "2026-12-15",
                        # 问财最新行是原始浮点字符串
                        "main_force_net": "5753008.530000001",
                        "amount": "9.1699352004E8",
                        "volume": None,
                        "close": None,
                    },
                ],
                "dde_retail_quantity": [
                    {"date": "2026-12-14", "dde_retail_qty": 11.531, "close": 9.96},
                    {"date": "2026-12-15", "dde_retail_qty": 47.583, "close": "10.25"},
                ],
                "concepts": [],
            },
        }


def test_fund_flow_separates_amount_from_volume_and_formats_latest_row(monkeypatch):
    monkeypatch.setattr(playwright_vendor, "_get_client", lambda: _AmountClient())

    text = playwright_vendor.get_fund_flow_playwright("600360", None)

    # Latest-row numeric strings are normalized, not printed raw
    assert "5753008.530000001" not in text
    assert "9.1699352004E8" not in text
    assert "+5,753,009" in text
    assert "916,993,520" in text
    # 成交额 is labelled separately from 成交量
    assert "成交额(元)" in text
    assert "主力净流入(元)" in text
    assert "成交量 " not in text  # no volume column when source has no volume
    # Close / pct change are surfaced for the sentiment analyst
    assert "最新交易日 2026-12-15" in text
    assert "收盘参考 10.25" in text
    assert "涨跌幅 +2.91%" in text


class _MixedColumnsClient:
    def fund_flow(self, ticker):
        return {
            "success": True,
            "data": {
                "stock_name": "测试股份",
                "fund_flow": [
                    {
                        "date": "2026-12-15",
                        "main_force_net": 100,
                        "amount": 1234567,
                        "volume": 89012,
                    }
                ],
                "dde_retail_quantity": [],
                "concepts": [],
            },
        }


def test_fund_flow_shows_both_columns_when_both_present(monkeypatch):
    monkeypatch.setattr(playwright_vendor, "_get_client", lambda: _MixedColumnsClient())

    text = playwright_vendor.get_fund_flow_playwright("600360", None)

    assert "成交额(元)" in text
    assert "1,234,567" in text
    assert "89,012" in text


class _DdeCountClient:
    def fund_flow(self, ticker):
        return {
            "success": True,
            "data": {
                "stock_name": "测试股份",
                "fund_flow": [
                    {"date": "2026-12-15", "main_force_net": 1, "amount": 2}
                ],
                "dde_retail_quantity": [
                    {"date": f"2026-11-{day:02d}", "dde_retail_qty": 1.0}
                    for day in range(1, 31)
                ],
                "concepts": [],
            },
        }


def test_dde_count_matches_displayed_rows(monkeypatch):
    monkeypatch.setattr(playwright_vendor, "_get_client", lambda: _DdeCountClient())

    text = playwright_vendor.get_fund_flow_playwright("600360", None)

    assert "近30日数据（仅显示最近20日）" in text
    assert "2026-11-01" not in text
    assert "2026-11-30" in text
    assert "全样本(30日)均值: +1.00" in text
    assert "最近20日均值: +1.00" in text
    assert "近5日均值: +1.00" in text
