"""Regression tests for P0 data-correctness fixes (period attribution, market,
F10 sanity guards, dividend ratio wording, lockup tools)."""

from __future__ import annotations

from datetime import date

import pytest

from tradingagents.agents.utils import playwright_tools as pt
from tradingagents.agents.utils import prompt_library
from tradingagents.tool_catalog import ANALYST_TOOL_NAMES


# ── get_financial_quarterly: per-table period attribution ──


def test_server_normalizes_change_tables_with_periods():
    from playwright_service.server import _normalize_financial_changes

    raw = [
        {
            "period": "2026-06-30",
            "rows": [
                ["变动科目", "本期数值", "上期数值", "变动幅度", "变动原因"],
                ["营业收入(元)", "2013.64亿", "2002.02亿", "0.60%", "业务结构优化"],
            ],
        },
        {
            "period": "2025-12-31",
            "rows": [
                ["变动科目", "本期数值", "上期数值", "变动幅度", "变动原因"],
                ["营业成本(元)", "1460.34亿", "1400.31亿", "4.29%", "投入增加"],
            ],
        },
    ]
    changes = _normalize_financial_changes(raw)
    assert [c["period"] for c in changes] == ["2026-06-30", "2025-12-31"]
    assert changes[0]["subject"] == "营业收入(元)"
    assert changes[1]["current"] == "1460.34亿"

    # Legacy input without table period must not inherit any latest period.
    legacy = _normalize_financial_changes(
        [
            [
                ["变动科目", "本期数值", "上期数值", "变动幅度", "变动原因"],
                ["营业收入(元)", "1亿", "2亿", "-50%", "旧缓存"],
            ]
        ]
    )
    assert legacy[0]["period"] == ""


def test_quarterly_changes_render_grouped_real_periods():
    changes = [
        {
            "period": "2025-12-31",
            "subject": "营业成本(元)",
            "current": "1460.34亿",
            "previous": "1400.31亿",
            "change_pct": "4.29%",
            "reason": "年度成本",
        },
        {
            "period": "2026-06-30",
            "subject": "经营活动产生的现金流量净额(元)",
            "current": "332.79亿",
            "previous": "292.99亿",
            "change_pct": "13.60%",
            "reason": "加快回款节奏",
        },
        {
            "period": "",
            "subject": "未知期指标(元)",
            "current": "1亿",
            "previous": "2亿",
            "change_pct": "-50%",
            "reason": "无表头",
        },
    ]
    text = "\n".join(pt._render_financial_changes(changes))
    assert "按报告期分组，共 3 项" in text
    assert "### 报告期 2026-06-30 | 本期=2026Q2(累计)，上期=2025Q2(累计)（1 项）" in text
    assert "### 报告期 2025-12-31 | 本期=2025Q4(累计)，上期=2024Q4(累计)（1 项）" in text
    assert "### [期间未知]（1 项；F10 未给出报告期表头，不得归属到最新期）" in text
    assert "2026Q3" not in text  # matrix latest must never bleed into H1 rows
    assert text.index("报告期 2026-06-30") < text.index("报告期 2025-12-31")
    # 2026H1 cash-flow reason must appear under its own 2026-06-30 section.
    h1_pos = text.index("### 报告期 2026-06-30")
    annual_pos = text.index("### 报告期 2025-12-31")
    assert h1_pos < text.index("332.79亿") < annual_pos
    assert annual_pos < text.index("1460.34亿")


def test_web_search_falls_back_from_quark_to_bing(monkeypatch, tmp_path):
    from tradingagents.dataflows import text_cache as tc
    from tradingagents.dataflows import config as data_config

    monkeypatch.setattr(
        tc,
        "cached_text",
        lambda namespace, key, ttl, loader: loader(),
    )
    monkeypatch.setattr(
        data_config,
        "get_config",
        lambda: {"search_engine": "quark"},
    )
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_FAILURES", {})
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_COOLDOWN_UNTIL", {})
    monkeypatch.setattr(pt, "_search_state_path", lambda: tmp_path / "search.json")

    class FakeClient:
        def search_quark(self, query, count):
            return {"success": False, "error": "夸克未返回结果(风控)"}

        def search_bing(self, query, count, freshness):
            return {
                "success": True,
                "results": [
                    {"title": "结果", "url": "https://example.com/a", "publish_time": "2026-12-18"}
                ],
            }

    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())
    text = pt.get_web_search.invoke(
        {
            "curr_date": date.today().isoformat(),
            "query": "测试",
            "count": 5,
        }
    )
    assert "Bing (cn)" in text
    assert "引擎回退" in text
    assert "结果" in text


