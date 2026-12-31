"""F10 snapshot tools must cut dated sections and omit undatable snapshots."""

from __future__ import annotations

from datetime import date

import pytest

from tradingagents.agents.utils import playwright_tools as pt
from tradingagents.dataflows import a_stock
from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import f10_cache

HISTORICAL = "2026-01-05"
TODAY = date.today().isoformat()


class _FakeF10Client:
    def stock_basic(self, code):
        return {
            "success": True,
            "data": {
                "name": "测试股份",
                "总股本": 10.0,
                "流通股本": 8.0,
                "限售A股": 2.0,
                "shareHistory": [
                    {"date": "2025-12-31", "totalShares": 9.0},
                    {"date": "2026-06-30", "totalShares": 10.0},
                ],
            },
        }

    def stock_homepage(self, code):
        return {
            "success": True,
            "data": {
                "name": "测试股份",
                "pe_dynamic": 20.0,
                "pe_static": 18.0,
                "pb": 3.0,
                "total_mcap_yi": 1000.0,
                "total_shares_yi": 10.0,
                "float_shares_yi": 8.0,
                "pledge_shares": 0.1,
                "pledge_ratio": 1.0,
                "category": "大盘",
            },
        }

    def stock_dividend(self, code):
        return {
            "success": True,
            "data": {
                "programme": {
                    "status_code": 0,
                    "data": {
                        "page_result": {
                            "total": 2,
                            "data": [
                                {
                                    "date": "2025-12-31",
                                    "dividend_plan": "10派1",
                                    "equity_registration_date": "2026-06-20",
                                    "ex_dividend_date": "2026-06-21",
                                    "stock_dividend_total": 1e8,
                                    "payment_rate": 0.3,
                                    "progress_name": "实施",
                                },
                                {
                                    "date": "2024-12-31",
                                    "dividend_plan": "10派2",
                                    "equity_registration_date": "2025-06-20",
                                    "ex_dividend_date": "2025-06-21",
                                    "stock_dividend_total": 2e8,
                                    "payment_rate": 0.4,
                                    "progress_name": "实施",
                                },
                            ],
                        }
                    },
                },
                "label": {"status_code": 0, "data": [{"name": "高股息"}]},
            },
        }

    def stock_industry_peers(self, code):
        return {
            "success": True,
            "data": {
                "industry": "白酒",
                "companyRank": "1/10",
                "peers": [{"name": "同行A", "ROE": "20%"}],
            },
        }

    def stock_holder(self, code):
        return {
            "success": True,
            "data": {
                "shareHolderCount": [
                    {"date": "2025-12-31", "股东总人数": "10万"},
                    {"date": "2026-06-30", "股东总人数": "9万"},
                ],
                "top10Holders": [
                    {"period": "2025-12-31", "holders": [{"name": "股东A"}]},
                    {"period": "2026-06-30", "holders": [{"name": "股东B"}]},
                ],
                "top10Shareholders": [
                    {"period": "2026-06-30", "holders": [{"name": "股东C"}]}
                ],
                "exitedFloatHolders": [{"name": "退出A"}],
                "peerComparison": {"topIncrease": [{"name": "同行B"}]},
            },
        }

    def stock_equity_history(self, code):
        return {
            "success": True,
            "data": {
                "shareStructure": [
                    {"date": "2025-12-31", "label": "总股本", "value": "9亿"},
                    {"date": "2026-06-30", "label": "总股本", "value": "10亿"},
                ],
                "historicalChanges": [
                    {"date": "2025-12-31", "reason": "增发", "totalAfter": "9亿"},
                    {"date": "2026-06-30", "reason": "送转", "totalAfter": "10亿"},
                ],
            },
        }

    def stock_position(self, code):
        return {
            "success": True,
            "data": {
                "institutionSummary": [
                    {"period": "2025-12-31", "label": "机构数量(家)", "value": "10"},
                    {"period": "2026-06-30", "label": "机构数量(家)", "value": "12"},
                ],
                "institutionDetail": [
                    {"name": "基金A", "shares": "1亿", "ratio": "2%", "change": "新进"}
                ],
            },
        }


@pytest.fixture(autouse=True)
def temp_f10_cache(tmp_path):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    f10_cache.clear_cache()
    yield
    data_config.set_config(old)


@pytest.fixture()
def fake_f10(monkeypatch):
    monkeypatch.setattr(pt, "_get_client", lambda: _FakeF10Client())


def test_stock_basic_historical_filters_history_and_omits_current_shares(fake_f10):
    text = pt.get_stock_basic.invoke({"code": "600519", "curr_date": HISTORICAL})
    assert "2025-12-31" in text
    assert "2026-06-30" not in text
    assert "A股总股本" not in text
    assert "历史分析" in text


def test_stock_basic_current_keeps_current_shares(fake_f10):
    text = pt.get_stock_basic.invoke({"code": "600519", "curr_date": TODAY})
    assert "A股总股本" in text
    assert "2026-06-30" in text


def test_stock_homepage_historical_omits_valuation(fake_f10):
    text = pt.get_stock_homepage.invoke({"code": "600519", "curr_date": HISTORICAL})
    assert "PE(动态)" not in text
    assert "总市值" not in text
    assert "未来函数警告" in text


def test_stock_dividend_historical_drops_future_ex_date(fake_f10):
    text = pt.get_stock_dividend.invoke({"code": "600519", "curr_date": HISTORICAL})
    assert "10派2" in text
    assert "10派1" not in text
    assert "高股息" not in text
    assert "当前分红诊断" in text


