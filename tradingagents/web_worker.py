"""Subprocess entry point for one Web analysis run.

The Streamlit process must stay responsive and cancellable: every analysis is
executed here as a child process, writes progress to a status JSON file, and
appends session events.  The parent can terminate this process tree at any
time without touching the UI process.
"""

from __future__ import annotations

import argparse
import faulthandler
import json
import os
import threading
import time
import traceback
from pathlib import Path

from tradingagents.analysis_stages import ANALYST_STAGE_IDS
from tradingagents.config.paths import resolve_paths
from tradingagents.events import EventEmitter, EventType
from tradingagents.sessions import SessionStore
from tradingagents.utils.logging_setup import setup_file_logging
from tradingagents.utils.redaction import redact
from web.history import record_incomplete_task
from web.progress import ProgressTracker
from web.runs import pid_alive, write_json_atomic


def _status_payload(
    run_id: str,
    tracker: ProgressTracker,
    *,
    status: str | None = None,
) -> dict:
    snapshot = tracker.snapshot()
    if status is None:
        if tracker.error:
            status = "error"
        elif tracker.is_complete:
            status = "complete"
        elif tracker.stop_requested:
            status = "stopped"
        else:
            status = "running"
    snapshot.update(
        {
            "run_id": run_id,
            "pid": os.getpid(),
            "parent_pid": os.getppid(),
            "status": status,
            "updated_at": time.time(),
        }
    )
    return snapshot


def _watch_parent(parent_pid: int, stop: threading.Event) -> None:
    while not stop.wait(2.0):
        if parent_pid > 0 and not pid_alive(parent_pid):
            # The Streamlit server is gone; do not leave an orphan worker.
            try:
                os._exit(0)
            except Exception:
                return


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--trade-date", required=True)
    parser.add_argument("--session-id", default="")
    parser.add_argument("--status", required=True)
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()

    status_file = Path(args.status)
    try:
        crash_handle = open(
            status_file.with_name("faulthandler.log"), "a", encoding="utf-8"
        )
        faulthandler.enable(file=crash_handle, all_threads=True)
    except OSError:
        crash_handle = None

    setup_file_logging(
        resolve_paths().home / "logs",
        "tradingagents_web_worker",
    )

    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        write_json_atomic(
            Path(args.status),
            {
                "run_id": args.run_id,
                "pid": os.getpid(),
                "status": "error",
                "error": f"读取运行配置失败: {exc}",
                "updated_at": time.time(),
            },
        )
        return 2

    tracker = ProgressTracker(
        ticker=args.ticker,
        trade_date=args.trade_date,
        session_id=args.session_id,
    )
    tracker.is_running = True
    tracker.mark_stage_active("market")

    stop_writer = threading.Event()
    stop_watchdog = threading.Event()

    def _write_status(status: str | None = None) -> None:
        try:
            write_json_atomic(
                status_file, _status_payload(args.run_id, tracker, status=status)
            )
        except Exception:
            # Status is best-effort; never take down the analysis for it.
            return

    def _writer() -> None:
        while not stop_writer.wait(0.5):
            _write_status()
        _write_status()

    if args.parent_pid > 0:
        threading.Thread(
            target=_watch_parent,
            args=(args.parent_pid, stop_watchdog),
            daemon=True,
            name=f"parent-watch-{args.run_id}",
        ).start()

    writer = threading.Thread(
        target=_writer, daemon=True, name=f"status-writer-{args.run_id}"
    )
    writer.start()

    store = SessionStore()
    summary = store.summary(args.session_id) if args.session_id else None
    if summary is None:
        info = store.create(
            args.ticker,
            args.trade_date,
            analysts=list(
                config.get("selected_analysts") or ANALYST_STAGE_IDS
            ),
            provider=str(config.get("llm_provider", "")),
            quick_model=str(config.get("quick_think_llm", "")),
            deep_model=str(config.get("deep_think_llm", "")),
            depth=int(config.get("max_debate_rounds", 1) or 1),
            config=config,
            session_id=args.session_id or None,
        )
        tracker.session_id = info.id
        session_id = info.id
        next_seq = info.next_seq
    else:
        tracker.session_id = args.session_id
        session_id = args.session_id
        next_seq = int(summary.get("next_seq", 2))

    config["evidence_run_id"] = session_id
    emitter = EventEmitter(session_id, store=store, start_seq=next_seq)

    try:
        from web.runner import _run

        _run(args.ticker, args.trade_date, config, tracker, emitter)
    except Exception as exc:
        message = redact(exc)
        traceback.print_exc()
        record_incomplete_task(
            args.ticker,
            args.trade_date,
            status="error",
            error=message,
            completed_stages=tracker.completed_stages,
        )
        try:
            emitter.emit(EventType.ANALYSIS_FAILED, error=message)
        except Exception:
            pass
        tracker.mark_error(message)
    finally:
        stop_writer.set()
        stop_watchdog.set()
        writer.join(timeout=2)
        _write_status()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
