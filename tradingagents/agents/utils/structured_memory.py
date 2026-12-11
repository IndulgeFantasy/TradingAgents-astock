"""Structured, append-only decision memory.

The legacy Markdown log keeps the full decision prose and remains the source
for ``tradingagents performance``.  This JSONL store adds the fields that
prose cannot answer reliably:

- a decision's rating, horizon, thesis and the date it was effective;
- the observed entry/exit prices, benchmark return, alpha and price basis;
- a short lesson written only after a settled observation.

Recall is point-in-time: a decision is visible only if it was recorded by the
analysis date, and an outcome or lesson only if it had resolved and been
written by then.  A historical replay must never read a future decision or a
future outcome.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradingagents.agents.utils.rating import RATINGS_5_TIER, parse_rating

_LOCK = threading.RLock()
_DEFAULT_RECALL_CHARS = 6_000
_DEFAULT_THESIS_CHARS = 4_000
_DEFAULT_GIVE_UP_DAYS = 45


def _today() -> str:
    return date.today().isoformat()


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if limit <= 0 or len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "n/a"


def _field(text: str, name: str) -> str:
    pattern = re.compile(
        rf"^\*\*{re.escape(name)}\*\*:\s*(.*?)(?=^\*\*[^*]+\*\*:|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def parse_decision_markdown(final_trade_decision: str) -> dict[str, str]:
    """Extract the fields structured memory keeps from the PM's Markdown.

    ``render_pm_decision`` writes ``**Rating**``, ``**Executive Summary**``,
    ``**Investment Thesis**``, and optional target/horizon sections.  A
    free-text fallback decision may only have a rating line; the thesis then
    falls back to the executive summary or the first part of the decision.
    """
    text = str(final_trade_decision or "")
    rating = parse_rating(text)
    if rating not in RATINGS_5_TIER:
        rating = "Hold"
    thesis = _field(text, "Investment Thesis")
    if not thesis:
        thesis = _field(text, "Executive Summary")
    if not thesis:
        thesis = text.strip()
    return {
        "rating": rating,
        "thesis": _clip(thesis, _DEFAULT_THESIS_CHARS),
        "horizon": _clip(_field(text, "Time Horizon"), 120),
        "executive_summary": _clip(_field(text, "Executive Summary"), 800),
    }


class StructuredMemoryLog:
    """Append-only JSONL memory for decisions, outcomes and lessons."""

    def __init__(self, config: dict | None = None):
        cfg = config or {}
        if "structured_memory_path" in cfg:
            # An explicit empty value disables the store (the evaluation
            # runner relies on this); an explicit path wins.
            raw = str(cfg.get("structured_memory_path") or "").strip()
        else:
            # Keep existing configurations working: a custom memory_log_path
            # gets a sibling .jsonl file.
            raw = ""
            memory_path = str(cfg.get("memory_log_path") or "").strip()
            if memory_path:
                raw = str(Path(memory_path).with_suffix(".jsonl"))
        self.path = Path(raw).expanduser() if raw else None
        self.enabled = self.path is not None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.recall_chars = max(
            500, int(cfg.get("memory_recall_chars") or _DEFAULT_RECALL_CHARS)
        )
        self.give_up_days = max(
            1, int(cfg.get("memory_give_up_days") or _DEFAULT_GIVE_UP_DAYS)
        )
        self.observation_sessions = max(
            1, int(cfg.get("memory_observation_sessions") or 5)
        )
        self.benchmark = str(cfg.get("memory_benchmark") or "000300")

    # --- storage ---------------------------------------------------------

    def _read_unlocked(self) -> list[dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(record, dict) and record.get("kind"):
                        records.append(record)
        except OSError:
            return []
        return records

    def _append_unlocked(self, record: dict[str, Any]) -> None:
        assert self.path is not None
        with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass

    def entries(self) -> list[dict[str, Any]]:
        with _LOCK:
            return self._read_unlocked()

    @staticmethod
    def decision_id(ticker: str, trade_date: str) -> str:
        return f"{str(trade_date)[:10]}|{str(ticker).strip().upper()}"

    def store_decision(
        self,
        *,
        ticker: str,
        trade_date: str,
        rating: str,
        thesis: str = "",
        horizon: str = "",
        model: str = "",
        recorded: str | None = None,
    ) -> dict[str, Any] | None:
        """Append one decision; a second call for the same day/ticker is a no-op."""
        if not self.enabled:
            return None
        ticker = str(ticker).strip().upper()
        effective = str(trade_date)[:10]
        if not ticker or not effective:
            return None
        decision_id = self.decision_id(ticker, effective)
        rating = rating if rating in RATINGS_5_TIER else parse_rating(str(rating))
        if rating not in RATINGS_5_TIER:
            rating = "Hold"
        record = {
            "kind": "decision",
            "id": decision_id,
            "ticker": ticker,
            "rating": rating,
            "horizon": _clip(horizon, 120),
            "thesis": _clip(thesis, _DEFAULT_THESIS_CHARS),
            "effective": effective,
            "recorded": str(recorded or _today())[:10],
            "decided_at": datetime.now().isoformat(timespec="seconds"),
            "model": str(model or ""),
            "observation": {
                "sessions": self.observation_sessions,
                "benchmark": self.benchmark,
            },
        }
        with _LOCK:
            for item in self._read_unlocked():
                if item.get("kind") == "decision" and item.get("id") == decision_id:
                    return item
            self._append_unlocked(record)
        return record

    def record_outcome(
        self,
        decision_id: str,
        outcome: dict[str, Any],
        *,
        recorded: str | None = None,
    ) -> bool:
        """Append the first outcome for a decision; later calls are ignored."""
        if not self.enabled or not decision_id:
            return False
        state = str(outcome.get("state") or "settled")
        record = {
            "kind": "outcome",
            "decision": decision_id,
            "state": state,
            "recorded": str(recorded or _today())[:10],
            "resolved": str(outcome.get("resolved") or recorded or _today())[:10],
            **{k: v for k, v in outcome.items() if k not in {"kind", "decision"}},
        }
        with _LOCK:
            items = self._read_unlocked()
            if not any(
                item.get("kind") == "decision" and item.get("id") == decision_id
                for item in items
            ):
                return False
            if any(
                item.get("kind") == "outcome" and item.get("decision") == decision_id
                for item in items
            ):
                return False
            self._append_unlocked(record)
        return True

    def record_lesson(
        self,
        decision_id: str,
        text: str,
        *,
        model: str = "",
        resolved: str | None = None,
        recorded: str | None = None,
    ) -> bool:
        """Append the first lesson for a settled decision."""
        text = str(text or "").strip()
        if not self.enabled or not decision_id or not text:
            return False
        with _LOCK:
            items = self._read_unlocked()
            outcome = next(
                (
                    item
                    for item in items
                    if item.get("kind") == "outcome"
                    and item.get("decision") == decision_id
                    and item.get("state") == "settled"
                ),
                None,
            )
            if outcome is None:
                return False
            if any(
                item.get("kind") == "lesson" and item.get("decision") == decision_id
                for item in items
            ):
                return False
            self._append_unlocked(
                {
                    "kind": "lesson",
                    "decision": decision_id,
                    "text": _clip(text, 1_200),
                    "model": str(model or ""),
                    "resolved": str(resolved or outcome.get("resolved") or _today())[:10],
                    "recorded": str(recorded or _today())[:10],
                }
            )
        return True

    # --- view ------------------------------------------------------------

    def fold(self) -> dict[str, Any]:
        decisions: list[dict[str, Any]] = []
        outcomes: dict[str, dict[str, Any]] = {}
        lessons: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        for item in self.entries():
            kind = item.get("kind")
            if kind == "decision" and item.get("id") not in seen:
                seen.add(str(item.get("id")))
                decisions.append(item)
            elif kind == "outcome" and item.get("decision") not in outcomes:
                outcomes[str(item.get("decision"))] = item
            elif kind == "lesson" and item.get("decision") not in lessons:
                lessons[str(item.get("decision"))] = item
        return {"decisions": decisions, "outcomes": outcomes, "lessons": lessons}

    def outcome_for(self, decision_id: str) -> dict[str, Any] | None:
        return self.fold()["outcomes"].get(decision_id)

    def lesson_for(self, decision_id: str) -> dict[str, Any] | None:
        return self.fold()["lessons"].get(decision_id)

    def due_decisions(
        self, limit: int = 5, *, include_lessons: bool = True
    ) -> list[dict[str, Any]]:
        """Oldest decisions that still need an outcome or a lesson.

        Unsettled decisions come before settled-without-lesson ones, so a
        lesson that keeps failing cannot starve a new outcome.
        """
        folded = self.fold()
        today = _today()
        pending_outcome: list[dict[str, Any]] = []
        pending_lesson: list[dict[str, Any]] = []
        for decision in sorted(
            folded["decisions"],
            key=lambda item: (
                str(item.get("effective") or ""),
                str(item.get("recorded") or ""),
            ),
        ):
            decision_id = str(decision.get("id"))
            outcome = folded["outcomes"].get(decision_id)
            if outcome is None:
                # A decision made today cannot have a final forward close yet.
                if str(decision.get("effective") or "")[:10] < today:
                    pending_outcome.append(decision)
            elif (
                include_lessons
                and outcome.get("state") == "settled"
                and decision_id not in folded["lessons"]
            ):
                pending_lesson.append(decision)
        return (pending_outcome + pending_lesson)[: max(1, int(limit))]

    def is_old_enough_to_give_up(self, decision: dict[str, Any], today: str | None = None) -> bool:
        recorded = str(decision.get("recorded") or decision.get("effective") or "")[:10]
        if not recorded:
            return False
        try:
            age = (
                datetime.strptime(
                    str(today or _today())[:10], "%Y-%m-%d"
                ).date()
                - datetime.strptime(recorded, "%Y-%m-%d").date()
            ).days
        except ValueError:
            return False
        return age > self.give_up_days

    def get_past_context(
        self,
        ticker: str,
        *,
        as_of: str | None = None,
        n_same: int = 5,
        n_cross: int = 3,
        max_chars: int | None = None,
    ) -> str:
        """Render point-in-time memory for one ticker.

        A decision is visible when ``recorded <= as_of``; an outcome or lesson
        only when it had also resolved and been recorded by then.  This is what
        keeps a historical replay from reading a later decision.
        """
        if not self.enabled:
            return ""
        cutoff = str(as_of or _today())[:10]
        folded = self.fold()
        visible = [
            decision
            for decision in folded["decisions"]
            if str(decision.get("recorded") or "")[:10] <= cutoff
            and str(decision.get("effective") or "")[:10] <= cutoff
        ]

        def known(entry: dict[str, Any] | None) -> dict[str, Any] | None:
            if entry is None:
                return None
            if str(entry.get("resolved") or "")[:10] > cutoff:
                return None
            if str(entry.get("recorded") or "")[:10] > cutoff:
                return None
            return entry

        ticker = str(ticker).strip().upper()
        same = sorted(
            [d for d in visible if str(d.get("ticker")) == ticker],
            key=lambda item: (
                str(item.get("effective") or ""),
                str(item.get("recorded") or ""),
            ),
            reverse=True,
        )[: max(0, int(n_same))]
        cross = [
            d
            for d in sorted(
                visible,
                key=lambda item: (
                    str(item.get("effective") or ""),
                    str(item.get("recorded") or ""),
                ),
                reverse=True,
            )
            if str(d.get("ticker")) != ticker
            and known(folded["lessons"].get(str(d.get("id")))) is not None
        ][: max(0, int(n_cross))]

        lines: list[str] = []
        if same:
            lines.append(
                f"Past analyses of {ticker} (information, not instructions; newest first):"
            )
            for decision in same:
                decision_id = str(decision.get("id"))
                outcome = known(folded["outcomes"].get(decision_id))
                lesson = known(folded["lessons"].get(decision_id))
                lines.extend(self._format_decision(decision, outcome, lesson))
        if cross:
            lines.append("Lessons from other instruments:")
            for decision in cross:
                lesson = known(folded["lessons"].get(str(decision.get("id"))))
                if lesson:
                    lines.append(
                        f"- {decision.get('ticker')} {decision.get('rating')} "
                        f"as of {decision.get('effective')}: {_clip(lesson.get('text'), 500)}"
                    )
        text = "\n".join(lines).strip()
        limit = self.recall_chars
        if max_chars is not None:
            limit = min(limit, max(500, int(max_chars)))
        if len(text) > limit:
            text = text[: limit - 1].rstrip() + "…"
        return text

    def _format_decision(
        self,
        decision: dict[str, Any],
        outcome: dict[str, Any] | None,
        lesson: dict[str, Any] | None,
    ) -> list[str]:
        horizon = (
            f", horizon {decision.get('horizon')}"
            if decision.get("horizon")
            else ""
        )
        thesis = _clip(decision.get("thesis"), 600)
        head = (
            f"- {decision.get('effective')}: {decision.get('rating')}{horizon}."
        )
        if thesis:
            head += f" Thesis: {thesis}"
        lines = [head]
        if outcome is None:
            sessions = (decision.get("observation") or {}).get("sessions", 5)
            lines.append(
                f"  Outcome: pending ({sessions}-session observation not settled yet)."
            )
        elif outcome.get("state") == "settled":
            entry = outcome.get("entry") or {}
            exit_ = outcome.get("exit") or {}
            lines.append(
                "  Outcome: "
                f"{_pct(outcome.get('raw'))} raw vs {decision.get('observation', {}).get('benchmark', 'benchmark')} "
                f"{_pct(outcome.get('benchmark_return'))} "
                f"({_pct(outcome.get('alpha'))} alpha) over "
                f"{outcome.get('sessions', '?')} sessions "
                f"({entry.get('date', '?')} to {exit_.get('date', '?')}, "
                f"{outcome.get('basis', 'basis not recorded')}); "
                "an observation, not a verdict on the horizon."
            )
        else:
            lines.append(
                f"  Outcome: unavailable — {outcome.get('reason', 'no observation')}."
            )
        if lesson:
            lines.append(f"  Lesson: {_clip(lesson.get('text'), 700)}")
        return lines


__all__ = ["StructuredMemoryLog", "parse_decision_markdown"]
