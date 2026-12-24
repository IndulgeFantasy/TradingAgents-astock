"""Sidebar archive/session semantics and completed-session guard."""

from __future__ import annotations

import types

import pytest

from tradingagents.events import EventEmitter, EventType
from tradingagents.sessions import SessionStore
from web import runner
from web.components import sidebar


def test_session_status_text_distinguishes_completed_and_later_attempt():
    assert (
        sidebar._session_status_text(
            {"status": "completed", "last_attempt_status": "completed"}
        )
        == "已完成"
    )
    assert (
        sidebar._session_status_text(
            {"status": "completed", "last_attempt_status": "cancelled"}
        )
        == "已完成（后续尝试已取消）"
    )
    assert (
        sidebar._session_status_text(
            {"status": "cancelled", "last_attempt_status": "cancelled"}
        )
        == "已取消"
    )


def test_find_report_path_for_session_matches_history():
    entry = {"ticker": "000425", "trade_date": "2026-12-24"}
    history = [
        {"ticker": "601898", "date": "2026-12-24", "path": "/reports/601898.json"},
        {"ticker": "000425", "date": "2026-12-24", "path": "/reports/000425.json"},
    ]

    assert (
        sidebar._find_report_path_for_session(entry, history)
        == "/reports/000425.json"
    )
    assert sidebar._find_report_path_for_session(entry, []) == ""
    assert (
        sidebar._find_report_path_for_session(
            {**entry, "result_path": "/fallback.json"}, []
        )
        == "/fallback.json"
    )


def test_archive_click_completed_opens_report_instead_of_resume(monkeypatch):
    fake_st = types.SimpleNamespace(
        session_state={"pending_plan": {"x": 1}, "pending_batch_plan": {"y": 2}}
    )
    monkeypatch.setattr(sidebar, "st", fake_st)
    entry = {
        "id": "20261224-211805-000425-06935c",
        "ticker": "000425",
        "trade_date": "2026-12-24",
        "status": "completed",
        "last_attempt_status": "cancelled",
    }

    action = sidebar._handle_session_archive_click(entry, "/reports/000425.json")

    assert action == "view"
    assert fake_st.session_state["viewing_history"] == "/reports/000425.json"
    assert fake_st.session_state["start_analysis"] is None
    assert "pending_plan" not in fake_st.session_state
    assert "pending_batch_plan" not in fake_st.session_state


def test_archive_click_incomplete_resumes_same_session(monkeypatch):
    fake_st = types.SimpleNamespace(session_state={})
    monkeypatch.setattr(sidebar, "st", fake_st)
    entry = {
        "id": "20261224-211805-000425-06935c",
        "ticker": "000425",
        "trade_date": "2026-12-24",
        "status": "cancelled",
    }

    action = sidebar._handle_session_archive_click(entry, "")

    assert action == "resume"
    assert fake_st.session_state["start_analysis"] == {
        "ticker": "000425",
        "trade_date": "2026-12-24",
        "session_id": "20261224-211805-000425-06935c",
    }
    assert fake_st.session_state["viewing_history"] is None


def test_run_analysis_thread_rejects_resuming_completed_session(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    store = SessionStore(tmp_path)
    info = store.create("000425", "2026-12-24", analysts=["market"])
    emitter = EventEmitter(info.id, store=store, start_seq=info.next_seq)
    emitter.emit(EventType.ANALYSIS_COMPLETED, signal="Underweight")
    tracker = types.SimpleNamespace()

    with pytest.raises(ValueError, match="已完成会话不能继续运行"):
        runner.run_analysis_in_thread(
            ticker="000425",
            trade_date="2026-12-24",
            config={},
            tracker=tracker,
            session_id=info.id,
        )

    assert not hasattr(tracker, "is_running")
