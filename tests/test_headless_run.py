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
    started = next(e for e in events if e["type"] == "analysis.started")
    assert started["payload"]["analysts"] == ["market"]
    assert started["session"] == info.id

