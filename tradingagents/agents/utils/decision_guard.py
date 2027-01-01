"""Deterministic post-decision quality constraints.

The Quality Gate grades each analyst report (A-F).  When a critical report
(market / fundamentals / news) failed or is mostly missing (D/F), the final
decision must not read as a high-conviction call.  These guards run after the
Portfolio Manager's structured/free-text output and:
- downgrade extreme Buy/Sell calls one notch toward Hold;
- cap numeric confidence at 0.30 and set qualitative confidences to low;
- append an explicit system note so readers know why.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from tradingagents.agents.schemas import (
    PortfolioDecision,
    PortfolioRating,
    PositionAction,
)
from tradingagents.analysis_stages import ANALYST_STAGES

CRITICAL_ANALYSTS: tuple[str, ...] = ("market", "fundamentals", "news")
WEAK_GRADES = frozenset({"D", "F"})
CAUTION_GRADES = frozenset({"C"})
_CONFIDENCE_CAP = 0.30
_CAUTION_CONFIDENCE_CAP = 0.50

_LABEL_TO_ID: dict[str, str] = {}
for _stage in ANALYST_STAGES:
    _id = str(_stage.get("id") or "")
    if not _id:
        continue
    for _key in ("id", "quality_label", "stage_name"):
        _label = str(_stage.get(_key) or "").strip()
        if _label:
            _LABEL_TO_ID[_label] = _id
_GRADE_LINE_RE = re.compile(r"^\s*-\s*([^:：\[\]]+?)\s*[:：]\s*\[([A-F])\]")

_SYSTEM_NOTE_PREFIX = "系统质量约束"


def parse_quality_grades(quality_summary: Any) -> dict[str, str]:
    """Map analyst id -> grade from the Quality Gate hard-check lines."""
    grades: dict[str, str] = {}
    for line in str(quality_summary or "").splitlines():
        match = _GRADE_LINE_RE.match(line)
        if not match:
            continue
        label = match.group(1).strip()
        analyst_id = _LABEL_TO_ID.get(label)
        if analyst_id:
            grades[analyst_id] = match.group(2).upper()
    return grades


def _analyst_label(analyst_id: str) -> str:
    for stage in ANALYST_STAGES:
        if stage.get("id") == analyst_id:
            return str(stage.get("quality_label") or analyst_id)
    return analyst_id


def _classify_grades(
    state: Mapping[str, Any] | None,
) -> tuple[list[str], list[str]]:
    grades = parse_quality_grades((state or {}).get("data_quality_summary"))
    severe = [
        analyst_id
        for analyst_id in CRITICAL_ANALYSTS
        if grades.get(analyst_id) in WEAK_GRADES
    ]
    caution = [
        analyst_id
        for analyst_id in CRITICAL_ANALYSTS
        if grades.get(analyst_id) in CAUTION_GRADES
    ]
    return severe, caution


def quality_constraint_note(state: Mapping[str, Any] | None) -> str:
    severe, caution = _classify_grades(state)
    if not severe and not caution:
        return ""
    grades = parse_quality_grades((state or {}).get("data_quality_summary"))
    flagged = severe + caution
    details = "、".join(f"{_analyst_label(item)}={grades[item]}" for item in flagged)
    if severe:
        labels = "、".join(_analyst_label(item) for item in severe)
        return (
            f"{_SYSTEM_NOTE_PREFIX}：关键报告质量不足（{details}），"
            f"系统已限制极端评级并将置信度压至低档；"
            f"不得把 {labels} 的缺失数据当作确定事实。"
        )
    labels = "、".join(_analyst_label(item) for item in caution)
    return (
        f"{_SYSTEM_NOTE_PREFIX}：关键报告存在较多缺失（{details}），"
        f"置信度已压低；不得把 {labels} 的缺失数据当作确定事实。"
    )


def _downgrade_rating(rating: PortfolioRating | None) -> PortfolioRating | None:
    if rating == PortfolioRating.BUY:
        return PortfolioRating.OVERWEIGHT
    if rating == PortfolioRating.SELL:
        return PortfolioRating.UNDERWEIGHT
    return rating


def _cap_action(action: PositionAction | None) -> PositionAction | None:
    if action in (PositionAction.EXIT, PositionAction.AVOID):
        return PositionAction.TRIM
    return action


def apply_quality_constraints(
    decision: PortfolioDecision,
    state: Mapping[str, Any] | None,
) -> PortfolioDecision:
    note = quality_constraint_note(state)
    if not note:
        return decision
    severe, _caution = _classify_grades(state)

    if severe:
        decision.rating = _downgrade_rating(decision.rating) or decision.rating
        decision.absolute_rating = (
            _downgrade_rating(decision.absolute_rating) or decision.absolute_rating
        )
        if decision.position_rating_60d is not None:
            decision.position_rating_60d = _downgrade_rating(
                decision.position_rating_60d
            )
        if decision.position_rating_20d is not None:
            decision.position_rating_20d = _downgrade_rating(
                decision.position_rating_20d
            )
        if decision.position_action_60d is not None:
            decision.position_action_60d = (
                _cap_action(decision.position_action_60d) or decision.position_action_60d
            )
        if decision.position_action_20d is not None:
            decision.position_action_20d = (
                _cap_action(decision.position_action_20d) or decision.position_action_20d
            )
        decision.position_action = (
            _cap_action(decision.position_action) or decision.position_action
        )

        # Keep legacy mirrors synced after mutations.
        if decision.position_rating_60d is not None:
            decision.rating = decision.position_rating_60d
        if decision.position_action_60d is not None:
            decision.position_action = decision.position_action_60d
        cap = _CONFIDENCE_CAP
    else:
        cap = _CAUTION_CONFIDENCE_CAP

    if decision.confidence_score is None or decision.confidence_score > cap:
        decision.confidence_score = cap
    decision.absolute_confidence = "low"
    decision.relative_confidence = "low"

    existing = str(decision.conflict_note or "").strip()
    if _SYSTEM_NOTE_PREFIX not in existing:
        decision.conflict_note = f"{existing}；{note}".strip("；")
    return decision


def apply_quality_constraints_to_text(
    decision_text: str,
    state: Mapping[str, Any] | None,
) -> str:
    """Fallback guard for free-text decisions (no schema to mutate)."""
    note = quality_constraint_note(state)
    text = str(decision_text or "")
    if not note or _SYSTEM_NOTE_PREFIX in text:
        return text
    return (
        text.rstrip()
        + f"\n\n**系统质量约束**: {note.removeprefix(_SYSTEM_NOTE_PREFIX + '：')}"
    )


__all__ = [
    "CAUTION_GRADES",
    "CRITICAL_ANALYSTS",
    "WEAK_GRADES",
    "apply_quality_constraints",
    "apply_quality_constraints_to_text",
    "parse_quality_grades",
    "quality_constraint_note",
]
