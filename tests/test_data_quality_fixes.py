"""Regression tests for data errors found in the 2026-12-15 audit."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from tradingagents.agents.utils import financial_rigor
from tradingagents.agents.utils import playwright_tools as pt
from tradingagents.agents.utils.playwright_tools import (
    get_f10_metrics,
    get_stock_basic,
    get_stock_equity_history,
)
from tradingagents.dataflows import a_stock
from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import f10_cache


class _F10Client:
    def stock_basic(self, code):
        return {
            "success": True,
            "data": {
                "name": "华微电子",
                "总股本": 9.6,
                "流通股本": 9.6,
                # Same date duplicated because the table has both
                # "总股本" and "A股总股本" rows.
                "shareHistory": [
                    {"date": "2026-09-30", "totalShares": 9.6},
                    {"date": "2026-06-30", "totalShares": 9.6},
                    {"date": "2026-09-30", "totalShares": 9.6},
                    {"date": "2026-06-30", "totalShares": 9.6},
                ],
            },
        }

    def stock_equity_history(self, code):
        return {
            "success": True,
            "data": {
                "shareStructure": [
                    # Noise placeholder row from the table's first row
                    {"date": "2026-09-30", "label": "股份构成", "value": "2026-09-30"},
                    {"date": "2026-06-30", "label": "股份构成", "value": "2026-06-30"},
                    {"date": "2026-09-30", "label": "总股本(股)", "value": "9.60亿"},
                    {"date": "2026-06-30", "label": "总股本(股)", "value": "9.60亿"},
                    {"date": "2026-09-30", "label": "  流通A股(股)", "value": "9.60亿"},
                ],
                "historicalChanges": [
                    {"date": "2020-08-06", "reason": "注销回购股份", "totalAfter": "9.60亿"}
                ],
            },
        }


def _adapt_pt_f10(monkeypatch):
    monkeypatch.setattr(pt, "_get_client", lambda: _F10Client())


@pytest.fixture(autouse=True)
def _isolate_f10_cache(tmp_path):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    f10_cache.clear_cache()
    yield
    data_config.set_config(old)


def test_stock_basic_deduplicates_share_history(monkeypatch):
    _adapt_pt_f10(monkeypatch)
    text = get_stock_basic.invoke({"code": "600360", "curr_date": date.today().isoformat()})
    assert text.count("2026-09-30:") == 1
    assert text.count("2026-06-30:") == 1


def test_stock_equity_history_drops_placeholder_rows(monkeypatch):
    _adapt_pt_f10(monkeypatch)
    text = get_stock_equity_history.invoke(
        {"code": "600360", "curr_date": date.today().isoformat()}
    )
    assert "股份构成: 2026-09-30" not in text
    assert "总股本(股): 2026-09-30: 9.60亿" in text
    assert "流通A股(股): 2026-09-30: 9.60亿" in text


def test_verify_stock_valuation_implied_roe_is_pb_over_pe(monkeypatch):
    class _Client:
        def stock_homepage(self, code):
            return {
                "success": True,
                "data": {
                    "name": "华微电子",
                    "pe_static": 55.33,
                    "pe_dynamic": 44.716,
                    "pb": 2.69,
                    "total_mcap_yi": 95.0,
                    "total_shares_yi": 9.6,
                    "float_shares_yi": 9.6,
                },
            }

        def financial_quarterly(self, code):
            return {
                "success": True,
                "data": [
                    {"period": "2026Q3", "EPS": 0.17, "BPS": 3.70},
                    {"period": "2025Q4", "EPS": 0.18, "BPS": 3.60},
                    {"period": "2025Q3", "EPS": 0.16, "BPS": 3.57},
                ],
            }

    monkeypatch.setattr(pt, "_get_client", lambda: _Client())
    monkeypatch.setattr(
        a_stock,
        "_tencent_quote",
        lambda codes: {"600360": {"price": 10.25}},
    )
    text = financial_rigor.verify_stock_valuation.invoke(
        {"code": "600360", "curr_date": date.today().isoformat()}
    )
    assert "隐含ROE = PB/PE = 4.86%" in text
    assert "2056" not in text
    assert "优质企业" not in text
    assert "验算PE(TTM)" in text
    assert "53.95x" in text
    assert "验算ROE(TTM)" in text


def test_f10_metrics_keeps_non_currency_unit(monkeypatch):
    snapshot = {
        "success": True,
        "code": "600360",
        "page": "operate",
        "fetched_at": "2026-12-15T20:56:25",
        "tabs": [
            {
                "label": "累计值",
                "rows": [
                    ["指标", "2025-12-31"],
                    ["半导体分立器件销量(只)", "69.89亿"],
                    ["营业收入(元)", "10亿"],
                ],
            }
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        pt, "_f10_snapshot", lambda code, page="operate": snapshot
    )
    text = get_f10_metrics.invoke(
        {"code": "600360", "curr_date": date.today().isoformat(), "query": "销量|营业收入"}
    )
    assert "6,989,000,000.00 只" in text
    assert "6,989,000,000.00 元" not in text
    assert "1,000,000,000.00 元" in text


def test_historical_valuation_prefers_balance_sheet_share_capital(monkeypatch):
    from tradingagents.dataflows import historical_valuation as hv

    rows = [
        {
            "date": "2026-06-30",
            "ni": 110.0,
            "eps": 11.0,
            "equity": 220.0,
            "share_capital": 11.0,
        },
        {"date": "2025-12-31", "ni": 100.0, "eps": 10.0, "equity": 200.0},
        {"date": "2025-06-30", "ni": 50.0, "eps": 5.0, "equity": 190.0},
    ]
    monkeypatch.setattr(
        hv,
        "_fetch_raw_price",
        lambda code, curr: {
            "close": 300.0,
            "date": "2026-08-24",
            "bars": [{"date": "2026-08-24", "close": 300.0}],
            "failed": False,
            "reason": "",
        },
    )
    # 通达信 xdxr 不可用时，股本退回已披露资产负债表股本（并注明未核对除权）
    monkeypatch.setattr(
        hv,
        "_historical_total_shares",
        lambda code, curr: (None, None, "通达信取数出错", [], "error"),
    )
    monkeypatch.setattr(hv, "_sina_valuation_rows", lambda code, curr: rows)
    monkeypatch.setattr(
        hv,
        "_load_sina_field_frames",
        lambda code, curr: (pd.DataFrame(), pd.DataFrame()),
    )

    text = hv.historical_valuation_text("600360", "2026-08-24")

    # shares=11 -> BPS=20, TTM EPS=160/11, PE=20.62, PB=15.00
    assert "PE（TTM）: 20.62" in text
    assert "PB（MRQ）: 15.00" in text
    assert "总股本按已披露财报股本估算，未核对除权日" in text


def test_get_fundamentals_does_not_render_rating_rows_as_eps(monkeypatch):
    monkeypatch.setattr(
        a_stock,
        "_eps_forecast_playwright",
        lambda code: (
            {},
            [
                "\n--- Consensus EPS Forecast (同花顺F10 playwright) ---",
                "  无有效机构一致预期覆盖数据",
            ],
        ),
    )
    monkeypatch.setattr(a_stock, "_tencent_quote", lambda codes: {})
    monkeypatch.setattr(a_stock, "_mootdx_call", lambda *a, **k: None)
    monkeypatch.setattr(a_stock, "_em_get", lambda *a, **k: type("R", (), {"json": lambda self: {}})())
    text = a_stock.get_fundamentals("600360", date.today().isoformat())
    assert "FY公司评级" not in text
    assert "FY买 入" not in text


def test_get_profit_forecast_rejects_rating_table(monkeypatch):
    df = pd.DataFrame(
        {
            "项目": ["公司评级", "买入"],
            "预测机构数": [0, 0],
            "最小值": ["N/A", "N/A"],
            "均值": ["N/A", "N/A"],
            "最大值": ["N/A", "N/A"],
        }
    )
    monkeypatch.setattr(a_stock, "_ths_eps_forecast", lambda code: df)
    text = a_stock.get_profit_forecast("600360", date.today().isoformat())
    assert "No analyst coverage" in text
    assert "FY公司评级" not in text


def test_hot_stocks_omits_missing_metric_placeholders(monkeypatch):
    class _Resp:
        def json(self):
            return {
                "errocode": 0,
                "data": [
                    {
                        "code": "600641",
                        "name": "先导基电",
                        "reason": "SOFC+半导体设备",
                    }
                ],
            }

    monkeypatch.setattr("requests.get", lambda *a, **k: _Resp())
    text = a_stock.get_hot_stocks("2026-12-15")
    assert "600641 先导基电" in text
    assert "+% 换手%" not in text
    assert "SOFC+半导体设备" in text


def test_lockup_expiry_uses_current_eastmoney_field_names(monkeypatch):
    rows = [
        {
            "FREE_DATE": "2020-01-17 00:00:00",
            "FREE_SHARES_TYPE": "股权激励限售股份",
            "CURRENT_FREE_SHARES": 522.7,
            "FREE_RATIO": 0.005443117318,
        }
    ]

    def fake_datacenter(report_name, **kwargs):
        if ">=" in str(kwargs.get("filter_str", "")):
            return []
        return rows

    monkeypatch.setattr(a_stock, "_eastmoney_datacenter", fake_datacenter)
    text = a_stock.get_lockup_expiry("600360", "2026-12-15", forward_days=120)
    assert "股权激励限售股份" in text
    assert "522.70万股" in text
    assert "0.54%" in text
    assert "未来 120 天无待解禁" in text
