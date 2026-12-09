"""Dedicated field parsers for K-line, statements, fund flow, LHB and lockups."""

from __future__ import annotations

import pytest

from tradingagents.dataflows import field_parsers, missing_data


def _fields(parsed):
    return {state["field"]: state for state in parsed["field_states"]}


@pytest.fixture
def missing_index(monkeypatch, tmp_path):
    monkeypatch.setattr(
        missing_data, "_MISSING_DATA_TASKS_FILE", tmp_path / "missing.json"
    )
    monkeypatch.setattr(
        missing_data, "_MISSING_DATA_CACHE_DIR", tmp_path / "cache"
    )
    missing_data._INDEX_CACHE.clear()
    yield
    missing_data._INDEX_CACHE.clear()


KLINE_HISTORICAL = """# 完整K线数据 600519 (东财push2his) | 截至 2026-12-08 共 30日 | 3条

# 分析日: 2026-12-08 | 仅使用该日及之前的K线
# 历史分析：已略去当前涨跌停价/最新价快照，请勿当作分析日事实

# 字段说明: 换手率(turnover)判断筹码活跃度(>5%活跃,<1%低迷)
  日均换手率: 1.23%

  日期         收盘       涨跌幅     换手率   成交量(手)
  -------------------------------------------------------
  2026-12-04   1680.00    +0.50%    1.10%    12000
  2026-12-05   1690.00    N/A       1.15%    12100
  2026-12-08   1700.00    +1.20%    1.23%    12345
"""


def test_kline_parses_missing_cells_and_historical_snapshot():
    parsed = field_parsers.parse_tool_fields(
        "get_stock_kline_full", KLINE_HISTORICAL
    )
    states = _fields(parsed)
    assert parsed["source"] == "东财 push2his"
    assert parsed["as_of"] == "2026-12-08"
    assert states["涨跌幅"]["state"] == "missing"
    assert states["涨跌幅"]["retryable"] is False
    assert "停牌" in states["涨跌幅"]["reason"]
    assert states["涨停价/跌停价/最新价"]["state"] == "empty"
    assert states["涨停价/跌停价/最新价"]["retryable"] is False


def test_kline_failure_marks_all_core_fields_retryable():
    parsed = field_parsers.parse_tool_fields(
        "get_stock_kline_full", "[K线增强] 获取异常: timeout"
    )
    states = _fields(parsed)
    assert parsed["failed"] is True
    assert states["收盘价"]["state"] == "missing"
    assert states["收盘价"]["retryable"] is True


SINA_BALANCE = """# Balance Sheet for 600519 (A-stock, quarterly)
# Data source: sina direct HTTP (point-in-time filtered)
# Data retrieved on: 2026-12-09 10:00:00

报告期,货币资金,资产总计,所有者权益合计,应收账款
2026-09-30,100,1000,700,50
2026-06-30,90,950,670,
"""


def test_sina_statement_uses_period_and_reports_missing_column():
    parsed = field_parsers.parse_tool_fields(
        "get_balance_sheet", SINA_BALANCE
    )
    states = _fields(parsed)
    assert parsed["source"] == "新浪财经"
    assert parsed["as_of"] == "2026-09-30"
    assert parsed["revision"] == "final"
    assert parsed["fallback"] == ""
    assert states["负债合计"]["state"] == "missing"
    assert states["负债合计"]["retryable"] is True


PLAYWRIGHT_CASHFLOW = """# Cash Flow for 600519 (A-stock)
# Data source: 同花顺F10 (playwright fallback)
# Data retrieved on: 2026-12-09 10:00:00
# 单位: 亿元 | 2 科目 × 2 期 (报告期由新到旧)
# point-in-time: 仅保留法定披露截止日早于 2026-12-08 的报告期（playwright 无公告日，保守截断）
报告期: 2026-09-30, 2026-06-30
经营活动产生的现金流量净额: 100, 90
现金及现金等价物净增加额: --, --
"""


def test_playwright_statement_marks_fallback_and_empty_periods():
    parsed = field_parsers.parse_tool_fields("get_cashflow", PLAYWRIGHT_CASHFLOW)
    states = _fields(parsed)
    assert parsed["source"] == "同花顺F10"
    assert parsed["fallback"]
    assert parsed["as_of"] == "2026-09-30"
    assert states["现金及现金等价物净增加额"]["state"] == "missing"
    assert states["现金及现金等价物净增加额"]["retryable"] is True


FUND_FLOW_HISTORICAL = """# Fund Flow for 600519 (A-stock)
# Source: 东财 push2 (Eastmoney)
# Retrieved: 2026-12-09 10:00:00

（分析日期 2026-08-01 早于今天，已略去实时分钟资金流——那是今天的盘中数据，不是 2026-08-01 当天的。）

## Historical Daily Fund Flow (last 2 trading days, 截至 2026-08-01)
Date | 主力净流入(万) | 大单(万) | 中单(万) | 小单(万) | 超大单(万)
  2026-07-31 | main=-100 | large=-50 | mid=10 | small=5 | super=-20
  2026-08-01 | main=80 | large=40 | mid=-5 | small=-2 | super=10
"""


