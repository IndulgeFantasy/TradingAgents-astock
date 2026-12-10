"""Post-decision return lookup used by memory reflection.

Kept outside ``trading_graph`` so the graph class is not responsible for the
playwright client details.  The method delegates here for compatibility with
existing callers/tests.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional, Tuple

from tradingagents.dataflows.utils import safe_ticker_component

logger = logging.getLogger(__name__)


def fetch_returns(
    ticker: str, trade_date: str, holding_days: int = 5
) -> Tuple[Optional[float], Optional[float], Optional[int]]:
    """Fetch raw and alpha return for ticker over holding_days from trade_date.

    Uses the playwright_service browser channel (Eastmoney pages) for K-line
    data instead of direct HTTP, because Eastmoney push2his rejects direct
    requests from non-browser clients (RemoteDisconnected).  The same channel
    powers the get_stock_kline_full agent tool.

    Returns (raw_return, alpha_return, actual_holding_days) or
    (None, None, None) if price data is unavailable (too recent, delisted,
    or network error).
    """
    try:
        from tradingagents.agents.utils import playwright_tools

        code = safe_ticker_component(ticker)
        if not code or len(code) != 6:
            return None, None, None

        # 北交所（4/8开头）在部分行情源下数据不完整：提前警告，仍尝试获取
        if code.startswith(("4", "8")):
            logger.warning(
                "Cannot reliably resolve outcome for %s: %s is a Beijing Stock "
                "Exchange (BSE) ticker. Price data may be incomplete or delayed. "
                "Use a non-BSE ticker if you need reliable memory reflection.",
                ticker, code,
            )

        # holding_days 按交易日计；+15 条 buffer 应对节假日/停牌。
        # 为覆盖最近约 1 年内任意 trade_date，至少拉 250 条。
        fetch_count = max(holding_days + 15, 250)

        client = playwright_tools._get_client()
        # 个股与沪深300基准均走 playwright_service（浏览器通道，规避东财 push2his 直连风控）
        stock_res = client.stock_kline_full(code, fetch_count)
        bench_res = client.stock_kline_full("000300", fetch_count)

        if not stock_res.get("success") or not bench_res.get("success"):
            err = stock_res.get("error") or bench_res.get("error") or "unknown"
            logger.warning(
                "Could not resolve outcome for %s on %s: K-line fetch failed: %s",
                ticker, trade_date, err,
            )
            return None, None, None

        stock_klines = stock_res.get("data", []) or []
        bench_klines = bench_res.get("data", []) or []

        if not stock_klines or not bench_klines:
            return None, None, None

        start_dt = datetime.strptime(trade_date, "%Y-%m-%d")

        def _find_closest(klines, target_date):
            """Find index of the first K-line on or after target_date."""
            for i, k in enumerate(klines):
                if k["date"] >= target_date:
                    return i
            return None

        stock_idx = _find_closest(stock_klines, trade_date)
        bench_idx = _find_closest(bench_klines, trade_date)

        if stock_idx is None or bench_idx is None:
            return None, None, None

        # 守卫：数据窗口不够老 —— 当 trade_date 早于 K 线起点（或个股长期
        # 停牌）时，_find_closest 会退化为 index 0，导致从错误起点计算收益。
        # 允许 ≤15 个自然日的宽容（周末+节假日），超过则视为数据不足。
        for klines, idx in ((stock_klines, stock_idx), (bench_klines, bench_idx)):
            gap_days = (datetime.strptime(klines[idx]["date"], "%Y-%m-%d") - start_dt).days
            if gap_days > 15:
                return None, None, None

        # 宽容模式：个股/基准可用天数取最小，数据略不足时也返回部分持有期结果
        stock_available = len(stock_klines) - stock_idx - 1
        bench_available = len(bench_klines) - bench_idx - 1
        actual_days = min(holding_days, stock_available, bench_available)

        if actual_days < 1:
            # 连 1 个交易日的数据都不够（如 trade_date 就是最近交易日），下次再试
            return None, None, None

        stock_start_price = stock_klines[stock_idx]["close"]
        stock_end_price = stock_klines[stock_idx + actual_days]["close"]
        bench_start_price = bench_klines[bench_idx]["close"]
        bench_end_price = bench_klines[bench_idx + actual_days]["close"]

        if stock_start_price <= 0 or bench_start_price <= 0:
            return None, None, None

        raw = float((stock_end_price - stock_start_price) / stock_start_price)
        bench_ret = float((bench_end_price - bench_start_price) / bench_start_price)
        alpha = raw - bench_ret

        return raw, alpha, actual_days

    except Exception as e:
        logger.warning(
            "Could not resolve outcome for %s on %s (will retry next run): %s",
            ticker, trade_date, e,
        )
        return None, None, None