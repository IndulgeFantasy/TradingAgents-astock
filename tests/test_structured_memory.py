"""Structured decision memory: point-in-time recall and cross-ticker settlement."""

from __future__ import annotations

import functools
from pathlib import Path
from types import SimpleNamespace

from tradingagents.agents.utils.memory import TradingMemoryLog
from tradingagents.agents.utils.structured_memory import (
    StructuredMemoryLog,
    parse_decision_markdown,
)
from tradingagents.graph.returns import ReturnObservation


def _memory(tmp_path: Path, **config) -> StructuredMemoryLog:
    return StructuredMemoryLog(
        {"structured_memory_path": str(tmp_path / "memory.jsonl"), **config}
    )


def _observation(ticker="600519", entry="2026-01-06", exit_="2026-01-13"):
    return ReturnObservation(
        ticker=ticker,
        trade_date="2026-01-05",
        holding_days=5,
        entry_date=entry,
        exit_date=exit_,
        entry_close=100.0,
        exit_close=105.0,
        benchmark_entry=4000.0,
        benchmark_exit=4040.0,
        raw=0.05,
        benchmark_return=0.01,
        alpha=0.04,
        actual_days=5,
    )


def test_parse_pm_markdown_extracts_thesis_and_horizon():
    parsed = parse_decision_markdown(
        "**Rating**: Overweight\n\n"
        "**Executive Summary**: Build gradually.\n\n"
        "**Investment Thesis**: AI capex remains intact.\n\n"
        "**Time Horizon**: 3-6 months"
    )
    assert parsed["rating"] == "Overweight"
    assert parsed["thesis"] == "AI capex remains intact."
    assert parsed["horizon"] == "3-6 months"


def test_initial_state_and_analyst_suffix_carry_memory_context():
    from tradingagents.agents.utils.agent_utils import get_analyst_prompt_suffix
    from tradingagents.graph.propagation import Propagator

    state = Propagator().create_initial_state(
        "600519", "2026-01-05", memory_context="past lesson"
    )
    assert state["memory_context"] == "past lesson"

    suffix = get_analyst_prompt_suffix("market", "past lesson")
    assert "历史决策记忆" in suffix
    assert "past lesson" in suffix
    assert "不是当前证据" in suffix


def test_reflector_settled_prompt_uses_observation_language():
    from tradingagents.graph.reflection import Reflector

    class FakeLLM:
        def invoke(self, messages):
            self.messages = messages
            return SimpleNamespace(content="lesson")

    llm = FakeLLM()
    reflector = Reflector(llm)
    outcome = _observation().as_dict()
    text = reflector.reflect_on_settled_decision(
        {
            "ticker": "600519",
            "rating": "Buy",
            "horizon": "3 months",
            "thesis": "thesis",
            "effective": "2026-01-05",
        },
        outcome,
    )
    assert text == "lesson"
    human = llm.messages[1][1]
    assert "observation" in human
    assert "not a verdict" in human


def test_explicit_empty_path_disables_the_store(tmp_path):
    memory = StructuredMemoryLog(
        {
            "memory_log_path": str(tmp_path / "memory.md"),
            "structured_memory_path": "",
        }
    )
    assert memory.enabled is False
    assert memory.store_decision(
        ticker="600519", trade_date="2026-01-05", rating="Buy"
    ) is None


def test_store_decision_is_idempotent(tmp_path):
    memory = _memory(tmp_path)
    first = memory.store_decision(
        ticker="600519",
        trade_date="2026-01-05",
        rating="Buy",
        thesis="first",
        recorded="2026-01-05",
    )
    second = memory.store_decision(
        ticker="600519",
        trade_date="2026-01-05",
        rating="Sell",
        thesis="second",
        recorded="2026-01-05",
    )
    assert first is not None and second is not None
    assert second["rating"] == "Buy"
    assert second["thesis"] == "first"
    assert len([e for e in memory.entries() if e["kind"] == "decision"]) == 1


def test_recall_excludes_future_decisions_and_outcomes(tmp_path):
    memory = _memory(tmp_path)
    memory.store_decision(
        ticker="600519",
        trade_date="2026-01-05",
        rating="Buy",
        thesis="as-of thesis",
        recorded="2026-01-05",
    )
    memory.store_decision(
        ticker="600519",
        trade_date="2026-02-01",
        rating="Sell",
        thesis="future thesis",
        recorded="2026-02-01",
    )
    memory.record_outcome(
        "2026-01-05|600519", _observation().as_dict(), recorded="2026-01-13"
    )

    as_of = memory.get_past_context("600519", as_of="2026-01-05")
    assert "as-of thesis" in as_of
    assert "future thesis" not in as_of
    # The outcome had not resolved by the analysis date, so it stays pending.
    assert "pending" in as_of

    after = memory.get_past_context("600519", as_of="2026-01-13")
    assert "Outcome:" in after
    assert "+5.00% raw" in after
    assert "+4.00% alpha" in after


