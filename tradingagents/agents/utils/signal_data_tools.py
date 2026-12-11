from datetime import date

from langchain_core.tools import tool
from typing import Annotated
from tradingagents.contracts.tools import ToolResult
from tradingagents.dataflows.evidence_metadata import tool_result_from_text
from tradingagents.dataflows.interface import route_to_vendor
from tradingagents.dataflows.text_cache import text_cache_decorator


@tool
def get_profit_forecast(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    """
    Retrieve consensus EPS forecasts and analyst ratings from 同花顺F10.
    Returns: EPS/净利润一致预期(含调高调低标记), 机构预测明细,
    详细指标预测(营收/净利/ROE/PE等12指标×6年), Forward PE/PEG/PE消化时间,
    机构评级分布(买入/增持/中性/减持/卖出), 逐条研报评级(机构+评级+标题+日期),
    机构观点摘要.

    ⚠️ curr_date 是**必填**：一致预期只有"当前"版本，没有历史时点值。历史分析
    直接返回未来函数告警并**略去当前数值**，不输出一致预期/前向估值。给默认值等于没设防——
    模型按 {"ticker": "600519"} 调用时 curr_date 为空串，判定为"非历史"，告警永远
    不触发，今天的预测就被当成分析日当天的事实（v0.5.5 加告警，v0.5.8 才真正生效）。
    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date, used to flag look-ahead when historical
    Returns:
        str: Consensus forecast report with valuation metrics and analyst ratings
    """
    return route_to_vendor("get_profit_forecast", ticker, curr_date)


@tool
def get_hot_stocks(
    curr_date: Annotated[str, "Date in YYYY-MM-DD format, empty for today"] = "",
) -> str:
    """
    Retrieve today's strong stocks with topic attribution reason tags.
    Shows WHY stocks surged (e.g. '算力租赁+AI政务'), curated by 同花顺 editorial team.
    Includes theme frequency analysis.
    Uses the configured signal_data vendor.
    Args:
        curr_date (str): Date in YYYY-MM-DD format, empty string for today
    Returns:
        str: Hot stocks list with reason tags and theme frequency
    """
    return route_to_vendor("get_hot_stocks", curr_date)


@tool
def get_northbound_flow(
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    include_history: Annotated[
        bool, "Include historical daily data (last 20 trading days)"
    ] = False,
) -> str:
    """
    Retrieve northbound capital flow (沪深股通) data.
    Realtime: minute-level cumulative net buying for HGT + SGT.
    History (optional): daily-level data for trend analysis.
    Uses the configured signal_data vendor.
    Args:
        curr_date (str): Date in YYYY-MM-DD format
        include_history (bool): Whether to include historical daily data
    Returns:
        str: Northbound capital flow report with bullish/bearish signal
    """
    return route_to_vendor("get_northbound_flow", curr_date, include_history)


@tool
def get_concept_blocks(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
) -> str:
    """
    Retrieve concept/sector blocks that a stock belongs to.
    Default (a_stock): 百度股市通, returns industry + concepts + region with daily change.
    Playwright: 问财(iwencai), returns 同花顺 concepts + 3-level industry classification.
    Args:
        ticker (str): A-stock code
    Returns:
        str: Concept and sector block membership
    """
    return route_to_vendor("get_concept_blocks", ticker)


@tool("get_fund_flow", response_format="content_and_artifact")
def get_fund_flow(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    include_history: Annotated[
        bool, "Include historical daily fund flow (last 20 days)"
    ] = True,
) -> tuple[str, ToolResult]:
    """
    Retrieve individual stock fund flow (main force vs retail investor).
    Realtime: minute-level super/large/medium/small order flow.
    History: daily net inflow by order size for 20 trading days.
    Uses the configured signal_data vendor.
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
        include_history (bool): Include 20-day historical daily flow
    Returns:
        str: Fund flow report with main force signal
    """
    text = route_to_vendor("get_fund_flow", ticker, curr_date, include_history)
    return text, tool_result_from_text(
        text,
        tool_name="get_fund_flow",
        subject=ticker,
        as_of=curr_date,
    )


@tool("get_dragon_tiger_board", response_format="content_and_artifact")
def get_dragon_tiger_board(
    ticker: Annotated[str, "A-stock code (e.g. 000858)"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    look_back_days: Annotated[int, "Days to look back (default 30)"] = 30,
) -> tuple[str, ToolResult]:
    """
    Retrieve dragon-tiger board (龙虎榜) data for a stock.
    Shows recent LHB appearances, top buyer/seller seats (营业部),
    and institutional involvement. Key signal for hot money tracking.
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
        look_back_days (int): How many days back to search
    Returns:
        str: LHB appearances with seat details and institutional activity
    """
    text = route_to_vendor("get_dragon_tiger_board", ticker, curr_date, look_back_days)
    return text, tool_result_from_text(
        text,
        tool_name="get_dragon_tiger_board",
        subject=ticker,
        as_of=curr_date,
    )


@tool
def get_lockup_expiry(
    ticker: Annotated[str, "A-stock code (e.g. 000858)"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    forward_days: Annotated[int, "Days forward to check (default 90)"] = 90,
) -> str:
    """
    Retrieve lockup expiry (限售解禁) schedule for a stock.
    Shows historical unlock records and upcoming expiry calendar
    with impact metrics (unlock quantity, market cap ratio).
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
        forward_days (int): How many days forward to check
    Returns:
        str: Lockup expiry schedule with impact assessment
    """
    return route_to_vendor("get_lockup_expiry", ticker, curr_date, forward_days)


@tool
@text_cache_decorator(
    "industry_comparison",
    lambda ticker, curr_date: (ticker, curr_date),
    lambda ticker, curr_date: (
        600
        if str(curr_date)[:10] >= date.today().isoformat()
        else 86_400
    ),
)
def get_industry_comparison(
    ticker: Annotated[str, "A-stock code (e.g. 000858)"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
) -> str:
    """
    Retrieve industry sector performance comparison (行业横向对比).
    Eastmoney official industry board ranking (~128 sectors, gridlist#industry_board_2)
    sorted by daily change %: rank, latest index value, change amount, change %,
    total market cap, turnover, up/down stock counts, and leading stock with its
    change %. Useful for sector rotation and valuation benchmarking.
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
    Returns:
        str: Industry performance ranking with key metrics
    """
    return route_to_vendor("get_industry_comparison", ticker, curr_date)


@tool
def get_chip_distribution(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；必须传当前分析日期，历史分析只使用该日及之前的前复权K线",
    ],
) -> str:
    """
    Retrieve chip distribution (筹码分布) for an A-stock.
    通达信口径: ~350 根前复权日K + 自归一三角分布(峰值(H+L)/2) + 衰减系数1.0，
    经 fengwo(通达信DLL) 与东财官方数据交叉验证（平均误差 <1.5pt）。
    curr_date 必传：历史复盘时只使用分析日及之前的 K 线，不把未来的筹码分布喂给模型。
    Shows chip health assessment (healthy/warning based on concentration and profit ratio).
    Args:
        ticker (str): A-stock code
        curr_date (str): analysis date yyyy-mm-dd
    Returns:
        str: Chip distribution report with profit ratio, cost zones, concentration
    """
    return route_to_vendor("get_chip_distribution", ticker, curr_date)


@tool
def get_limit_up_pool(
    curr_date: Annotated[str, "Date in YYYY-MM-DD format, empty for today"] = "",
) -> str:
    """
    Retrieve limit-up pool with consecutive board ladder (涨停池/连板梯队).
    Shows all limit-up stocks sorted by consecutive boards (连板数) descending.
    Includes seal amount, break count, first limit time, and industry.
    Args:
        curr_date (str): Date in YYYY-MM-DD format, empty string for today
    Returns:
        str: Limit-up pool with board ladder summary and top stocks table
    """
    return route_to_vendor("get_limit_up_pool", curr_date)
