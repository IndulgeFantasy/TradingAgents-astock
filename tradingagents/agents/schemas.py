"""Pydantic schemas used by agents that produce structured output.

The framework's primary artifact is still prose: each agent's natural-language
reasoning is what users read in the saved markdown reports and what the
downstream agents read as context.  Structured output is layered onto the
three decision-making agents (Research Manager, Trader, Portfolio Manager)
so that:

- Their outputs follow consistent section headers across runs and providers
- Each provider's native structured-output mode is used (json_schema for
  OpenAI/xAI, response_schema for Gemini, tool-use for Anthropic)
- Schema field descriptions become the model's output instructions, freeing
  the prompt body to focus on context and the rating-scale guidance
- A render helper turns the parsed Pydantic instance back into the same
  markdown shape the rest of the system already consumes, so display,
  memory log, and saved reports keep working unchanged
"""

from __future__ import annotations

from enum import Enum
import math
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Shared rating types
# ---------------------------------------------------------------------------


class PortfolioRating(str, Enum):
    """5-tier rating used by the Research Manager and Portfolio Manager."""

    BUY = "Buy"
    OVERWEIGHT = "Overweight"
    HOLD = "Hold"
    UNDERWEIGHT = "Underweight"
    SELL = "Sell"


class RelativeRating(str, Enum):
    """3-tier view versus the benchmark (CSI300)."""

    OUTPERFORM = "Outperform"
    NEUTRAL = "Neutral"
    UNDERPERFORM = "Underperform"


class PositionAction(str, Enum):
    """Concrete portfolio action, separate from the analytical views."""

    ADD = "Add"
    HOLD = "Hold"
    TRIM = "Trim"
    EXIT = "Exit"
    AVOID = "Avoid"


class TraderAction(str, Enum):
    """3-tier transaction direction used by the Trader.

    The Trader's job is to translate the Research Manager's investment plan
    into a concrete transaction proposal: should the desk execute a Buy, a
    Sell, or sit on Hold this round.  Position sizing and the nuanced
    Overweight / Underweight calls happen later at the Portfolio Manager.
    """

    BUY = "Buy"
    HOLD = "Hold"
    SELL = "Sell"


# ---------------------------------------------------------------------------
# Research Manager
# ---------------------------------------------------------------------------


class ResearchPlan(BaseModel):
    """Structured investment plan produced by the Research Manager.

    Hand-off to the Trader: the recommendation pins the directional view,
    the rationale captures which side of the bull/bear debate carried the
    argument, and the strategic actions translate that into concrete
    instructions the trader can execute against.

    ``recommendation`` is the single medium-term (about 60 trading days)
    analytical stance, not the final position rating. The Portfolio Manager
    owns the separate 20d/60d position ratings plus the absolute and relative
    views; downstream code must not treat this field as a 20d tactical call.
    """

    recommendation: PortfolioRating = Field(
        description=(
            "The single medium-term (about 60 trading days) investment "
            "recommendation. Exactly one of Buy / Overweight / Hold / "
            "Underweight / Sell. Reserve Hold for situations where the "
            "evidence on both sides is genuinely balanced; otherwise commit to "
            "the side with the stronger arguments. This is not the 20d/60d "
            "position decision (the Portfolio Manager owns that)."
        ),
    )
    rationale: str = Field(
        description=(
            "Conversational summary of the key points from both sides of the "
            "debate, ending with which arguments led to the recommendation. "
            "Speak naturally, as if to a teammate."
        ),
    )
    strategic_actions: str = Field(
        description=(
            "Concrete steps for the trader to implement the recommendation, "
            "consistent with the rating."
        ),
    )
    absolute_rating: Optional[PortfolioRating] = Field(
        default=None,
        description=(
            "Absolute (standalone 3-6 month) view, separate from the relative "
            "view. Fill when evidence supports a view; null when not judged."
        ),
    )
    relative_rating_20d: Optional[RelativeRating] = Field(
        default=None,
        description=(
            "Relative view vs CSI300 over the next 20 trading sessions: "
            "Outperform / Neutral / Underperform."
        ),
    )
    relative_rating_60d: Optional[RelativeRating] = Field(
        default=None,
        description=(
            "Relative view vs CSI300 over the next 60 trading sessions: "
            "Outperform / Neutral / Underperform."
        ),
    )
    thesis: str = Field(
        default="",
        description=(
            "Optional core thesis in 2-4 sentences, with [eN] citations where "
            "possible. Do not duplicate the full rationale."
        ),
    )