def test_fund_flow_distinguishes_designed_omission_from_failure():
    parsed = field_parsers.parse_tool_fields("get_fund_flow", FUND_FLOW_HISTORICAL)
    states = _fields(parsed)
    assert parsed["source"] == "东财 push2"
    assert parsed["as_of"] == "2026-08-01"
    assert parsed["revision"] == "final"
    assert states["主力净流入(实时)"]["state"] == "empty"
    assert states["主力净流入(实时)"]["retryable"] is False
    assert "主力净流入(日级)" not in states


FUND_FLOW_HISTORY_OUT_OF_RANGE = """# Fund Flow for 600519 (A-stock)
# Source: 东财 push2 (Eastmoney)
# Retrieved: 2026-12-09 10:00:00

## Historical Daily Fund Flow
（2020-01-02 及之前的资金流未能取到：该接口只提供从今天回溯的窗口，分析日过早时可能已超出可回溯范围。）
"""


def test_fund_flow_out_of_range_is_not_retryable():
    parsed = field_parsers.parse_tool_fields(
        "get_fund_flow", FUND_FLOW_HISTORY_OUT_OF_RANGE
    )
    states = _fields(parsed)
    assert states["主力净流入(日级)"]["state"] == "missing"
    assert states["主力净流入(日级)"]["retryable"] is False


DRAGON_EMPTY = """# 龙虎榜数据 | 600519 | 2026-12-08 (近30日)

近30日未上龙虎榜。
"""

DRAGON_FAILED = """# 龙虎榜数据 | 600519 | 2026-12-08 (近30日)
龙虎榜列表查询失败: timeout
"""


def test_dragon_tiger_empty_is_an_empty_state_not_a_failure():
    parsed = field_parsers.parse_tool_fields("get_dragon_tiger_board", DRAGON_EMPTY)
    states = _fields(parsed)
    assert parsed["failed"] is False
    assert states["龙虎榜上榜记录"]["state"] == "empty"
    assert states["龙虎榜上榜记录"]["retryable"] is False
    assert states["买入席位"]["state"] == "empty"


def test_dragon_tiger_query_failure_is_retryable():
    parsed = field_parsers.parse_tool_fields(
        "get_dragon_tiger_board", DRAGON_FAILED
    )
    states = _fields(parsed)
    assert parsed["failed"] is True
    assert states["龙虎榜上榜记录"]["state"] == "missing"
    assert states["龙虎榜上榜记录"]["retryable"] is True


LOCKUP_EMPTY = """# 限售解禁日历 | 600519 | 2026-12-08

无历史解禁记录。

未来 90 天无待解禁。
"""

LOCKUP_FAILED = """# 限售解禁日历 | 600519 | 2026-12-08
个股解禁查询失败: timeout
解禁日历查询失败: timeout
"""


def test_lockup_empty_windows_are_empty_states():
    parsed = field_parsers.parse_tool_fields("get_lockup_expiry", LOCKUP_EMPTY)
    states = _fields(parsed)
    assert parsed["failed"] is False
    assert states["历史解禁记录"]["state"] == "empty"
    assert states["未来待解禁"]["state"] == "empty"
    assert all(state["retryable"] is False for state in states.values())


def test_lockup_query_failure_is_retryable():
    parsed = field_parsers.parse_tool_fields("get_lockup_expiry", LOCKUP_FAILED)
    states = _fields(parsed)
    assert parsed["failed"] is True
    assert states["历史解禁记录"]["retryable"] is True
    assert states["未来待解禁"]["retryable"] is True


def test_missing_task_created_for_kline_field(missing_index):
    task = missing_data.record_tool_result(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={"code": "600519", "curr_date": "2026-12-08"},
        content=KLINE_HISTORICAL,
    )
    assert task is not None
    assert task["source"] == "东财 push2his"
    assert task["as_of"] == "2026-12-08"
    assert any(
        state["field"] == "涨跌幅" and state["retryable"] is False
        for state in task["field_states"]
    )


def test_evidence_metadata_merges_tool_specific_fields():
    from tradingagents.dataflows import evidence

    metadata = evidence.parse_metadata(
        FUND_FLOW_HISTORICAL, tool_name="get_fund_flow"
    )
    assert metadata["source"] == "东财 push2"
    assert metadata["as_of"] == "2026-08-01"
    assert "主力净流入(实时)" in {
        state["field"] for state in metadata["field_states"]
    }
    assert metadata["missing_items"] == []


def test_evidence_metadata_surfaces_statement_fallback():
    from tradingagents.dataflows import evidence

    metadata = evidence.parse_metadata(
        PLAYWRIGHT_CASHFLOW, tool_name="get_cashflow"
    )
    assert metadata["source"] == "同花顺F10"
    assert "同花顺F10" in metadata["fallback"]
    assert "现金及现金等价物净增加额" in metadata["missing_items"]


def test_valid_empty_dragon_tiger_does_not_create_a_task(missing_index):
    task = missing_data.record_tool_result(
        ticker="600519",
        trade_date="2026-12-08",
        stage="social",
        tool_name="get_dragon_tiger_board",
        args={"ticker": "600519", "trade_date": "2026-12-08"},
        content=DRAGON_EMPTY,
    )
    assert task is None
    assert missing_data.get_missing_tasks("600519", "2026-12-08") == []
