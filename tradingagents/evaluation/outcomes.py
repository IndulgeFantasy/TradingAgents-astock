"""Forward outcomes from one price snapshot, using the benchmark calendar.

The benchmark (CSI 300 by default) defines the sessions.  Price convention
(since v0.5.32): **next common session open → horizon close**.  Entry is the
first benchmark session *strictly after* the analysis date on which the stock
also traded; entry return uses that session's **open** for both stock and
benchmark.  For each horizon, the exit is that many benchmark sessions later
at the **close**; a stock that stops trading before then is marked at its last
close and flagged truncated.  The 20-day momentum baseline is measured at the
analysis date close (information available before the next-open entry), never
from a post-entry bar.

No network or LLM calls: callers pass K-line rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Iterable, Mapping, Sequence

DEFAULT_HORIZONS = (5, 20, 60)
MAX_ENTRY_GAP_DAYS = 15


@dataclass(frozen=True)
class Outcome:
    """One horizon's return for one decision."""

    horizon: int
    raw: float | None = None
    alpha: float | None = None
    days: int | None = None
    entry_date: str | None = None
    exit_date: str | None = None
    truncated: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "horizon": self.horizon,
            "raw": self.raw,
            "alpha": self.alpha,
            "days": self.days,
            "entry_date": self.entry_date,
            "exit_date": self.exit_date,
            "truncated": self.truncated,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DecisionOutcome:
    """All horizons for one (date, ticker) decision."""

    trade_date: str
    entry_date: str | None
    momentum_20d: float | None
    outcomes: dict[int, Outcome] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "trade_date": self.trade_date,
            "entry_date": self.entry_date,
            "momentum_20d": self.momentum_20d,
            "outcomes": {
                horizon: outcome.as_dict()
                for horizon, outcome in self.outcomes.items()
            },
        }


def _bars_by_date(bars: Iterable[dict] | None) -> dict[str, dict]:
    indexed = {}
    for bar in bars or []:
        if not isinstance(bar, dict) or not bar.get("date"):
            continue
        indexed[str(bar["date"])[:10]] = bar
    return indexed


def _close(bar: Mapping) -> float:
    return float(bar["close"])


def _open(bar: Mapping) -> float | None:
    raw = bar.get("open", bar.get("Open"))
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0:
        return None
    return value


def _first_strictly_after(days: Sequence[str], target: str) -> int | None:
    for index, day in enumerate(days):
        if day > target:
            return index
    return None


def _last_on_or_before(days: Sequence[str], target: str) -> int | None:
    found = None
    for index, day in enumerate(days):
        if day <= target:
            found = index
        else:
            break
    return found


def _calendar_gap_days(start: str, end: str) -> int:
    return (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days


def _past_close(
    stock_by_date: Mapping[str, dict], days: Sequence[str], index: int
) -> tuple[str, float] | None:
    for day in reversed(days[: index + 1]):
        bar = stock_by_date.get(day)
        if bar is not None:
            return day, _close(bar)
    return None


def _momentum(
    stock_by_date: Mapping[str, dict],
    bench_days: Sequence[str],
    analysis_index: int | None,
    lookback: int = 20,
) -> float | None:
    """20-session momentum known at the analysis date (pre-entry)."""
    if analysis_index is None or analysis_index <= 0:
        return None
    current = _past_close(stock_by_date, bench_days, analysis_index)
    if current is None:
        return None
    current_day, current_close = current
    past_start = max(0, analysis_index - lookback)
    past = _past_close(stock_by_date, bench_days, past_start)
    if past is None:
        return None
    past_day, past_close = past
    if past_day == current_day or past_close <= 0 or current_close <= 0:
        return None
    return current_close / past_close - 1.0


def forward_outcomes(
    stock_bars: Iterable[dict] | None,
    bench_bars: Iterable[dict] | None,
    trade_date: str,
    horizons: Sequence[int] = DEFAULT_HORIZONS,
    momentum_lookback: int = 20,
) -> DecisionOutcome:
    """Compute raw/alpha for each horizon of one decision.

    ``trade_date`` is the analysis date (YYYY-MM-DD).  Missing forward data
    yields an ``Outcome`` with ``raw=None`` and a reason, never a zero.
    """
    trade_date = str(trade_date)[:10]
    stock = _bars_by_date(stock_bars)
    bench = _bars_by_date(bench_bars)
    horizons = tuple(int(h) for h in horizons)
    empty = {
        horizon: Outcome(horizon, reason="no price data")
        for horizon in horizons
    }
    if not stock or not bench:
        return DecisionOutcome(trade_date, None, None, empty)

    bench_days = sorted(bench)
    analysis_index = _last_on_or_before(bench_days, trade_date)
    start_index = _first_strictly_after(bench_days, trade_date)
    if start_index is None:
        return DecisionOutcome(trade_date, None, None, empty)

    entry_index = None
    for index in range(start_index, len(bench_days)):
        if bench_days[index] in stock:
            entry_index = index
            break
    if entry_index is None:
        return DecisionOutcome(trade_date, None, None, empty)

    entry_day = bench_days[entry_index]
    if _calendar_gap_days(trade_date, entry_day) > MAX_ENTRY_GAP_DAYS:
        reason = f"first common session {entry_day} is too far from {trade_date}"
        return DecisionOutcome(
            trade_date,
            None,
            None,
            {horizon: Outcome(horizon, reason=reason) for horizon in horizons},
        )

    momentum = _momentum(stock, bench_days, analysis_index, momentum_lookback)
    entry_price = _open(stock[entry_day])
    bench_entry = _open(bench[entry_day])
    outcomes: dict[int, Outcome] = {}
    if entry_price is None or bench_entry is None:
        reason = (
            "missing entry open price"
            if entry_price is None
            else "missing benchmark open price"
        )
        for horizon in horizons:
            outcomes[horizon] = Outcome(
                horizon,
                entry_date=entry_day,
                reason=reason,
            )
        return DecisionOutcome(trade_date, entry_day, momentum, outcomes)

    for horizon in horizons:
        target_index = entry_index + horizon
        if target_index >= len(bench_days):
            outcomes[horizon] = Outcome(
                horizon,
                entry_date=entry_day,
                reason="insufficient forward sessions",
            )
            continue

        target_day = bench_days[target_index]
        stock_days = [
            day
            for day in bench_days[entry_index : target_index + 1]
            if day in stock
        ]
        if len(stock_days) < 2:
            outcomes[horizon] = Outcome(
                horizon,
                entry_date=entry_day,
                reason="stock stopped trading before the exit",
            )
            continue

        exit_day = stock_days[-1]
        exit_price = _close(stock[exit_day])
        bench_exit = _close(bench[exit_day])
        if exit_price <= 0 or bench_exit <= 0:
            outcomes[horizon] = Outcome(
                horizon,
                entry_date=entry_day,
                exit_date=exit_day,
                reason="non-positive price",
            )
            continue

        raw = exit_price / entry_price - 1.0
        bench_return = bench_exit / bench_entry - 1.0
        outcomes[horizon] = Outcome(
            horizon=horizon,
            raw=raw,
            alpha=raw - bench_return,
            days=bench_days.index(exit_day) - entry_index,
            entry_date=entry_day,
            exit_date=exit_day,
            truncated=exit_day != target_day,
        )

    return DecisionOutcome(trade_date, entry_day, momentum, outcomes)


__all__ = [
    "DEFAULT_HORIZONS",
    "DecisionOutcome",
    "Outcome",
    "forward_outcomes",
]
