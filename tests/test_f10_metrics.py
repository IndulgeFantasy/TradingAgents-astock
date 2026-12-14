"""Dynamic F10 snapshot: page-agnostic metric search."""

from __future__ import annotations

from datetime import date

from tradingagents.agents.utils import playwright_tools
from tradingagents.agents.utils.playwright_tools import get_f10_metrics


def _snapshot(page: str = "finance"):
    return {
        "success": True,
        "code": "601318",
        "page": page,
        "fetched_at": "2026-12-13T16:00:00",
        "tabs": [
            {
                "label": "其他专项指标",  # deliberately not "保险专项指标"
                "rows": [
                    ["科目\\年度", "2026-06-30", "2025-12-31"],
                    ["内含价值(元)", "1.57万亿", "1.50万亿"],
                    [
                        "扣除偿付能力额度成本之后的一年新业务价值(元)",
                        "248.47亿",
                        "暂无",
                    ],
                ],
            },
            {
                "label": "主要指标",
                "rows": [
                    ["科目\\年度", "2026-06-30"],
                    ["净利润", "925.85亿"],
                ],
            },
        ],
        "responses": [],
    }


def test_f10_metrics_finds_ev_in_an_unknown_tab(monkeypatch):
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": _snapshot(page)
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "内含价值|NBV",
        }
    )
    assert "其他专项指标" in text
    assert "内含价值(元)" in text
    assert "1.57万亿" in text
    assert "248.47亿" in text
    # 暂无 must not be rendered as a value.
    assert "2025-12-31: 暂无" not in text


def test_f10_metrics_empty_query_lists_tabs_and_labels(monkeypatch):
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": _snapshot(page)
    )
    text = get_f10_metrics.invoke(
        {"code": "601318", "curr_date": "2026-12-13", "query": ""}
    )
    assert "可用页面 / tab / 指标" in text
    assert "其他专项指标" in text
    assert "内含价值(元)" in text
    assert "净利润" in text


def test_f10_metrics_filters_periods_by_disclosure_deadline(monkeypatch):
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": _snapshot(page)
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-08-24",
            "query": "内含价值",
        }
    )
    # 2025 annual report (deadline 2026-04-30) is visible; 2026 H1 (deadline
    # 2026-08-31) is conservatively hidden on 2026-08-24.
    assert "2025-12-31: 1.50万亿" in text
    assert "2026-06-30" not in text


def test_f10_metrics_reports_no_match_without_claiming_data_absence(monkeypatch):
    snapshot = _snapshot()
    snapshot["tabs"] = [snapshot["tabs"][1]]  # main indicators only, no EV
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "内含价值|NBV",
        }
    )
    assert "未在表格中找到" in text
    assert "净利润" in text


def test_f10_rows_from_transposed_table():
    rows = [
        ["指标", "内含价值(元)", "NBV(元)"],
        ["2026-06-30", "1.57万亿", "248.47亿"],
        ["2025-12-31", "1.50万亿", "暂无"],
    ]
    parsed = playwright_tools._f10_rows_from_table(rows)
    labels = {row["label"] for row in parsed}
    assert "内含价值(元)" in labels
    assert "NBV(元)" in labels
    ev = next(row for row in parsed if row["label"] == "内含价值(元)")
    assert ev["values"]["2026-06-30"] == "1.57万亿"


def test_f10_metrics_merges_frozen_label_header_value_tables(monkeypatch):
    """同花顺宽表把指标名、报告期、数值拆成同一容器下的三张表。"""
    group = "DIV.table_data"
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "finance",
        "fetched_at": "2026-12-13T16:00:00",
        "tabs": [
            {"label": "保险专项指标", "group": group, "rows": [["科目\\年度"]]},
            {
                "label": "保险专项指标",
                "group": group,
                "rows": [["2026-06-30", "2025-12-31"]],
            },
            {
                "label": "保险专项指标",
                "group": group,
                "rows": [
                    ["内含价值(元)"],
                    ["扣除偿付能力额度成本之后的一年新业务价值(元)"],
                ],
            },
            {
                "label": "保险专项指标",
                "group": group,
                "rows": [["1.57万亿", "1.50万亿"], ["248.47亿", "暂无"]],
            },
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "内含价值|NBV",
        }
    )
    assert "内含价值(元)" in text
    assert "1.57万亿" in text
    assert "248.47亿" in text
    assert "2025-12-31: 暂无" not in text