def test_cross_ticker_lessons_require_a_known_lesson(tmp_path):
    memory = _memory(tmp_path)
    memory.store_decision(
        ticker="300750",
        trade_date="2026-01-05",
        rating="Sell",
        thesis="battery price war",
        recorded="2026-01-05",
    )
    memory.record_outcome(
        "2026-01-05|300750", _observation(ticker="300750").as_dict(), recorded="2026-01-13"
    )
    assert memory.get_past_context("600519", as_of="2026-01-13") == ""

    memory.record_lesson(
        "2026-01-05|300750",
        "Margin pressure showed up before the price did.",
        recorded="2026-01-13",
    )
    context = memory.get_past_context("600519", as_of="2026-01-13")
    assert "Lessons from other instruments" in context
    assert "Margin pressure" in context


def test_due_decisions_include_settled_without_lesson(tmp_path):
    memory = _memory(tmp_path)
    memory.store_decision(
        ticker="600519",
        trade_date="2026-01-05",
        rating="Buy",
        thesis="thesis",
        recorded="2026-01-05",
    )
    memory.record_outcome(
        "2026-01-05|600519", _observation().as_dict(), recorded="2026-01-13"
    )
    due = memory.due_decisions(limit=5)
    assert [d["id"] for d in due] == ["2026-01-05|600519"]

    memory.record_lesson(
        "2026-01-05|600519", "lesson", recorded="2026-01-13"
    )
    assert memory.due_decisions(limit=5) == []


def test_unsettled_decisions_precede_missing_lessons(tmp_path):
    memory = _memory(tmp_path)
    memory.store_decision(
        ticker="600519",
        trade_date="2026-01-01",
        rating="Buy",
        thesis="older",
        recorded="2026-01-01",
    )
    memory.record_outcome(
        "2026-01-01|600519", _observation().as_dict(), recorded="2026-01-09"
    )
    memory.store_decision(
        ticker="300750",
        trade_date="2026-01-05",
        rating="Sell",
        thesis="newer",
        recorded="2026-01-05",
    )

    due = memory.due_decisions(limit=1)
    assert [d["ticker"] for d in due] == ["300750"]


def test_settle_all_tickers_and_mirror_to_markdown(tmp_path):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    structured = _memory(tmp_path)
    legacy = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    for ticker in ("600519", "300750"):
        legacy.store_decision(ticker, "2026-01-05", "Rating: Buy\nBuy.")
        structured.store_decision(
            ticker=ticker,
            trade_date="2026-01-05",
            rating="Buy",
            thesis=f"{ticker} thesis",
            recorded="2026-01-05",
        )

    class Reflector:
        def reflect_on_settled_decision(self, decision, outcome):
            return f"{decision['ticker']} lesson"

    fake = SimpleNamespace(
        structured_memory=structured,
        memory_log=legacy,
        reflector=Reflector(),
        config={
            "memory_settlements_per_run": 5,
            "memory_lessons_per_run": 2,
            "deep_think_llm": "test-model",
        },
        _fetch_return_observation=lambda ticker, trade_date, sessions, benchmark="000300": _observation(
            ticker=ticker
        ),
    )
    fake._migrate_legacy_pending = functools.partial(
        TradingAgentsGraph._migrate_legacy_pending, fake
    )

    TradingAgentsGraph._settle_structured_memory(fake)

    folded = structured.fold()
    assert set(folded["outcomes"]) == {
        "2026-01-05|600519",
        "2026-01-05|300750",
    }
    assert set(folded["lessons"]) == {
        "2026-01-05|600519",
        "2026-01-05|300750",
    }
    # The legacy Markdown log is no longer pending for either ticker.
    assert legacy.get_pending_entries() == []
    entries = legacy.load_entries()
    assert all(entry["pending"] is False for entry in entries)
    assert all("lesson" in entry["reflection"] for entry in entries)


