"""Quality-gate summary survives saving and reloading history."""

from __future__ import annotations

import json

from tradingagents.graph.trading_graph import TradingAgentsGraph
from tradingagents.sessions import SessionStore
from web import history


def _final_state(**overrides):
    state = {
        "company_of_interest": "600050",
        "trade_date": "2026-12-20",
        "market_report": "market",
        "sentiment_report": "sentiment",
        "news_report": "news",
        "fundamentals_report": "fundamentals",
        "investment_debate_state": {
            "bull_history": "bull",
            "bear_history": "bear",
            "history": "history",
            "current_response": "response",
            "judge_decision": "judge",
        },
        "trader_investment_plan": "trader plan",
        "risk_debate_state": {
            "aggressive_history": "aggressive",
            "conservative_history": "conservative",
            "neutral_history": "neutral",
            "history": "risk history",
            "judge_decision": "risk judge",
        },
        "investment_plan": "plan",
        "final_trade_decision": "decision",
        "data_quality_summary": "质量门控摘要：冲突 0 项",
        "quality_conflicts": [{"kind": "metric_conflict"}],
    }
    state.update(overrides)
    return state


def test_log_state_persists_quality_summary_and_conflicts(tmp_path):
    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.config = {"results_dir": str(tmp_path)}
    graph.ticker = "600050"
    graph.log_states_dict = {}

    graph._log_state("2026-12-20", _final_state())

    log_path = (
        tmp_path
        / "600050"
        / "TradingAgentsStrategy_logs"
        / "full_states_log_2026-12-20.json"
    )
    saved = json.loads(log_path.read_text(encoding="utf-8"))
    assert saved["data_quality_summary"] == "质量门控摘要：冲突 0 项"
    assert saved["quality_conflicts"] == [{"kind": "metric_conflict"}]


def _write_session_event(tmp_path, monkeypatch, event_type, payload):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path / "sessions"))
    store = SessionStore()
    info = store.create("600050", "2026-12-20", analysts=["market"])
    store.append_event(
        {
            "v": 1,
            "seq": 2,
            "ts": "2026-12-20T00:00:00Z",
            "session": info.id,
            "type": event_type,
            "payload": payload,
        }
    )
    return info.id


def test_load_analysis_recovers_quality_summary_from_completed_event(
    tmp_path, monkeypatch
):
    session_id = _write_session_event(
        tmp_path,
        monkeypatch,
        "analysis.completed",
        {"reports": {"data_quality_summary": "会话归档中的质量摘要"}},
    )
    log_path = tmp_path / "full_states_log_2026-12-20.json"
    log_path.write_text(
        json.dumps(
            {
                "final_trade_decision": "Hold",
                "evidence_run_id": session_id,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state = history.load_analysis(str(log_path))

    assert state["data_quality_summary"] == "会话归档中的质量摘要"


def test_load_analysis_recovers_quality_summary_from_stage_event(
    tmp_path, monkeypatch
):
    session_id = _write_session_event(
        tmp_path,
        monkeypatch,
        "stage.completed",
        {"id": "quality_gate", "report": "阶段事件中的质量摘要"},
    )
    log_path = tmp_path / "full_states_log_2026-12-20.json"
    log_path.write_text(
        json.dumps({"evidence_run_id": session_id}, ensure_ascii=False),
        encoding="utf-8",
    )

    state = history.load_analysis(str(log_path))

    assert state["data_quality_summary"] == "阶段事件中的质量摘要"


def test_load_analysis_keeps_existing_quality_summary(tmp_path, monkeypatch):
    session_id = _write_session_event(
        tmp_path,
        monkeypatch,
        "analysis.completed",
        {"reports": {"data_quality_summary": "归档摘要"}},
    )
    log_path = tmp_path / "full_states_log_2026-12-20.json"
    log_path.write_text(
        json.dumps(
            {
                "evidence_run_id": session_id,
                "data_quality_summary": "已保存的摘要",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state = history.load_analysis(str(log_path))

    assert state["data_quality_summary"] == "已保存的摘要"


def test_load_analysis_tolerates_missing_session_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path / "sessions"))
    log_path = tmp_path / "full_states_log_2026-12-20.json"
    log_path.write_text(
        json.dumps({"evidence_run_id": "missing-session"}, ensure_ascii=False),
        encoding="utf-8",
    )

    state = history.load_analysis(str(log_path))

    assert "data_quality_summary" not in state