def test_f10_metrics_all_searches_multiple_pages(monkeypatch):
    holder = {
        "success": True,
        "code": "601318",
        "page": "holder",
        "fetched_at": "2026-12-13T16:00:01",
        "tabs": [
            {
                "label": "股东人数",
                "rows": [
                    ["报告期", "股东总户数(户)"],
                    ["2026-06-30", "72.5万"],
                    ["2025-12-31", "70.1万"],
                ],
            }
        ],
        "responses": [],
    }

    def fake_snapshot(code, page="finance"):
        return holder if page == "holder" else _snapshot(page)

    monkeypatch.setattr(playwright_tools, "_f10_snapshot", fake_snapshot)
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "内含价值|股东人数",
            "page": "all",
        }
    )
    assert "页面: finance, operate, worth" in text
    assert "finance |" in text
    assert "holder |" in text
    assert "72.5万" in text
    assert "1.57万亿" in text


def test_f10_metrics_page_alias(monkeypatch):
    seen = {}

    def fake_snapshot(code, page="finance"):
        seen["page"] = page
        return _snapshot(page)

    monkeypatch.setattr(playwright_tools, "_f10_snapshot", fake_snapshot)
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "净利润",
            "page": "经营",
        }
    )
    assert seen["page"] == "operate"
    assert "operate" in text


def test_f10_metrics_unknown_page_is_readable(monkeypatch):
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "净利润",
            "page": "unknown-page",
        }
    )
    assert "未知页面" in text
    assert "finance" in text


def test_f10_period_end_rejects_axis_numbers():
    assert playwright_tools._f10_period_end("2026") == "2026-12-31"
    assert playwright_tools._f10_period_end("1058") is None
    assert playwright_tools._f10_period_end("2050") is None


def test_f10_pair_rows_parse_label_value_cells():
    rows = [
        ["主营业务： 提供多元化的金融产品及服务。", "电话： 86-400"],
        ["总 经 理： 谢永林"],
    ]
    parsed = playwright_tools._f10_pair_rows(rows)
    values = {row["label"]: row["values"][""] for row in parsed}
    assert values["主营业务"] == "提供多元化的金融产品及服务。"
    assert values["电话"] == "86-400"
    assert values["总经理"] == "谢永林"


def test_f10_merge_group_rejects_page_level_wrapper():
    # Six unrelated tables under one wrapper must not be merged into a fake
    # label/header/value group.
    tables = [
        [["公告日期：2023-01-29", "处罚金额：--"]],
        [["处罚对象：公司A", "违规行为："]],
        [["处罚说明：说明A"]],
        [["变动股东", "变动数量"], ["2026-05-27", "增持100股"]],
        [["公告日期：2022-06-24", "处罚金额：--"]],
        [["处罚对象：公司B", "违规行为："]],
    ]
    assert playwright_tools._f10_merge_group(tables) == []


def test_f10_record_table_parses_holding_company_rows():
    rows = [
        ["序号", "关联公司名称", "参控关系", "参控比例", "投资金额(元)"],
        ["1", "中国长江电力股份有限公司", "联营企业", "未披露", "174.48亿"],
        ["2", "上海怡滨置业有限公司", "联营企业", "未披露", "132.86亿"],
    ]
    parsed = playwright_tools._f10_rows_from_table(rows)
    by_label = {row["label"]: row["values"] for row in parsed}
    assert "中国长江电力股份有限公司" in by_label
    assert by_label["中国长江电力股份有限公司"]["参控关系"] == "联营企业"
    assert by_label["中国长江电力股份有限公司"]["投资金额(元)"] == "174.48亿"


def test_f10_metrics_announcement_dates(monkeypatch):
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "news",
        "fetched_at": "2026-12-14T16:00:00",
        "tabs": [],
        "reports": [],
        "texts": [],
        "announcements": [
            {
                "date": "2026-12-04",
                "title": "中国平安：中国平安H股公告",
                "href": "https://example.test/a",
            },
            {
                "date": "2026-11-03",
                "title": "中国平安：中国平安H股公告2",
                "href": "https://example.test/b",
            },
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": date.today().isoformat(),
            "query": "公告",
            "page": "news",
        }
    )
    assert "最新公告日期: 2026-12-04" in text
    assert "2026-12-04 | 中国平安：中国平安H股公告" in text

    historical = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-11-10",
            "query": "公告",
            "page": "news",
        }
    )
    assert "2026-11-03" in historical
    assert "2026-12-04" not in historical


