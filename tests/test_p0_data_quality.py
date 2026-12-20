"""P0 data-correctness regressions: dynamic tables, labels and identity guard."""

from __future__ import annotations

from datetime import date

import pytest

from tradingagents.agents.utils import playwright_tools as pt
from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import f10_cache
from tradingagents.dataflows import qfq_daily
from tradingagents.utils.prompt_safety import sanitize_instrument_identity


@pytest.fixture(autouse=True)
def _isolate_f10_cache(tmp_path):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    f10_cache.clear_cache()
    yield
    data_config.set_config(old)


def _peer_table(path, period, declared, rows, table_id):
    headers = [
        "股票代码", "股票简称", "排名", "每股收益(元)",
        "每股净资产(元)", "营业总收入(元)",
    ]
    return {
        "path": path,
        "period": period,
        "declared_count": declared,
        "rows": [headers] + rows,
        "table_id": table_id,
        "visible": True,
    }


def test_industry_table_selection_uses_structure_not_largest_table():
    from playwright_service.server import _select_industry_peer_table

    tertiary = _peer_table(
        "电子 -- 半导体 -- 分立器件", "2026-09-30", 4,
        [
            ["300373", "扬杰科技", "-", "2.28", "19.30", "71.83亿"],
            ["600460", "士兰微", "-", "0.32", "7.43", "109.4亿"],
            ["600360", "华微电子", "-", "0.17", "3.704", "19.49亿"],
            ["688711", "宏微科技", "-", "0.0159", "5.549", "11.82亿"],
        ],
        "hy3_table_1",
    )
    older_tertiary = _peer_table(
        "电子 -- 半导体 -- 分立器件", "2026-06-30", 4,
        [
            ["300373", "扬杰科技", "-", "1.42", "18.44", "45.15亿"],
            ["600460", "士兰微", "-", "0.31", "7.42", "72.62亿"],
            ["600360", "华微电子", "-", "0.12", "3.702", "13.26亿"],
            ["688711", "宏微科技", "-", "0.0187", "4.979", "7.38亿"],
        ],
        "hy3_table_2",
    )
    secondary = _peer_table(
        "电子 -- 半导体", "2026-09-30", 5,
        [
            ["301308", "江波龙", "1", "33.97", "67.82", "387.2亿"],
            ["001309", "德明利", "2", "27.77", "53.02", "285.6亿"],
            ["600360", "华微电子", "-", "0.17", "3.704", "19.49亿"],
            ["002371", "北方华创", "3", "7.435", "58.80", "400.0亿"],
            ["603986", "兆易创新", "4", "15.83", "109.1", "200.0亿"],
        ],
        "hy2_table_1",
    )

    # Secondary table appears first and is larger; structural signals must
    # still choose the tertiary latest-period table.
    selected = _select_industry_peer_table(
        [secondary, older_tertiary, tertiary], "600360"
    )

    assert selected is not None
    assert selected["path"] == "电子 -- 半导体 -- 分立器件"
    assert selected["period"] == "2026-09-30"
    assert selected["universe_count"] == 4
    peer_codes = {p["name"] for p in selected["peers"]}
    assert peer_codes == {"300373", "600460", "688711"}
    assert "301308" not in peer_codes
    assert selected["companyRank"].startswith("第3名")


def test_industry_table_selection_survives_renamed_headings():
    from playwright_service.server import _select_industry_peer_table

    renamed_tertiary = _peer_table(
        "", "2026-09-30", 3,
        [
            ["300373", "扬杰科技", "-", "2.28", "19.30", "71.83亿"],
            ["600360", "华微电子", "-", "0.17", "3.704", "19.49亿"],
            ["688711", "宏微科技", "-", "0.0159", "5.549", "11.82亿"],
        ],
        "hy3_table_1",
    )
    renamed_secondary = _peer_table(
        "", "2026-09-30", 3,
        [
            ["301308", "江波龙", "1", "33.97", "67.82", "387.2亿"],
            ["600360", "华微电子", "-", "0.17", "3.704", "19.49亿"],
            ["002371", "北方华创", "3", "7.435", "58.80", "400.0亿"],
        ],
        "hy2_table_1",
    )
    selected = _select_industry_peer_table(
        [renamed_secondary, renamed_tertiary], "600360"
    )
    assert selected is not None
    assert selected["depth"] == 3
    assert {p["name"] for p in selected["peers"]} == {"300373", "688711"}


