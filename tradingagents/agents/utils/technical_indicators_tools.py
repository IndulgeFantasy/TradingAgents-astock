from __future__ import annotations

import re
from typing import Annotated

from langchain_core.tools import tool

from tradingagents.dataflows.interface import route_to_vendor


def wilder_rsi(values, sessions: int = 14) -> float | None:
    """Wilder RSI, matching stockstats' ``smma`` used by ``get_indicators``.

    ``get_indicators`` delegates to stockstats, whose RSI uses an
    exponentially smoothed average (``alpha=1/window``).  A simple
    ``rolling(14).mean()`` is Cutler's RSI and can differ by tens of points
    after a trend reversal, so both tools must use this same definition.
    """
    if len(values) <= sessions:
        return None
    delta = values.diff()
    gain = delta.clip(lower=0).ewm(
        alpha=1.0 / sessions, adjust=True, min_periods=0
    ).mean()
    loss = (-delta.clip(upper=0)).ewm(
        alpha=1.0 / sessions, adjust=True, min_periods=0
    ).mean()
    last_gain = float(gain.iloc[-1])
    last_loss = float(loss.iloc[-1])
    if not last_loss:
        return 100.0 if last_gain > 0 else 50.0
    rs = last_gain / last_loss
    return 100.0 - 100.0 / (1.0 + rs)


@tool
def get_benchmark_context(
    symbol: Annotated[
        str,
        "6-digit A-stock code (e.g. 600519). Must be numeric, NOT company name or Chinese text",
    ],
    curr_date: Annotated[str, "analysis date, YYYY-mm-dd"],
) -> str:
    """Point-in-time CSI300 context and the stock's relative strength.

    The historical snapshot tools intentionally omit current index/valuation
    data, which leaves the model rating a stock's absolute move without knowing
    whether it outperformed the market.  This tool builds the missing context
    from the shared qfq daily cache (index 000300 + the stock), using only bars
    on or before ``curr_date``.

    Args:
        symbol: 6-digit A-stock code.
        curr_date: analysis date, YYYY-mm-dd.
    """
    from tradingagents.dataflows.qfq_daily import get_qfq_daily

    code = str(symbol or "").strip()
    day = str(curr_date or "").strip()[:10]
    if not re.fullmatch(r"\d{6}", code):
        return f"[大盘/相对强弱] 需要 6 位 A 股代码，收到 {symbol!r}。"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return f"[大盘/相对强弱] 需要 YYYY-mm-dd 日期，收到 {curr_date!r}。"

    index_series = get_qfq_daily("000300", day, min_bars=260)
    stock_series = get_qfq_daily(code, day, min_bars=260)
    if index_series is None:
        return (
            f"[大盘/相对强弱] 沪深300 截至 {day} 的 qfq K线不可用"
            "（playwright/腾讯均失败）；不要用当前指数快照替代。"
        )
    if stock_series is None:
        return (
            f"[大盘/相对强弱] {code} 截至 {day} 的 qfq K线不可用；"
            "无法计算相对强弱。"
        )

    index_df = index_series.to_dataframe()[["Date", "Close"]].rename(
        columns={"Close": "bench"}
    )
    stock_df = stock_series.to_dataframe()[["Date", "Close"]].rename(
        columns={"Close": "stock"}
    )
    merged = index_df.merge(stock_df, on="Date", how="inner").sort_values("Date")
    if len(merged) < 25:
        return (
            f"[大盘/相对强弱] {code} 与沪深300 在 {day} 之前的共同交易日不足"
            f"（{len(merged)} 条），无法计算相对强弱。"
        )

    merged["date"] = merged["Date"].astype(str).str[:10]
    last_date = str(merged["date"].iloc[-1])

    def _ret(column: str, sessions: int) -> float | None:
        if len(merged) <= sessions:
            return None
        start = float(merged[column].iloc[-1 - sessions])
        end = float(merged[column].iloc[-1])
        if not start:
            return None
        return end / start - 1.0

    def _sma(column: str, sessions: int) -> float | None:
        if len(merged) < sessions:
            return None
        return float(merged[column].iloc[-sessions:].mean())

    def _rsi(column: str, sessions: int = 14) -> float | None:
        return wilder_rsi(merged[column], sessions)

    def _pct(value: float | None) -> str:
        return "N/A" if value is None else f"{value:+.2%}"

    def _num(value: float | None, digits: int = 2) -> str:
        return "N/A" if value is None else f"{value:.{digits}f}"

    index_close = float(merged["bench"].iloc[-1])
    stock_close = float(merged["stock"].iloc[-1])
    lines = [
        f"## 大盘与相对强弱（截至 {day}，共同数据日 {last_date}）",
        f"# 数据源: 沪深300={index_series.source}/{index_series.basis} | "
        f"个股={stock_series.source}/{stock_series.basis}",
        "",
        "### 沪深300",
        f"- 收盘: {_num(index_close)} | 5日: {_pct(_ret('bench', 5))} | "
        f"20日: {_pct(_ret('bench', 20))} | 60日: {_pct(_ret('bench', 60))}",
        f"- 50SMA: {_num(_sma('bench', 50))} | 200SMA: {_num(_sma('bench', 200))} | "
        f"RSI14: {_num(_rsi('bench'), 1)}",
        "",
        f"### {code}",
        f"- 收盘: {_num(stock_close)} | 5日: {_pct(_ret('stock', 5))} | "
        f"20日: {_pct(_ret('stock', 20))} | 60日: {_pct(_ret('stock', 60))}",
        f"- 50SMA: {_num(_sma('stock', 50))} | 200SMA: {_num(_sma('stock', 200))} | "
        f"RSI14: {_num(_rsi('stock'), 1)}",
        "",
        "### 相对收益（个股 - 沪深300）",
        f"- 5日: {_pct(_diff(_ret('stock', 5), _ret('bench', 5)))} | "
        f"20日: {_pct(_diff(_ret('stock', 20), _ret('bench', 20)))} | "
        f"60日: {_pct(_diff(_ret('stock', 60), _ret('bench', 60)))}",
        "",
        "提示：正数=跑赢沪深300，负数=跑输。评级应说明这是相对观点还是绝对观点；"
        "不要因为个股绝对下跌就直接给 Underweight/Sell，先看相对强弱。",
    ]
    return "\n".join(lines)


