from langchain_core.tools import tool
from typing import Annotated
from tradingagents.contracts.tools import ToolResult
from tradingagents.dataflows.evidence_metadata import tool_result_from_text
from tradingagents.dataflows.interface import route_to_vendor


@tool("get_stock_data", response_format="content_and_artifact")
def get_stock_data(
    symbol: Annotated[str, "6-digit A-stock code (e.g. 600379). Must be numeric, NOT company name or Chinese text"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> tuple[str, ToolResult]:
    """
    Retrieve stock price data (OHLCV) for a given stock code.
    Uses the configured core_stock_apis vendor.
    Args:
        symbol (str): 6-digit A-stock code, e.g. 600379, 300750. Must be the numeric code, not the company name.
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted dataframe containing the stock price data for the specified stock code in the specified date range.
    """
    text = route_to_vendor("get_stock_data", symbol, start_date, end_date)
    return text, tool_result_from_text(
        text,
        tool_name="get_stock_data",
        subject=symbol,
        as_of=end_date,
    )
