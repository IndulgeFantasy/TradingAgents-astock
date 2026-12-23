"""Headless analysis runner used by ``tradingagents analyze --json``.

Interactive mode keeps the Rich Live dashboard.  This module is deliberately
UI-free: it emits versioned events, archives the session, and returns an exit
code.  ``--json`` writes only events to stdout; logs go to stderr.
"""

from __future__ import annotations

import datetime as _dt
import sys
import time
from pathlib import Path
from typing import Any

from rich.console import Console

from tradingagents.analysis_stages import ANALYST_STAGE_IDS, PIPELINE_STAGES
from tradingagents.config_validation import has_errors, validate_config
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.events import EventEmitter, EventType, stage_updates
from tradingagents.plan import build_research_plan, format_plan_text
from tradingagents.sessions import SessionInfo, SessionStore
from tradingagents.utils.redaction import redact

console = Console(stderr=False)
error_console = Console(stderr=True)


def parse_analysts(value: str | None) -> list[str]:
    if not value:
        return list(ANALYST_STAGE_IDS)
    requested = [item.strip().lower() for item in value.split(",") if item.strip()]
    unknown = [item for item in requested if item not in ANALYST_STAGE_IDS]
    if unknown:
        raise ValueError(
            f"unknown analyst(s): {', '.join(unknown)}; "
            f"choose from {', '.join(ANALYST_STAGE_IDS)}"
        )
    # Preserve the canonical order, not the user's typing order.
    return [item for item in ANALYST_STAGE_IDS if item in set(requested)]


def build_headless_config(
    *,
    provider: str | None = None,
    model: str | None = None,
    quick_model: str | None = None,
    deep_model: str | None = None,
    depth: int = 1,
    checkpoint: bool = False,
    market_lookback_days: int | None = None,
) -> dict[str, Any]:
    config = DEFAULT_CONFIG.copy()
    if provider:
        config["llm_provider"] = provider.strip().lower()
    if model:
        config["quick_think_llm"] = model
        config["deep_think_llm"] = model
    if quick_model:
        config["quick_think_llm"] = quick_model
    if deep_model:
        config["deep_think_llm"] = deep_model
    config["max_debate_rounds"] = max(1, int(depth))
    config["max_risk_discuss_rounds"] = max(1, int(depth))
    config["checkpoint_enabled"] = bool(checkpoint)
    if market_lookback_days is not None:
        config["market_lookback_days"] = int(market_lookback_days)
    return config


def _resolve_session(
    store: SessionStore,
    *,
    ticker: str | None,
    trade_date: str | None,
    analysts: list[str] | None,
    session_id: str | None,
    resume: str | None,
) -> tuple[SessionInfo, str, str, list[str]]:
    summary = None
    if resume:
        summary = store.summary(resume)
        if summary is None:
            raise ValueError(f"session not found: {resume}")
        session_id = resume
    elif session_id:
        summary = store.summary(session_id)

    resolved_ticker = (ticker or (summary or {}).get("ticker") or "").strip()
    resolved_date = (trade_date or (summary or {}).get("trade_date") or "").strip()
    resolved_analysts = analysts or list((summary or {}).get("analysts") or ANALYST_STAGE_IDS)
    if not resolved_ticker:
        raise ValueError("--ticker is required for a headless run")
    if not resolved_date:
        resolved_date = _dt.date.today().isoformat()
    _dt.date.fromisoformat(resolved_date)

    if summary is not None:
        return (
            SessionInfo(
                id=str(summary["id"]),
                path=Path(summary["path"]),
                ticker=resolved_ticker,
                trade_date=resolved_date,
                created_at=str(summary.get("created_at", "")),
                analysts=tuple(resolved_analysts),
                next_seq=int(summary.get("next_seq", 2)),
            ),
            resolved_ticker,
            resolved_date,
            resolved_analysts,
        )

    return (
        SessionInfo(
            id=session_id or "",
            path=Path(""),
            ticker=resolved_ticker,
            trade_date=resolved_date,
            created_at="",
            analysts=tuple(resolved_analysts),
            next_seq=1,
        ),
        resolved_ticker,
        resolved_date,
        resolved_analysts,
    )