def _diff(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return left - right


@tool
def get_indicators(
    symbol: Annotated[str, "6-digit A-stock code (e.g. 600379). Must be numeric, NOT company name or Chinese text"],
    indicator: Annotated[str, "technical indicator to get the analysis and report of"],
    curr_date: Annotated[str, "The current trading date you are trading on, YYYY-mm-dd"],
    look_back_days: Annotated[int, "how many days to look back"] = 30,
) -> str:
    """
    Retrieve a single technical indicator for a given stock code.
    Uses the configured technical_indicators vendor.
    Args:
        symbol (str): 6-digit A-stock code, e.g. 600379, 300750. Must be the numeric code, not the company name.
        indicator (str): A single technical indicator name, e.g. 'rsi', 'macd'. Call this tool once per indicator.
        curr_date (str): The current trading date you are trading on, YYYY-mm-dd
        look_back_days (int): How many days to look back, default is 30
    Returns:
        str: A formatted dataframe containing the technical indicators for the specified stock code and indicator.
    """
    # LLMs sometimes pass multiple indicators as a comma-separated string;
    # split and process each individually.
    indicators = [i.strip().lower() for i in indicator.split(",") if i.strip()]
    results = []
    for ind in indicators:
        try:
            results.append(route_to_vendor("get_indicators", symbol, ind, curr_date, look_back_days))
        except ValueError as e:
            results.append(str(e))
    return "\n\n".join(results)