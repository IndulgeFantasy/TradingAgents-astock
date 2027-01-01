"""Point-in-time evaluation: calendar outcomes, baselines and verdicts."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tradingagents.evaluation import metrics
from tradingagents.evaluation.outcomes import forward_outcomes


def _bars(start: str = "2025-12-01", count: int = 120, base: float = 100.0, step: float = 1.0):
    days = [
        (date.fromisoformat(start) + timedelta(days=index)).isoformat()
        for index in range(count)
    ]
    return [
        {"date": day, "open": base + step * index, "close": base + step * index}
        for index, day in enumerate(days)
    ]


def _drop(bars, days):
    return [bar for bar in bars if bar["date"] not in set(days)]


def test_normal_horizons_use_the_benchmark_calendar():
    stock = _bars(base=100.0, step=1.0)
    bench = _bars(base=4000.0, step=2.0)
    trade_date = stock[40]["date"]

    result = forward_outcomes(stock, bench, trade_date, horizons=(5, 20, 60))

    # Entry is strictly the next session (index 41) at its open; momentum is
    # still measured at the analysis-date close (index 40 vs index 20).
    assert result.entry_date == stock[41]["date"]
    assert result.entry_date != trade_date
    assert result.momentum_20d == pytest.approx(140.0 / 120.0 - 1.0)
    five = result.outcomes[5]
    assert five.days == 5
    assert five.raw == pytest.approx(146.0 / 141.0 - 1.0)
    assert five.alpha == pytest.approx(
        (146.0 / 141.0 - 1.0) - (4092.0 / 4082.0 - 1.0)
    )
    assert five.truncated is False
    twenty = result.outcomes[20]
    assert twenty.days == 20
    assert twenty.raw == pytest.approx(161.0 / 141.0 - 1.0)
    assert twenty.alpha == pytest.approx(
        (161.0 / 141.0 - 1.0) - (4122.0 / 4082.0 - 1.0)
    )


def test_insufficient_forward_sessions_is_not_zero():
    stock = _bars(count=50)
    bench = _bars(base=4000.0, count=50)
    trade_date = stock[40]["date"]

    result = forward_outcomes(stock, bench, trade_date, horizons=(20,))

    outcome = result.outcomes[20]
    assert outcome.raw is None
    assert outcome.alpha is None
    assert "insufficient forward" in outcome.reason


def test_stock_stopping_early_trims_the_window():
    stock = _bars(count=120)
    bench = _bars(base=4000.0, count=120)
    trade_date = stock[40]["date"]
    # Entry bar at index 41 exists, but no stock close after entry.
    stock = stock[:42]

    result = forward_outcomes(stock, bench, trade_date, horizons=(5,))

    assert result.outcomes[5].raw is None
    assert "stopped trading" in result.outcomes[5].reason


def test_suspension_before_exit_marks_at_the_last_close():
    stock = _bars(count=120)
    bench = _bars(base=4000.0, count=120)
    trade_date = stock[40]["date"]
    target = stock[46]["date"]
    stock = _drop(stock, [target])

    result = forward_outcomes(stock, bench, trade_date, horizons=(5,))

    outcome = result.outcomes[5]
    assert outcome.truncated is True
    assert outcome.exit_date == stock[45]["date"]
    assert outcome.days == 4
    assert outcome.raw == pytest.approx(145.0 / 141.0 - 1.0)


def test_entry_uses_next_session_open_and_missing_open_is_not_filled():
    stock = _bars(count=120)
    bench = _bars(base=4000.0, count=120, step=2.0)
    trade_date = stock[40]["date"]
    stock[41] = {**stock[41], "open": 90.0, "close": 95.0}

    result = forward_outcomes(stock, bench, trade_date, horizons=(5,))
    outcome = result.outcomes[5]
    assert result.entry_date == stock[41]["date"]
    assert outcome.raw == pytest.approx(146.0 / 90.0 - 1.0)
    assert outcome.alpha == pytest.approx(
        (146.0 / 90.0 - 1.0) - (4092.0 / 4082.0 - 1.0)
    )

    missing = _bars(count=120)
    missing[41] = {k: v for k, v in missing[41].items() if k != "open"}
    broken = forward_outcomes(missing, bench, trade_date, horizons=(5,))
    assert broken.outcomes[5].raw is None
    assert "missing entry open price" in broken.outcomes[5].reason


def test_entry_gap_is_rejected():
    stock = _bars(start="2026-02-01", count=80)
    bench = _bars(start="2025-12-01", count=120, base=4000.0, step=2.0)
    trade_date = "2026-01-05"

    result = forward_outcomes(stock, bench, trade_date, horizons=(5,))

    assert result.entry_date is None
    assert "too far" in result.outcomes[5].reason


def _record(rating, alpha, momentum=None, horizon=5, date="2026-01-05"):
    return {
        "date": date,
        "rating": rating,
        "momentum_20d": momentum,
        "outcomes": {horizon: {"alpha": alpha, "raw": alpha}},
    }


def test_direction_accuracy_excludes_hold_and_uses_alpha():
    records = [
        _record("Buy", 0.03),
        _record("Buy", -0.01),
        _record("Sell", -0.02),
        _record("Hold", 0.05),
    ]

    sample = metrics.direction_sample(records, 5)

    assert sample.n == 3
    assert sample.mean == pytest.approx(2 / 3)
    assert sample.ci_low <= sample.mean <= sample.ci_high


def test_always_long_baseline_and_momentum_baseline():
    records = [
        _record("Buy", 0.03, momentum=0.1),
        _record("Sell", -0.02, momentum=-0.1),
        _record("Buy", -0.01, momentum=0.2),
    ]

    always = metrics.baseline_always_long(records, 5)
    momentum = metrics.baseline_momentum(records, 5)

    assert always.n == 3
    assert always.mean == pytest.approx(1 / 3)
    assert momentum.n == 3
    assert momentum.mean == pytest.approx(2 / 3)


def test_verdict_needs_sample_and_positive_interval():
    alpha = metrics.Sample(
        n=30, mean=0.02, ci_low=0.01, ci_high=0.03, n_clusters=30
    )
    direction = metrics.Sample(
        n=30, mean=0.7, ci_low=0.55, ci_high=0.85, n_clusters=30
    )
    baseline = metrics.Sample(
        n=30, mean=0.5, ci_low=0.35, ci_high=0.65, n_clusters=30
    )

    assert metrics.verdict(alpha, direction, baseline) == "candidate_edge"
    assert (
        metrics.verdict(
            metrics.Sample(
                n=29, mean=0.02, ci_low=0.01, ci_high=0.03, n_clusters=29
            ),
            metrics.Sample(
                n=29, mean=0.7, ci_low=0.55, ci_high=0.85, n_clusters=29
            ),
            baseline,
        )
        == "insufficient_sample"
    )
    assert (
        metrics.verdict(
            alpha,
            metrics.Sample(
                n=30, mean=0.5, ci_low=0.4, ci_high=0.6, n_clusters=30
            ),
            baseline,
        )
        == "no_edge_vs_always_long"
    )
    assert (
        metrics.verdict(
            metrics.Sample(
                n=30, mean=-0.02, ci_low=-0.03, ci_high=-0.01, n_clusters=30
            ),
            direction,
            baseline,
        )
        == "negative_edge"
    )


def test_signed_alpha_reverses_a_wrong_sell():
    records = [
        _record("Buy", 0.02, date="2026-01-05"),
        _record("Sell", 0.02, date="2026-01-06"),
    ]

    unsigned = metrics.alpha_sample(records, 5, signed=False)
    signed = metrics.alpha_sample(records, 5, signed=True)

    assert unsigned.mean == pytest.approx(0.02)
    assert signed.mean == pytest.approx(0.0)
    sell_only = metrics.alpha_sample(
        [records[1]], 5, signed=True
    )
    assert sell_only.mean == pytest.approx(-0.02)


def test_absolute_and_relative_returns_can_disagree():
    # A Sell on a stock that fell 5% while the index fell 8%: right in
    # absolute terms, wrong relative to the benchmark.
    record = {
        "date": "2026-01-05",
        "rating": "Sell",
        "momentum_20d": -0.1,
        "outcomes": {5: {"raw": -0.05, "alpha": 0.03}},
    }

    signed_raw = metrics.raw_sample([record], 5, signed=True)
    signed_alpha = metrics.alpha_sample([record], 5, signed=True)

    assert signed_raw.mean == pytest.approx(+0.05)
    assert signed_alpha.mean == pytest.approx(-0.03)


def test_rating_monotonicity_and_summary_are_serializable():
    records = []
    for rating, alpha in [
        ("Buy", 0.05),
        ("Overweight", 0.02),
        ("Hold", 0.01),
        ("Underweight", -0.02),
        ("Sell", -0.05),
    ]:
        records.extend([_record(rating, alpha) for _ in range(8)])
    for index, record in enumerate(records):
        record["date"] = (
            date(2026, 1, 1) + timedelta(days=index)
        ).isoformat()

    assert metrics.rating_monotonicity(records, 5) is True
    summary = metrics.summarize(records, horizons=(5,))

    assert summary["n_records"] == 40
    assert summary["n_with_outcomes"] == 40
    assert summary["horizons"][5]["by_rating"]["Buy"]["count"] == 8
    assert summary["horizons"][5]["verdict"] in (
        "candidate_edge",
        "negative_edge",
        "no_edge_detected",
        "no_edge_vs_always_long",
    )
