"""Sequential multi-stock analysis queue for the Streamlit Web UI."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from web import analysis_queue as queue
from web.progress import ProgressTracker


class _FakeHandle:
    def __init__(self, run_id: str, tracker: ProgressTracker):
        self.run_id = run_id
        self.tracker = tracker


def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


def test_split_and_resolve_batch_input(monkeypatch):
    assert queue.split_ticker_tokens("600050, 600519\n宁德时代；600050") == [
        "600050",
        "600519",
        "宁德时代",
        "600050",
    ]

    def fake_resolve(token):
        mapping = {"600050": "600050", "宁德时代": "300750"}
        if token in mapping:
            return mapping[token]
        raise ValueError("未知代码")

    monkeypatch.setattr(
        "tradingagents.dataflows.a_stock.resolve_ticker", fake_resolve
    )
    codes, errors = queue.resolve_batch_input("600050\n宁德时代\n600050\nBAD")
    assert codes == ["600050", "300750"]
    assert len(errors) == 1 and "BAD" in errors[0]


def test_queue_runs_sequentially_and_persists_state(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "_result_path_for", lambda ticker, day: "")
    queue_file = tmp_path / "current.json"
    calls: list[str] = []

    def fake_launch(ticker, trade_date, config, tracker, on_finished):
        calls.append(ticker)
        tracker.is_running = True
        tracker.mark_complete({"final_trade_decision": "Hold"}, f"sig-{ticker}")
        handle = _FakeHandle(f"run-{ticker}", tracker)
        if on_finished:
            on_finished(handle)
        return handle

    controller = queue.QueueController(
        queue_file,
        launch=fake_launch,
        stop=lambda tracker: True,
    )
    controller.start_batch(
        ["600050", "600519", "300750"],
        "2026-12-20",
        {"data_cache_dir": str(tmp_path / "cache")},
    )
    _wait_until(
        lambda: (controller.get_state() or {}).get("status") == "completed"
    )
    state = controller.get_state()
    assert calls == ["600050", "600519", "300750"]
    assert [item["status"] for item in state["items"]] == [
        "completed",
        "completed",
        "completed",
    ]
    assert [item["signal"] for item in state["items"]] == [
        "sig-600050",
        "sig-600519",
        "sig-300750",
    ]
    assert queue_file.exists()
    saved = json.loads(queue_file.read_text(encoding="utf-8"))
    assert saved["queue_id"] == state["queue_id"]

    reloaded = queue.QueueController(queue_file, launch=fake_launch)
    assert reloaded.get_state()["status"] == "completed"


def test_queue_continue_on_error_true_runs_next(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "_result_path_for", lambda ticker, day: "")
    calls: list[str] = []

    def fake_launch(ticker, trade_date, config, tracker, on_finished):
        calls.append(ticker)
        tracker.is_running = True
        if ticker == "600050":
            tracker.mark_error("boom")
        else:
            tracker.mark_complete({}, "Hold")
        handle = _FakeHandle(f"run-{ticker}", tracker)
        if on_finished:
            on_finished(handle)
        return handle

    controller = queue.QueueController(
        tmp_path / "q.json", launch=fake_launch, stop=lambda tracker: True
    )
    controller.start_batch(
        ["600050", "600519"],
        "2026-12-20",
        {"data_cache_dir": str(tmp_path / "cache")},
        continue_on_error=True,
    )
    _wait_until(lambda: (controller.get_state() or {}).get("status") == "completed")
    state = controller.get_state()
    assert calls == ["600050", "600519"]
    assert state["items"][0]["status"] == "error"
    assert state["items"][1]["status"] == "completed"


def test_queue_continue_on_error_false_stops_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "_result_path_for", lambda ticker, day: "")
    calls: list[str] = []

    def fake_launch(ticker, trade_date, config, tracker, on_finished):
        calls.append(ticker)
        tracker.is_running = True
        tracker.mark_error("boom")
        handle = _FakeHandle(f"run-{ticker}", tracker)
        if on_finished:
            on_finished(handle)
        return handle

    controller = queue.QueueController(
        tmp_path / "q.json", launch=fake_launch, stop=lambda tracker: True
    )
    controller.start_batch(
        ["600050", "600519"],
        "2026-12-20",
        {"data_cache_dir": str(tmp_path / "cache")},
        continue_on_error=False,
    )
    _wait_until(lambda: (controller.get_state() or {}).get("status") == "stopped")
    state = controller.get_state()
    assert calls == ["600050"]
    assert state["items"][0]["status"] == "error"
    assert state["items"][1]["status"] == "cancelled"


def test_queue_stop_current_continues_next(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "_result_path_for", lambda ticker, day: "")
    first_started = threading.Event()
    callbacks = {}
    trackers = {}
    calls: list[str] = []

    def fake_launch(ticker, trade_date, config, tracker, on_finished):
        calls.append(ticker)
        trackers[ticker] = tracker
        callbacks[ticker] = on_finished
        tracker.is_running = True
        if ticker == "600050":
            first_started.set()
        else:
            tracker.mark_complete({}, "Hold")
            if on_finished:
                on_finished(_FakeHandle(f"run-{ticker}", tracker))
        return _FakeHandle(f"run-{ticker}", tracker)

    def fake_stop(tracker):
        tracker.mark_stopped()
        for ticker, tr in trackers.items():
            if tr is tracker and callbacks.get(ticker):
                callbacks[ticker](_FakeHandle(f"run-{ticker}", tracker))
        return True

    controller = queue.QueueController(
        tmp_path / "q.json", launch=fake_launch, stop=fake_stop
    )
    controller.start_batch(
        ["600050", "600519"],
        "2026-12-20",
        {"data_cache_dir": str(tmp_path / "cache")},
    )
    assert first_started.wait(timeout=3)
    _wait_until(lambda: any(item["status"] == "running" for item in controller.get_state()["items"]))
    assert controller.stop_current(continue_next=True) is True
    _wait_until(lambda: (controller.get_state() or {}).get("status") == "completed")
    state = controller.get_state()
    assert calls == ["600050", "600519"]
    assert state["items"][0]["status"] == "cancelled"
    assert state["items"][1]["status"] == "completed"


def test_queue_stop_queue_cancels_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "_result_path_for", lambda ticker, day: "")
    first_started = threading.Event()
    callbacks = {}

    def fake_launch(ticker, trade_date, config, tracker, on_finished):
        trackers = {ticker: tracker}
        callbacks[ticker] = on_finished
        tracker.is_running = True
        first_started.set()
        return _FakeHandle(f"run-{ticker}", tracker)

    def fake_stop(tracker):
        tracker.mark_stopped()
        for ticker, callback in callbacks.items():
            callback(_FakeHandle(f"run-{ticker}", tracker))
        return True

    controller = queue.QueueController(
        tmp_path / "q.json", launch=fake_launch, stop=fake_stop
    )
    controller.start_batch(
        ["600050", "600519"],
        "2026-12-20",
        {"data_cache_dir": str(tmp_path / "cache")},
    )
    assert first_started.wait(timeout=3)
    _wait_until(lambda: any(item["status"] == "running" for item in controller.get_state()["items"]))
    assert controller.stop_queue() is True
    _wait_until(lambda: (controller.get_state() or {}).get("status") == "stopped")
    state = controller.get_state()
    assert state["items"][0]["status"] == "cancelled"
    assert state["items"][1]["status"] == "cancelled"


def test_queue_reconciles_stale_running_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "_result_path_for", lambda ticker, day: "")
    queue_file = tmp_path / "q.json"
    queue_file.write_text(
        json.dumps(
            {
                "version": 1,
                "queue_id": "old",
                "status": "running",
                "continue_on_error": True,
                "config": {"data_cache_dir": str(tmp_path / "cache")},
                "items": [
                    {
                        "id": "item-1",
                        "ticker": "600050",
                        "trade_date": "2026-12-20",
                        "status": "running",
                        "run_id": "missing-run",
                    },
                    {
                        "id": "item-2",
                        "ticker": "600519",
                        "trade_date": "2026-12-20",
                        "status": "pending",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []

    def fake_launch(ticker, trade_date, config, tracker, on_finished):
        calls.append(ticker)
        tracker.is_running = True
        tracker.mark_complete({}, "Hold")
        handle = _FakeHandle(f"run-{ticker}", tracker)
        if on_finished:
            on_finished(handle)
        return handle

    controller = queue.QueueController(
        queue_file, launch=fake_launch, stop=lambda tracker: True
    )
    state = controller.get_state()
    assert state["status"] == "stopped"
    assert state["items"][0]["status"] == "error"
    assert "队列中断" in state["items"][0]["error"]
    assert controller.resume_queue() is True
    _wait_until(lambda: (controller.get_state() or {}).get("status") == "completed")
    assert calls == ["600519"]
    assert controller.get_state()["items"][1]["status"] == "completed"


def test_web_package_does_not_shadow_stdlib_queue():
    """Streamlit adds web/ to sys.path; a web/queue.py would break stdlib queue."""
    import web

    assert not (Path(web.__file__).resolve().parent / "queue.py").exists()
    assert (Path(web.__file__).resolve().parent / "analysis_queue.py").exists()
