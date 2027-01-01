"""Parse the calibrated decision fields rendered by ``render_pm_decision``.

These helpers are deliberately tolerant and deterministic: they only read the
exact Markdown labels written by ``render_pm_decision`` (plus common Chinese
variants) and return ``None`` when a field is absent.  They never infer a
probability or confidence from prose.
"""

from __future__ import annotations

import re
from typing import Any

_CONFIDENCE_RE = re.compile(
    r"^\*\*(?:Confidence Score|置信度评分|数值置信度)\*\*:\s*([+-]?\d+(?:\.\d+)?)\s*$",
    re.MULTILINE,
)
_PROB_UP_RE = re.compile(
    r"^\*\*Prob Up\*\*:\s*(.+)$", re.MULTILINE
)
_PROB_ITEM_RE = re.compile(r"(\d+)\s*d\s*=\s*([+-]?\d+(?:\.\d+)?)\s*%", re.I)
_RETURN_RE = re.compile(r"^\*\*Expected Return\*\*:\s*(.+)$", re.MULTILINE)
_RETURN_ITEM_RE = re.compile(
    r"(\d+)\s*d\s*=\s*([+-]?\d+(?:\.\d+)?)\s*%", re.I
)
_SCENARIO_RE = re.compile(
    r"^\*\*Scenario Probabilities\*\*:\s*(.+)$", re.MULTILINE
)
_SCENARIO_ITEM_RE = re.compile(
    r"(base|bull|bear)\s*=\s*([+-]?\d+(?:\.\d+)?)\s*%", re.I
)
_INVALIDATION_RE = re.compile(
    r"^\*\*Invalidation Conditions\*\*:\s*(.*)$", re.MULTILINE
)


def _percent_to_fraction(value: Any) -> float | None:
    try:
        number = float(str(value).replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return round(max(0.0, min(1.0, number / 100.0)), 4)


def _confidence_to_fraction(value: Any) -> float | None:
    try:
        number = float(str(value).replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    if 1.0 < number <= 100.0:
        number = number / 100.0
    return round(max(0.0, min(1.0, number)), 4)


def parse_confidence_score(text: str) -> float | None:
    match = _CONFIDENCE_RE.search(str(text or ""))
    if not match:
        return None
    return _confidence_to_fraction(match.group(1))


def parse_prob_up(text: str) -> dict[str, float | None]:
    result: dict[str, float | None] = {"20d": None, "60d": None}
    match = _PROB_UP_RE.search(str(text or ""))
    if not match:
        return result
    for horizon, value in _PROB_ITEM_RE.findall(match.group(1)):
        if horizon in ("20", "60"):
            result[f"{horizon}d"] = _percent_to_fraction(value)
    return result


def parse_expected_returns(text: str) -> dict[str, float | None]:
    result: dict[str, float | None] = {"20d": None, "60d": None}
    match = _RETURN_RE.search(str(text or ""))
    if not match:
        return result
    for horizon, value in _RETURN_ITEM_RE.findall(match.group(1)):
        if horizon in ("20", "60"):
            try:
                result[f"{horizon}d"] = round(float(value), 4)
            except ValueError:
                pass
    return result


def parse_scenarios(text: str) -> dict[str, float | None]:
    result: dict[str, float | None] = {"base": None, "bull": None, "bear": None}
    match = _SCENARIO_RE.search(str(text or ""))
    if not match:
        return result
    for label, value in _SCENARIO_ITEM_RE.findall(match.group(1)):
        result[label.lower()] = _percent_to_fraction(value)
    return result


def parse_invalidation_conditions(text: str) -> list[str]:
    match = _INVALIDATION_RE.search(str(text or ""))
    if not match:
        return []
    raw = match.group(1).strip()
    if not raw:
        return []
    parts = re.split(r"[；;]+", raw)
    return [part.strip() for part in parts if part.strip()]


def parse_calibration_fields(text: str) -> dict[str, Any]:
    """Return every calibrated field (``None`` / ``[]`` when absent)."""
    probs = parse_prob_up(text)
    returns = parse_expected_returns(text)
    scenarios = parse_scenarios(text)
    return {
        "confidence_score": parse_confidence_score(text),
        "prob_up_20d": probs["20d"],
        "prob_up_60d": probs["60d"],
        "scenario_base_prob": scenarios["base"],
        "scenario_bull_prob": scenarios["bull"],
        "scenario_bear_prob": scenarios["bear"],
        "expected_return_20d_pct": returns["20d"],
        "expected_return_60d_pct": returns["60d"],
        "invalidation_conditions": parse_invalidation_conditions(text),
    }


def compact_calibration(fields: dict[str, Any]) -> dict[str, Any]:
    """Drop absent fields for storage in memory records."""
    compact: dict[str, Any] = {}
    for key, value in (fields or {}).items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)) and not value:
            continue
        compact[key] = value
    return compact


__all__ = [
    "compact_calibration",
    "parse_calibration_fields",
    "parse_confidence_score",
    "parse_expected_returns",
    "parse_invalidation_conditions",
    "parse_prob_up",
    "parse_scenarios",
]
