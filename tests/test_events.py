"""Event protocol and stage detection."""

from __future__ import annotations

import io
import json

from tradingagents.events import EventEmitter, EventType, stage_updates


def test_plan_event_type_is_registered():
    assert EventType.PLAN_UPDATED == "plan.updated"


class _Store:
    def __init__(self) -> None:
        self.events = []

    def append_event(self, event):
        self.events.append(event)


def test_stage_updates_follow_pipeline_order_and_dedupe():
    chunk = {
        "market_report": "market",
        "sentiment_report": "sentiment",
        "data_quality_summary": "quality",
        "investment_debate_state": {"judge_decision": "debate"},
        "trader_investment_plan": "trader",
        "risk_debate_state": {"judge_decision": "risk"},
        "final_trade_decision": "final",
    }
    seen: set[str] = set()
    updates = stage_updates(chunk, seen)

    assert [item["id"] for item in updates] == [
        "market",
        "social",
        "quality_gate",
        "debate",
        "trader",
        "risk",
        "pm",
    ]
    assert updates[0]["report"] == "market"
    assert stage_updates(chunk, seen) == []


def test_event_emitter_writes_envelopes_and_redacts(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret-123456")
    store = _Store()
    stream = io.StringIO()
    emitter = EventEmitter("s1", store=store, stream=stream, start_seq=4)

    first = emitter.emit(EventType.ANALYSIS_STARTED, ticker="600519")
    second = emitter.emit(EventType.ANALYSIS_FAILED, error="bad key sk-test-secret-123456")

    assert first["v"] == 1
    assert first["seq"] == 4
    assert second["seq"] == 5
    assert first["session"] == "s1"
    assert store.events == [first, second]
    assert "sk-test-secret-123456" not in second["payload"]["error"]
    assert "***" in second["payload"]["error"]

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [line["seq"] for line in lines] == [4, 5]
    assert lines[0]["type"] == EventType.ANALYSIS_STARTED
