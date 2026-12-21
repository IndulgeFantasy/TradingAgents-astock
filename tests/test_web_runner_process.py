"""Tests for the subprocess-based Web run lifecycle."""

from __future__ import annotations

import subprocess
import sys

from web import history, runner
from web.progress import ProgressTracker
from web.runs import terminate_process_tree, write_json_atomic
from web.runner import RunHandle, stop_analysis_run


def test_progress_tracker_snapshot_roundtrip():
    source = ProgressTracker(ticker="600360", trade_date="2026-12-14")
    source.is_running = True
    source.mark_stage_done("market", "market report")
    source.update_stats(3, 4, 100, 50)

    target = ProgressTracker()
    target.apply_snapshot(source.snapshot())

    assert target.ticker == "600360"
    assert target.trade_date == "2026-12-14"
    assert target.is_running is True
    assert "market" in target.completed_stages
    assert target.stage_reports["market"] == "market report"
    assert (target.llm_calls, target.tool_calls) == (3, 4)


def test_progress_tracker_stop_is_not_overwritten_by_stale_snapshot():
    tracker = ProgressTracker(ticker="600360", trade_date="2026-12-14")
    tracker.is_running = True
    assert tracker.request_stop() is True

    tracker.apply_snapshot(
        {
            "ticker": "600360",
            "trade_date": "2026-12-14",
            "is_running": True,
            "completed_stages": ["market"],
        }
    )

    assert tracker.stop_requested is True
    assert tracker.completed_stages == []


def test_terminate_process_tree_stops_a_blocked_process(tmp_path):
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    try:
        terminate_process_tree(process, timeout=5)
        assert process.poll() is not None
    finally:
        if process.poll() is None:
            process.kill()


def test_monitor_applies_complete_status(tmp_path, monkeypatch):
    monkeypatch.setattr(
        history, "_INCOMPLETE_TASKS_FILE", tmp_path / "incomplete_tasks.json"
    )
    status = tmp_path / "status.json"
    write_json_atomic(
        status,
        {
            "status": "complete",
            "ticker": "600360",
            "trade_date": "2026-12-14",
            "is_running": False,
            "is_complete": True,
            "final_state": {"final_trade_decision": "Hold"},
            "signal": "Hold",
        },
    )
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)
    tracker = ProgressTracker(ticker="600360", trade_date="2026-12-14")
    tracker.is_running = True
    handle = RunHandle(
        run_id="test-complete",
        tracker=tracker,
        process=process,
        status_file=status,
        session_id="",
        data_cache_dir=str(tmp_path / "cache"),
    )
    runner._ACTIVE_HANDLE = handle
    try:
        runner._monitor_run(handle)
        assert tracker.is_complete is True
        assert tracker.is_running is False
        assert tracker.final_state["final_trade_decision"] == "Hold"
        assert runner._ACTIVE_HANDLE is None
    finally:
        runner._ACTIVE_HANDLE = None


def test_stop_analysis_run_marks_tracker_and_clears_active(tmp_path, monkeypatch):
    monkeypatch.setattr(
        history, "_INCOMPLETE_TASKS_FILE", tmp_path / "incomplete_tasks.json"
    )
    status = tmp_path / "status.json"
    write_json_atomic(status, {"status": "running"})
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    tracker = ProgressTracker(ticker="600360", trade_date="2026-12-14")
    tracker.is_running = True
    tracker.session_id = "20261214-214216-600360-test"
    handle = RunHandle(
        run_id="test-run",
        tracker=tracker,
        process=process,
        status_file=status,
        session_id="",
        data_cache_dir=str(tmp_path / "cache"),
    )
    runner._ACTIVE_HANDLE = handle
    try:
        assert stop_analysis_run(tracker, clean=True) is True
        assert process.poll() is not None
        assert tracker.is_running is False
        assert runner._ACTIVE_HANDLE is None
    finally:
        runner._ACTIVE_HANDLE = None
        if process.poll() is None:
            process.kill()


def test_monitor_invokes_on_finished_callback(tmp_path, monkeypatch):
    monkeypatch.setattr(
        history, "_INCOMPLETE_TASKS_FILE", tmp_path / "incomplete_tasks.json"
    )
    status = tmp_path / "status.json"
    write_json_atomic(
        status,
        {
            "status": "complete",
            "ticker": "600360",
            "trade_date": "2026-12-14",
            "is_running": False,
            "is_complete": True,
            "final_state": {"final_trade_decision": "Hold"},
            "signal": "Hold",
        },
    )
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)
    tracker = ProgressTracker(ticker="600360", trade_date="2026-12-14")
    tracker.is_running = True
    finished = []
    handle = RunHandle(
        run_id="test-callback",
        tracker=tracker,
        process=process,
        status_file=status,
        session_id="",
        data_cache_dir=str(tmp_path / "cache"),
        on_finished=finished.append,
    )
    runner._ACTIVE_HANDLE = handle
    try:
        runner._monitor_run(handle)
        assert finished == [handle]
    finally:
        runner._ACTIVE_HANDLE = None


def test_monitor_triggers_completion_notification(tmp_path, monkeypatch):
    from tradingagents.notifications import dispatcher

    monkeypatch.setattr(
        history, "_INCOMPLETE_TASKS_FILE", tmp_path / "incomplete_tasks.json"
    )
    captured = []
    monkeypatch.setattr(
        dispatcher,
        "notify_analysis_result",
        lambda *args, **kwargs: captured.append((args, kwargs)) or True,
    )
    status = tmp_path / "status.json"
    write_json_atomic(
        status,
        {
            "status": "complete",
            "ticker": "600360",
            "trade_date": "2026-12-14",
            "is_running": False,
            "is_complete": True,
            "final_state": {"final_trade_decision": "Hold"},
            "signal": "Hold",
        },
    )
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)
    tracker = ProgressTracker(ticker="600360", trade_date="2026-12-14")
    tracker.is_running = True
    handle = RunHandle(
        run_id="test-notify",
        tracker=tracker,
        process=process,
        status_file=status,
        session_id="sess-notify",
        data_cache_dir=str(tmp_path / "cache"),
    )
    runner._ACTIVE_HANDLE = handle
    try:
        runner._monitor_run(handle)
        assert len(captured) == 1
        args, kwargs = captured[0]
        assert args[0] == "600360"
        assert args[1] == "2026-12-14"
        assert kwargs["status"] == "completed"
        assert kwargs["signal"] == "Hold"
        assert kwargs["async_send"] is True
    finally:
        runner._ACTIVE_HANDLE = None