def test_settles_both_horizons_and_mirrors_to_markdown(tmp_path):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    structured = _memory(tmp_path)
    legacy = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    decision = (
        "**Rating**: Overweight\n\n"
        "**Position Rating (20d)**: Underweight\n\n"
        "**Position Rating (60d)**: Overweight\n"
    )
    legacy.store_decision("601318", "2026-01-05", decision)
    structured.store_decision(
        ticker="601318",
        trade_date="2026-01-05",
        rating="Overweight",
        thesis="dual horizon thesis",
        position_ratings={"20d": "Underweight", "60d": "Overweight"},
        recorded="2026-01-05",
    )

    def observation(ticker, trade_date, sessions, benchmark="000300"):
        return ReturnObservation(
            ticker=ticker,
            trade_date=trade_date,
            holding_days=sessions,
            entry_date="2026-01-06",
            exit_date="2026-03-01",
            entry_close=100.0,
            exit_close=105.0,
            benchmark_entry=4000.0,
            benchmark_exit=4040.0,
            raw=0.05,
            benchmark_return=0.01,
            alpha=0.04,
            actual_days=sessions,
        )

    class Reflector:
        def reflect_on_settled_decision(self, decision, outcome):
            return "dual lesson"

    fake = SimpleNamespace(
        structured_memory=structured,
        memory_log=legacy,
        reflector=Reflector(),
        config={
            "memory_settlements_per_run": 5,
            "memory_lessons_per_run": 2,
            "deep_think_llm": "test-model",
        },
        _fetch_return_observation=observation,
    )
    fake._migrate_legacy_pending = lambda: None

    TradingAgentsGraph._settle_structured_memory(fake)

    decision_id = structured.decision_id("601318", "2026-01-05")
    assert set(structured.outcomes_by_horizon(decision_id)) == {"20d", "60d"}
    assert structured.lesson_for(decision_id) is not None

    entries = {entry["horizon"]: entry for entry in legacy.load_entries()}
    assert set(entries) == {"20d", "60d"}
    assert entries["20d"]["holding"] == "20d"
    assert entries["60d"]["holding"] == "60d"
    assert all(not entry["pending"] for entry in entries.values())
    assert all("dual lesson" in entry["reflection"] for entry in entries.values())


def test_lesson_cap_leaves_the_rest_for_the_next_run(tmp_path):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    structured = _memory(tmp_path)
    legacy = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    for ticker in ("600519", "300750"):
        structured.store_decision(
            ticker=ticker,
            trade_date="2026-01-05",
            rating="Buy",
            thesis="thesis",
            recorded="2026-01-05",
        )

    class Reflector:
        def reflect_on_settled_decision(self, decision, outcome):
            return f"{decision['ticker']} lesson"

    fake = SimpleNamespace(
        structured_memory=structured,
        memory_log=legacy,
        reflector=Reflector(),
        config={
            "memory_settlements_per_run": 5,
            "memory_lessons_per_run": 1,
        },
        _fetch_return_observation=lambda ticker, trade_date, sessions, benchmark="000300": _observation(
            ticker=ticker
        ),
    )
    fake._migrate_legacy_pending = lambda: None

    TradingAgentsGraph._settle_structured_memory(fake)

    folded = structured.fold()
    assert len(folded["outcomes"]) == 2
    assert len(folded["lessons"]) == 1
    assert len(structured.due_decisions(limit=5)) == 1


def test_historical_past_context_does_not_fall_back_to_legacy_markdown(tmp_path):
    from datetime import date

    from tradingagents.graph.trading_graph import TradingAgentsGraph

    legacy = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    legacy.store_decision("NVDA", "2026-01-05", "Rating: Buy\nBuy NVDA.")
    legacy.update_with_outcome(
        "NVDA", "2026-01-05", 0.05, 0.02, 5, "A lesson written later."
    )
    empty_structured = _memory(tmp_path / "empty")

    fake = SimpleNamespace(
        memory_log=legacy,
        structured_memory=empty_structured,
    )

    assert (
        TradingAgentsGraph._past_context_for(fake, "NVDA", "2026-01-05") == ""
    )
    live = TradingAgentsGraph._past_context_for(
        fake, "NVDA", date.today().isoformat()
    )
    assert "A lesson written later." in live