def test_web_search_respects_quark_circuit_breaker(monkeypatch, tmp_path):
    import time

    from tradingagents.dataflows import config as data_config
    from tradingagents.dataflows import text_cache as tc

    monkeypatch.setattr(
        tc, "cached_text", lambda namespace, key, ttl, loader: loader()
    )
    monkeypatch.setattr(
        data_config, "get_config", lambda: {"search_engine": "quark"}
    )
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_FAILURES", {})
    monkeypatch.setattr(
        pt,
        "_SEARCH_ENGINE_COOLDOWN_UNTIL",
        {"quark": time.time() + 60},
    )
    monkeypatch.setattr(pt, "_search_state_path", lambda: tmp_path / "search.json")
    calls = {"quark": 0}

    class FakeClient:
        def search_quark(self, query, count):
            calls["quark"] += 1
            return {"success": True, "results": []}

        def search_bing(self, query, count, freshness):
            return {
                "success": True,
                "results": [
                    {
                        "title": "Bing结果",
                        "url": "https://example.com/b",
                        "publish_time": date.today().isoformat(),
                    }
                ],
            }

    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())
    text = pt.get_web_search.invoke(
        {"curr_date": date.today().isoformat(), "query": "测试", "count": 5}
    )
    assert calls["quark"] == 0
    assert "熔断冷却期" in text
    assert "Bing (cn)" in text
    assert "Bing结果" in text


def test_search_engine_cooldown_persists_across_process_state(monkeypatch, tmp_path):
    state_file = tmp_path / "search_engine_state.json"
    monkeypatch.setattr(pt, "_search_state_path", lambda: state_file)
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_FAILURES", {})
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_COOLDOWN_UNTIL", {})
    pt._mark_search_engine_failure("quark")
    assert state_file.exists()
    # Simulate a new process with empty in-memory counters.
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_FAILURES", {})
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_COOLDOWN_UNTIL", {})
    assert "quark" in state_file.read_text(encoding="utf-8")
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_FAILURE_THRESHOLD", 1)
    pt._mark_search_engine_failure("quark")
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_FAILURES", {})
    monkeypatch.setattr(pt, "_SEARCH_ENGINE_COOLDOWN_UNTIL", {})
    assert pt._search_engine_cooling("quark") is True


def test_market_context_surfaces_partial_missing_indices(monkeypatch):
    from tradingagents.dataflows import text_cache as tc

    monkeypatch.setattr(
        tc,
        "cached_text",
        lambda namespace, key, ttl, loader: loader(),
    )

    class FakeClient:
        def market_overview(self, timeout=120):
            return {
                "success": True,
                "partial": True,
                "missing_indices": ["000688:科创50", "000905:中证500"],
                "details": [
                    "000688: TimeoutError: timeout",
                    "000905: 无K线数据",
                ],
                "data": {
                    "上证指数": {
                        "最新": 3619.74,
                        "涨跌幅": 0.1,
                        "近60日涨跌幅": 1.2,
                    }
                },
                "extra": {},
            }

    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())
    text = pt.get_market_context.invoke({"curr_date": date.today().isoformat()})
    assert "数据不完整: 指数覆盖 1/7" in text
    assert "来源状态: partial" in text
    assert "[数据缺失: 大盘指数 000688:科创50、000905:中证500]" in text
    assert "上证指数" in text


# ── get_market_context: margin balance / leading sectors ──


