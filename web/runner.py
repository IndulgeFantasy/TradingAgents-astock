"""Subprocess runner for the TradingAgentsGraph pipeline.

Each Web analysis runs in a child process so the Streamlit UI can terminate it
immediately (including blocked LLM/tool calls), survive analysis crashes, and
reattach after a page refresh.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from tradingagents.analysis_stages import (
    ANALYST_REPORT_KEYS,
    ANALYST_STAGE_IDS,
    PIPELINE_STAGES,
)
from tradingagents.events import (
    EventEmitter,
    EventType,
    has_pending_tool_calls,
)
from tradingagents.plan import build_research_plan
from tradingagents.sessions import SessionStore
from web.history import clear_incomplete_task, record_incomplete_task
from web.progress import ProgressTracker
from web.runs import (
    config_path,
    post_cancel_event,
    post_run_event,
    read_json,
    status_path,
    terminate_process_tree,
    write_json_atomic,
)
from web.stock_display import normalize_report_state_mentions, normalize_stock_mentions

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_RUN_LOCK = threading.Lock()
_ACTIVE_HANDLE: "RunHandle | None" = None


_REPORT_KEY_TO_STAGE = {s["report_key"]: s["id"] for s in PIPELINE_STAGES}
_STAGE_BY_ID = {s["id"]: s for s in PIPELINE_STAGES}

_ANALYST_REPORT_KEYS = list(ANALYST_REPORT_KEYS)


def _discard_stopped_run(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
    emitter: EventEmitter | None = None,
) -> None:
    """Clear resumable artifacts for a user-stopped run."""
    from tradingagents.graph.checkpointer import clear_checkpoint

    if emitter is not None:
        emitter.emit(EventType.ANALYSIS_CANCELLED, reason="user stopped")
    clear_incomplete_task(ticker, trade_date)
    clear_checkpoint(config["data_cache_dir"], ticker, trade_date)
    tracker.mark_stopped()


def _strip_think_tags(text: str) -> str:
    """Remove <think>...</think> blocks from LLM output."""
    return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL).strip()


def _detect_completed_stages(
    chunk: dict[str, Any],
    tracker: ProgressTracker,
    *,
    final: bool = False,
) -> list[tuple[str, str]]:
    """Check the streamed chunk for newly completed stages.

    Returns ``(stage_id, report)`` pairs so the caller can archive them as
    events without re-parsing the chunk.  Intermediate assistant turns that
    still carry ``tool_calls`` are skipped unless ``final=True`` drains the
    complete final state.
    """
    if not final and has_pending_tool_calls(chunk):
        return []
    completed: list[tuple[str, str]] = []
    for report_key in _ANALYST_REPORT_KEYS:
        stage_id = _REPORT_KEY_TO_STAGE[report_key]
        content = chunk.get(report_key, "")
        if content and tracker.stage_status(stage_id) != "done":
            report = normalize_stock_mentions(str(content), tracker.ticker, chunk)
            report = _strip_think_tags(report)
            tracker.mark_stage_done(stage_id, report)
            completed.append((stage_id, report))

    dqs = chunk.get("data_quality_summary", "")
    if dqs and tracker.stage_status("quality_gate") != "done":
        report = normalize_stock_mentions(str(dqs), tracker.ticker, chunk)
        tracker.mark_stage_done("quality_gate", report)
        completed.append(("quality_gate", report))

    debate = chunk.get("investment_debate_state")
    if debate and isinstance(debate, dict):
        judge = debate.get("judge_decision", "")
        if judge and tracker.stage_status("debate") != "done":
            report = normalize_stock_mentions(str(judge), tracker.ticker, chunk)
            tracker.mark_stage_done("debate", report)
            completed.append(("debate", report))

    trader_plan = chunk.get("trader_investment_plan", "")
    if trader_plan and tracker.stage_status("trader") != "done":
        report = normalize_stock_mentions(str(trader_plan), tracker.ticker, chunk)
        report = _strip_think_tags(report)
        tracker.mark_stage_done("trader", report)
        completed.append(("trader", report))

    risk = chunk.get("risk_debate_state")
    if risk and isinstance(risk, dict):
        risk_judge = risk.get("judge_decision", "")
        if risk_judge and tracker.stage_status("risk") != "done":
            report = normalize_stock_mentions(str(risk_judge), tracker.ticker, chunk)
            tracker.mark_stage_done("risk", report)
            completed.append(("risk", report))

    final = chunk.get("final_trade_decision", "")
    if final and tracker.stage_status("pm") != "done":
        report = normalize_stock_mentions(str(final), tracker.ticker, chunk)
        report = _strip_think_tags(report)
        tracker.mark_stage_done("pm", report)
        completed.append(("pm", report))

    return completed


def _infer_active_stage(tracker: ProgressTracker) -> None:
    """Set the current_stage to the first non-completed stage."""
    from web.progress import STAGE_IDS
    for sid in STAGE_IDS:
        if tracker.stage_status(sid) == "pending":
            tracker.mark_stage_active(sid)
            return


def _run(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
    emitter: EventEmitter | None = None,
) -> None:
    """Execute the full pipeline in the current thread."""
    from tradingagents.utils.stats_handler import StatsCallbackHandler
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    stats = StatsCallbackHandler(
        provider=str(config.get("llm_provider") or ""),
        model=str(config.get("quick_think_llm") or ""),
    )

    graph = TradingAgentsGraph(
        debug=True,
        config=config,
        callbacks=[stats],
    )

    init_state, args, _ = graph.prepare_graph_run(
        ticker,
        trade_date,
        callbacks=[stats],
    )

    last_chunk: dict[str, Any] = {}

    try:
        def _close_and_discard() -> None:
            try:
                graph.close_graph_run()
            except Exception:
                pass
            try:
                _discard_stopped_run(ticker, trade_date, config, tracker, emitter)
            except Exception:
                traceback.print_exc()

        if tracker.stop_requested:
            _close_and_discard()
            return

        def _emit_completed(completed: list[tuple[str, str]]) -> None:
            for stage_id, report in completed:
                if emitter is not None:
                    stage = _STAGE_BY_ID.get(stage_id, {})
                    emitter.emit(
                        EventType.STAGE_COMPLETED,
                        id=stage_id,
                        name=stage.get("name", stage_id),
                        icon=stage.get("icon", ""),
                        report_key=stage.get("report_key", ""),
                        report=report,
                        chars=len(report),
                    )

        stream = graph.graph.stream(init_state, **args)
        while True:
            tracker.wait_if_paused()
            if tracker.stop_requested:
                _close_and_discard()
                return
            try:
                chunk = next(stream)
            except StopIteration:
                break
            except Exception:
                if tracker.stop_requested:
                    _close_and_discard()
                    return
                raise

            if tracker.stop_requested:
                _close_and_discard()
                return

            last_chunk = chunk
            _emit_completed(_detect_completed_stages(chunk, tracker))
            _infer_active_stage(tracker)
            record_incomplete_task(
                ticker,
                trade_date,
                status="paused" if tracker.is_paused else "running",
                completed_stages=tracker.completed_stages,
            )

            s = stats.get_stats()
            tracker.update_stats(s["llm_calls"], s["tool_calls"], s["tokens_in"], s["tokens_out"])

        if tracker.stop_requested:
            _close_and_discard()
            return

        if not last_chunk:
            raise RuntimeError("分析没有返回任何结果，请清理断点后重试。")

        # Drain stages that only became complete in the final state snapshot
        # (e.g. a stage whose last intermediate chunk still had tool_calls).
        _emit_completed(_detect_completed_stages(last_chunk, tracker, final=True))
        _infer_active_stage(tracker)

        # #55: 报告标的统一显示为「代码+名称」，须在 finalize 落盘前归一化 last_chunk
        normalize_report_state_mentions(last_chunk, ticker)

        signal = graph.finalize_graph_run(ticker, trade_date, last_chunk)
        if tracker.stop_requested:
            _close_and_discard()
            return

        tracker.mark_complete(last_chunk, signal)
        clear_incomplete_task(ticker, trade_date)
        if emitter is not None:
            reports = {
                key: str(last_chunk.get(key, "") or "")
                for key in (
                    "market_report",
                    "sentiment_report",
                    "news_report",
                    "fundamentals_report",
                    "policy_report",
                    "hot_money_report",
                    "lockup_report",
                    "data_quality_summary",
                    "investment_plan",
                    "trader_investment_plan",
                    "final_trade_decision",
                )
            }
            emitter.emit(
                EventType.ANALYSIS_COMPLETED,
                ticker=ticker,
                trade_date=trade_date,
                signal=signal,
                final_trade_decision=reports["final_trade_decision"],
                reports=reports,
                evidence_sources=last_chunk.get("evidence_sources", []),
                missing_data=last_chunk.get("missing_data_tasks", []),
                usage=stats.get_stats(),
                metrics=last_chunk.get("run_metrics", {}),
            )
    finally:
        try:
            graph.close_graph_run()
        except Exception:
            pass


@dataclass
class RunHandle:
    run_id: str
    tracker: ProgressTracker
    process: subprocess.Popen
    status_file: Path
    session_id: str
    data_cache_dir: str
    stopped: bool = False
    on_finished: Callable[["RunHandle"], None] | None = None


def _clear_checkpoint_safely(data_cache_dir: str, ticker: str, trade_date: str) -> None:
    from tradingagents.graph.checkpointer import clear_checkpoint

    if not data_cache_dir:
        return
    for _ in range(3):
        try:
            clear_checkpoint(data_cache_dir, ticker, trade_date)
            return
        except Exception:
            time.sleep(0.2)


def _monitor_run(handle: RunHandle) -> None:
    """Mirror worker status into the parent tracker and finalize the run."""
    global _ACTIVE_HANDLE

    tracker = handle.tracker
    notify_status = ""
    notify_state: dict[str, Any] = {}
    notify_signal = ""
    notify_error = ""
    notify_session = str(handle.session_id or tracker.session_id or "")
    try:
        while True:
            data = read_json(handle.status_file)
            if data and not handle.stopped:
                tracker.apply_snapshot(data)
            code = handle.process.poll()
            if code is not None:
                break
            time.sleep(0.4)

        if not handle.stopped:
            data = read_json(handle.status_file)
            if data:
                tracker.apply_snapshot(data)
            status = str((data or {}).get("status") or "")
            if status == "complete":
                tracker.mark_complete(
                    (data or {}).get("final_state") or tracker.final_state,
                    str((data or {}).get("signal") or tracker.signal),
                )
                notify_status = "completed"
                notify_state = dict(tracker.final_state or {})
                notify_signal = str(tracker.signal or "")
                clear_incomplete_task(tracker.ticker, tracker.trade_date)
            elif status == "error":
                error = str((data or {}).get("error") or "分析进程异常退出")
                tracker.mark_error(error)
                notify_status = "error"
                notify_error = error
            elif status == "stopped":
                tracker.mark_stopped()
                notify_status = "cancelled"
            elif tracker.is_running:
                # No terminal status: the worker died hard (native crash, OOM,
                # killed externally).  Keep the checkpoint so it can be resumed.
                error = f"分析进程异常退出（exit={code}），请从断点继续或重新开始。"
                record_incomplete_task(
                    tracker.ticker,
                    tracker.trade_date,
                    status="error",
                    error=error,
                    completed_stages=tracker.completed_stages,
                )
                tracker.mark_error(error)
                notify_status = "error"
                notify_error = error
                from tradingagents.events import EventType

                post_run_event(
                    handle.session_id or tracker.session_id,
                    EventType.ANALYSIS_FAILED,
                    error=error,
                )
        else:
            notify_status = "cancelled"
    except Exception as exc:
        traceback.print_exc()
        if not handle.stopped:
            tracker.mark_error(f"监控分析进程失败: {exc}")
            notify_status = "error"
            notify_error = f"监控分析进程失败: {exc}"
    finally:
        with _RUN_LOCK:
            if _ACTIVE_HANDLE is handle:
                _ACTIVE_HANDLE = None
        callback = getattr(handle, "on_finished", None)
        if callback is not None:
            try:
                callback(handle)
            except Exception:
                traceback.print_exc()
        if notify_status:
            try:
                from tradingagents.notifications.dispatcher import (
                    notify_analysis_result,
                )

                notify_analysis_result(
                    tracker.ticker,
                    tracker.trade_date,
                    notify_state,
                    signal=notify_signal,
                    status=notify_status,
                    error=notify_error,
                    session_id=notify_session,
                    async_send=True,
                )
            except Exception:
                traceback.print_exc()


def _handle_for(tracker: ProgressTracker | None) -> RunHandle | None:
    with _RUN_LOCK:
        handle = _ACTIVE_HANDLE
    if handle is None:
        return None
    if tracker is None or handle.tracker is tracker:
        return handle
    if (
        handle.tracker.ticker == tracker.ticker
        and handle.tracker.trade_date == tracker.trade_date
    ):
        return handle
    return None


def stop_analysis_run(
    tracker: ProgressTracker | None = None,
    *,
    clean: bool = True,
) -> bool:
    """Terminate the active worker tree and finalize the run.

    Safe to call from the Streamlit thread: the process is killed first, then
    checkpoint cleanup happens, so we never delete SQLite rows underneath a
    live writer.
    """
    global _ACTIVE_HANDLE

    handle = _handle_for(tracker)
    if handle is None:
        if tracker is not None:
            tracker.mark_stopped()
        return False

    handle.stopped = True
    terminate_process_tree(handle.process)
    tracker_to_update = tracker or handle.tracker
    tracker_to_update.mark_stopped()
    try:
        stopped_status = tracker_to_update.snapshot()
        stopped_status.update(
            {
                "run_id": handle.run_id,
                "status": "stopped",
                "updated_at": time.time(),
            }
        )
        write_json_atomic(handle.status_file, stopped_status)
    except Exception:
        pass

    clear_incomplete_task(handle.tracker.ticker, handle.tracker.trade_date)
    if clean:
        _clear_checkpoint_safely(
            handle.data_cache_dir,
            handle.tracker.ticker,
            handle.tracker.trade_date,
        )
    post_cancel_event(
        handle.session_id or handle.tracker.session_id, reason="user stopped"
    )
    with _RUN_LOCK:
        if _ACTIVE_HANDLE is handle:
            _ACTIVE_HANDLE = None
    return True


def get_active_tracker() -> ProgressTracker | None:
    """Return the in-process active run, used to reattach after a page refresh."""
    with _RUN_LOCK:
        handle = _ACTIVE_HANDLE
    if handle is None or handle.stopped:
        return None
    return handle.tracker


def run_analysis_in_thread(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
    session_id: str | None = None,
    on_finished: Callable[[RunHandle], None] | None = None,
) -> RunHandle:
    """Launch one analysis in a child process. Returns its run handle."""
    global _ACTIVE_HANDLE

    store = SessionStore()
    summary = store.summary(session_id) if session_id else None
    if summary and summary.get("has_completed"):
        raise ValueError(
            "已完成会话不能继续运行；请查看报告，或使用“重新分析”创建新会话。"
        )

    tracker.ticker = ticker
    tracker.trade_date = trade_date
    tracker.is_running = True
    tracker.mark_stage_active("market")

    # A refresh can lose the session tracker but leave the registry intact.
    # Stop an existing run before starting another one to avoid two workers
    # writing the same checkpoint DB.
    with _RUN_LOCK:
        previous = _ACTIVE_HANDLE
    if (
        previous is not None
        and not previous.stopped
        and previous.process.poll() is None
    ):
        stop_analysis_run(previous.tracker, clean=True)

    emitter: EventEmitter | None = None
    try:
        if summary:
            analysts = list(summary.get("analysts") or ANALYST_STAGE_IDS)
            tracker.session_id = session_id or ""
            emitter = EventEmitter(
                summary["id"],
                store=store,
                start_seq=int(summary.get("next_seq", 2)),
            )
        else:
            analysts = list(config.get("selected_analysts") or ANALYST_STAGE_IDS)
            info = store.create(
                ticker,
                trade_date,
                analysts=analysts,
                provider=str(config.get("llm_provider", "")),
                quick_model=str(config.get("quick_think_llm", "")),
                deep_model=str(config.get("deep_think_llm", "")),
                depth=int(config.get("max_debate_rounds", 1) or 1),
                config=config,
                session_id=session_id,
            )
            tracker.session_id = info.id
            emitter = EventEmitter(info.id, store=store, start_seq=info.next_seq)
        config["evidence_run_id"] = tracker.session_id
        config["evidence_append"] = bool(session_id)
        plan = build_research_plan(
            ticker=ticker,
            trade_date=trade_date,
            analysts=analysts,
            config=config,
        )
        if emitter is not None:
            emitter.emit(EventType.PLAN_UPDATED, plan=plan)
            emitter.emit(
                EventType.ANALYSIS_STARTED,
                ticker=ticker,
                trade_date=trade_date,
                analysts=analysts,
                provider=str(config.get("llm_provider", "")),
                quick_model=str(config.get("quick_think_llm", "")),
                deep_model=str(config.get("deep_think_llm", "")),
                depth=int(config.get("max_debate_rounds", 1) or 1),
            )
    except Exception:
        traceback.print_exc()

    record_incomplete_task(
        ticker,
        trade_date,
        status="running",
        completed_stages=tracker.completed_stages,
    )

    run_id = uuid.uuid4().hex
    cfg_path = config_path(run_id)
    status_file = status_path(run_id)
    write_json_atomic(cfg_path, config)

    cmd = [
        sys.executable,
        "-m",
        "tradingagents.web_worker",
        "--config",
        str(cfg_path),
        "--ticker",
        ticker,
        "--trade-date",
        trade_date,
        "--session-id",
        tracker.session_id,
        "--status",
        str(status_file),
        "--parent-pid",
        str(os.getpid()),
        "--run-id",
        run_id,
    ]
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        str(_PROJECT_ROOT)
        if not existing_pythonpath
        else str(_PROJECT_ROOT) + os.pathsep + existing_pythonpath
    )
    kwargs: dict[str, Any] = {
        "cwd": str(_PROJECT_ROOT),
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True

    try:
        process = subprocess.Popen(cmd, **kwargs)
    except Exception as exc:
        message = f"启动分析子进程失败: {exc}"
        record_incomplete_task(
            ticker,
            trade_date,
            status="error",
            error=message,
            completed_stages=tracker.completed_stages,
        )
        tracker.mark_error(message)
        if emitter is not None:
            try:
                emitter.emit(EventType.ANALYSIS_FAILED, error=message)
            except Exception:
                pass
        raise RuntimeError(message) from exc

    handle = RunHandle(
        run_id=run_id,
        tracker=tracker,
        process=process,
        status_file=status_file,
        session_id=tracker.session_id,
        data_cache_dir=str(config.get("data_cache_dir") or ""),
        on_finished=on_finished,
    )
    with _RUN_LOCK:
        _ACTIVE_HANDLE = handle

    threading.Thread(
        target=_monitor_run,
        args=(handle,),
        daemon=True,
        name=f"analysis-monitor-{run_id[:8]}",
    ).start()
    return handle