def test_stock_industry_peers_historical_omits_snapshot(fake_f10):
    text = pt.get_stock_industry_peers.invoke(
        {"code": "600519", "curr_date": HISTORICAL}
    )
    assert "同行A" not in text
    assert "1/10" not in text
    assert "未来函数警告" in text


def test_stock_holder_historical_filters_periods_and_snapshots(fake_f10):
    text = pt.get_stock_holder.invoke({"code": "600519", "curr_date": HISTORICAL})
    assert "2025-12-31" in text
    assert "2026-06-30" not in text
    assert "股东B" not in text
    assert "退出A" not in text
    assert "同业股东人数" not in text


def test_stock_equity_history_historical_filters_dates(fake_f10):
    text = pt.get_stock_equity_history.invoke(
        {"code": "600519", "curr_date": HISTORICAL}
    )
    assert "2025-12-31" in text
    assert "2026-06-30" not in text
    assert "送转" not in text


def test_stock_position_historical_filters_summary_and_omits_detail(fake_f10):
    text = pt.get_stock_position.invoke({"code": "600519", "curr_date": HISTORICAL})
    assert "2025-12-31" in text
    assert "2026-06-30" not in text
    assert "基金A" not in text
    assert "历史分析已略去" in text


def test_date_le_accepts_chinese_report_period_labels():
    assert pt._date_le("2026三季报", "2026-12-18")
    assert pt._date_le("2025年报", "2026-01-02")
    assert not pt._date_le("2026三季报", "2026-09-01")
    assert not pt._date_le("2026中报", "2026-06-01")


def test_stock_position_historical_keeps_detail_when_period_within_cutoff(monkeypatch):
    class ClientWithDetailPeriod:
        def stock_position(self, code):
            return {
                "success": True,
                "data": {
                    "institutionSummary": [
                        {
                            "period": "2025-12-31",
                            "label": "机构数量(家)",
                            "value": "10",
                        },
                        {
                            "period": "2026-06-30",
                            "label": "机构数量(家)",
                            "value": "12",
                        },
                    ],
                    "institutionDetail": [
                        {
                            "name": "基金A",
                            "shares": "1亿",
                            "ratio": "2%",
                            "change": "新进",
                        }
                    ],
                    "institutionDetailPeriod": "2025-12-31",
                },
            }

    monkeypatch.setattr(pt, "_get_client", lambda: ClientWithDetailPeriod())
    text = pt.get_stock_position.invoke(
        {"code": "600519", "curr_date": HISTORICAL}
    )
    assert "2025-12-31" in text
    assert "基金A" in text
    assert "2026-06-30" not in text


def test_fundamentals_historical_uses_recomputed_valuation(monkeypatch):
    import pandas as pd

    from tradingagents.dataflows import historical_valuation as hv

    def live_source(*a, **k):
        raise AssertionError("历史分析不该再取实时快照")

    monkeypatch.setattr(a_stock, "_tencent_quote", live_source)
    monkeypatch.setattr(a_stock, "_mootdx_call", lambda *a, **k: None)
    monkeypatch.setattr(a_stock, "_get_financial_report_sina", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(
        hv,
        "_fetch_raw_price",
        lambda *a, **k: {
            "close": None,
            "date": None,
            "bars": [],
            "failed": True,
            "reason": "failed",
        },
    )

    text = a_stock.get_fundamentals("600519", HISTORICAL)

    assert "已略去实时行情、估值、财务快照和机构一致预期" in text
    assert "分析日估值" in text
    assert "估值与实时基本面" not in text


def test_profit_forecast_historical_explains_omission():
    text = a_stock.get_profit_forecast("600519", HISTORICAL)
    assert "历史分析已略去机构一致预期和前向估值" in text
    assert "没有历史版本" in text
    assert "一致预期" in text
    assert "历史分析" in text


def test_company_events_historical_filters_dated_sections(monkeypatch):
    class FakePlaywrightClient:
        def company_events(self, code):
            return {
                "success": True,
                "data": {
                    "events": [
                        {"date": "2025-12-01", "description": "旧事件"},
                        {"date": "2026-02-01", "description": "未来事件"},
                    ],
                    "executive_changes": [
                        {"date": "2025-12-02", "person": "张三"},
                        {"date": "2026-02-02", "person": "李四"},
                    ],
                    "shareholder_changes": [
                        {"announcement_date": "2025-12-03", "shareholder": "股东A"},
                        {"announcement_date": "2026-02-03", "shareholder": "股东B"},
                    ],
                    "guarantees": [{"amount": "1亿"}],
                    "violations": [
                        {"date": "2025-12-04", "description": "旧违规"},
                        {"date": "2026-02-04", "description": "未来违规"},
                    ],
                    "research_visits": [{"category": "调研", "institutions": "机构A"}],
                },
            }

    monkeypatch.setattr(
        "playwright_service.client.PlaywrightClient", FakePlaywrightClient
    )
    monkeypatch.setattr(
        a_stock, "_fetch_institution_research_em", lambda code, curr_date=None: []
    )
    text = a_stock.get_company_events("600519", HISTORICAL)
    assert "旧事件" in text
    assert "未来事件" not in text
    assert "张三" in text
    assert "李四" not in text
    assert "股东A" in text
    assert "股东B" not in text
    assert "机构A" not in text
    assert "历史分析" in text
