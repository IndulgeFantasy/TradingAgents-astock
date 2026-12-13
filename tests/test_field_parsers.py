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


TENCENT_KLINE = """# 完整K线数据 601318 (腾讯qfq) | 截至 2026-08-24 近3日 | 3条

# 分析日: 2026-08-24 | 仅使用该日及之前的K线
# 历史分析：已略去当前涨跌停价/最新价快照，请勿当作分析日事实
# 字段说明: 换手率(turnover)判断筹码活跃度(>5%活跃,<1%低迷)
日均换手率: N/A（源未提供）
⚠️ Tencent qfq fallback; turnover/limit prices are unavailable.

  日期         收盘       涨跌幅     换手率   成交量(手)
  -------------------------------------------------------
  2026-08-20   53.00      +0.50%    N/A      12000
  2026-08-21   53.50      +0.94%    N/A      12100
  2026-08-24   53.94      +0.82%    N/A      12345
"""


def test_tencent_fallback_turnover_is_empty_not_retryable_missing():
    parsed = field_parsers.parse_tool_fields(
        "get_stock_kline_full", TENCENT_KLINE
    )
    states = _fields(parsed)
    assert states["换手率"]["state"] == "empty"
    assert states["换手率"]["retryable"] is False
    assert states["涨停价/跌停价/最新价"]["state"] == "empty"


QUARTERLY_INSURER = """# 财务综合数据 601318 (同花顺F10)
# 分析日: 2026-08-24 | 仅保留法定披露截止日早于该日的报告期（保守截断）

## 分析日可见的最新一期概览 (2026Q1)
最新净利润同比: -7.38%
最新营收同比: -6.18%
最新扣非净利同比: -20.98%
最新ROE: 2.50%
最新毛利率: N/A
最新净利率: 15.23%
最新负债率: 89.88%
最新每股收益: 1.43
最新经营现金流/净利润: 5.06
"""


def test_quarterly_gross_margin_na_is_empty_not_retryable_missing():
    parsed = field_parsers.parse_tool_fields(
        "get_financial_quarterly", QUARTERLY_INSURER
    )
    states = _fields(parsed)
    assert states["毛利率"]["state"] == "empty"
    assert states["毛利率"]["retryable"] is False
    assert "ROE" not in states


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


SINA_CASHFLOW_REPORT_DAY = """# Cash Flow for 600050 (A-stock, quarterly)
# Data source: sina direct HTTP (point-in-time filtered)
# Data retrieved on: 2026-12-13 15:06:33

报告日,经营活动产生的现金流量,经营活动产生的现金流量净额,现金及现金等价物净增加额
2026-09-30,59686090074,59686090074,3964956192
2026-06-30,33278997676,33278997676,3449331590
"""


def test_sina_statement_accepts_report_day_header():
    parsed = field_parsers.parse_tool_fields(
        "get_cashflow", SINA_CASHFLOW_REPORT_DAY
    )
    assert parsed["source"] == "新浪财经"
    assert parsed["as_of"] == "2026-09-30"
    # Both required cash-flow lines are present with values, so no retry task.
    assert _fields(parsed) == {}


def test_dedicated_parser_does_not_treat_blank_second_cell_as_missing_date():
    from tradingagents.dataflows import evidence

    text = (
        "# 限售解禁日历 | 600050 | 2026-12-13\n"
        "## 个股解禁记录 (共 2 批)\n"
        "解禁时间 | 类型 | 解禁数量 | 占比\n"
        "2026-04-02 | | | 0.00721458771\n"
        "2024-11-18 | | | 0.010053925425\n"
        "未来 120 天无待解禁。\n"
    )
    metadata = evidence.parse_metadata(text, tool_name="get_lockup_expiry")
    fields = {state["field"] for state in metadata["field_states"]}
    assert "2026-04-02" not in fields
    assert "2024-11-18" not in fields
    assert "未来待解禁" in fields