def test_margin_balance_selects_three_market_fin_balance_not_bj_row():
    from playwright_service.server import _select_margin_fin_balance

    items = [
        {
            "TRADE_DATE": "2026-12-15 00:00:00",
            "MARKET": "京市",
            "BOARD_CODE": "007",
            "FIN_BALANCE": 7423678014,
            "LOAN_BALANCE": 135585,
            "MARGIN_BALANCE": 7423813599,
        },
        {
            "TRADE_DATE": "2026-12-15 00:00:00",
            "MARKET": "沪市",
            "BOARD_CODE": "001",
            "FIN_BALANCE": 1154506663828,
            "LOAN_BALANCE": 18817060516,
            "MARGIN_BALANCE": 1173323724344,
        },
        {
            "TRADE_DATE": "2026-12-15 00:00:00",
            "MARKET": "深市",
            "BOARD_CODE": "002",
            "FIN_BALANCE": 1039333513840,
            "LOAN_BALANCE": 10987863099,
            "MARGIN_BALANCE": 1050321376939,
        },
        {
            "TRADE_DATE": "2026-12-15 00:00:00",
            "MARKET": "两市",
            "BOARD_CODE": "003",
            "FIN_BALANCE": 2193840177668,
            "LOAN_BALANCE": 29804923615,
            "MARGIN_BALANCE": 2223645101283,
        },
        {
            "TRADE_DATE": "2026-12-15 00:00:00",
            "MARKET": "三市",
            "BOARD_CODE": "008",
            "FIN_BALANCE": 2201263855682,
            "LOAN_BALANCE": 29805059200,
            "MARGIN_BALANCE": 2231068914882,
        },
    ]
    balance, trade_date = _select_margin_fin_balance(items)
    assert round(balance / 1e8, 2) == 22012.64
    assert trade_date == "2026-12-15"

    # No market-total row -> explicitly unavailable instead of 京市/融资融券.
    assert _select_margin_fin_balance([items[0]]) == (None, "")
    # MARGIN_BALANCE alone must never be mislabeled as 融资余额.
    only_margin = [
        {**items[4], "FIN_BALANCE": None},
    ]
    assert _select_margin_fin_balance(only_margin) == (None, "")


def test_industry_rank_request_detection_and_parsing():
    from playwright_service.server import (
        _is_industry_rank_url,
        _parse_industry_rank_items,
    )

    rank_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?np=1&fltt=1&invt=2"
        "&fs=m%3A90%2Bt%3A2&fields=f14%2Cf12%2Cf13%2Cf3%2Cf4"
        "&fid=f3&pn=1&pz=5&po=1"
    )
    assert _is_industry_rank_url(rank_url)
    assert not _is_industry_rank_url(
        rank_url.replace("t%3A2", "t%3A3")  # concept boards
    )
    assert not _is_industry_rank_url(
        rank_url.replace("fid=f3", "fid=f62")  # fund flow ranking
    )
    assert not _is_industry_rank_url(
        "https://push2.eastmoney.com/api/qt/kamt/get?fields1=f1"
    )

    parsed = _parse_industry_rank_items(
        [
            {"f14": "教育运营及其他", "f3": 525},
            {"f14": "果蔬加工", "f3": 365},
            {"f14": "通信线缆及配套", "f3": 241},
        ],
        "1",
    )
    assert [p["name"] for p in parsed] == ["教育运营及其他", "果蔬加工", "通信线缆及配套"]
    assert [p["chg"] for p in parsed] == [5.25, 3.65, 2.41]


# ── F10 anomaly guard ──


def _anomaly_metrics():
    return [
        {
            "page": "operate",
            "tab": "累计值",
            "caption": "期末值 当月值 累计值 当季值",
            "label": "算力业务营业收入(元)",
            "values": {"2026-06-30": "2419.00亿", "2026-03-31": "154.00亿"},
        },
        {
            "page": "operate",
            "tab": "累计值",
            "caption": "期末值 当月值 累计值 当季值",
            "label": "算力业务营业收入同比增长率(%)",
            "values": {"2026-06-30": "-", "2026-03-31": "8.30"},
        },
    ]


