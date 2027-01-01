"""Direction accuracy, alpha, bootstrap intervals and naive baselines.

The point is not to produce a single "win rate", but to show whether the
ratings beat a trivial rule and whether the sample is large enough to say
anything at all.  Every ratio comes with a bootstrap interval; a small sample
is labelled as such.
"""

from __future__ import annotations

import random
import statistics
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

MIN_MEANINGFUL_SAMPLE = 30
MIN_MEANINGFUL_CLUSTERS = 10
RATINGS = ("Buy", "Overweight", "Hold", "Underweight", "Sell")
RELATIVE_RATINGS = ("Outperform", "Neutral", "Underperform")
_DIRECTION = {"Buy": 1, "Overweight": 1, "Hold": 0, "Underweight": -1, "Sell": -1}
_RELATIVE_DIRECTION = {"Outperform": 1, "Neutral": 0, "Underperform": -1}


@dataclass(frozen=True)
class Sample:
    """A mean with a bootstrap interval (the mean is the statistic).

    ``n_clusters`` is the number of independent dates (or other clusters)
    resampled by the interval; overlapping decisions on the same day are not
    independent observations.
    """

    n: int = 0
    mean: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    n_clusters: int = 0

    def as_dict(self) -> dict:
        return {
            "n": self.n,
            "mean": self.mean,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "n_clusters": self.n_clusters,
        }


def _bootstrap(
    values: Sequence[float],
    clusters: Sequence[str] | None = None,
    *,
    iterations: int = 2_000,
    seed: int = 42,
) -> Sample:
    """Bootstrap by cluster when names are given (default: by date)."""
    if not values:
        return Sample()

    if clusters is None:
        clusters = [str(index) for index in range(len(values))]
    groups: dict[str, list[float]] = defaultdict(list)
    for value, cluster in zip(values, clusters):
        groups[str(cluster)].append(value)
    keys = list(groups)
    if not keys:
        return Sample()

    rng = random.Random(seed)
    means = []
    for _ in range(iterations):
        sample = []
        for _ in range(len(keys)):
            sample.extend(groups[keys[rng.randrange(len(keys))]])
        if sample:
            means.append(statistics.fmean(sample))
    if not means:
        return Sample()
    means.sort()
    low_index = max(0, int(0.025 * iterations) - 1)
    high_index = min(iterations - 1, int(0.975 * iterations))
    return Sample(
        n=len(values),
        mean=round(statistics.fmean(values), 6),
        ci_low=round(means[low_index], 6),
        ci_high=round(means[high_index], 6),
        n_clusters=len(keys),
    )


def _outcome(record: Mapping, horizon: int) -> Mapping | None:
    outcomes = record.get("outcomes") or {}
    value = outcomes.get(horizon)
    if value is None:
        value = outcomes.get(str(horizon))
    return value if isinstance(value, Mapping) else None


