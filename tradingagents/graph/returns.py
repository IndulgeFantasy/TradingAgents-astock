"""Post-decision return lookup used by memory reflection.

Price convention (since v0.5.32): **next trading session open → horizon close**.
The benchmark (``000300``) defines the trading calendar.  Entry is the first
benchmark session *strictly after* the analysis date on which the stock also
traded (first common session after the analysis date), and both the stock and
benchmark are priced at that session's **open**.  Exit is ``holding_days``
benchmark sessions after entry, at the stock's/benchmark's **close**.  This
avoids using the analysis-day close as a fill price, which would embed a
look-ahead / execution gap.

A stock suspended inside the window is marked at its last close at or before
the exit, so the stock and the benchmark always cover the same calendar
window.  If the stock stops trading before the window ends, the window is
trimmed to its last close and the shorter holding period is reported.

A gap of more than 15 days between the analysis date and the first common
session is treated as missing data (too recent, wrong code or a long
suspension) and retried on a later run.

Kept outside ``trading_graph`` so the graph class is not responsible for the
playwright client details.  The method delegates here for compatibility with
existing callers/tests.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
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


def _first_strictly_after(dates: list[str], target: str) -> Optional[int]:
    for index, day in enumerate(dates):
        if day > target:
            return index
    return None


def _close(bar: dict) -> float:
    return float(bar["close"])


def _open(bar: dict) -> Optional[float]:
    raw = bar.get("open", bar.get("Open"))
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0:  # NaN / non-positive
        return None
    return value


@dataclass(frozen=True)
class ReturnObservation:
    """A settled observation with the prices and basis behind it.

    ``raw``/``alpha`` are what the old ``fetch_returns`` tuple returned; the
    other fields let structured memory record where the observation came from
    and whether the holding window was trimmed by a suspension.
    """

    ticker: str
    trade_date: str
    holding_days: int
    entry_date: str
    exit_date: str
    entry_close: float
    exit_close: float
    benchmark_entry: float
    benchmark_exit: float
    raw: float
    benchmark_return: float
    alpha: float
    actual_days: int
    source: str = "playwright/eastmoney"
    basis: str = "qfq"
    benchmark: str = _BENCHMARK
    truncated: bool = False
    entry_kind: str = "next_common_open"
    exit_kind: str = "close"

    def as_dict(self) -> dict:
        return {
            "state": "settled",
            "sessions": self.actual_days,
            "benchmark": self.benchmark,
            "price_convention": "next_common_open_to_close",
            "entry": {
                "date": self.entry_date,
                "price": self.entry_close,
                "open": self.entry_close,
                "price_kind": self.entry_kind,
                "benchmark": self.benchmark_entry,
            },
            "exit": {
                "date": self.exit_date,
                "price": self.exit_close,
                "close": self.exit_close,
                "price_kind": self.exit_kind,
                "benchmark": self.benchmark_exit,
            },
            "raw": self.raw,
            "benchmark_return": self.benchmark_return,
            "alpha": self.alpha,
            "source": self.source,
            "basis": self.basis,
            "truncated": self.truncated,
            "resolved": self.exit_date,
        }


def _fetch_bar_pair(
    ticker: str, benchmark: str, count: int
) -> Optional[tuple[list[dict], list[dict], str]]:
    """Daily closes for stock and benchmark from one source.

    Playwright/Eastmoney is primary (the browser channel avoids push2his
    rejecting direct requests).  If either series fails, both are re-read from
    Tencent qfq: a comparison must never mix sources or adjustment bases.
    """
    try:
        from tradingagents.agents.utils import playwright_tools

        client = playwright_tools._get_client()
        # fqt=1 (forward-adjusted): once ``days`` exceeds the page's ~120-bar
        # window the service re-fetches with fqt=0 by default.  Long windows
        # then mix raw and adjusted prices, fabricating returns across
        # ex-dividend/ex-rights dates.
        stock_res = client.stock_kline_full(ticker, count, fqt=1)
        bench_res = client.stock_kline_full(benchmark, count, fqt=1)
        if (
            stock_res.get("success")
            and bench_res.get("success")
            and stock_res.get("data")
            and bench_res.get("data")
        ):
            return stock_res["data"], bench_res["data"], "playwright/eastmoney"
        logger.warning(
            "K-line pair incomplete for %s/%s through playwright (%s); "
            "falling back to Tencent qfq",
            ticker,
            benchmark,
            stock_res.get("error") or bench_res.get("error") or "empty series",
        )
    except Exception as exc:
        logger.warning(
            "K-line pair failed for %s/%s through playwright (%s); "
            "falling back to Tencent qfq",
            ticker,
            benchmark,
            str(exc)[:200],
        )

    try:
        from tradingagents.dataflows.a_stock import _tencent_qfq_kline

        stock_frame = _tencent_qfq_kline(ticker, datalen=count)
        bench_frame = _tencent_qfq_kline(benchmark, datalen=count)
        if stock_frame is None or stock_frame.empty:
            return None
        if bench_frame is None or bench_frame.empty:
            return None

        def bars(frame) -> list[dict]:
            rows = []
            for _, row in frame.iterrows():
                day = str(row.get("Date"))[:10]
                close = row.get("Close")
                if not day or close is None:
                    continue
                item = {"date": day, "close": float(close)}
                open_ = row.get("Open")
                if open_ is not None:
                    item["open"] = float(open_)
                rows.append(item)
            return rows

        stock_bars = bars(stock_frame)
        bench_bars = bars(bench_frame)
        if not stock_bars or not bench_bars:
            return None
        return stock_bars, bench_bars, "tencent/qfq"
    except Exception as exc:
        logger.warning(
            "K-line pair failed for %s/%s through Tencent qfq: %s",
            ticker,
            benchmark,
            str(exc)[:200],
        )
        return None


def fetch_return_observation(
    ticker: str,
    trade_date: str,
    holding_days: int = 5,
    *,
    benchmark: str = _BENCHMARK,
    today: Optional[str] = None,
) -> Optional[ReturnObservation]:
    """Fetch the stock/benchmark prices behind one forward observation.

    Uses the playwright_service browser channel (Eastmoney pages) for both
    series; if either fails, both are re-read from Tencent qfq.  A comparison
    never mixes sources or adjustment bases.  ``today`` (yyyy-mm-dd) is
    injectable for tests; by default it is the wall clock.  An exit session
    that is today or later is not settled: its close may still change.
    """
    try:
        code = safe_ticker_component(ticker)
        if not code or len(code) != 6:
            return None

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
        today = today or date.today().isoformat()

        pair = _fetch_bar_pair(code, benchmark, fetch_count)
        if pair is None:
            return None
        stock_bars, bench_bars, source = pair

        stock_by_date = _bars_by_date(stock_bars)
        bench_by_date = _bars_by_date(bench_bars)
        if not stock_by_date or not bench_by_date:
            return None

        # The benchmark's sessions are the calendar both series are read on.
        # Entry must be strictly after the analysis date (next trading session
        # open, not the analysis-day close).
        bench_days = sorted(bench_by_date)
        start_index = _first_strictly_after(bench_days, trade_date)
        if start_index is None:
            return None

        # A stock suspended on the next session enters when it first trades
        # again (first common session after the analysis date).
        entry_index = None
        for index in range(start_index, len(bench_days)):
            if bench_days[index] in stock_by_date:
                entry_index = index
                break
        if entry_index is None:
            return None

        start_dt = datetime.strptime(trade_date, "%Y-%m-%d")
        entry_day = bench_days[entry_index]
        if (datetime.strptime(entry_day, "%Y-%m-%d") - start_dt).days > _MAX_ENTRY_GAP_DAYS:
            logger.info(
                "Outcome for %s on %s is not readable yet: first common session is %s",
                ticker, trade_date, entry_day,
            )
            return None

        window = bench_days[entry_index: entry_index + holding_days + 1]
        stock_days = [day for day in window if day in stock_by_date]
        if len(stock_days) < 2:
            # Only the entry close (or nothing) is available: not enough for
            # an observation, so retry on a later run.
            return None

        # Trim to the stock's last close inside the window.  This keeps the
        # benchmark exit on the same date and reports a shorter holding period
        # when the stock stops trading before the window ends.
        exit_day = stock_days[-1]
        truncated = exit_day != window[-1]
        if truncated:
            window = window[: window.index(exit_day) + 1]
            logger.info(
                "Outcome for %s on %s settled over %d session(s): stock last close %s",
                ticker, trade_date, len(window) - 1, exit_day,
            )

        # A close that is today or later may still change; leave it pending.
        if window[-1] >= today:
            logger.info(
                "Outcome for %s on %s is not final yet: exit session %s",
                ticker, trade_date, window[-1],
            )
            return None

        stock_entry = _open(stock_by_date[window[0]])
        bench_entry = _open(bench_by_date[window[0]])
        stock_exit = _close(stock_by_date[window[-1]])
        bench_exit = _close(bench_by_date[window[-1]])

        if (
            stock_entry is None
            or bench_entry is None
            or stock_entry <= 0
            or bench_entry <= 0
            or stock_exit <= 0
            or bench_exit <= 0
        ):
            logger.info(
                "Outcome for %s on %s is not readable: missing entry open price",
                ticker,
                trade_date,
            )
            return None

        raw = float((stock_exit - stock_entry) / stock_entry)
        bench_ret = float((bench_exit - bench_entry) / bench_entry)
        alpha = raw - bench_ret
        actual_days = len(window) - 1

        return ReturnObservation(
            ticker=code,
            trade_date=str(trade_date)[:10],
            holding_days=int(holding_days),
            entry_date=window[0],
            exit_date=window[-1],
            entry_close=stock_entry,
            exit_close=stock_exit,
            benchmark_entry=bench_entry,
            benchmark_exit=bench_exit,
            raw=raw,
            benchmark_return=bench_ret,
            alpha=alpha,
            actual_days=actual_days,
            source=source,
            benchmark=benchmark,
            truncated=truncated,
        )

    except Exception as e:
        logger.warning(
            "Could not resolve outcome for %s on %s (will retry next run): %s",
            ticker, trade_date, e,
        )
        return None


def fetch_returns(
    ticker: str, trade_date: str, holding_days: int = 5
) -> Tuple[Optional[float], Optional[float], Optional[int]]:
    """Backward-compatible tuple view of :func:`fetch_return_observation`."""
    observation = fetch_return_observation(ticker, trade_date, holding_days)
    if observation is None:
        return None, None, None
    return observation.raw, observation.alpha, observation.actual_days