def test_f10_anomaly_flag_marks_contradictory_amount_period_only():
    flags = pt._f10_anomaly_flags(_anomaly_metrics())
    assert ("算力业务营业收入(元)", "2026-06-30") in flags
    reason = flags[("算力业务营业收入(元)", "2026-06-30")]
    assert "F10 口径矛盾，请核对原文" in reason
    assert "15.7" in reason
    assert ("算力业务营业收入(元)", "2026-03-31") not in flags

    normal = [
        {
            "page": "finance",
            "tab": "累计值",
            "label": "营业收入(元)",
            "values": {"2026-06-30": "120.00亿", "2026-03-31": "100.00亿"},
        },
        {
            "page": "finance",
            "tab": "累计值",
            "label": "营业收入同比增长率(%)",
            "values": {"2026-06-30": "20.00"},
        },
    ]
    assert pt._f10_anomaly_flags(normal) == {}
    # Extreme >=10x same-year jump still flags even without a growth row.
    no_companion = pt._f10_anomaly_flags(_anomaly_metrics()[:1])
    assert ("算力业务营业收入(元)", "2026-06-30") in no_companion
    assert "异常跳变" in no_companion[("算力业务营业收入(元)", "2026-06-30")]
    assert "无同口径同比对照" in no_companion[("算力业务营业收入(元)", "2026-06-30")]


def test_f10_anomaly_ignores_normal_quarters_and_cross_year_reset():
    metrics = [
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业总收入(元)",
            "values": {
                "2025-12-31": "3922.23亿",
                "2026-03-31": "1028.24亿",
                "2026-06-30": "2013.64亿",
                "2026-09-30": "2946.47亿",
            },
        }
    ]
    assert pt._f10_anomaly_flags(metrics) == {}


def test_f10_anomaly_recomputes_yoy_growth_disclosure():
    good = [
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业收入(元)",
            "values": {"2025-06-30": "100.00亿", "2026-06-30": "120.00亿"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业收入同比增长率(%)",
            "values": {"2026-06-30": "20.00"},
        },
    ]
    assert pt._f10_anomaly_flags(good) == {}

    bad = [
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业收入(元)",
            "values": {"2025-06-30": "100.00亿", "2026-06-30": "120.00亿"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业收入同比增长率(%)",
            "values": {"2026-06-30": "5.00"},
        },
    ]
    flags = pt._f10_anomaly_flags(bad)
    reason = flags[("营业收入(元)", "2026-06-30")]
    assert "F10 同比口径矛盾，请核对原文" in reason
    assert "+20.00%" in reason


def test_f10_anomaly_flags_segment_revenue_above_total_revenue():
    metrics = [
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业总收入(元)",
            "values": {"2026-06-30": "2013.64亿"},
        },
        {
            "page": "operate",
            "tab": "累计值",
            "label": "算力业务营业收入(元)",
            "values": {"2026-06-30": "2419.00亿"},
        },
        {
            "page": "operate",
            "tab": "累计值",
            "label": "国际业务营业收入(元)",
            "values": {"2026-06-30": "136.00亿"},
        },
    ]
    flags = pt._f10_anomaly_flags(metrics)
    reason = flags[("算力业务营业收入(元)", "2026-06-30")]
    assert "F10 跨表口径矛盾，请核对原文" in reason
    assert "超过公司营业总收入(元)" in reason
    assert ("国际业务营业收入(元)", "2026-06-30") not in flags


