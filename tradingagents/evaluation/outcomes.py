"""Forward outcomes from one price snapshot, using the benchmark calendar.

The benchmark (CSI 300 by default) defines the sessions.  Entry is the first
benchmark session on or after the analysis date on which the stock also traded.
For each horizon, the exit is that many benchmark sessions later; a stock that
stops trading before then is marked at its last close and flagged truncated.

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


def _first_on_or_after(days: Sequence[str], target: str) -> int | None:
    for index, day in enumerate(days):
        if day >= target:
            return index
    return None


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
    entry_index: int,
    lookback: int = 20,
) -> float | None:
    if entry_index <= 0:
        return None
    entry_day = bench_days[entry_index]
    entry_bar = stock_by_date.get(entry_day)
    if entry_bar is None:
        return None
    past_start = max(0, entry_index - lookback)
    past = _past_close(stock_by_date, bench_days, past_start)
    if past is None:
        return None
    past_day, past_close = past
    if past_day == entry_day or past_close <= 0:
        return None
    return _close(entry_bar) / past_close - 1.0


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
    start_index = _first_on_or_after(bench_days, trade_date)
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

    momentum = _momentum(stock, bench_days, entry_index, momentum_lookback)
    entry_price = _close(stock[entry_day])
    outcomes: dict[int, Outcome] = {}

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
        bench_entry = _close(bench[entry_day])
        bench_exit = _close(bench[exit_day])
        if entry_price <= 0 or exit_price <= 0 or bench_entry <= 0 or bench_exit <= 0:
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