def test_industry_table_selection_returns_none_when_target_missing():
    from playwright_service.server import _select_industry_peer_table

    table = _peer_table(
        "电子 -- 半导体 -- 分立器件", "2026-09-30", 2,
        [
            ["300373", "扬杰科技", "-", "2.28", "19.30", "71.83亿"],
            ["600460", "士兰微", "-", "0.32", "7.43", "109.4亿"],
        ],
        "hy3_table_1",
    )
    assert _select_industry_peer_table([table], "600360") is None


def test_f10_metrics_skips_peer_company_table(monkeypatch):
    snapshot = {
        "success": True,
        "code": "600360",
        "page": "operate",
        "fetched_at": "2026-12-15T23:27:33",
        "tabs": [
            {
                "label": "营业收入",
                "group": "",
                "caption": "",
                "rows": [
                    ["序号", "股票代码", "股票名称", "主营产品", "主营比例", "净利润"],
                    ["1", "001270", "铖昌科技", "相控阵T/R芯片", "100.00%", "0.45亿"],
                    ["2", "002185", "华天科技", "集成电路", "99.98%", "0.87亿"],
                ],
            },
            {
                "label": "累计值",
                "group": "",
                "caption": "期末值",
                "rows": [
                    ["业务名称", "2025-12-31", "2024-12-31"],
                    ["销量:半导体分立器件(只)", "69.89亿", "68.02亿"],
                    ["半导体分立器件销量(只)", "-", "67.95亿"],
                ],
            },
        ],
        "reports": [],
        "announcements": [],
        "texts": [],
        "responses": [],
    }
    monkeypatch.setattr(pt, "_f10_snapshot", lambda code, page="finance": snapshot)
    text = pt.get_f10_metrics.invoke(
        {"code": "600360", "curr_date": date.today().isoformat(), "query": "主营|毛利率|产能|销量", "page": "operate"}
    )
    assert "001270" not in text
    assert "铖昌科技" not in text
    assert "华天科技" not in text
    assert "69.89亿" in text


def test_quarterly_changes_labels_periods_and_cumulative_basis(monkeypatch):
    period = {
        "period": "2026Q3",
        "report_date": "2026-09-30",
        "YOYNI_label": "+7.38%",
        "YOYRevenue_label": "+11.69%",
        "YOYCoreProfit_label": "+10.93%",
        "ROE_label": "4.55%",
        "GrossMargin_label": "20.42%",
        "NetMargin_label": "8.41%",
        "DebtRatio_label": "35.15%",
        "ROEDiluted_label": "4.51%",
        "EPS": 0.17,
        "CFOToNP": 0.82,
        "Revenue": 19.49,
        "NetProfit": 1.60,
        "CoreProfit": 1.59,
        "BPS": 3.70,
        "CapitalReserve": 1.18,
        "RetainedEarning": 1.35,
        "CFPS": 0.14,
        "OperatingCycle": 182.19,
        "InventoryTurnover": 3.08,
        "InventoryDays": 87.78,
        "ReceivableDays": 94.41,
        "CurrentRatio": 1.34,
        "QuickRatio": 1.03,
        "ConservativeQuickRatio": 0.99,
        "EquityRatio": 0.55,
    }
    prior = {**period, "period": "2025Q3", "report_date": "2025-09-30"}

    class _Client:
        def financial_quarterly(self, code):
            return {
                "success": True,
                "data": [period, prior],
                "changes": [
                    {
                        "subject": "经营活动产生的现金流量净额(元)",
                        "current": "1.36亿",
                        "previous": "17.38亿",
                        "change_pct": "-92.16%",
                        "reason": "公司上年同期收到上海鹏盛归还的全部占用资金",
                        "period": "2026-06-30",
                    }
                ],
                "audit": [],
                "assets": [],
                "liabilities": [],
                "balance_sheet": {},
                "income_statement": {},
                "cash_flow": {},
            }

    monkeypatch.setattr(pt, "_get_client", lambda: _Client())
    message = pt.get_financial_quarterly.invoke(
        {
            "name": "get_financial_quarterly",
            "args": {"code": "600360", "curr_date": date.today().isoformat()},
            "id": "call_q",
            "type": "tool_call",
        }
    )
    text = message.content
    assert "报告期 2026-06-30" in text
    assert "2026Q2(累计)" in text
    assert "2025Q2(累计)" in text
    # The matrix latest period is 2026Q3, but this change table is 2026H1:
    # it must not be mislabeled as 2026Q3 vs 2025Q3.
    assert "2026Q3(累计)" not in text
    assert "不要把“上期”当作上一年年报" in text


