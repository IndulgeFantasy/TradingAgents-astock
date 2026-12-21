"""Persistent sequential analysis queue for the Streamlit Web UI.

The queue is intentionally independent from Streamlit ``session_state``:
it persists under ``~/.tradingagents/queues/current.json`` and a single
daemon scheduler thread launches one child analysis at a time via
``web.runner.run_analysis_in_thread``.  A page refresh reattaches to the
same controller/state; a stale running item after a server restart is marked
interrupted and can be resumed explicitly.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from tradingagents.config.paths import resolve_paths
from web.progress import ProgressTracker
from web.runs import pid_alive, read_json, status_path, write_json_atomic

MAX_BATCH_TICKERS = 50
_QUEUE_VERSION = 1
_QUEUE_FILE = resolve_paths().home / "queues" / "current.json"
_CONTROLLER_LOCK = threading.Lock()
_CONTROLLER: "QueueController | None" = None


def queue_file_path() -> Path:
    return _QUEUE_FILE


def split_ticker_tokens(raw: str) -> list[str]:
    """Split user batch input by newline/comma/semicolon/whitespace."""
    return [
        token.strip()
        for token in re.split(r"[\s,，;；]+", str(raw or ""))
        if token.strip()
    ]


def resolve_batch_input(raw: str) -> tuple[list[str], list[str]]:
    """Resolve raw batch input to deduplicated 6-digit codes + errors."""
    from tradingagents.dataflows.a_stock import resolve_ticker

    tokens = split_ticker_tokens(raw)
    codes: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        try:
            code = resolve_ticker(token)
        except ValueError as exc:
            errors.append(f"{token}: {exc}")
            continue
        code = str(code).strip()
        if not re.fullmatch(r"\d{6}", code):
            errors.append(f"{token}: 无法解析为 6 位 A 股代码")
            continue
        if code in seen:
            continue
        seen.add(code)
        codes.append(code)
    if len(codes) > MAX_BATCH_TICKERS:
        errors.append(f"一次最多分析 {MAX_BATCH_TICKERS} 只股票，当前 {len(codes)} 只")
    return codes, errors


def _default_launch(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
    on_finished: Callable[[Any], None] | None,
):
    from web.runner import run_analysis_in_thread

    return run_analysis_in_thread(
        ticker=ticker,
        trade_date=trade_date,
        config=config,
        tracker=tracker,
        on_finished=on_finished,
    )


def _default_stop(tracker: ProgressTracker | None) -> bool:
    from web.runner import stop_analysis_run

    return stop_analysis_run(tracker, clean=True)


def _new_item(ticker: str, trade_date: str, index: int) -> dict[str, Any]:
    return {
        "id": f"item-{index + 1}",
        "ticker": str(ticker).strip().upper(),
        "trade_date": str(trade_date)[:10],
        "status": "pending",
        "run_id": "",
        "session_id": "",
        "signal": "",
        "error": "",
        "result_path": "",
        "started_at": None,
        "finished_at": None,
    }


def _normalize_state(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    items = data.get("items")
    if not isinstance(items, list):
        return None
    normalized_items = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker") or "").strip().upper()
        trade_date = str(item.get("trade_date") or "")[:10]
        if not ticker or not trade_date:
            continue
        normalized_items.append(
            {
                "id": str(item.get("id") or f"item-{index + 1}"),
                "ticker": ticker,
                "trade_date": trade_date,
                "status": str(item.get("status") or "pending"),
                "run_id": str(item.get("run_id") or ""),
                "session_id": str(item.get("session_id") or ""),
                "signal": str(item.get("signal") or ""),
                "error": str(item.get("error") or ""),
                "result_path": str(item.get("result_path") or ""),
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
            }
        )
    if not normalized_items:
        return None
    return {
        "version": int(data.get("version") or _QUEUE_VERSION),
        "queue_id": str(data.get("queue_id") or uuid.uuid4().hex),
        "created_at": float(data.get("created_at") or time.time()),
        "updated_at": float(data.get("updated_at") or time.time()),
        "status": str(data.get("status") or "completed"),
        "continue_on_error": bool(data.get("continue_on_error", True)),
        "config": data.get("config") if isinstance(data.get("config"), dict) else {},
        "items": normalized_items,
    }


def _result_path_for(ticker: str, trade_date: str) -> str:
    try:
        from web.history import get_history

        matches = [
            entry
            for entry in get_history()
            if str(entry.get("ticker", "")).upper() == ticker.upper()
            and str(entry.get("date", "")) == trade_date
        ]
        if matches:
            return str(matches[0].get("path") or "")
    except Exception:
        pass
    return ""


def _single_run_active() -> bool:
    try:
        from web.runner import get_active_tracker

        return get_active_tracker() is not None
    except Exception:
        return False


class QueueController:
    """Owns one sequential queue and its scheduler thread."""

    def __init__(
        self,
        queue_file: str | Path | None = None,
        *,
        launch: Callable[..., Any] | None = None,
        stop: Callable[[ProgressTracker | None], bool] | None = None,
    ):
        self.queue_file = Path(queue_file) if queue_file is not None else queue_file_path()
        self._launch = launch or _default_launch
        self._stop_worker = stop or _default_stop
        self._lock = threading.RLock()
        self._state: dict[str, Any] | None = None
        self._loaded = False
        self._scheduler: threading.Thread | None = None
        self._active_handle: Any = None
        self._active_item_id: str | None = None
        self._stop_all = False
        self._stop_current_only = False
        self._summary_notified_id = ""

    # ── persistence ──────────────────────────────────────────────────────
    def _read_state_file(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.queue_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        return _normalize_state(data)

    def _save_locked(self) -> None:
        if self._state is None:
            return
        self._state["updated_at"] = time.time()
        try:
            self.queue_file.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self.queue_file, self._state)
        except OSError:
            pass

    def _reconcile_locked(self) -> None:
        """Recover queue state when its scheduler/worker is no longer alive.

        Runs on every ``get_state`` so a worker that exits *after* a Web
        restart (or a stale persisted ``running`` entry) cannot keep the queue
        stuck in the active state forever.
        """
        if self._state is None:
            return
        scheduler_alive = bool(self._scheduler and self._scheduler.is_alive())
        if self._active_handle is not None or scheduler_alive:
            return
        items = self._state["items"]
        has_running = any(item.get("status") == "running" for item in items)
        if self._state.get("status") != "running" and not has_running:
            return
        changed = False
        now = time.time()
        for item in items:
            if item.get("status") != "running":
                continue
            run_id = str(item.get("run_id") or "")
            run_data: dict[str, Any] = {}
            if run_id:
                try:
                    run_data = read_json(status_path(run_id))
                except Exception:
                    run_data = {}
            run_status = str(run_data.get("status") or "")
            if run_status == "complete":
                item["status"] = "completed"
                item["signal"] = str(run_data.get("signal") or item.get("signal") or "")
                item["session_id"] = str(
                    run_data.get("session_id") or item.get("session_id") or ""
                )
                item["result_path"] = _result_path_for(
                    str(item.get("ticker") or ""), str(item.get("trade_date") or "")
                )
                item["finished_at"] = item.get("finished_at") or now
                changed = True
                continue
            if run_status == "error":
                item["status"] = "error"
                item["error"] = str(
                    run_data.get("error")
                    or "队列中断：分析进程已退出，可重试或继续队列。"
                )
                item["finished_at"] = item.get("finished_at") or now
                changed = True
                continue
            if run_status == "stopped":
                item["status"] = "cancelled"
                item["error"] = str(item.get("error") or "用户停止")
                item["finished_at"] = item.get("finished_at") or now
                changed = True
                continue
            pid = 0
            try:
                pid = int(run_data.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            alive = bool(pid > 0 and pid_alive(pid))
            if alive:
                try:
                    from web.runs import terminate_pid_tree

                    terminate_pid_tree(pid)
                except Exception:
                    pass
                item["status"] = "error"
                item["error"] = "队列中断：残留分析进程已终止，可重试或继续队列。"
                item["finished_at"] = now
                changed = True
                continue
            item["status"] = "error"
            item["error"] = "队列中断：分析进程已退出，可重试或继续队列。"
            item["finished_at"] = now
            changed = True
        if changed or self._state.get("status") == "running":
            has_active = any(
                item.get("status") in ("pending", "running") for item in items
            )
            self._state["status"] = "stopped" if has_active else "completed"
            self._save_locked()

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        self._state = self._read_state_file()
        self._loaded = True
        self._reconcile_locked()

    def get_state(self) -> dict[str, Any] | None:
        with self._lock:
            self._ensure_loaded_locked()
            self._reconcile_locked()
            return copy.deepcopy(self._state) if self._state is not None else None

    # ── public controls ──────────────────────────────────────────────────
    def start_batch(
        self,
        tickers: list[str],
        trade_date: str,
        config: dict[str, Any],
        *,
        continue_on_error: bool = True,
    ) -> dict[str, Any]:
        clean_tickers: list[str] = []
        seen: set[str] = set()
        for ticker in tickers:
            code = str(ticker or "").strip().upper()
            if not re.fullmatch(r"\d{6}", code) or code in seen:
                continue
            seen.add(code)
            clean_tickers.append(code)
        if not clean_tickers:
            raise ValueError("队列中没有有效的 6 位股票代码")
        if len(clean_tickers) > MAX_BATCH_TICKERS:
            raise ValueError(f"一次最多分析 {MAX_BATCH_TICKERS} 只股票")
        with self._lock:
            self._ensure_loaded_locked()
            if self._scheduler and self._scheduler.is_alive():
                raise ValueError("已有分析队列正在运行")
            if self._active_handle is not None:
                raise ValueError("已有分析正在运行")
            if self._state and self._state.get("status") == "running":
                raise ValueError("已有分析队列正在运行")
            if _single_run_active():
                raise ValueError("已有单股分析正在运行，请等待其完成或先停止")
            self._stop_all = False
            self._stop_current_only = False
            self._summary_notified_id = ""
            now = time.time()
            self._state = {
                "version": _QUEUE_VERSION,
                "queue_id": uuid.uuid4().hex,
                "created_at": now,
                "updated_at": now,
                "status": "running",
                "continue_on_error": bool(continue_on_error),
                "config": copy.deepcopy(config),
                "items": [
                    _new_item(ticker, trade_date, index)
                    for index, ticker in enumerate(clean_tickers)
                ],
            }
            self._save_locked()
            self._start_scheduler_locked()
            return copy.deepcopy(self._state)

    def resume_queue(self) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            if self._state is None:
                return False
            if self._scheduler and self._scheduler.is_alive():
                return False
            if _single_run_active():
                return False
            if not any(item.get("status") == "pending" for item in self._state["items"]):
                return False
            self._stop_all = False
            self._stop_current_only = False
            self._summary_notified_id = ""
            self._state["status"] = "running"
            self._save_locked()
            self._start_scheduler_locked()
            return True

    def stop_current(self, *, continue_next: bool = True) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            if self._state is None or self._state.get("status") != "running":
                return False
            handle = self._active_handle
            if handle is None:
                if self._scheduler and self._scheduler.is_alive():
                    return False
                now = time.time()
                changed = False
                for item in self._state["items"]:
                    if item.get("status") == "running":
                        item["status"] = "cancelled"
                        item["error"] = "用户停止"
                        item["finished_at"] = now
                        changed = True
                if not continue_next:
                    self._stop_all = True
                    self._cancel_pending_locked()
                self._state["status"] = "stopped"
                self._save_locked()
                return changed or not continue_next
            self._stop_current_only = True
            if not continue_next:
                self._stop_all = True
                self._cancel_pending_locked()
            tracker = getattr(handle, "tracker", None)
        if tracker is not None:
            try:
                self._stop_worker(tracker)
            except Exception:
                pass
        return True

    def stop_queue(self) -> bool:
        orphan_run_ids: list[str] = []
        with self._lock:
            self._ensure_loaded_locked()
            if self._state is None:
                return False
            has_running = any(
                item.get("status") == "running" for item in self._state["items"]
            )
            if self._state.get("status") not in ("running", "paused") and not has_running:
                return False
            self._stop_all = True
            self._stop_current_only = False
            self._cancel_pending_locked()
            handle = self._active_handle
            tracker = getattr(handle, "tracker", None) if handle else None
            if handle is None:
                now = time.time()
                for item in self._state["items"]:
                    if item.get("status") == "running":
                        item["status"] = "cancelled"
                        item["error"] = "用户停止"
                        item["finished_at"] = now
                        run_id = str(item.get("run_id") or "")
                        if run_id:
                            orphan_run_ids.append(run_id)
                self._state["status"] = "stopped"
                self._save_locked()
                self._notify_summary_locked()
        if tracker is not None:
            try:
                self._stop_worker(tracker)
            except Exception:
                pass
        else:
            for run_id in orphan_run_ids:
                try:
                    data = read_json(status_path(run_id))
                    pid = int(data.get("pid") or 0)
                    if pid > 0 and pid_alive(pid):
                        from web.runs import terminate_pid_tree

                        terminate_pid_tree(pid)
                except Exception:
                    pass
        return True

    def clear_queue(self) -> bool:
        """Remove a finished/stopped queue so the Web panel disappears."""
        with self._lock:
            self._ensure_loaded_locked()
            self._reconcile_locked()
            if self._state is None:
                return False
            if self._scheduler and self._scheduler.is_alive():
                return False
            if self._active_handle is not None:
                return False
            if self._state.get("status") == "running" or any(
                item.get("status") == "running" for item in self._state["items"]
            ):
                return False
            try:
                self.queue_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._state = None
            self._loaded = True
            self._active_item_id = None
            self._stop_all = False
            self._stop_current_only = False
            self._summary_notified_id = ""
            return True

    def retry_item(self, item_id: str) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            if self._state is None:
                return False
            target = None
            for item in self._state["items"]:
                if item.get("id") == item_id and item.get("status") in ("error", "cancelled"):
                    target = item
                    break
            if target is None:
                return False
            starting_new_run = self._state.get("status") != "running"
            if starting_new_run and (
                self._active_handle is not None or _single_run_active()
            ):
                return False
            target.update(
                {
                    "status": "pending",
                    "error": "",
                    "signal": "",
                    "run_id": "",
                    "session_id": "",
                    "result_path": "",
                    "started_at": None,
                    "finished_at": None,
                }
            )
            if starting_new_run:
                self._state["status"] = "running"
                self._stop_all = False
                self._stop_current_only = False
                self._summary_notified_id = ""
                if not (self._scheduler and self._scheduler.is_alive()):
                    self._start_scheduler_locked()
            self._save_locked()
            return True

    def cancel_item(self, item_id: str) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            if self._state is None:
                return False
            for item in self._state["items"]:
                if item.get("id") == item_id and item.get("status") == "pending":
                    item["status"] = "cancelled"
                    item["finished_at"] = time.time()
                    if not any(i.get("status") in ("pending", "running") for i in self._state["items"]):
                        self._state["status"] = "stopped"
                    self._save_locked()
                    if self._state.get("status") == "stopped":
                        self._notify_summary_locked()
                    return True
            return False

    # ── scheduler ────────────────────────────────────────────────────────
    def _cancel_pending_locked(self) -> None:
        if self._state is None:
            return
        now = time.time()
        for item in self._state["items"]:
            if item.get("status") == "pending":
                item["status"] = "cancelled"
                item["error"] = item.get("error") or "队列已停止"
                item["finished_at"] = now

    def _start_scheduler_locked(self) -> None:
        if self._scheduler and self._scheduler.is_alive():
            return
        self._scheduler = threading.Thread(
            target=self._scheduler_loop,
            daemon=True,
            name="analysis-queue-scheduler",
        )
        self._scheduler.start()

    def _notify_summary_locked(self) -> None:
        if self._state is None:
            return
        queue_id = str(self._state.get("queue_id") or "")
        if queue_id and queue_id == self._summary_notified_id:
            return
        self._summary_notified_id = queue_id
        snapshot = copy.deepcopy(self._state)
        try:
            from tradingagents.notifications.dispatcher import notify_queue_summary

            threading.Thread(
                target=notify_queue_summary,
                args=(snapshot,),
                kwargs={"async_send": False},
                daemon=True,
                name="wxpusher-queue-summary",
            ).start()
        except Exception:
            pass

    def _scheduler_loop(self) -> None:
        while True:
            with self._lock:
                self._ensure_loaded_locked()
                if self._state is None:
                    return
                if self._stop_all:
                    self._cancel_pending_locked()
                    self._state["status"] = "stopped"
                    self._save_locked()
                    self._notify_summary_locked()
                    return
                pending = next(
                    (item for item in self._state["items"] if item.get("status") == "pending"),
                    None,
                )
                if pending is None:
                    self._state["status"] = "completed"
                    self._save_locked()
                    self._notify_summary_locked()
                    return
                item = pending
                item["status"] = "running"
                item["started_at"] = time.time()
                item["error"] = ""
                config = copy.deepcopy(self._state.get("config") or {})
                ticker = str(item["ticker"])
                trade_date = str(item["trade_date"])
                self._active_item_id = item["id"]
                self._save_locked()
            tracker = ProgressTracker(ticker=ticker, trade_date=trade_date)
            done_event = threading.Event()

            def _on_finished(_handle: Any) -> None:
                done_event.set()

            handle = None
            launch_error = ""
            try:
                try:
                    from tradingagents.graph.checkpointer import clear_checkpoint
                    from web.history import clear_incomplete_task

                    clear_incomplete_task(ticker, trade_date)
                    cache_dir = str(config.get("data_cache_dir") or "")
                    if cache_dir:
                        clear_checkpoint(cache_dir, ticker, trade_date)
                except Exception:
                    pass
                handle = self._launch(
                    ticker,
                    trade_date,
                    config,
                    tracker,
                    _on_finished,
                )
            except Exception as exc:
                launch_error = f"启动分析失败: {exc}"
            with self._lock:
                if handle is not None:
                    self._active_handle = handle
                    item["run_id"] = str(getattr(handle, "run_id", "") or "")
                    if getattr(tracker, "session_id", ""):
                        item["session_id"] = str(tracker.session_id)
                    self._save_locked()
                if launch_error:
                    item["status"] = "error"
                    item["error"] = launch_error
                    item["finished_at"] = time.time()
                    self._active_item_id = None
                    if not self._state.get("continue_on_error", True):
                        self._cancel_pending_locked()
                        self._state["status"] = "stopped"
                    self._save_locked()
                    if not self._state.get("continue_on_error", True):
                        self._notify_summary_locked()
                        return
                    continue
            if self._stop_current_only or self._stop_all:
                with self._lock:
                    handle_to_stop = self._active_handle
                if handle_to_stop is not None:
                    try:
                        self._stop_worker(getattr(handle_to_stop, "tracker", tracker))
                    except Exception:
                        pass
            done_event.wait()
            with self._lock:
                self._active_handle = None
                self._active_item_id = None
                tracker_ref = getattr(handle, "tracker", tracker) if handle is not None else tracker
                cancelled = bool(self._stop_all or self._stop_current_only or getattr(tracker_ref, "stop_requested", False))
                if cancelled:
                    item["status"] = "cancelled"
                    item["error"] = "用户停止"
                elif getattr(tracker_ref, "is_complete", False):
                    item["status"] = "completed"
                    item["signal"] = str(getattr(tracker_ref, "signal", "") or "")
                    item["result_path"] = _result_path_for(ticker, trade_date)
                elif getattr(tracker_ref, "error", None):
                    item["status"] = "error"
                    item["error"] = str(tracker_ref.error)
                else:
                    item["status"] = "error"
                    item["error"] = "分析进程异常退出"
                item["session_id"] = str(
                    getattr(tracker_ref, "session_id", "") or item.get("session_id", "")
                )
                item["finished_at"] = time.time()
                if self._stop_all:
                    self._cancel_pending_locked()
                    self._state["status"] = "stopped"
                    self._save_locked()
                    self._notify_summary_locked()
                    return
                if item["status"] == "error" and not self._state.get("continue_on_error", True):
                    self._cancel_pending_locked()
                    self._state["status"] = "stopped"
                    self._save_locked()
                    self._notify_summary_locked()
                    return
                self._stop_current_only = False
                self._save_locked()


def get_controller() -> QueueController:
    global _CONTROLLER
    with _CONTROLLER_LOCK:
        if _CONTROLLER is None:
            _CONTROLLER = QueueController()
        return _CONTROLLER


def reset_controller_for_tests() -> None:
    global _CONTROLLER
    with _CONTROLLER_LOCK:
        _CONTROLLER = None


def get_queue_state() -> dict[str, Any] | None:
    return get_controller().get_state()


def is_queue_active() -> bool:
    state = get_queue_state()
    if not state:
        return False
    return state.get("status") == "running" or any(
        item.get("status") == "running" for item in state.get("items", [])
    )


def start_batch(
    tickers: list[str],
    trade_date: str,
    config: dict[str, Any],
    *,
    continue_on_error: bool = True,
) -> dict[str, Any]:
    return get_controller().start_batch(
        tickers,
        trade_date,
        config,
        continue_on_error=continue_on_error,
    )


def stop_queue() -> bool:
    return get_controller().stop_queue()


def stop_current(continue_next: bool = True) -> bool:
    return get_controller().stop_current(continue_next=continue_next)


def resume_queue() -> bool:
    return get_controller().resume_queue()


def retry_item(item_id: str) -> bool:
    return get_controller().retry_item(item_id)


def cancel_item(item_id: str) -> bool:
    return get_controller().cancel_item(item_id)


def clear_queue() -> bool:
    return get_controller().clear_queue()


__all__ = [
    "MAX_BATCH_TICKERS",
    "QueueController",
    "cancel_item",
    "clear_queue",
    "get_controller",
    "get_queue_state",
    "is_queue_active",
    "queue_file_path",
    "reset_controller_for_tests",
    "resolve_batch_input",
    "resume_queue",
    "retry_item",
    "split_ticker_tokens",
    "start_batch",
    "stop_current",
    "stop_queue",
]
