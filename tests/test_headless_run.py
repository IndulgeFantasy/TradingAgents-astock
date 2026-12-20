"""End-to-end headless run with a fake graph (no network, no LLM)."""

from __future__ import annotations

import json
import types

from cli.headless import run_headless
from tradingagents.sessions import SessionStore


class _FakeGraph:
    def __init__(self, *args, **kwargs):
        self.graph = types.SimpleNamespace(stream=self._stream)

    def _stream(self, init_state, **kwargs):
        yield {
            "market_report": "market report",
            "data_quality_summary": "quality summary",
            "investment_debate_state": {"judge_decision": "debate judge"},
            "trader_investment_plan": "trader plan",
            "risk_debate_state": {"judge_decision": "risk judge"},
            "final_trade_decision": "final decision",
        }

    def prepare_graph_run(self, ticker, trade_date, callbacks=None):
        return {}, {}, None

    def finalize_graph_run(self, ticker, trade_date, final_state):
        return "Buy"

    def close_graph_run(self):
        return None


def test_headless_run_emits_events_and_archives(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    import tradingagents.graph.trading_graph as tg

    monkeypatch.setattr(tg, "TradingAgentsGraph", _FakeGraph)

    code = run_headless(
        ticker="600519",
        trade_date="2026-12-08",
        analysts="market",
        json_mode=True,
    )
    assert code == 0

    out = capsys.readouterr().out
    events = [json.loads(line) for line in out.splitlines() if line.strip()]
    types_seen = [event["type"] for event in events]
    assert "analysis.started" in types_seen
    assert "stage.completed" in types_seen
    assert "analysis.completed" in types_seen
    assert events[-1]["payload"]["signal"] == "Buy"

    session_id = events[0]["session"]
    summary = SessionStore(tmp_path).summary(session_id)
    assert summary is not None
    assert summary["status"] == "completed"
    assert summary["ticker"] == "600519"


def test_headless_resume_uses_archived_analysts(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    import tradingagents.graph.trading_graph as tg

    monkeypatch.setattr(tg, "TradingAgentsGraph", _FakeGraph)
    store = SessionStore(tmp_path)
    info = store.create("600519", "2026-12-08", analysts=["market"])

    code = run_headless(resume=info.id, json_mode=True)
    assert code == 0
    events = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip()
    ]
    resumed = next(e for e in events if e["type"] == "analysis.resumed")
    assert resumed["payload"]["analysts"] == ["market"]
    assert resumed["session"] == info.id
    assert not any(e["type"] == "analysis.started" for e in events)
    assert not any(e["type"] == "plan.updated" for e in events)


def test_headless_resume_does_not_replay_completed_stage_events(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    import tradingagents.graph.trading_graph as tg
    from tradingagents.events import EventEmitter, EventType

    monkeypatch.setattr(tg, "TradingAgentsGraph", _FakeGraph)
    store = SessionStore(tmp_path)
    info = store.create("600519", "2026-12-08", analysts=["market"])
    emitter = EventEmitter(info.id, store=store, start_seq=info.next_seq)
    emitter.emit(EventType.PLAN_UPDATED, plan={"ticker": "600519"})
    emitter.emit(EventType.ANALYSIS_STARTED, ticker="600519")
    emitter.emit(EventType.STAGE_STARTED, id="market", name="技术分析", icon="x")
    emitter.emit(
        EventType.STAGE_COMPLETED,
        id="market",
        name="技术分析",
        icon="x",
        report_key="market_report",
        report="old market",
        chars=10,
    )

    code = run_headless(resume=info.id, json_mode=True)
    assert code == 0
    capsys.readouterr()
    events = store.load(info.id)
    types = [event["type"] for event in events]
    assert types.count("plan.updated") == 1
    assert types.count("analysis.started") == 1
    assert types.count("analysis.resumed") == 1
    assert sum(
        1 for event in events
        if event["type"] == "stage.completed"
        and (event.get("payload") or {}).get("id") == "market"
    ) == 1
    assert sum(
        1 for event in events
        if event["type"] == "stage.started"
        and (event.get("payload") or {}).get("id") == "market"
    ) == 1

