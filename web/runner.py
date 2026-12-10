"""Background thread runner for TradingAgentsGraph pipeline."""

from __future__ import annotations

import re
import threading
import traceback
from typing import Any

from tradingagents.analysis_stages import (
    ANALYST_REPORT_KEYS,
    ANALYST_STAGE_IDS,
    PIPELINE_STAGES,
)
from tradingagents.events import EventEmitter, EventType
from tradingagents.plan import build_research_plan
from tradingagents.sessions import SessionStore
from tradingagents.utils.redaction import redact
from web.history import clear_incomplete_task, record_incomplete_task
from web.progress import ProgressTracker
from web.stock_display import normalize_report_state_mentions, normalize_stock_mentions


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
) -> list[tuple[str, str]]:
    """Check the streamed chunk for newly completed stages.

    Returns ``(stage_id, report)`` pairs so the caller can archive them as
    events without re-parsing the chunk.
    """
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

    stats = StatsCallbackHandler()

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
            for stage_id, report in _detect_completed_stages(chunk, tracker):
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


def run_analysis_in_thread(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
    session_id: str | None = None,
) -> threading.Thread:
    """Launch the pipeline in a daemon thread. Returns the thread handle."""
    tracker.ticker = ticker
    tracker.trade_date = trade_date
    tracker.is_running = True
    tracker.mark_stage_active("market")

    emitter: EventEmitter | None = None
    try:
        store = SessionStore()
        summary = store.summary(session_id) if session_id else None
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

    def _target() -> None:
        try:
            _run(ticker, trade_date, config, tracker, emitter)
        except Exception as exc:
            if tracker.stop_requested:
                try:
                    _discard_stopped_run(ticker, trade_date, config, tracker, emitter)
                except Exception:
                    traceback.print_exc()
                return
            traceback.print_exc()
            message = redact(exc)
            record_incomplete_task(
                ticker,
                trade_date,
                status="error",
                error=message,
                completed_stages=tracker.completed_stages,
            )
            if emitter is not None:
                emitter.emit(EventType.ANALYSIS_FAILED, error=message)
            tracker.mark_error(message)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    return t
