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
_DIRECTION = {"Buy": 1, "Overweight": 1, "Hold": 0, "Underweight": -1, "Sell": -1}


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


def _rating_direction(record: Mapping) -> int:
    return _DIRECTION.get(str(record.get("rating") or ""), 0)


def _cluster(record: Mapping) -> str:
    return str(record.get("date") or "unknown")


def direction_pairs(
    records: Iterable[Mapping], horizon: int, field: str = "alpha"
) -> tuple[list[float], list[str]]:
    """Hits (1/0) and their date clusters; Hold excluded."""
    values = []
    clusters = []
    for record in records:
        direction = _rating_direction(record)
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
) -> tuple[list[float], list[str]]:
    """Returns (raw or alpha) and date clusters.

    ``signed=True`` multiplies by the rating direction, so a Sell whose stock
    outperforms contributes a negative signal alpha.  Hold is excluded when
    ``directional_only`` is true.
    """
    values = []
    clusters = []
    for record in records:
        direction = _rating_direction(record)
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
    records: Iterable[Mapping], horizon: int, field: str = "alpha"
) -> Sample:
    return _bootstrap(*direction_pairs(records, horizon, field))


def return_sample(
    records: Iterable[Mapping],
    horizon: int,
    *,
    field: str = "alpha",
    directional_only: bool = True,
    signed: bool = False,
) -> Sample:
    return _bootstrap(
        *return_pairs(
            records,
            horizon,
            field=field,
            directional_only=directional_only,
            signed=signed,
        )
    )


def alpha_sample(
    records: Iterable[Mapping],
    horizon: int,
    *,
    directional_only: bool = True,
    signed: bool = False,
) -> Sample:
    return return_sample(
        records,
        horizon,
        field="alpha",
        directional_only=directional_only,
        signed=signed,
    )


def raw_sample(
    records: Iterable[Mapping],
    horizon: int,
    *,
    directional_only: bool = True,
    signed: bool = False,
) -> Sample:
    return return_sample(
        records,
        horizon,
        field="raw",
        directional_only=directional_only,
        signed=signed,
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
    }


def format_rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def format_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.1%}"


__all__ = [
    "MIN_MEANINGFUL_CLUSTERS",
    "MIN_MEANINGFUL_SAMPLE",
    "RATINGS",
    "Sample",
    "alpha_pairs",
    "alpha_sample",
    "alpha_values",
    "baseline_always_long",
    "baseline_momentum",
    "direction_pairs",
    "direction_sample",
    "direction_values",
    "raw_sample",
    "format_pct",
    "format_rate",
    "rating_monotonicity",
    "rating_table",
    "summarize",
    "verdict",
]
