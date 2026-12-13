"""Dynamic F10 snapshot: tab-agnostic metric search."""

from __future__ import annotations

from tradingagents.agents.utils import playwright_tools
from tradingagents.agents.utils.playwright_tools import get_f10_metrics


def _snapshot():
    return {
        "success": True,
        "code": "601318",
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
        playwright_tools, "_f10_snapshot", lambda code: _snapshot()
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
        playwright_tools, "_f10_snapshot", lambda code: _snapshot()
    )
    text = get_f10_metrics.invoke(
        {"code": "601318", "curr_date": "2026-12-13", "query": ""}
    )
    assert "可用 tab / 指标" in text
    assert "其他专项指标" in text
    assert "内含价值(元)" in text
    assert "净利润" in text


def test_f10_metrics_filters_periods_by_disclosure_deadline(monkeypatch):
    monkeypatch.setattr(
        playwright_tools, "_f10_snapshot", lambda code: _snapshot()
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
        playwright_tools, "_f10_snapshot", lambda code: snapshot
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
        playwright_tools, "_f10_snapshot", lambda code: snapshot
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