def test_explicit_missing_marker_survives_dedicated_parser():
    from tradingagents.dataflows import evidence

    text = SINA_CASHFLOW_REPORT_DAY + "\n[数据缺失: 经营现金流]\n"
    metadata = evidence.parse_metadata(text, tool_name="get_cashflow")
    assert "经营现金流" in metadata["missing_items"]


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


QUARTERLY = """# 财务综合数据 600519 (同花顺F10)
# 分析日: 2026-12-08 | 仅保留法定披露截止日早于该日的报告期（保守截断）

## 分析日可见的最新一期概览 (2026-09-30)
  最新净利润同比: 15.2%
  最新营收同比: N/A
  最新扣非净利同比: 12.0%
  最新ROE: 8.5%
  最新毛利率: 90.0%
  最新净利率: 50.0%
  最新负债率: N/A
  最新每股收益: 20.0
  最新经营现金流/净利润: 1.1

## 财务指标矩阵 - 成长/盈利/每股 (1 期)
  期间       营收       营收同比
  2026-09-30 100.0      N/A
"""


def test_quarterly_parses_overview_and_empty_metrics():
    parsed = field_parsers.parse_tool_fields(
        "get_financial_quarterly", QUARTERLY
    )
    states = _fields(parsed)
    assert parsed["source"] == "同花顺F10"
    assert parsed["as_of"] == "2026-09-30"
    assert parsed["revision"] == "final"
    assert states["营收同比"]["state"] == "missing"
    assert states["营收同比"]["retryable"] is True
    assert states["负债率"]["state"] == "missing"
    assert "ROE" not in states


CHIP = """# 筹码分布 | 600519
# 分析日: 2026-12-08 | 仅使用该日及之前的前复权K线
# 数据源: 东财行情(playwright, 350根, 前复权) + 通达信CYQ算法

当前价: 1700.0
获利比例: 72.5%
平均成本: 1650.0
90%成本区间: 1500.0 ~ 1800.0
90%集中度: 12.00% (集中)
70%成本区间: 1550.0 ~ 1750.0
70%集中度: 8.00%
筹码健康度: 健康（筹码集中且获利比例适中）
"""


def test_chip_distribution_parses_all_fields():
    parsed = field_parsers.parse_tool_fields("get_chip_distribution", CHIP)
    states = _fields(parsed)
    assert parsed["source"].startswith("东财行情")
    assert parsed["as_of"] == "2026-12-08"
    assert "获利比例" not in states
    assert parsed["missing_items"] == []


CHIP_FAILED = """# 筹码分布 | 600519
# 分析日: 2026-12-08 | 仅使用该日及之前的前复权K线
[筹码分布] 600519: 获取异常: TimeoutError"""


def test_chip_distribution_failure_marks_fields_retryable():
    parsed = field_parsers.parse_tool_fields(
        "get_chip_distribution", CHIP_FAILED
    )
    states = _fields(parsed)
    assert parsed["failed"] is True
    assert states["当前价"]["state"] == "missing"
    assert states["当前价"]["retryable"] is True


LIMIT_UP = """# 涨停池/连板梯队 | 2026-12-08
# 数据源: 东财push2ex | 共 2 只涨停

连板梯队: 2连板(1只) > 1板(1只)

代码     名称       连板      涨幅      现价       封板资金  炸板 行业     首封时间
--------------------------------------------------------------------------------
600519   贵州茅台      2   +10.0%   1700.00        1.20亿    0 白酒     09:31:00
000001   平安银行      1   +10.0%     12.00         N/A    1 银行     10:15:00
"""


def test_limit_up_pool_parses_ladder_and_missing_seal_amount():
    parsed = field_parsers.parse_tool_fields("get_limit_up_pool", LIMIT_UP)
    states = _fields(parsed)
    assert parsed["source"] == "东财push2ex"
    assert parsed["as_of"] == "2026-12-08"
    assert states["封板资金"]["state"] == "missing"
    assert states["封板资金"]["retryable"] is False