def run_headless(
    *,
    ticker: str | None = None,
    trade_date: str | None = None,
    analysts: str | None = None,
    depth: int = 1,
    provider: str | None = None,
    model: str | None = None,
    quick_model: str | None = None,
    deep_model: str | None = None,
    json_mode: bool = False,
    checkpoint: bool = False,
    session_id: str | None = None,
    resume: str | None = None,
    plan_only: bool = False,
) -> int:
    """Run one analysis without any interactive prompt; return an exit code."""
    started = time.time()
    try:
        selected = parse_analysts(analysts)
        config = build_headless_config(
            provider=provider,
            model=model,
            quick_model=quick_model,
            deep_model=deep_model,
            depth=depth,
            # Resuming an archived session should also resume its LangGraph
            # checkpoint when one exists; a completed/cleared run simply starts
            # fresh under the same session id.
            checkpoint=checkpoint or bool(resume),
        )
    except (TypeError, ValueError) as exc:
        error_console.print(f"[red]{redact(exc)}[/red]")
        return 2

    store = SessionStore()
    try:
        resolved, resolved_ticker, resolved_date, resolved_analysts = _resolve_session(
            store,
            ticker=ticker,
            trade_date=trade_date,
            analysts=selected if analysts else None,
            session_id=session_id,
            resume=resume,
        )
    except (TypeError, ValueError) as exc:
        error_console.print(f"[red]{redact(exc)}[/red]")
        return 2

    plan = build_research_plan(
        ticker=resolved_ticker,
        trade_date=resolved_date,
        analysts=resolved_analysts,
        config=config,
    )
    if plan_only:
        if json_mode:
            emitter = EventEmitter(
                "plan",
                stream=sys.stdout,
                stream_ensure_ascii=True,
            )
            emitter.emit(EventType.PLAN_UPDATED, plan=plan)
        else:
            console.print(format_plan_text(plan))
        return 0

    resumed_existing = bool(
        resolved.id and resolved.path and resolved.path.exists()
    )
    if resumed_existing:
        # Resuming an existing archive: keep its events and continue at next_seq.
        pass
    elif resolved.id:
        resolved = store.create(
            resolved_ticker,
            resolved_date,
            analysts=resolved_analysts,
            provider=config["llm_provider"],
            quick_model=config["quick_think_llm"],
            deep_model=config["deep_think_llm"],
            depth=depth,
            config=config,
            session_id=resolved.id,
        )
    else:
        resolved = store.create(
            resolved_ticker,
            resolved_date,
            analysts=resolved_analysts,
            provider=config["llm_provider"],
            quick_model=config["quick_think_llm"],
            deep_model=config["deep_think_llm"],
            depth=depth,
            config=config,
        )

    stage_projection = (
        store.project_stages(resolved.id)
        if resumed_existing
        else {
            "completed_stages": [],
            "active_stage": "",
            "last_seq": 0,
        }
    )
    emitter = EventEmitter(
        resolved.id,
        store=store,
        stream=sys.stdout if json_mode else None,
        start_seq=resolved.next_seq,
        stream_ensure_ascii=json_mode,
    )
    config["evidence_run_id"] = resolved.id
    config["evidence_append"] = bool(resume or session_id)
    if resumed_existing:
        emitter.emit(
            EventType.ANALYSIS_RESUMED,
            ticker=resolved_ticker,
            trade_date=resolved_date,
            analysts=resolved_analysts,
            provider=config["llm_provider"],
            quick_model=config["quick_think_llm"],
            deep_model=config["deep_think_llm"],
            depth=depth,
            session=resolved.id,
            resume_from_seq=stage_projection.get("last_seq", 0),
            completed_stages=stage_projection.get("completed_stages", []),
            active_stage=stage_projection.get("active_stage", ""),
        )
    else:
        emitter.emit(EventType.PLAN_UPDATED, plan=plan)
        emitter.emit(
            EventType.ANALYSIS_STARTED,
            ticker=resolved_ticker,
            trade_date=resolved_date,
            analysts=resolved_analysts,
            provider=config["llm_provider"],
            quick_model=config["quick_think_llm"],
            deep_model=config["deep_think_llm"],
            depth=depth,
            session=resolved.id,
        )

    issues = validate_config(config)
    if issues:
        for issue in issues:
            log = error_console.print if issue.severity == "error" else console.print
            log(f"[{issue.severity}] {issue.field}: {issue.message}")
        if has_errors(issues):
            emitter.emit(
                EventType.ANALYSIS_FAILED,
                error="invalid configuration",
                issues=[issue.to_dict() for issue in issues],
            )
            return 2

    from tradingagents.utils.stats_handler import StatsCallbackHandler
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    stats = StatsCallbackHandler(
        provider=str(config.get("llm_provider") or ""),
        model=str(config.get("quick_think_llm") or ""),
    )
    graph = None
    seen_stages: set[str] = set(stage_projection.get("completed_stages", []))
    active_stage = str(stage_projection.get("active_stage") or "")
    announced: set[str] = set(seen_stages)
    if active_stage:
        announced.add(active_stage)
    usage_snapshot = (0, 0, 0, 0)

    def announce_next_stage() -> None:
        nonlocal active_stage
        if active_stage and active_stage not in seen_stages:
            return
        active_stage = ""
        for stage in PIPELINE_STAGES:
            if stage["id"] in seen_stages:
                continue
            active_stage = stage["id"]
            announced.add(stage["id"])
            emitter.emit(
                EventType.STAGE_STARTED,
                id=stage["id"],
                name=stage["name"],
                icon=stage["icon"],
            )
            return

    try:
        graph = TradingAgentsGraph(
            resolved_analysts,
            config=config,
            debug=False,
            callbacks=[stats],
        )
        init_state, args, _ = graph.prepare_graph_run(
            resolved_ticker,
            resolved_date,
            callbacks=[stats],
        )

        # Emit the first pending stage; subsequent stages are announced only
        # after the previous stage actually completes.
        announce_next_stage()

        def _advance_completed(events: list[dict[str, Any]]) -> None:
            nonlocal active_stage
            for _event in events:
                if active_stage and active_stage in seen_stages:
                    active_stage = ""
                announce_next_stage()

        trace: list[dict[str, Any]] = []
        for chunk in graph.graph.stream(init_state, **args):
            trace.append(chunk)
            updates = emitter.emit_stage_updates(chunk, seen_stages)
            if updates:
                _advance_completed(updates)

            current = stats.get_stats()
            snapshot = (
                current["llm_calls"],
                current["tool_calls"],
                current["tokens_in"],
                current["tokens_out"],
            )
            if snapshot != usage_snapshot:
                usage_snapshot = snapshot
                emitter.emit(EventType.LLM_USAGE, **current)

        if not trace:
            raise RuntimeError("analysis produced no streamed state")

        final_state = trace[-1]
        # Drain stages that only became complete in the final snapshot so a
        # skipped intermediate tool-call chunk never leaves a missing event.
        final_updates = emitter.emit_stage_updates(
            final_state, seen_stages, final=True
        )
        if final_updates:
            _advance_completed(final_updates)
        signal = graph.finalize_graph_run(resolved_ticker, resolved_date, final_state)
        reports = {
            stage["report_key"]: str(final_state.get(stage["report_key"], "") or "")
            for stage in PIPELINE_STAGES
            if stage["id"] not in ("debate", "risk")
        }
        reports["investment_plan"] = str(final_state.get("investment_plan", "") or "")
        reports["final_trade_decision"] = str(
            final_state.get("final_trade_decision", "") or ""
        )
        emitter.emit(
            EventType.ANALYSIS_COMPLETED,
            ticker=resolved_ticker,
            trade_date=resolved_date,
            signal=signal,
            final_trade_decision=reports["final_trade_decision"],
            reports=reports,
            evidence_sources=final_state.get("evidence_sources", []),
            missing_data=final_state.get("missing_data_tasks", []),
            usage=stats.get_stats(),
            metrics=final_state.get("run_metrics", {}),
            duration_ms=int((time.time() - started) * 1000),
            session=resolved.id,
        )
        try:
            from tradingagents.notifications.dispatcher import (
                notify_analysis_result,
            )

            notify_analysis_result(
                resolved_ticker,
                resolved_date,
                final_state,
                signal=signal,
                status="completed",
                session_id=resolved.id,
            )
        except Exception:
            pass
        if not json_mode:
            console.print(
                f"[bold green]Analysis complete[/bold green] "
                f"{resolved_ticker} {resolved_date} -> {signal}"
            )
            console.print(f"[dim]session: {resolved.id}[/dim]")
        return 0
    except KeyboardInterrupt:
        emitter.emit(EventType.ANALYSIS_CANCELLED, reason="keyboard interrupt")
        return 130
    except Exception as exc:  # noqa: BLE001 - reported as one failed run
        message = redact(exc)
        emitter.emit(EventType.ANALYSIS_FAILED, error=message)
        error_console.print(f"[red]analysis failed: {message}[/red]")
        try:
            ticker_value = locals().get("resolved_ticker")
            date_value = locals().get("resolved_date")
            if ticker_value and date_value:
                from tradingagents.notifications.dispatcher import (
                    notify_analysis_result,
                )

                notify_analysis_result(
                    ticker_value,
                    date_value,
                    None,
                    status="error",
                    error=message,
                    session_id=locals().get("resolved").id if locals().get("resolved") else "",
                )
        except Exception:
            pass
        return 1
    finally:
        if graph is not None:
            try:
                graph.close_graph_run()
            except Exception:
                pass