def _return(
    record: Mapping, horizon: int, field: str = "alpha"
) -> float | None:
    outcome = _outcome(record, horizon)
    if outcome is None:
        return None
    value = outcome.get(field)
    if value is None and field == "alpha":
        value = outcome.get("raw")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _rating_direction(
    record: Mapping,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> int:
    if relative_horizon:
        key = f"relative_rating_{relative_horizon}d"
        return _RELATIVE_DIRECTION.get(str(record.get(key) or ""), 0)
    return _DIRECTION.get(str(record.get(rating_field) or ""), 0)


def _cluster(record: Mapping) -> str:
    return str(record.get("date") or "unknown")


def direction_pairs(
    records: Iterable[Mapping],
    horizon: int,
    field: str = "alpha",
    *,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> tuple[list[float], list[str]]:
    """Hits (1/0) and their date clusters; Hold/Neutral excluded."""
    values = []
    clusters = []
    for record in records:
        direction = _rating_direction(record, rating_field, relative_horizon)
        if direction == 0:
            continue
        value = _return(record, horizon, field)
        if value is None:
            continue
        values.append(1.0 if value * direction > 0 else 0.0)
        clusters.append(_cluster(record))
    return values, clusters


def return_pairs(
    records: Iterable[Mapping],
    horizon: int,
    *,
    field: str = "alpha",
    directional_only: bool = True,
    signed: bool = False,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> tuple[list[float], list[str]]:
    """Returns (raw or alpha) and date clusters.

    ``signed=True`` multiplies by the rating direction, so a Sell whose stock
    outperforms contributes a negative signal alpha.  Hold/Neutral is excluded
    when ``directional_only`` is true.  ``relative_horizon`` switches the
    direction source to ``relative_rating_20d`` / ``relative_rating_60d``;
    otherwise ``rating_field`` selects the 5-tier field.
    """
    values = []
    clusters = []
    for record in records:
        direction = _rating_direction(record, rating_field, relative_horizon)
        if directional_only and direction == 0:
            continue
        value = _return(record, horizon, field)
        if value is None:
            continue
        values.append(value * direction if signed else value)
        clusters.append(_cluster(record))
    return values, clusters


def direction_values(
    records: Iterable[Mapping], horizon: int, field: str = "alpha"
) -> list[float]:
    return direction_pairs(records, horizon, field)[0]


def alpha_values(
    records: Iterable[Mapping],
    horizon: int,
    *,
    directional_only: bool = True,
    signed: bool = False,
) -> list[float]:
    return return_pairs(
        records,
        horizon,
        field="alpha",
        directional_only=directional_only,
        signed=signed,
    )[0]


def direction_sample(
    records: Iterable[Mapping],
    horizon: int,
    field: str = "alpha",
    *,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> Sample:
    return _bootstrap(
        *direction_pairs(
            records,
            horizon,
            field,
            rating_field=rating_field,
            relative_horizon=relative_horizon,
        )
    )


def return_sample(
    records: Iterable[Mapping],
    horizon: int,
    *,
    field: str = "alpha",
    directional_only: bool = True,
    signed: bool = False,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> Sample:
    return _bootstrap(
        *return_pairs(
            records,
            horizon,
            field=field,
            directional_only=directional_only,
            signed=signed,
            rating_field=rating_field,
            relative_horizon=relative_horizon,
        )
    )


def alpha_sample(
    records: Iterable[Mapping],
    horizon: int,
    *,
    directional_only: bool = True,
    signed: bool = False,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> Sample:
    return return_sample(
        records,
        horizon,
        field="alpha",
        directional_only=directional_only,
        signed=signed,
        rating_field=rating_field,
        relative_horizon=relative_horizon,
    )


def raw_sample(
    records: Iterable[Mapping],
    horizon: int,
    *,
    directional_only: bool = True,
    signed: bool = False,
    rating_field: str = "rating",
    relative_horizon: str | None = None,
) -> Sample:
    return return_sample(
        records,
        horizon,
        field="raw",
        directional_only=directional_only,
        signed=signed,
        rating_field=rating_field,
        relative_horizon=relative_horizon,
    )


def baseline_always_long(
    records: Iterable[Mapping], horizon: int, field: str = "alpha"
) -> Sample:
    """Hit rate of buying every recorded name (return > 0)."""
    values = []
    clusters = []
    for record in records:
        value = _return(record, horizon, field)
        if value is not None:
            values.append(1.0 if value > 0 else 0.0)
            clusters.append(_cluster(record))
    return _bootstrap(values, clusters)


def baseline_momentum(
    records: Iterable[Mapping], horizon: int, field: str = "alpha"
) -> Sample:
    """20-day momentum rule: long above zero, short below; Hold impossible."""
    values = []
    clusters = []
    for record in records:
        momentum = record.get("momentum_20d")
        value = _return(record, horizon, field)
        if momentum is None or value is None:
            continue
        try:
            momentum = float(momentum)
        except (TypeError, ValueError):
            continue
        direction = 1 if momentum >= 0 else -1
        values.append(1.0 if value * direction > 0 else 0.0)
        clusters.append(_cluster(record))
    return _bootstrap(values, clusters)


def rating_table(records: Iterable[Mapping], horizon: int) -> dict[str, dict]:
    records = list(records)
    table = {}
    for rating in RATINGS:
        subset = [record for record in records if record.get("rating") == rating]
        direction = direction_sample(subset, horizon)
        alpha = alpha_sample(subset, horizon, directional_only=False)
        raw = raw_sample(subset, horizon, directional_only=False)
        table[rating] = {
            "count": len(subset),
            "direction": direction.as_dict(),
            "alpha": alpha.as_dict(),
            "raw": raw.as_dict(),
        }
    return table


def rating_monotonicity(records: Iterable[Mapping], horizon: int) -> bool | None:
    records = list(records)
    means = []
    for rating in RATINGS:
        values = alpha_values(
            (record for record in records if record.get("rating") == rating),
            horizon,
            directional_only=False,
        )
        if not values:
            return None
        means.append(statistics.fmean(values))
    return all(left >= right for left, right in zip(means, means[1:]))


def verdict(
    alpha: Sample,
    direction: Sample,
    baseline: Sample,
    *,
    min_sample: int = MIN_MEANINGFUL_SAMPLE,
) -> str:
    """One of ``insufficient_sample`` / ``no_edge_*`` / ``candidate_edge``."""
    if (
        direction.n < min_sample
        or alpha.n < min_sample
        or direction.n_clusters < MIN_MEANINGFUL_CLUSTERS
        or alpha.n_clusters < MIN_MEANINGFUL_CLUSTERS
    ):
        return "insufficient_sample"
    if alpha.ci_high is not None and alpha.ci_high < 0:
        return "negative_edge"
    if (
        direction.mean is not None
        and baseline.mean is not None
        and direction.mean <= baseline.mean
    ):
        return "no_edge_vs_always_long"
    if (
        alpha.ci_low is not None
        and alpha.ci_low > 0
        and direction.ci_low is not None
        and direction.ci_low > 0.5
    ):
        return "candidate_edge"
    return "no_edge_detected"


def view_verdict(
    alpha: Sample,
    direction: Sample,
    *,
    min_sample: int = MIN_MEANINGFUL_SAMPLE,
    min_clusters: int = MIN_MEANINGFUL_CLUSTERS,
) -> str:
    """Verdict for one analytical view (no always-long baseline)."""
    if (
        direction.n < min_sample
        or alpha.n < min_sample
        or direction.n_clusters < min_clusters
        or alpha.n_clusters < min_clusters
    ):
        return "insufficient_sample"
    if alpha.ci_high is not None and alpha.ci_high < 0:
        return "negative_edge"
    if (
        alpha.ci_low is not None
        and alpha.ci_low > 0
        and direction.ci_low is not None
        and direction.ci_low > 0.5
    ):
        return "candidate_edge"
    return "no_edge_detected"


def _view_hit(direction: int, value: float | None) -> bool:
    return direction != 0 and value is not None and value * direction > 0


def _position_views(records: list[Mapping]) -> tuple[dict, dict]:
    """Split the explicit 20d/60d position ratings by their own horizon.

    5d is a diagnostic only: it has no position rating and therefore no
    direction accuracy.  Records without ``position_rating_*`` stay in the
    legacy table instead of being assigned a horizon after the fact.
    """
    position: dict = {}
    valid = set(_DIRECTION)
    for horizon in (20, 60):
        field = f"position_rating_{horizon}d"
        rated = [
            record
            for record in records
            if str(record.get(field) or "") in valid
        ]
        raw = raw_sample(rated, horizon, signed=True, rating_field=field)
        alpha = alpha_sample(rated, horizon, signed=True, rating_field=field)
        direction = direction_sample(
            rated, horizon, field="raw", rating_field=field
        )
        stock_raw = raw_sample(
            rated,
            horizon,
            signed=False,
            directional_only=False,
            rating_field=field,
        )
        stock_alpha = alpha_sample(
            rated,
            horizon,
            signed=False,
            directional_only=False,
            rating_field=field,
        )
        position[f"{horizon}d"] = {
            "raw": raw.as_dict(),
            "alpha": alpha.as_dict(),
            "direction": direction.as_dict(),
            "stock_raw": stock_raw.as_dict(),
            "stock_alpha": stock_alpha.as_dict(),
            "verdict": view_verdict(raw, direction),
        }

    position["5d"] = {
        "raw": raw_sample(
            records, 5, signed=False, directional_only=False
        ).as_dict(),
        "alpha": alpha_sample(
            records, 5, signed=False, directional_only=False
        ).as_dict(),
        "diagnostic": True,
    }

    modes = {"dual": 0, "partial": 0, "legacy": 0, "unknown": 0}
    for record in records:
        mode = str(record.get("position_horizons") or "unknown")
        modes[mode if mode in modes else "unknown"] += 1
    return position, modes


def view_summary(
    records: Iterable[Mapping],
    horizons: Sequence[int] = (5, 20, 60),
) -> dict:
    """Split metrics by analytical view.

    Relative view uses ``relative_rating_20d`` at 20d and
    ``relative_rating_60d`` at 60d; 5d has no relative rating.  Absolute view
    uses ``absolute_rating`` at every horizon.  Position view uses
    ``position_rating_20d`` at 20d and ``position_rating_60d`` at 60d; 5d is a
    diagnostic only.  Legacy records without those fields produce empty
    samples, so the caller can fall back to ``rating``.
    """
    records = list(records)

    position, position_modes = _position_views(records)

    relative = {}
    for horizon in (20, 60):
        alpha = alpha_sample(
            records, horizon, signed=True, relative_horizon=str(horizon)
        )
        direction = direction_sample(
            records, horizon, relative_horizon=str(horizon)
        )
        stock_alpha = alpha_sample(
            records,
            horizon,
            signed=False,
            directional_only=False,
            relative_horizon=str(horizon),
        )
        relative[f"{horizon}d"] = {
            "alpha": alpha.as_dict(),
            "direction": direction.as_dict(),
            "stock_alpha": stock_alpha.as_dict(),
            "verdict": view_verdict(alpha, direction),
        }

    absolute = {}
    for horizon in horizons:
        raw = raw_sample(
            records, horizon, signed=True, rating_field="absolute_rating"
        )
        direction = direction_sample(
            records, horizon, field="raw", rating_field="absolute_rating"
        )
        stock_raw = raw_sample(
            records,
            horizon,
            signed=False,
            directional_only=False,
            rating_field="absolute_rating",
        )
        absolute[str(horizon)] = {
            "raw": raw.as_dict(),
            "direction": direction.as_dict(),
            "stock_raw": stock_raw.as_dict(),
            "verdict": view_verdict(raw, direction),
        }
    absolute["primary_horizon"] = 60

    n_both = 0
    n_sign_conflict = 0
    n_pm_flagged = 0
    n_pm_conflict = 0
    for record in records:
        absolute_direction = _DIRECTION.get(
            str(record.get("absolute_rating") or ""), 0
        )
        rel20 = _RELATIVE_DIRECTION.get(
            str(record.get("relative_rating_20d") or ""), 0
        )
        rel60 = _RELATIVE_DIRECTION.get(
            str(record.get("relative_rating_60d") or ""), 0
        )
        has_relative = bool(rel20 or rel60)
        if absolute_direction and has_relative:
            n_both += 1
            if (rel20 and absolute_direction != rel20) or (
                rel60 and absolute_direction != rel60
            ):
                n_sign_conflict += 1
        if record.get("conflict") is True:
            n_pm_flagged += 1
            if absolute_direction and has_relative:
                n_pm_conflict += 1

    matrix = {
        "abs_right_rel_right": 0,
        "abs_right_rel_wrong": 0,
        "abs_wrong_rel_right": 0,
        "abs_wrong_rel_wrong": 0,
        "n": 0,
    }
    for record in records:
        absolute_direction = _DIRECTION.get(
            str(record.get("absolute_rating") or ""), 0
        )
        rel60 = _RELATIVE_DIRECTION.get(
            str(record.get("relative_rating_60d") or ""), 0
        )
        raw = _return(record, 60, "raw")
        alpha = _return(record, 60, "alpha")
        if not absolute_direction or not rel60 or raw is None or alpha is None:
            continue
        abs_hit = _view_hit(absolute_direction, raw)
        rel_hit = _view_hit(rel60, alpha)
        matrix["n"] += 1
        if abs_hit and rel_hit:
            matrix["abs_right_rel_right"] += 1
        elif abs_hit:
            matrix["abs_right_rel_wrong"] += 1
        elif rel_hit:
            matrix["abs_wrong_rel_right"] += 1
        else:
            matrix["abs_wrong_rel_wrong"] += 1

    modes = {"dual": 0, "partial": 0, "legacy": 0, "unknown": 0}
    for record in records:
        mode = str(record.get("views") or "unknown")
        modes[mode if mode in modes else "unknown"] += 1

    return {
        "relative": relative,
        "absolute": absolute,
        "position": position,
        "position_modes": position_modes,
        "conflict": {
            "n_both": n_both,
            "n_sign_conflict": n_sign_conflict,
            "sign_conflict_rate": (
                n_sign_conflict / n_both if n_both else None
            ),
            "n_pm_flagged": n_pm_flagged,
            "n_pm_conflict": n_pm_conflict,
        },
        "matrix_60d": matrix,
        "modes": modes,
    }


def _float_field(record: Mapping, key: str) -> float | None:
    value = record.get(key)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def probability_calibration(
    records: Iterable[Mapping], horizon: int, *, bins: int = 5
) -> dict:
    """Brier score and ECE for ``prob_up_{horizon}d`` vs positive raw return."""
    field = f"prob_up_{horizon}d"
    pairs: list[tuple[float, float]] = []
    for record in records:
        probability = _float_field(record, field)
        raw = _return(record, horizon, "raw")
        if probability is None or raw is None:
            continue
        pairs.append(
            (max(0.0, min(1.0, probability)), 1.0 if raw > 0 else 0.0)
        )
    if not pairs:
        return {
            "n": 0,
            "brier": None,
            "ece": None,
            "base_rate": None,
            "mean_prob": None,
            "bins": [],
        }
    n = len(pairs)
    brier = sum((p - y) ** 2 for p, y in pairs) / n
    ece = 0.0
    bin_rows = []
    bin_count = max(1, int(bins))
    for index in range(bin_count):
        low = index / bin_count
        high = (index + 1) / bin_count
        subset = [
            (p, y)
            for p, y in pairs
            if (low <= p < high)
            or (index == bin_count - 1 and high >= 1.0 and p == 1.0)
        ]
        if not subset:
            continue
        mean_p = statistics.fmean(p for p, _ in subset)
        mean_y = statistics.fmean(y for _, y in subset)
        ece += len(subset) / n * abs(mean_p - mean_y)
        bin_rows.append(
            {
                "low": round(low, 2),
                "high": round(high, 2),
                "n": len(subset),
                "mean_prob": round(mean_p, 4),
                "actual_up_rate": round(mean_y, 4),
            }
        )
    return {
        "n": n,
        "brier": round(brier, 6),
        "ece": round(ece, 6),
        "base_rate": round(sum(y for _, y in pairs) / n, 4),
        "mean_prob": round(sum(p for p, _ in pairs) / n, 4),
        "bins": bin_rows,
    }


_CONFIDENCE_BUCKETS = (
    ("low", 0.0, 0.45),
    ("medium", 0.45, 0.65),
    ("high", 0.65, 1.01),
)


def confidence_buckets(
    records: Iterable[Mapping], horizon: int
) -> dict:
    """Direction hit rate / signed alpha grouped by ``confidence_score``."""
    groups: dict[str, list[tuple[float, float, float]]] = {
        label: [] for label, _, _ in _CONFIDENCE_BUCKETS
    }
    for record in records:
        score = _float_field(record, "confidence_score")
        direction = _rating_direction(record)
        if score is None or direction == 0:
            continue
        alpha = _return(record, horizon, "alpha")
        raw = _return(record, horizon, "raw")
        if alpha is None or raw is None:
            continue
        label = None
        for name, low, high in _CONFIDENCE_BUCKETS:
            if low <= score < high:
                label = name
                break
        if label is None:
            label = "high" if score >= 0.65 else "low"
        signed_alpha = alpha * direction
        signed_raw = raw * direction
        groups[label].append(
            (signed_alpha, signed_raw, 1.0 if signed_alpha > 0 else 0.0)
        )
    result: dict[str, dict] = {}
    for label in ("low", "medium", "high"):
        rows = groups[label]
        if not rows:
            result[label] = {"n": 0}
            continue
        result[label] = {
            "n": len(rows),
            "direction_hit_rate": round(
                statistics.fmean(row[2] for row in rows), 4
            ),
            "signed_alpha_mean": round(
                statistics.fmean(row[0] for row in rows), 6
            ),
            "signed_raw_mean": round(
                statistics.fmean(row[1] for row in rows), 6
            ),
        }
    rates = [
        result[label]["direction_hit_rate"]
        for label in ("low", "medium", "high")
        if result[label].get("n")
    ]
    result["monotonic"] = (
        all(left <= right for left, right in zip(rates, rates[1:]))
        if len(rates) >= 2
        else None
    )
    return result


def expected_return_error(
    records: Iterable[Mapping], horizon: int
) -> dict:
    """Compare ``expected_return_{horizon}d_pct`` with realized raw return."""
    field = f"expected_return_{horizon}d_pct"
    errors = []
    for record in records:
        expected = _float_field(record, field)
        raw = _return(record, horizon, "raw")
        if expected is None or raw is None:
            continue
        errors.append(expected - raw * 100.0)
    if not errors:
        return {"n": 0, "mean_error_pct": None, "mae_pct": None}
    return {
        "n": len(errors),
        "mean_error_pct": round(statistics.fmean(errors), 4),
        "mae_pct": round(statistics.fmean(abs(item) for item in errors), 4),
    }


def calibration_summary(
    records: Iterable[Mapping], horizons: Sequence[int]
) -> dict:
    records = list(records)
    result: dict[str, dict] = {}
    for horizon in horizons:
        if int(horizon) not in (20, 60):
            continue
        result[str(int(horizon))] = {
            "prob_up": probability_calibration(records, int(horizon)),
            "confidence": confidence_buckets(records, int(horizon)),
            "expected_return": expected_return_error(records, int(horizon)),
        }
    return result


def cost_sensitivity(
    records: Iterable[Mapping],
    horizon: int,
    *,
    costs_bps: Sequence[float] = (0, 10, 20, 50),
    field: str = "alpha",
) -> dict:
    """Signed signal return after subtracting round-trip cost (bps)."""
    records = list(records)
    result: dict[str, dict] = {}
    for cost in costs_bps:
        values, clusters = return_pairs(
            records, horizon, field=field, signed=True
        )
        adjusted = [value - float(cost) / 10_000.0 for value in values]
        result[str(cost)] = _bootstrap(adjusted, clusters).as_dict()
    return result


def portfolio_proxy(
    records: Iterable[Mapping], horizon: int, *, cost_bps: float = 0.0
) -> dict:
    """Date-level equal-weight signal portfolio proxy (not a backtest).

    Each date's directional signals are equal-weighted; the date-level return
    is their mean signed alpha (``relative``) or raw return (``absolute``)
    minus a one-way round-trip cost per observation.  Overlapping horizons are
    not modeled as a reinvested equity curve; use it as a sensitivity check.
    """
    by_date: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    for record in records:
        direction = _rating_direction(record)
        alpha = _return(record, horizon, "alpha")
        raw = _return(record, horizon, "raw")
        if direction == 0 or alpha is None or raw is None:
            continue
        by_date[_cluster(record)].append((direction, alpha, raw))
    if not by_date:
        return {
            "n_dates": 0,
            "n_signals": 0,
            "cost_bps": float(cost_bps),
            "relative": None,
            "absolute": None,
        }
    cost = float(cost_bps) / 10_000.0
    dates = sorted(by_date)

    def _stats(column: int) -> dict:
        returns = []
        for day in dates:
            rows = by_date[day]
            returns.append(
                statistics.fmean(row[0] * row[column] for row in rows) - cost
            )
        equity = 1.0
        peak = 1.0
        max_drawdown = 0.0
        for value in returns:
            equity *= 1.0 + value
            peak = max(peak, equity)
            max_drawdown = min(max_drawdown, equity / peak - 1.0)
        return {
            "cumulative_return": round(equity - 1.0, 6),
            "max_drawdown": round(max_drawdown, 6),
            "win_rate_dates": round(
                sum(1 for value in returns if value > 0) / len(returns), 4
            ),
        }

    return {
        "n_dates": len(dates),
        "n_signals": sum(len(rows) for rows in by_date.values()),
        "cost_bps": float(cost_bps),
        "relative": _stats(1),
        "absolute": _stats(2),
    }


def slice_summary(
    records: Iterable[Mapping], horizon: int, key_fn
) -> dict:
    groups: dict[str, list[Mapping]] = defaultdict(list)
    for record in records:
        try:
            label = key_fn(record)
        except Exception:
            label = None
        key = str(label) if label not in (None, "") else "unknown"
        groups[key].append(record)
    result: dict[str, dict] = {}
    for label in sorted(groups):
        subset = groups[label]
        alpha = alpha_sample(subset, horizon, signed=True)
        raw = raw_sample(subset, horizon, signed=True)
        direction = direction_sample(subset, horizon)
        result[label] = {
            "n": len(subset),
            "n_with_outcome": alpha.n,
            "direction": direction.as_dict(),
            "alpha": alpha.as_dict(),
            "raw": raw.as_dict(),
        }
    return result


def regime_slice(records: Iterable[Mapping], horizon: int) -> dict:
    def _key(record: Mapping) -> str:
        regime = record.get("regime")
        if not isinstance(regime, Mapping):
            return "unknown"
        trend = str(regime.get("trend") or "unknown")
        risk = str(regime.get("risk_appetite") or "unknown")
        if trend == "unknown" and risk == "unknown":
            return "unknown"
        return f"{trend}/{risk}"

    return slice_summary(records, horizon, _key)


def analyst_stance_attribution(
    records: Iterable[Mapping], horizon: int
) -> dict:
    """Score each analyst's structured stance against forward alpha."""
    stance_field = "stance_20d" if int(horizon) <= 20 else "stance_60d"
    fallback_field = "stance_60d" if stance_field == "stance_20d" else "stance_20d"
    by_role: dict[str, list[tuple[float, float, str]]] = defaultdict(list)
    for record in records:
        alpha = _return(record, horizon, "alpha")
        if alpha is None:
            continue
        summaries = record.get("analyst_summaries")
        if not isinstance(summaries, Mapping):
            continue
        cluster = _cluster(record)
        for role, summary in summaries.items():
            if not isinstance(summary, Mapping):
                continue
            stance = str(
                summary.get(stance_field) or summary.get(fallback_field) or ""
            ).lower()
            direction = {"bullish": 1, "bearish": -1}.get(stance, 0)
            if direction == 0:
                continue
            by_role[str(role)].append((alpha, direction, cluster))
    result: dict[str, dict] = {}
    for role in sorted(by_role):
        rows = by_role[role]
        hits = [1.0 if alpha * direction > 0 else 0.0 for alpha, direction, _ in rows]
        signed = [alpha * direction for alpha, direction, _ in rows]
        clusters = [cluster for _, _, cluster in rows]
        result[role] = {
            "n": len(rows),
            "direction": _bootstrap(hits, clusters).as_dict(),
            "alpha": _bootstrap(signed, clusters).as_dict(),
        }
    return result


def summarize(
    records: Iterable[Mapping],
    horizons: Sequence[int] = (5, 20, 60),
) -> dict:
    records = list(records)
    per_horizon = {}
    for horizon in horizons:
        alpha = alpha_sample(records, horizon, signed=True)
        raw = raw_sample(records, horizon, signed=True)
        stock_alpha = alpha_sample(records, horizon, signed=False)
        stock_raw = raw_sample(records, horizon, signed=False)
        alpha_all = alpha_sample(
            records, horizon, directional_only=False, signed=False
        )
        direction = direction_sample(records, horizon)
        direction_raw = direction_sample(records, horizon, field="raw")
        baseline = baseline_always_long(records, horizon)
        baseline_raw = baseline_always_long(records, horizon, field="raw")
        momentum = baseline_momentum(records, horizon)
        momentum_raw = baseline_momentum(records, horizon, field="raw")
        per_horizon[int(horizon)] = {
            "alpha": alpha.as_dict(),
            "raw": raw.as_dict(),
            "stock_alpha": stock_alpha.as_dict(),
            "stock_raw": stock_raw.as_dict(),
            "alpha_all": alpha_all.as_dict(),
            "direction": direction.as_dict(),
            "direction_raw": direction_raw.as_dict(),
            "baseline_always_long": baseline.as_dict(),
            "baseline_always_long_raw": baseline_raw.as_dict(),
            "baseline_momentum": momentum.as_dict(),
            "baseline_momentum_raw": momentum_raw.as_dict(),
            "by_rating": rating_table(records, horizon),
            "rating_monotonic": rating_monotonicity(records, horizon),
            "verdict": verdict(alpha, direction, baseline),
            "verdict_raw": verdict(raw, direction_raw, baseline_raw),
        }

    resolved = sum(
        1
        for record in records
        if any(
            _return(record, horizon) is not None
            for horizon in horizons
        )
    )
    return {
        "n_records": len(records),
        "n_with_outcomes": resolved,
        "min_meaningful_sample": MIN_MEANINGFUL_SAMPLE,
        "horizons": per_horizon,
        "views": view_summary(records, horizons),
        "calibration": calibration_summary(records, horizons),
        "cost_sensitivity": {
            str(int(h)): cost_sensitivity(records, int(h)) for h in horizons
        },
        "portfolio_proxy": {
            str(int(h)): {
                str(cost): portfolio_proxy(records, int(h), cost_bps=float(cost))
                for cost in (0, 10, 20, 50)
            }
            for h in horizons
        },
        "slices": {
            "regime": {
                str(int(h)): regime_slice(records, int(h)) for h in horizons
            },
            "volatility": {
                str(int(h)): slice_summary(
                    records,
                    int(h),
                    lambda record: record.get("volatility_bucket") or "unknown",
                )
                for h in horizons
            },
        },
        "analyst_attribution": {
            str(int(h)): analyst_stance_attribution(records, int(h))
            for h in horizons
        },
    }


def format_rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def format_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.1%}"


__all__ = [
    "MIN_MEANINGFUL_CLUSTERS",
    "MIN_MEANINGFUL_SAMPLE",
    "RATINGS",
    "RELATIVE_RATINGS",
    "Sample",
    "alpha_pairs",
    "alpha_sample",
    "alpha_values",
    "analyst_stance_attribution",
    "baseline_always_long",
    "baseline_momentum",
    "calibration_summary",
    "confidence_buckets",
    "cost_sensitivity",
    "direction_pairs",
    "direction_sample",
    "direction_values",
    "expected_return_error",
    "raw_sample",
    "format_pct",
    "format_rate",
    "portfolio_proxy",
    "probability_calibration",
    "rating_monotonicity",
    "rating_table",
    "regime_slice",
    "slice_summary",
    "summarize",
    "verdict",
    "view_summary",
    "view_verdict",
]