LIMIT_UP_EMPTY = """# 涨停池/连板梯队 | 2026-12-08
当日无涨停股或数据未更新
"""


def test_limit_up_pool_empty_is_not_a_failure():
    parsed = field_parsers.parse_tool_fields(
        "get_limit_up_pool", LIMIT_UP_EMPTY
    )
    assert parsed["failed"] is False
    assert parsed["field_states"][0]["state"] == "empty"
    assert parsed["missing_items"] == []


LEVELS = """# 支撑位/压力位: 贵州茅台 (600519)
# 数据源: 同花顺问财

支撑位 (止损参考): 1600.0
压力位 (止盈参考): 1800.0
"""


def test_stock_levels_parses_support_and_resistance():
    parsed = field_parsers.parse_tool_fields("get_stock_levels", LEVELS)
    assert parsed["source"] == "同花顺问财"
    assert parsed["missing_items"] == []
    assert len(parsed["field_states"]) == 0


LEVELS_HISTORICAL = """⚠️ 未来函数警告：以下支撑位/压力位是**此刻的实时快照**，不是 2026-12-08 当天的值。
本数据源不提供历史时点数据。在复盘历史日期时，**不得**把这些数字当作 2026-12-08 当天已知的事实。
（当前支撑/压力位快照已略去；历史复盘请用 get_stock_kline_full(code, curr_date) 返回的分析日及之前 K 线自行判断价位。）
"""


def test_stock_levels_historical_snapshot_is_empty():
    parsed = field_parsers.parse_tool_fields(
        "get_stock_levels", LEVELS_HISTORICAL
    )
    states = _fields(parsed)
    assert parsed["failed"] is False
    assert states["支撑位"]["state"] == "empty"
    assert states["支撑位"]["retryable"] is False


STOCK_DATA = """# Stock data for 600519 (A-stock) from 2026-12-01 to 2026-12-08
# Total records: 2
# Data source: mootdx (TCP) + sina HTTP supplement
# Data retrieved on: 2026-12-09 10:00:00

Date,Open,High,Low,Close,Volume
2026-12-05,1600.0,1610.0,1590.0,1605.0,1000
2026-12-08,1605.0,1620.0,1600.0,,1100
"""


def test_stock_data_parses_csv_and_partial_empty_column():
    parsed = field_parsers.parse_tool_fields("get_stock_data", STOCK_DATA)
    states = _fields(parsed)
    assert parsed["as_of"] == "2026-12-08"
    assert "新浪" in parsed["fallback"]
    assert states["Close"]["state"] == "missing"
    assert states["Close"]["retryable"] is False


STOCK_DATA_FAILED = "K线数据获取失败：mootdx和新浪备用源均不可用，请检查网络连接"


def test_stock_data_failure_marks_ohlcv_retryable():
    parsed = field_parsers.parse_tool_fields(
        "get_stock_data", STOCK_DATA_FAILED
    )
    states = _fields(parsed)
    assert parsed["failed"] is True
    assert all(states[field]["retryable"] for field in ("Open", "Close", "Volume"))


def test_limit_up_empty_does_not_create_a_task(missing_index):
    task = missing_data.record_tool_result(
        ticker="600519",
        trade_date="2026-12-08",
        stage="hot_money",
        tool_name="get_limit_up_pool",
        args={"curr_date": "2026-12-08"},
        content=LIMIT_UP_EMPTY,
    )
    assert task is None
    assert missing_data.get_missing_tasks("600519", "2026-12-08") == []


def test_chip_failure_creates_a_retryable_task(missing_index):
    task = missing_data.record_tool_result(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_chip_distribution",
        args={"ticker": "600519", "curr_date": "2026-12-08"},
        content=CHIP_FAILED,
    )
    assert task is not None
    assert task["source"].startswith("东财行情")
    assert task["as_of"] == "2026-12-08"
    assert any(
        state["field"] == "当前价" and state["retryable"] is True
        for state in task["field_states"]
    )