def test_f10_metrics_caption_distinguishes_identical_headers(monkeypatch):
    """盈利预测页多张表共用同一表头，靠附近标题区分 EPS / 净利润。"""
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "worth",
        "fetched_at": "2026-12-13T16:00:00",
        "tabs": [
            {
                "label": "业绩预测",
                "caption": "单位：元 汇总--预测年报每股收益",
                "rows": [
                    ["年度", "预测机构数", "均值"],
                    ["2026", "27", "6.49"],
                    ["2027", "27", "7.54"],
                ],
            },
            {
                "label": "业绩预测",
                "caption": "单位：亿元 汇总--预测年报净利润",
                "rows": [
                    ["年度", "预测机构数", "均值"],
                    ["2026", "27", "1171.89"],
                    ["2027", "27", "1362.61"],
                ],
            },
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": date.today().isoformat(),
            "query": "净利润",
            "page": "worth",
        }
    )
    assert "1171.89" in text
    assert "6.49" not in text
    assert "单位：亿元" in text


def test_f10_metrics_extracts_target_price_from_report_text(monkeypatch):
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "worth",
        "fetched_at": "2026-12-13T16:00:00",
        "tabs": [],
        "reports": [
            {
                "title": "东方证券：2026年三季报点评",
                "date": "2026-11-02",
                "rating": "买入",
                "target_price": 77.96,
                "target_price_raw": "目标价77.96元",
                "abstract": "估值方面，维持0.9倍P/EV，对应目标价77.96元。",
                "full_text": "",
            },
            {
                "title": "华西证券：2026年三季报点评",
                "date": "2026-10-30",
                "rating": "买入",
                "target_price": None,
                "target_price_raw": "",
                "abstract": "下调归母净利润预测。",
                "full_text": "",
            },
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-12-13",
            "query": "目标价",
            "page": "worth",
        }
    )
    assert "77.96" in text
    assert "东方证券" in text
    assert "华西证券" not in text
    assert "未在表格中找到" not in text

    historical = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2026-11-01",
            "query": "目标价",
            "page": "worth",
        }
    )
    assert "77.96" not in historical
    assert "未在表格中找到" in historical


def test_f10_metrics_includes_free_text_sections(monkeypatch):
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "operate",
        "fetched_at": "2026-12-13T16:00:00",
        "tabs": [],
        "reports": [],
        "texts": [
            {
                "label": "董事会经营评述",
                "caption": "3.1 经营业绩亮点",
                "date": "",
                "text": (
                    "2026年前三季度，集团实现归属于母公司股东的净利润966.5亿元，"
                    "同比增长8.3%，寿险及健康险业务保持稳健。"
                ),
            },
            {
                "label": "公司大事",
                "caption": "违规处理",
                "date": "2023-01-29",
                "text": (
                    "公告日期：2023-01-29 处罚对象：公司子公司，"
                    "处罚说明：上述事实违反相关监管规定，采取出具警示函的监管措施。"
                ),
            },
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    current = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": date.today().isoformat(),
            "query": "净利润",
            "page": "operate",
        }
    )
    assert "正文段落" in current
    assert "966.5亿元" in current

    # Undated free text is current-snapshot only; historical runs omit it.
    historical = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2024-01-02",
            "query": "净利润",
            "page": "operate",
        }
    )
    assert "966.5亿元" not in historical

    # Dated text is kept when its date is on/before the analysis date.
    dated = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2024-01-02",
            "query": "处罚对象",
            "page": "company",
        }
    )
    assert "公司子公司" in dated


def test_f10_metrics_historical_company_profile_is_explained(monkeypatch):
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "company",
        "fetched_at": "2026-12-14T16:00:00",
        "tabs": [
            {
                "label": "详细情况",
                "rows": [
                    ["主营业务： 提供多元化的金融产品及服务。", "电话： 86-400"],
                    ["总 经 理： 谢永林"],
                ],
            }
        ],
        "reports": [],
        "texts": [],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    text = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2020-01-02",
            "query": "主营业务",
            "page": "company",
        }
    )
    assert "已略去" in text
    assert "当前快照" in text
    assert "公司业务概要" in text


def test_f10_metrics_historical_omits_undated_current_snapshot(monkeypatch):
    snapshot = {
        "success": True,
        "code": "601318",
        "page": "worth",
        "fetched_at": "2026-12-13T16:00:00",
        "tabs": [
            {
                "label": "估值",
                "rows": [
                    ["指标", "数值"],
                    ["当前PE", "12.3"],
                ],
            }
        ],
        "responses": [],
    }
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code, page="finance": snapshot
    )
    current = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": date.today().isoformat(),
            "query": "当前PE",
            "page": "worth",
        }
    )
    assert "12.3" in current

    historical = get_f10_metrics.invoke(
        {
            "code": "601318",
            "curr_date": "2020-01-02",
            "query": "当前PE",
            "page": "worth",
        }
    )
    assert "12.3" not in historical
    assert "无日期" in historical