def render_research_plan(plan: ResearchPlan) -> str:
    """Render a ResearchPlan to markdown for storage and the trader's prompt context."""
    lines = [
        f"**Recommendation**: {plan.recommendation.value}",
        "",
        f"**Rationale**: {plan.rationale}",
        "",
        f"**Strategic Actions**: {plan.strategic_actions}",
    ]
    if plan.absolute_rating is not None:
        lines.extend(["", f"**Absolute Rating**: {plan.absolute_rating.value}"])
    if plan.relative_rating_20d is not None:
        lines.extend(
            ["", f"**Relative Rating (20d)**: {plan.relative_rating_20d.value}"]
        )
    if plan.relative_rating_60d is not None:
        lines.extend(
            ["", f"**Relative Rating (60d)**: {plan.relative_rating_60d.value}"]
        )
    if str(plan.thesis or "").strip():
        lines.extend(["", f"**Thesis**: {plan.thesis.strip()}"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Trader
# ---------------------------------------------------------------------------


class TraderProposal(BaseModel):
    """Structured transaction proposal produced by the Trader.

    The trader reads the Research Manager's investment plan and the analyst
    reports, then turns them into a concrete transaction: what action to
    take, the reasoning that justifies it, and the practical levels for
    entry, stop-loss, and sizing. This is an execution proposal for the
    medium-term plan, not a separate horizon rating; the Portfolio Manager
    makes the final 20d/60d position decision.
    """

    action: TraderAction = Field(
        description=(
            "The transaction direction for the Research Manager's "
            "medium-term plan. Exactly one of Buy / Hold / Sell. Not a "
            "20d/60d position rating."
        ),
    )
    reasoning: str = Field(
        description=(
            "The case for this action, anchored in the analysts' reports and "
            "the research plan. Two to four sentences."
        ),
    )
    entry_price: Optional[float] = Field(
        default=None,
        description="Optional entry price target in the instrument's quote currency.",
    )
    stop_loss: Optional[float] = Field(
        default=None,
        description="Optional stop-loss price in the instrument's quote currency.",
    )
    position_sizing: Optional[str] = Field(
        default=None,
        description="Optional sizing guidance, e.g. '5% of portfolio'.",
    )
    horizon_20d_action: Optional[TraderAction] = Field(
        default=None,
        description=(
            "Tactical 20-trading-day execution action, separate from the "
            "medium-term plan. Buy / Hold / Sell."
        ),
    )
    horizon_60d_action: Optional[TraderAction] = Field(
        default=None,
        description=(
            "Medium-term 60-trading-day execution action. When provided, the "
            "legacy `action` field mirrors it."
        ),
    )

    @model_validator(mode="after")
    def _sync_legacy_action(self):
        if (
            self.horizon_60d_action is not None
            and self.action != self.horizon_60d_action
        ):
            self.action = self.horizon_60d_action
        return self


def render_trader_proposal(proposal: TraderProposal) -> str:
    """Render a TraderProposal to markdown.

    The trailing ``FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL**`` line is
    preserved for backward compatibility with the analyst stop-signal text
    and any external code that greps for it.
    """
    parts = [
        f"**Action**: {proposal.action.value}",
        "",
        f"**Reasoning**: {proposal.reasoning}",
    ]
    if proposal.horizon_20d_action is not None:
        parts.extend(
            ["", f"**Horizon 20d Action**: {proposal.horizon_20d_action.value}"]
        )
    if proposal.horizon_60d_action is not None:
        parts.extend(
            ["", f"**Horizon 60d Action**: {proposal.horizon_60d_action.value}"]
        )
    if proposal.entry_price is not None:
        parts.extend(["", f"**Entry Price**: {proposal.entry_price}"])
    if proposal.stop_loss is not None:
        parts.extend(["", f"**Stop Loss**: {proposal.stop_loss}"])
    if proposal.position_sizing:
        parts.extend(["", f"**Position Sizing**: {proposal.position_sizing}"])
    parts.extend([
        "",
        f"FINAL TRANSACTION PROPOSAL: **{proposal.action.value.upper()}**",
    ])
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Portfolio Manager
# ---------------------------------------------------------------------------


def _normalize_probability(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace("%", "")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    # Tolerate models writing 60 instead of 0.60.
    if 1.0 < number <= 100.0:
        number = number / 100.0
    return round(max(0.0, min(1.0, number)), 4)


def _normalize_optional_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace("%", "")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, 2)


def _normalize_string_list(value: Any, *, max_items: int = 6, max_len: int = 300) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = " ".join(str(item or "").split()).strip()
        if not text:
            continue
        text = text[:max_len]
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_items:
            break
    return out


class PortfolioDecision(BaseModel):
    """Structured output produced by the Portfolio Manager.

    The model fills every field as part of its primary LLM call; no separate
    extraction pass is required. Field descriptions double as the model's
    output instructions, so the prompt body only needs to convey context and
    the rating-scale guidance.
    """

    rating: PortfolioRating = Field(
        description=(
            "The final medium-term (60 trading day) position rating. Exactly one "
            "of Buy / Overweight / Hold / Underweight / Sell. The tactical 20d "
            "rating is separate in `position_rating_20d`; the absolute and "
            "relative analytical views are also separate fields."
        ),
    )
    absolute_rating: PortfolioRating = Field(
        default=PortfolioRating.HOLD,
        description=(
            "Absolute view: is the stock's risk-adjusted absolute return "
            "attractive over 3-6 months? Buy / Overweight / Hold / "
            "Underweight / Sell."
        ),
    )
    absolute_horizon: str = Field(
        default="3-6 months",
        description="Horizon used for the absolute view, e.g. '3-6 months'.",
    )
    absolute_confidence: str = Field(
        default="medium",
        description="Confidence in the absolute view: low / medium / high.",
    )
    relative_rating_20d: RelativeRating = Field(
        default=RelativeRating.NEUTRAL,
        description=(
            "Relative view over 20 trading sessions: will the stock outperform, "
            "match, or underperform CSI300? Outperform / Neutral / Underperform."
        ),
    )
    relative_rating_60d: RelativeRating = Field(
        default=RelativeRating.NEUTRAL,
        description=(
            "Relative view over 60 trading sessions: will the stock outperform, "
            "match, or underperform CSI300? Outperform / Neutral / Underperform."
        ),
    )
    relative_confidence: str = Field(
        default="medium",
        description="Confidence in the relative view: low / medium / high.",
    )
    position_action: PositionAction = Field(
        default=PositionAction.HOLD,
        description=(
            "Legacy/medium-term 60d portfolio action: Add / Hold / Trim / Exit / "
            "Avoid. Must mirror `position_action_60d` when that field is set."
        ),
    )
    position_size: Optional[str] = Field(
        default=None,
        description=(
            "Optional medium-term (60d) sizing guidance, e.g. 'trim 1/3' or "
            "'cap at 3%'. Mirrors `position_size_60d`."
        ),
    )
    position_rating_20d: Optional[PortfolioRating] = Field(
        default=None,
        description=(
            "Tactical 20-trading-day position rating. Separate from the 60d "
            "medium-term rating; the two horizons may disagree."
        ),
    )
    position_action_20d: Optional[PositionAction] = Field(
        default=None,
        description=(
            "Tactical 20d action: Add / Hold / Trim / Exit / Avoid. Must match "
            "the tactical position rating and near-term evidence."
        ),
    )
    position_size_20d: Optional[str] = Field(
        default=None,
        description="Optional tactical sizing, e.g. 'cut tactical book 30%'.",
    )
    position_rating_60d: Optional[PortfolioRating] = Field(
        default=None,
        description=(
            "Medium-term 60-trading-day position rating. This is the canonical "
            "position rating; the legacy `rating` field mirrors it."
        ),
    )
    position_action_60d: Optional[PositionAction] = Field(
        default=None,
        description=(
            "Medium-term 60d action: Add / Hold / Trim / Exit / Avoid. The "
            "legacy `position_action` field mirrors it."
        ),
    )
    position_size_60d: Optional[str] = Field(
        default=None,
        description="Optional medium-term sizing, e.g. 'core position 1.0x'.",
    )
    conflict: bool = Field(
        default=False,
        description=(
            "True when the absolute and relative views disagree, or when the "
            "20d tactical and 60d medium position horizons disagree. Set "
            "conflict_note to explain how the actions and sizing resolve it."
        ),
    )
    conflict_note: str = Field(
        default="",
        description="Required when conflict=true; explain the disagreement.",
    )
    absolute_thesis: str = Field(
        ...,
        min_length=1,
        description=(
            "Required, must not be empty. Absolute-view argument: valuation, "
            "fundamentals, cash flow, industry percentile, cycle position, "
            "absolute downside. 2-4 sentences."
        ),
    )
    relative_thesis: str = Field(
        ...,
        min_length=1,
        description=(
            "Required, must not be empty. Relative-view argument: CSI300 "
            "relative returns, industry median, beta/defensiveness, sector "
            "rotation, 20d and 60d windows. 2-4 sentences."
        ),
    )
    executive_summary: str = Field(
        description=(
            "A concise action plan covering entry strategy, position sizing, "
            "key risk levels, and time horizon. Two to four sentences."
        ),
    )
    investment_thesis: str = Field(
        description=(
            "Detailed reasoning anchored in specific evidence from the analysts' "
            "debate. If prior lessons are referenced in the prompt context, "
            "incorporate them; otherwise rely solely on the current analysis."
        ),
    )
    price_target: Optional[float] = Field(
        default=None,
        description="Optional target price in the instrument's quote currency.",
    )
    time_horizon: Optional[str] = Field(
        default=None,
        description="Optional recommended holding period, e.g. '3-6 months'.",
    )
    confidence_score: Optional[float] = Field(
        default=None,
        description=(
            "Overall confidence as a probability-like number in [0, 1] "
            "(e.g. 0.35 low, 0.55 medium, 0.75 high). Not a rating."
        ),
    )
    prob_up_20d: Optional[float] = Field(
        default=None,
        description="Probability the stock's absolute return is positive over 20d, in [0, 1].",
    )
    prob_up_60d: Optional[float] = Field(
        default=None,
        description="Probability the stock's absolute return is positive over 60d, in [0, 1].",
    )
    scenario_base_prob: Optional[float] = Field(
        default=None,
        description="Base-case scenario probability in [0, 1].",
    )
    scenario_bull_prob: Optional[float] = Field(
        default=None,
        description="Bull-case scenario probability in [0, 1].",
    )
    scenario_bear_prob: Optional[float] = Field(
        default=None,
        description="Bear-case scenario probability in [0, 1].",
    )
    expected_return_20d_pct: Optional[float] = Field(
        default=None,
        description="Expected absolute return over 20d in percent (e.g. -3.5 for -3.5%).",
    )
    expected_return_60d_pct: Optional[float] = Field(
        default=None,
        description="Expected absolute return over 60d in percent (e.g. +8.0 for +8.0%).",
    )
    invalidation_conditions: list[str] = Field(
        default_factory=list,
        description=(
            "Concrete observable conditions that would invalidate the thesis "
            "(price/volume/fundamental/policy triggers). Up to 6 short items."
        ),
    )

    @field_validator("absolute_thesis", "relative_thesis")
    @classmethod
    def _non_empty_thesis(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("absolute_thesis/relative_thesis must not be empty")
        return text

    @field_validator(
        "confidence_score",
        "prob_up_20d",
        "prob_up_60d",
        "scenario_base_prob",
        "scenario_bull_prob",
        "scenario_bear_prob",
        mode="before",
    )
    @classmethod
    def _coerce_probability(cls, value: Any) -> Optional[float]:
        return _normalize_probability(value)

    @field_validator(
        "expected_return_20d_pct",
        "expected_return_60d_pct",
        mode="before",
    )
    @classmethod
    def _coerce_expected_return(cls, value: Any) -> Optional[float]:
        return _normalize_optional_float(value)

    @field_validator("invalidation_conditions", mode="before")
    @classmethod
    def _coerce_invalidation_conditions(cls, value: Any) -> list[str]:
        return _normalize_string_list(value)

    @model_validator(mode="after")
    def _sync_legacy_horizon_fields(self):
        """Keep the legacy ``rating`` / ``position_action`` on the 60d view.

        The explicit 60d fields are the source of truth when the model provides
        them; the legacy fields remain for Markdown parsers, memory and CLI.
        """
        if self.position_rating_60d is None:
            self.position_rating_60d = self.rating
        elif self.rating != self.position_rating_60d:
            self.rating = self.position_rating_60d

        if self.position_action_60d is None:
            self.position_action_60d = self.position_action
        elif self.position_action != self.position_action_60d:
            self.position_action = self.position_action_60d

        if self.position_size_60d is None:
            self.position_size_60d = self.position_size

        # Deterministic conflict flag: opposite absolute/relative signs or
        # differing 20d/60d position ratings must be surfaced, never hidden.
        abs_sign = (
            1
            if self.absolute_rating.value in ("Buy", "Overweight")
            else -1
            if self.absolute_rating.value in ("Underweight", "Sell")
            else 0
        )
        rel_sign = (
            1
            if self.relative_rating_60d.value == "Outperform"
            else -1
            if self.relative_rating_60d.value == "Underperform"
            else 0
        )
        horizons_differ = (
            self.position_rating_20d is not None
            and self.position_rating_60d is not None
            and self.position_rating_20d != self.position_rating_60d
        )
        if not self.conflict and (abs_sign * rel_sign < 0 or horizons_differ):
            self.conflict = True
        if self.conflict and not str(self.conflict_note or "").strip():
            self.conflict_note = (
                "（系统检测）绝对/相对观点或 20d/60d 周期观点存在分歧，"
                "模型未提供冲突说明。"
            )
        return self


def render_pm_decision(decision: PortfolioDecision) -> str:
    """Render a PortfolioDecision back to the markdown shape the rest of the system expects.

    Memory log, CLI display, and saved report files all read this markdown,
    so the rendered output preserves the exact section headers (``**Rating**``,
    ``**Executive Summary**``, ``**Investment Thesis**``) that downstream
    parsers and the report writers already handle.
    """
    parts = [
        f"**Rating**: {decision.rating.value}",
        "",
        f"**Absolute Rating**: {decision.absolute_rating.value}"
        f" ({decision.absolute_horizon})",
        "",
        f"**Relative Rating (20d)**: {decision.relative_rating_20d.value}",
        "",
        f"**Relative Rating (60d)**: {decision.relative_rating_60d.value}",
        "",
        f"**Position Action**: {decision.position_action.value}"
        + (f" / {decision.position_size}" if decision.position_size else ""),
        "",
    ]
    if decision.position_rating_20d is not None:
        parts.extend(
            [
                f"**Position Rating (20d)**: {decision.position_rating_20d.value}",
                "",
            ]
        )
    if decision.position_action_20d is not None:
        parts.extend(
            [
                f"**Position Action (20d)**: {decision.position_action_20d.value}"
                + (
                    f" / {decision.position_size_20d}"
                    if decision.position_size_20d
                    else ""
                ),
                "",
            ]
        )
    if decision.position_rating_60d is not None:
        parts.extend(
            [
                f"**Position Rating (60d)**: {decision.position_rating_60d.value}",
                "",
            ]
        )
    if decision.position_action_60d is not None:
        parts.extend(
            [
                f"**Position Action (60d)**: {decision.position_action_60d.value}"
                + (
                    f" / {decision.position_size_60d}"
                    if decision.position_size_60d
                    else ""
                ),
                "",
            ]
        )
    parts.extend(
        [
            f"**Conflict**: {'Yes' if decision.conflict else 'No'}",
        ]
    )
    if decision.conflict_note:
        parts.extend(["", f"**Conflict Note**: {decision.conflict_note}"])
    parts.extend(
        [
            "",
            f"**Absolute Thesis**: {decision.absolute_thesis}",
            "",
            f"**Relative Thesis**: {decision.relative_thesis}",
            "",
            f"**Executive Summary**: {decision.executive_summary}",
            "",
            f"**Investment Thesis**: {decision.investment_thesis}",
        ]
    )
    if decision.price_target is not None:
        parts.extend(["", f"**Price Target**: {decision.price_target}"])
    if decision.time_horizon:
        parts.extend(["", f"**Time Horizon**: {decision.time_horizon}"])
    if decision.confidence_score is not None:
        parts.extend(
            ["", f"**Confidence Score**: {decision.confidence_score:.2f}"]
        )
    if decision.prob_up_20d is not None or decision.prob_up_60d is not None:
        prob_parts = []
        if decision.prob_up_20d is not None:
            prob_parts.append(f"20d={decision.prob_up_20d * 100:.0f}%")
        if decision.prob_up_60d is not None:
            prob_parts.append(f"60d={decision.prob_up_60d * 100:.0f}%")
        parts.extend(
            ["", f"**Prob Up**: {', '.join(prob_parts)}"]
        )
    scenario_parts = []
    for label, value in (
        ("base", decision.scenario_base_prob),
        ("bull", decision.scenario_bull_prob),
        ("bear", decision.scenario_bear_prob),
    ):
        if value is not None:
            scenario_parts.append(f"{label}={value * 100:.0f}%")
    if scenario_parts:
        parts.extend(
            ["", f"**Scenario Probabilities**: {', '.join(scenario_parts)}"]
        )
    if (
        decision.expected_return_20d_pct is not None
        or decision.expected_return_60d_pct is not None
    ):
        ret_parts = []
        if decision.expected_return_20d_pct is not None:
            ret_parts.append(f"20d={decision.expected_return_20d_pct:+.2f}%")
        if decision.expected_return_60d_pct is not None:
            ret_parts.append(f"60d={decision.expected_return_60d_pct:+.2f}%")
        parts.extend(
            ["", f"**Expected Return**: {', '.join(ret_parts)}"]
        )
    if decision.invalidation_conditions:
        parts.extend(
            [
                "",
                "**Invalidation Conditions**: "
                + "；".join(decision.invalidation_conditions),
            ]
        )
    return "\n".join(parts)