def test_f10_anomaly_flags_cross_page_duplicate_and_unit_bounds():
    metrics = [
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "净利润(元)",
            "values": {"2026-06-30": "100.00亿"},
        },
        {
            "page": "operate",
            "tab": "累计值",
            "label": "净利润(元)",
            "values": {"2026-06-30": "150.00亿"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "营业收入(元)",
            "values": {"2026-06-30": "12.00%"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "销售毛利率(%)",
            "values": {"2026-06-30": "350.00%"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "主营构成占比(%)",
            "values": {"2026-06-30": "120.00%"},
        },
    ]
    flags = pt._f10_anomaly_flags(metrics)
    dup_reason = flags[("净利润(元)", "2026-06-30")]
    assert "F10 跨表同名指标冲突，请核对原文" in dup_reason
    assert "1.5 倍" in dup_reason
    unit_reason = flags[("营业收入(元)", "2026-06-30")]
    assert "F10 单位口径矛盾，请核对原文" in unit_reason
    margin_reason = flags[("销售毛利率(%)", "2026-06-30")]
    assert "F10 比例口径异常，请核对原文" in margin_reason
    assert "毛利率合理范围" in margin_reason
    share_reason = flags[("主营构成占比(%)", "2026-06-30")]
    assert "占比合理范围" in share_reason


def test_f10_metrics_output_marks_anomaly(monkeypatch):
    snapshot = {
        "success": True,
        "code": "600050",
        "page": "operate",
        "fetched_at": "2026-12-16T18:40:07",
        "tabs": [
            {
                "label": "累计值",
                "rows": [
                    ["业务名称", "2026-06-30", "2026-03-31"],
                    ["算力业务营业收入同比增长率(%)", "-", "8.30"],
                    ["算力业务营业收入(元)", "2419.00亿", "154.00亿"],
                ],
            }
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        pt, "_f10_snapshot", lambda code, page="operate": snapshot
    )
    text = pt.get_f10_metrics.invoke(
        {
            "code": "600050",
            "curr_date": date.today().isoformat(),
            "query": "算力业务营业收入",
            "page": "operate",
        }
    )
    assert "异常值提示" in text
    assert "数据异常 1 项，数据可疑 0 项" in text
    assert "- 2026-06-30: 2419.00亿" in text
    assert "[数据异常: F10 口径矛盾，请核对原文" in text
    assert "不得直接作为事实引用" in text


def test_f10_anomaly_accounting_identities_and_severity():
    def _m(label, values):
        return {
            "page": "finance",
            "tab": "利润表",
            "label": label,
            "values": values,
        }

    good = [
        _m("营业利润(元)", {"2026-06-30": "109.61亿"}),
        _m("营业外收入(元)", {"2026-06-30": "5.32亿"}),
        _m("营业外支出(元)", {"2026-06-30": "2.69亿"}),
        _m("利润总额(元)", {"2026-06-30": "112.24亿"}),
        _m("所得税费用(元)", {"2026-06-30": "17.89亿"}),
        _m("净利润(元)", {"2026-06-30": "94.35亿"}),
        _m("少数股东损益(元)", {"2026-06-30": "52.96亿"}),
        _m("归属于母公司所有者的净利润(元)", {"2026-06-30": "41.39亿"}),
        _m("经营活动产生的现金流量净额(元)", {"2026-06-30": "332.79亿"}),
        _m("投资活动产生的现金流量净额(元)", {"2026-06-30": "-221.77亿"}),
        _m("筹资活动产生的现金流量净额(元)", {"2026-06-30": "-74.63亿"}),
        _m("汇率变动对现金及现金等价物的影响(元)", {"2026-06-30": "-1.90亿"}),
        _m("现金及现金等价物净增加额(元)", {"2026-06-30": "34.49亿"}),
        _m("资产总计(元)", {"2026-06-30": "100.00亿"}),
        _m("负债合计(元)", {"2026-06-30": "60.00亿"}),
        _m("所有者权益合计(元)", {"2026-06-30": "40.00亿"}),
    ]
    assert pt._f10_anomaly_flags(good) == {}

    bad = [dict(metric) for metric in good]
    for metric in bad:
        if metric["label"] == "利润总额(元)":
            metric["values"] = {"2026-06-30": "200.00亿"}
        if metric["label"] == "现金及现金等价物净增加额(元)":
            metric["values"] = {"2026-06-30": "80.00亿"}
        if metric["label"] == "资产总计(元)":
            metric["values"] = {"2026-06-30": "120.00亿"}
    flags = pt._f10_anomaly_flags(bad)
    assert "F10 财务恒等式矛盾，请核对原文" in flags[
        ("利润总额(元)", "2026-06-30")
    ]
    assert "F10 财务恒等式矛盾，请核对原文" in flags[
        ("现金及现金等价物净增加额(元)", "2026-06-30")
    ]
    assert "F10 财务恒等式矛盾，请核对原文" in flags[
        ("资产总计(元)", "2026-06-30")
    ]
    assert pt._f10_anomaly_marker(flags[("利润总额(元)", "2026-06-30")]) == "数据异常"
    assert pt._f10_anomaly_marker("F10 同比口径矛盾，请核对原文") == "数据可疑"
    assert pt._f10_anomaly_marker("F10 相邻期异常跳变，请核对原文") == "数据可疑"


def test_f10_anomaly_only_checks_display_window():
    values = {
        "2024-06-30": "1.00亿",
        "2024-09-30": "100.00亿",
        "2024-12-31": "110.00亿",
        "2025-03-31": "120.00亿",
        "2025-06-30": "130.00亿",
        "2025-09-30": "140.00亿",
        "2025-12-31": "150.00亿",
        "2026-03-31": "160.00亿",
        "2026-06-30": "170.00亿",
    }
    metric = {
        "page": "finance",
        "tab": "主要指标",
        "label": "营业总收入(元)",
        "values": values,
    }
    # The 100x pair at 2024-06-30 -> 2024-09-30 is outside the newest 8
    # periods rendered by get_f10_metrics and must not leak into the warning.
    assert pt._f10_anomaly_flags([metric]) == {}


def test_f10_metrics_lazily_hydrates_finance_for_cross_table_check(monkeypatch):
    operate_snapshot = {
        "success": True,
        "code": "600050",
        "page": "operate",
        "fetched_at": "2026-12-16T20:00:00",
        "tabs": [
            {
                "label": "累计值",
                "rows": [
                    ["业务名称", "2026-06-30"],
                    ["算力业务营业收入(元)", "2419.00亿"],
                ],
            }
        ],
        "responses": [],
    }
    finance_snapshot = {
        "success": True,
        "code": "600050",
        "page": "finance",
        "fetched_at": "2026-12-16T20:00:01",
        "tabs": [
            {
                "label": "主要指标",
                "rows": [
                    ["指标", "2026-06-30"],
                    ["营业总收入(元)", "2013.64亿"],
                ],
            }
        ],
        "responses": [],
    }
    calls: list[str] = []

    def fake_snapshot(code, page="finance"):
        calls.append(page)
        return operate_snapshot if page == "operate" else finance_snapshot

    monkeypatch.setattr(pt, "_f10_snapshot", fake_snapshot)
    text = pt.get_f10_metrics.invoke(
        {
            "code": "600050",
            "curr_date": date.today().isoformat(),
            "query": "算力业务营业收入",
            "page": "operate",
        }
    )
    assert calls == ["operate", "finance"]
    assert "F10 跨表口径矛盾，请核对原文" in text
    assert "超过公司营业总收入(元) 2013.64亿" in text
    assert "[数据异常: F10 跨表口径矛盾" in text


# ── dividend ratio wording ──


def test_dividend_ratio_is_labeled_as_three_year_aggregate(monkeypatch):
    class _Client:
        def stock_dividend(self, code):
            return {
                "success": True,
                "data": {
                    "programme": {
                        "status_code": 0,
                        "data": {"page_result": {"total": 0, "data": []}},
                    },
                    "dividend_ratio": {
                        "status_code": 0,
                        "data": {
                            "divided_result": "1.6161378240340274",
                            "accumulated_cash_dividend": "14183894002.029999",
                            "parent_holder_net_profit_avg": "8776413614.666666",
                        },
                    },
                },
            }

    monkeypatch.setattr(pt, "_get_client", lambda: _Client())
    monkeypatch.setattr(
        pt, "cached_f10", lambda endpoint, code, loader: loader()
    )
    text = pt.get_stock_dividend.invoke(
        {"code": "600050", "curr_date": date.today().isoformat()}
    )
    assert "近三年累计现金分红 / 年均归母净利润: 161.61%" in text
    assert "141.84亿元" in text
    assert "87.76亿元" in text
    assert "不是单一年度分红率，也不是股息率" in text


# ── lockup toolset and guard prompts ──


def test_lockup_has_valuation_dividend_income_tools_and_guards():
    names = set(ANALYST_TOOL_NAMES["lockup"])
    assert {
        "get_historical_valuation",
        "get_stock_dividend",
        "get_income_statement",
    } <= names

    prompt = open(
        "tradingagents/prompts/analysts/lockup.md", encoding="utf-8"
    ).read()
    assert "不得用股东持股比例" in prompt
    assert "未复权收盘价" in prompt
    assert "低于 5% 的股东不得套用" in prompt
    assert "待公告/待确认" in prompt

    skill = prompt_library.load_skill("lockup")
    assert "不得用股东持股比例" in skill
    assert "get_historical_valuation" in skill


def test_f10_snapshot_statements_replace_mislabelled_tab_rows():
    snapshot = {
        "success": True,
        "code": "600050",
        "page": "finance",
        "tabs": [
            {
                "label": "利润表",
                "rows": [
                    ["科目\\年度", "2026-06-30"],
                    ["*资产合计(元)", "110.00亿"],
                    ["营业总收入(元)", "50.00亿"],
                ],
            }
        ],
        "responses": [],
        "statements": {
            "balanceSheet": {
                "periods": ["2026-06-30"],
                "items": {
                    "*资产合计": [100.0],
                    "负债合计": [60.0],
                    "所有者权益合计": [50.0],
                    "货币资金": [12.0],
                },
            }
        },
    }
    metrics = pt._f10_snapshot_metrics(snapshot)
    # Balance-sheet rows are authoritative from statements, under their own
    # tab; the shorthand tab-scanned duplicate must be dropped rather than
    # silently discarding the structured statement data.
    balance_by_key = {
        pt._f10_identity_key(metric["label"]): metric
        for metric in metrics
        if metric["tab"] == "资产负债表"
    }
    assert set(balance_by_key) >= {"资产总计", "负债合计", "所有者权益合计", "货币资金"}
    assert balance_by_key["资产总计"]["values"]["2026-06-30"] == "100.0000亿"
    assert not any(
        metric["tab"] == "利润表"
        and pt._f10_identity_key(metric["label"])
        in {"资产总计", "负债合计", "所有者权益合计", "货币资金"}
        for metric in metrics
    )
    income = next(
        metric
        for metric in metrics
        if pt._f10_identity_key(metric["label"]) == "营业总收入"
    )
    assert income["tab"] == "利润表"
    flags = pt._f10_anomaly_flags(metrics)
    assert "F10 财务恒等式矛盾，请核对原文" in flags[
        ("*资产合计", "2026-06-30")
    ]


def test_f10_metrics_empty_query_respects_period_filter(monkeypatch):
    snapshot = {
        "success": True,
        "code": "600050",
        "page": "finance",
        "fetched_at": "2026-12-16T20:00:00",
        "tabs": [
            {
                "label": "主要指标",
                "rows": [
                    ["科目\\年度", "2026-06-30", "2025-12-31", "2022-12-31"],
                    ["营业总收入(元)", "2013.64亿", "3922.23亿", "3549.44亿"],
                    ["研发费用(元)", "--", "--", "--"],
                ],
            }
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        pt, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = pt.get_f10_metrics.invoke(
        {
            "code": "600050",
            "curr_date": date.today().isoformat(),
            "query": "",
            "period": "2022-12-31",
        }
    )
    assert "# 报告期过滤: 2022-12-31" in text
    assert "- 营业总收入(元): 3549.44亿" in text
    assert "2013.64亿" not in text
    assert "3922.23亿" not in text
    assert "研发费用" not in text

    missing = pt.get_f10_metrics.invoke(
        {
            "code": "600050",
            "curr_date": date.today().isoformat(),
            "query": "",
            "period": "2020-12-31",
        }
    )
    assert "# 报告期过滤: 2020-12-31" in missing
    assert "> 报告期 2020-12-31 无可用指标。" in missing


def test_f10_snapshot_reads_balance_sheet_statements_and_checks_identity():
    snapshot = {
        "success": True,
        "code": "600050",
        "page": "finance",
        "tabs": [],
        "responses": [],
        "statements": {
            "balanceSheet": {
                "periods": ["2026-06-30"],
                "items": {
                    "资产总计": [100.0],
                    "负债合计": [60.0],
                    "所有者权益合计": [50.0],
                },
            }
        },
    }
    metrics = pt._f10_snapshot_metrics(snapshot)
    labels = {metric["label"] for metric in metrics}
    assert {"资产总计", "负债合计", "所有者权益合计"} <= labels
    total = next(metric for metric in metrics if metric["label"] == "资产总计")
    assert total["values"]["2026-06-30"].endswith("亿")
    flags = pt._f10_anomaly_flags(metrics)
    reason = flags[("资产总计", "2026-06-30")]
    assert "F10 财务恒等式矛盾，请核对原文" in reason
    assert "分项计算 110.00亿" in reason


def test_f10_identity_skips_missing_components_but_honors_explicit_zero():
    base = [
        {
            "page": "finance",
            "tab": "利润表",
            "label": "营业利润(元)",
            "values": {"2026-06-30": "109.61亿"},
        },
        {
            "page": "finance",
            "tab": "利润表",
            "label": "营业外收入(元)",
            "values": {"2026-06-30": "5.32亿"},
        },
        {
            "page": "finance",
            "tab": "利润表",
            "label": "利润总额(元)",
            "values": {"2026-06-30": "200.00亿"},
        },
    ]
    # 营业外支出科目缺失 -> rule skipped, not treated as zero -> no flag.
    assert pt._f10_anomaly_flags(base) == {}
    # Explicit zero counts as zero and still exposes the mismatch.
    explicit_zero = base + [
        {
            "page": "finance",
            "tab": "利润表",
            "label": "营业外支出(元)",
            "values": {"2026-06-30": "0.00亿"},
        }
    ]
    flags = pt._f10_anomaly_flags(explicit_zero)
    assert "F10 财务恒等式矛盾，请核对原文" in flags[
        ("利润总额(元)", "2026-06-30")
    ]


def test_f10_financial_profile_skips_margin_bounds_and_checks_bank_ratios():
    metrics = [
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "不良贷款率(%)",
            "values": {"2026-06-30": "1.20%"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "销售毛利率(%)",
            "values": {"2026-06-30": "350.00%"},
        },
        {
            "page": "finance",
            "tab": "主要指标",
            "label": "拨备覆盖率(%)",
            "values": {"2026-06-30": "-5.00%"},
        },
    ]
    assert pt._f10_company_profile(metrics) == "bank"
    flags = pt._f10_anomaly_flags(metrics)
    assert ("销售毛利率(%)", "2026-06-30") not in flags
    assert "F10 金融指标比例异常" in flags[("拨备覆盖率(%)", "2026-06-30")]


def test_f10_metrics_period_filter_expands_detection_window(monkeypatch):
    snapshot = {
        "success": True,
        "code": "600050",
        "page": "finance",
        "fetched_at": "2026-12-16T20:00:00",
        "tabs": [
            {
                "label": "主要指标",
                "rows": [
                    ["科目\年度", "2026-06-30", "2025-12-31", "2022-12-31"],
                    ["营业总收入(元)", "2013.64亿", "3922.23亿", "3549.44亿"],
                ],
            }
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        pt, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = pt.get_f10_metrics.invoke(
        {
            "code": "600050",
            "curr_date": date.today().isoformat(),
            "query": "营业总收入",
            "period": "2022-12-31",
        }
    )
    assert "# 报告期过滤: 2022-12-31" in text
    assert "- 2022-12-31: 3549.44亿" in text
    assert "- 2026-06-30:" not in text


def test_f10_lazy_finance_validation_retries_after_transient_failure(monkeypatch):
    operate_snapshot = {
        "success": True,
        "code": "600050",
        "page": "operate",
        "fetched_at": "2026-12-16T20:00:00",
        "tabs": [
            {
                "label": "累计值",
                "rows": [
                    ["业务名称", "2026-06-30"],
                    ["算力业务营业收入(元)", "2000.00亿"],
                ],
            }
        ],
        "responses": [],
    }
    finance_snapshot = {
        "success": True,
        "code": "600050",
        "page": "finance",
        "fetched_at": "2026-12-16T20:00:00",
        "tabs": [
            {
                "label": "主要指标",
                "rows": [
                    ["科目\\年度", "2026-06-30"],
                    ["营业总收入(元)", "1000.00亿"],
                ],
            }
        ],
        "responses": [],
    }
    calls = {"finance": 0}

    def fake_snapshot(code, page="finance"):
        if page == "finance":
            calls["finance"] += 1
            if calls["finance"] == 1:
                return {"success": False, "error": "transient timeout"}
            return finance_snapshot
        return operate_snapshot

    monkeypatch.setattr(pt, "_f10_snapshot", fake_snapshot)
    args = {
        "code": "600050",
        "curr_date": date.today().isoformat(),
        "query": "算力业务营业收入",
        "page": "operate",
    }
    first = pt.get_f10_metrics.invoke(args)
    assert calls["finance"] == 1
    assert "F10 跨表口径矛盾" not in first

    # A transient finance failure must not disable later cross-page validation
    # for the same ticker/date.
    second = pt.get_f10_metrics.invoke(args)
    assert calls["finance"] == 2
    assert "F10 跨表口径矛盾" in second


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
