from datetime import date

from langchain_core.tools import tool
from typing import Annotated
import re
from tradingagents.dataflows.interface import route_to_vendor
from tradingagents.dataflows.text_cache import text_cache_decorator


def _news_ttl(curr_date: str) -> int:
    return 600 if str(curr_date)[:10] >= date.today().isoformat() else 86_400

_A_STOCK_CODE_RE = re.compile(r"^\d{6}$")


def _invalid_a_stock_code_message(tool_name: str, ticker: str) -> str:
    return (
        f"Invalid ticker for `{tool_name}`: {ticker!r}. "
        "This tool only accepts a 6-digit A-stock code, not Chinese text, "
        "company names, sector names, concepts, or search keywords. "
        "Use the original analysis ticker/code in the tool call."
    )


def _validate_a_stock_code(tool_name: str, ticker: str) -> tuple[bool, str]:
    code = str(ticker or "").strip()
    if not _A_STOCK_CODE_RE.fullmatch(code):
        return False, _invalid_a_stock_code_message(tool_name, code)
    return True, code


@tool
@text_cache_decorator(
    "news_stock",
    lambda ticker, start_date, end_date: (ticker, start_date, end_date),
    lambda ticker, start_date, end_date: _news_ttl(end_date),
)
def get_news(
    ticker: Annotated[str, "6-digit A-stock code (e.g. 600379). Must be numeric, NOT company name or Chinese text"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """
    Retrieve news data for a given stock code.
    Uses the configured news_data vendor.
    Args:
        ticker (str): 6-digit A-stock code, e.g. 600379, 300750. Must be the numeric code, not the company name.
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted string containing news data
    """
    ok, code_or_message = _validate_a_stock_code("get_news", ticker)
    if not ok:
        return code_or_message
    return route_to_vendor("get_news", code_or_message, start_date, end_date)

@tool
@text_cache_decorator(
    "news_global",
    lambda curr_date, look_back_days=7, limit=20: (
        curr_date,
        look_back_days,
        limit,
    ),
    lambda curr_date, look_back_days=7, limit=20: _news_ttl(curr_date),
)
def get_global_news(
    curr_date: Annotated[str, "Current date in yyyy-mm-dd format"],
    look_back_days: Annotated[int, "Number of days to look back"] = 7,
    limit: Annotated[int, "Maximum number of articles to return"] = 20,
) -> str:
    """
    Retrieve global news data.
    Uses the configured news_data vendor.
    Args:
        curr_date (str): Current date in yyyy-mm-dd format
        look_back_days (int): Number of days to look back (default 7)
        limit (int): Maximum number of articles to return (default 5)
    Returns:
        str: A formatted string containing global news data
    """
    return route_to_vendor("get_global_news", curr_date, look_back_days, limit)

@tool
def get_company_events(
    ticker: Annotated[str, "6-digit A-stock code (e.g. 600379). Must be numeric, NOT company name"],
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析只保留该日及之前的事件"],
) -> str:
    """
    Retrieve company events (公司大事) from 同花顺F10 event.html.
    Returns: 近期重要事件(财报披露/公告/融资融券/大宗交易/业绩预告/股东大会/分红/回购/股权质押/股东增减持等),
    高管持股变动(变动日期/变动人/与高管关系/变动数量/均价/剩余股数/变动途径),
    股东持股变动(公告日期/变动股东/变动数量/均价/剩余股份/变动期间/途径),
    担保明细(担保金额/期限/担保方/类型/被担保方),
    违规处理(公告日期/处罚金额/处罚类型/处理人/处罚对象/违规行为/处罚说明),
    机构调研(公告日期/调研日期/接待方式/机构名单/公告原文问答正文；
    优先东方财富 RPT_ORG_SURVEY 的 CONTENT，缺失时回退同花顺 F10 event.html).
    Args:
        ticker (str): 6-digit A-stock code, e.g. 600379
        curr_date (str): 分析日期 yyyy-mm-dd
    Returns:
        str: Company events report
    """
    ok, code_or_message = _validate_a_stock_code("get_company_events", ticker)
    if not ok:
        return code_or_message
    # Only the A-share vendor understands curr_date; yfinance/alpha_vantage
    # keep their original one-argument signature.
    from tradingagents.dataflows.config import get_config

    cfg = get_config()
    vendor = (
        (cfg.get("tool_vendors") or {}).get("get_company_events")
        or (cfg.get("data_vendors") or {}).get("news_data")
        or "a_stock"
    )
    if str(vendor).strip().lower() == "a_stock":
        return route_to_vendor("get_company_events", code_or_message, curr_date)
    return route_to_vendor("get_company_events", code_or_message)