def test_migrates_and_settles_legacy_pending_entries(tmp_path):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    structured = _memory(tmp_path)
    legacy = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    legacy.store_decision("AAPL", "2026-01-05", "Rating: Buy\nBuy AAPL.")

    class Reflector:
        def reflect_on_settled_decision(self, decision, outcome):
            return "migrated lesson"

    fake = SimpleNamespace(
        structured_memory=structured,
        memory_log=legacy,
        reflector=Reflector(),
        config={
            "memory_settlements_per_run": 5,
            "memory_lessons_per_run": 2,
        },
        _fetch_return_observation=lambda ticker, trade_date, sessions, benchmark="000300": _observation(
            ticker=ticker
        ),
    )
    fake._migrate_legacy_pending = functools.partial(
        TradingAgentsGraph._migrate_legacy_pending, fake
    )

    TradingAgentsGraph._settle_structured_memory(fake)

    decisions = [d for d in structured.fold()["decisions"] if d["ticker"] == "AAPL"]
    assert len(decisions) == 1
    assert decisions[0]["recorded"] == "2026-01-05"
    assert structured.outcome_for("2026-01-05|AAPL") is not None
    assert legacy.get_pending_entries() == []


def test_give_up_marks_old_decision_unsettleable(tmp_path):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    structured = _memory(tmp_path, memory_give_up_days=45)
    structured.store_decision(
        ticker="600519",
        trade_date="2026-01-05",
        rating="Buy",
        thesis="thesis",
        recorded="2026-01-05",
    )

    legacy = TradingMemoryLog({"memory_log_path": str(tmp_path / "memory.md")})
    legacy.store_decision("600519", "2026-01-05", "Rating: Buy\nBuy.")

    fake = SimpleNamespace(
        structured_memory=structured,
        memory_log=legacy,
        reflector=SimpleNamespace(),
        config={
            "memory_settlements_per_run": 5,
            "memory_lessons_per_run": 0,
        },
        _fetch_return_observation=lambda *args, **kwargs: None,
    )
    fake._migrate_legacy_pending = lambda: None

    TradingAgentsGraph._settle_structured_memory(fake)

    outcome = structured.outcome_for("2026-01-05|600519")
    assert outcome is not None
    assert outcome["state"] == "unsettleable"
    assert structured.due_decisions(limit=5) == []
    assert legacy.get_pending_entries() == []
    assert legacy.load_entries()[0]["raw"] == "n/a"


DUAL_DECISION = (
    "**Rating**: Overweight\n\n"
    "**Position Rating (20d)**: Underweight\n\n"
    "**Position Rating (60d)**: Overweight\n"
)


def test_parse_decision_markdown_extracts_position_horizons():
    parsed = parse_decision_markdown(DUAL_DECISION)
    assert parsed["position_ratings"] == {
        "20d": "Underweight",
        "60d": "Overweight",
    }


def test_dual_horizon_outcomes_settle_independently(tmp_path):
    memory = _memory(tmp_path)
    memory.store_decision(
        ticker="601318",
        trade_date="2026-08-24",
        rating="Overweight",
        position_ratings={"20d": "Underweight", "60d": "Overweight"},
        recorded="2026-08-24",
    )
    decision_id = memory.decision_id("601318", "2026-08-24")
    decision = memory.due_decisions(limit=5)[0]
    assert decision["horizon_views"]["20d"]["rating"] == "Underweight"
    assert decision["horizon_views"]["60d"]["rating"] == "Overweight"
    assert memory.outcomes_by_horizon(decision_id) == {}

    memory.record_outcome(
        decision_id,
        {
            "state": "settled",
            "raw": -0.02,
            "alpha": -0.01,
            "sessions": 20,
            "resolved": "2026-09-21",
        },
        horizon="20d",
        recorded="2026-09-21",
    )
    assert "20d" in memory.outcomes_by_horizon(decision_id)
    assert "60d" not in memory.outcomes_by_horizon(decision_id)
    # Still due because the 60d horizon has no outcome yet.
    assert memory.due_decisions(limit=5)

    memory.record_outcome(
        decision_id,
        {
            "state": "settled",
            "raw": 0.04,
            "alpha": 0.03,
            "sessions": 60,
            "resolved": "2026-11-24",
        },
        horizon="60d",
        recorded="2026-11-24",
    )
    assert set(memory.outcomes_by_horizon(decision_id)) == {"20d", "60d"}
    assert memory.due_decisions(limit=5, include_lessons=False) == []
    # The legacy `outcome_for` prefers the 60d medium-term view.
    assert memory.outcome_for(decision_id)["horizon"] == "60d"

    context = memory.get_past_context("601318", as_of="2026-12-13")
    assert "20d Underweight / 60d Overweight" in context
    assert "20d outcome" in context
    assert "60d outcome" in context
