"""Post-decision return lookup used by memory reflection.

The benchmark (``000300``) defines the trading calendar.  Entry is the first
benchmark session on or after the analysis date on which the stock also traded;
exit is ``holding_days`` benchmark sessions later.  A stock suspended inside
the window is marked at its last close at or before the exit, so the stock and
the benchmark always cover the same calendar window.  If the stock stops
trading before the window ends, the window is trimmed to its last close and the
shorter holding period is reported.

A gap of more than 15 days between the analysis date and the first common
session is treated as missing data (too recent, wrong code or a long
suspension) and retried on a later run.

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

_BENCHMARK = "000300"
_MAX_ENTRY_GAP_DAYS = 15


def _bars_by_date(klines) -> dict[str, dict]:
    """Index a K-line series by its date, ignoring malformed rows."""
    return {
        str(bar["date"]): bar
        for bar in klines or []
        if isinstance(bar, dict) and bar.get("date")
    }


def _first_on_or_after(dates: list[str], target: str) -> Optional[int]:
    for index, day in enumerate(dates):
        if day >= target:
            return index
    return None


def _close(bar: dict) -> float:
    return float(bar["close"])


def fetch_returns(
    ticker: str, trade_date: str, holding_days: int = 5
) -> Tuple[Optional[float], Optional[float], Optional[int]]:
    """Fetch raw and alpha return for ``ticker`` over ``holding_days`` sessions.

    Uses the playwright_service browser channel (Eastmoney pages) for K-line
    data instead of direct HTTP, because Eastmoney push2his rejects direct
    requests from non-browser clients (RemoteDisconnected).  The same channel
    powers the ``get_stock_kline_full`` agent tool.

    Returns ``(raw_return, alpha_return, actual_holding_days)`` or
    ``(None, None, None)`` if the observation cannot be settled yet.
    """
    try:
        from tradingagents.agents.utils import playwright_tools

        code = safe_ticker_component(ticker)
        if not code or len(code) != 6:
            return None, None, None

        # 北交所代码在数据源里可能不完整，后验收益不可靠；不阻断，只告警。
        if code.startswith(("4", "8")):
            logger.warning(
                "Cannot reliably resolve outcome for %s: %s is a Beijing Stock "
                "Exchange (BSE) ticker. Price data may be incomplete or delayed. "
                "Use a non-BSE ticker if you need reliable memory reflection.",
                ticker, code,
            )

        # holding_days 按交易日计；+15 天 buffer 应对周末/节假日，至少取约 250 天。
        fetch_count = max(holding_days + 15, 250)

        client = playwright_tools._get_client()
        # fqt=1 (forward-adjusted): once ``days`` exceeds the page's ~120-bar
        # window the service re-fetches with fqt=0 by default.  Long windows
        # then mix raw and adjusted prices, fabricating returns across
        # ex-dividend/ex-rights dates.
        stock_res = client.stock_kline_full(code, fetch_count, fqt=1)
        bench_res = client.stock_kline_full(_BENCHMARK, fetch_count, fqt=1)

        if not stock_res.get("success") or not bench_res.get("success"):
            err = stock_res.get("error") or bench_res.get("error") or "unknown"
            logger.warning(
                "Could not resolve outcome for %s on %s: K-line fetch failed: %s",
                ticker, trade_date, err,
            )
            return None, None, None

        stock_by_date = _bars_by_date(stock_res.get("data", []))
        bench_by_date = _bars_by_date(bench_res.get("data", []))
        if not stock_by_date or not bench_by_date:
            return None, None, None

        # The benchmark's sessions are the calendar both series are read on.
        bench_days = sorted(bench_by_date)
        start_index = _first_on_or_after(bench_days, trade_date)
        if start_index is None:
            return None, None, None

        # A stock suspended on the analysis date enters when it trades again;
        # it is not compared against a later benchmark row by itself.
        entry_index = None
        for index in range(start_index, len(bench_days)):
            if bench_days[index] in stock_by_date:
                entry_index = index
                break
        if entry_index is None:
            return None, None, None

        start_dt = datetime.strptime(trade_date, "%Y-%m-%d")
        entry_day = bench_days[entry_index]
        if (datetime.strptime(entry_day, "%Y-%m-%d") - start_dt).days > _MAX_ENTRY_GAP_DAYS:
            logger.info(
                "Outcome for %s on %s is not readable yet: first common session is %s",
                ticker, trade_date, entry_day,
            )
            return None, None, None

        window = bench_days[entry_index: entry_index + holding_days + 1]
        stock_days = [day for day in window if day in stock_by_date]
        if len(stock_days) < 2:
            # Only the entry close (or nothing) is available: not enough for
            # an observation, so retry on a later run.
            return None, None, None

        # Trim to the stock's last close inside the window.  This keeps the
        # benchmark exit on the same date and reports a shorter holding period
        # when the stock stops trading before the window ends.
        exit_day = stock_days[-1]
        if exit_day != window[-1]:
            window = window[: window.index(exit_day) + 1]
            logger.info(
                "Outcome for %s on %s settled over %d session(s): stock last close %s",
                ticker, trade_date, len(window) - 1, exit_day,
            )

        stock_entry = _close(stock_by_date[window[0]])
        stock_exit = _close(stock_by_date[window[-1]])
        bench_entry = _close(bench_by_date[window[0]])
        bench_exit = _close(bench_by_date[window[-1]])

        if stock_entry <= 0 or stock_exit <= 0 or bench_entry <= 0 or bench_exit <= 0:
            return None, None, None

        raw = float((stock_exit - stock_entry) / stock_entry)
        bench_ret = float((bench_exit - bench_entry) / bench_entry)
        alpha = raw - bench_ret
        actual_days = len(window) - 1

        return raw, alpha, actual_days

    except Exception as e:
        logger.warning(
            "Could not resolve outcome for %s on %s (will retry next run): %s",
            ticker, trade_date, e,
        )
        return None, None, None