def test_kline_output_has_explicit_volume_ratios_and_streak(monkeypatch):
    def fake_daily(*a, **k):
        return qfq_daily.QfqSeries(
            code="600360",
            bars=[
                {"date": "2026-12-14", "open": 9.9, "high": 10.1, "low": 9.8, "close": 9.96,
                 "pctChg": 2.79, "turnover": 8.22, "volume": 788923.0, "amplitude": 2.0},
                {"date": "2026-12-15", "open": 10.0, "high": 10.3, "low": 9.9, "close": 10.25,
                 "pctChg": 2.91, "turnover": 9.41, "volume": 903997.0, "amplitude": 2.0},
            ],
            source="playwright/eastmoney",
            basis="qfq",
            as_of="2026-12-15",
            fetched_at="2026-12-15T15:00:00",
            revision="final",
            stock_name="华微电子",
            limit_prices={},
        )

    monkeypatch.setattr(qfq_daily, "get_qfq_daily", fake_daily)
    message = pt.get_stock_kline_full.invoke(
        {
            "name": "get_stock_kline_full",
            "args": {"code": "600360", "curr_date": date.today().isoformat(), "days": 30},
            "id": "call_k",
            "type": "tool_call",
        }
    )
    text = message.content
    assert "量能统计:" in text
    assert "当日成交量/20日均量" in text
    assert "5日均量/20日均量" in text
    assert "连续上涨天数: 2 日" in text


def test_homepage_labels_f10_snapshot_date(monkeypatch):
    class _Client:
        def stock_homepage(self, code):
            return {
                "success": True,
                "data": {
                    "name": "华微电子",
                    "pe_dynamic": "44.716",
                    "pe_static": 55.33,
                    "pb": 2.69,
                    "total_mcap_yi": 95.0,
                    "total_shares_yi": 9.6,
                    "float_shares_yi": 9.6,
                    "pledge_ratio": 11.16,
                    "category": "中盘股",
                },
            }

    monkeypatch.setattr(pt, "_get_client", lambda: _Client())
    text = pt.get_stock_homepage.invoke(
        {"code": "600360", "curr_date": date.today().isoformat()}
    )
    assert "F10估值快照(通常截至上一交易日)" in text
    assert "总市值快照: 95.0亿" in text
    assert "不可直接混用" in text


def test_instrument_identity_sanitizer_removes_pollution_keeps_normal_wording():
    polluted = (
        "# 华微电子(600360 的高贝塔属性提供情绪支撑)市场情绪分析报告\n"
        "get_news(600360 的高贝塔属性提供情绪支撑, 2026-11-15)\n"
        "标的是 600360 的高贝塔属性提供情绪支撑。"
    )
    cleaned = sanitize_instrument_identity(polluted, "600360")
    assert "高贝塔属性提供情绪支撑" not in cleaned
    assert "600360" in cleaned
    assert "华微电子" in cleaned

    normal = "# 600360 的行业分析报告\n600360 的营业收入同比增长 11.69%。"
    assert sanitize_instrument_identity(normal, "600360") == normal
