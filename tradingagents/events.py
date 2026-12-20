"""Versioned JSON event protocol for analysis runs.

The CLI ``--json`` mode, the Web runner and session archives all consume the
same events.  Keeping the envelope here means a client can ignore event types
it does not know without breaking, and a session file can be replayed later.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from typing import Any, TextIO

from tradingagents.analysis_stages import PIPELINE_STAGES
from tradingagents.utils.redaction import redact_obj

EVENT_SCHEMA_VERSION = 1


class EventType:
    """Event names.  Additive changes do not bump the schema version."""

    SESSION_STARTED = "session.started"
    PLAN_UPDATED = "plan.updated"
    ANALYSIS_STARTED = "analysis.started"
    ANALYSIS_RESUMED = "analysis.resumed"
    STAGE_STARTED = "stage.started"
    STAGE_COMPLETED = "stage.completed"
    REPORT_UPDATED = "report.updated"
    LLM_USAGE = "llm.usage"
    ANALYSIS_COMPLETED = "analysis.completed"
    ANALYSIS_FAILED = "analysis.failed"
    ANALYSIS_CANCELLED = "analysis.cancelled"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _report_for_stage(stage: dict[str, str], chunk: dict[str, Any]) -> str:
    stage_id = stage["id"]
    if stage_id == "debate":
        debate = chunk.get("investment_debate_state")
        if isinstance(debate, dict):
            judge = debate.get("judge_decision", "")
            if judge:
                return str(judge)
        return str(chunk.get("investment_plan", "") or "")
    if stage_id == "risk":
        risk = chunk.get("risk_debate_state")
        if isinstance(risk, dict):
            return str(risk.get("judge_decision", "") or "")
        return ""
    return str(chunk.get(stage["report_key"], "") or "")


def has_pending_tool_calls(chunk: dict[str, Any]) -> bool:
    """True when the latest streamed message is an assistant tool-call turn."""
    messages = chunk.get("messages") if isinstance(chunk, dict) else None
    if not messages:
        return False
    last = messages[-1] if isinstance(messages, (list, tuple)) else messages
    if isinstance(last, dict):
        tool_calls = last.get("tool_calls")
    else:
        tool_calls = getattr(last, "tool_calls", None)
    return bool(tool_calls)


def stage_updates(
    chunk: dict[str, Any],
    seen: set[str],
    *,
    final: bool = False,
) -> list[dict[str, str]]:
    """Return the pipeline stages that just produced a non-empty report.

    ``seen`` is mutated so callers can call this on every streamed chunk
    without emitting duplicate ``stage.completed`` events.  Intermediate
    assistant turns that still request tools are ignored unless ``final`` is
    set (the end-of-run drain from the complete final state).
    """
    if not final and has_pending_tool_calls(chunk):
        return []
    updates: list[dict[str, str]] = []
    for stage in PIPELINE_STAGES:
        stage_id = stage["id"]
        if stage_id in seen:
            continue
        report = _report_for_stage(stage, chunk)
        if not report.strip():
            continue
        seen.add(stage_id)
        updates.append(
            {
                "id": stage_id,
                "name": stage["name"],
                "icon": stage["icon"],
                "report_key": stage["report_key"],
                "report": report,
            }
        )
    return updates


class EventEmitter:
    """Write redacted, sequence-numbered events to a session and/or a stream."""

    def __init__(
        self,
        session_id: str,
        *,
        store: Any | None = None,
        stream: TextIO | None = None,
        redact: bool = True,
        start_seq: int = 0,
        stream_ensure_ascii: bool = False,
    ) -> None:
        self.session_id = session_id
        self.store = store
        self.stream = stream
        self.redact = redact
        self.stream_ensure_ascii = stream_ensure_ascii
        self._seq = max(0, int(start_seq) - 1)
        self._lock = threading.Lock()

    def _event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        return {
            "v": EVENT_SCHEMA_VERSION,
            "seq": self._seq,
            "ts": utc_now(),
            "session": self.session_id,
            "type": event_type,
            "payload": redact_obj(payload) if self.redact else payload,
        }

    def emit(self, event_type: str, **payload: Any) -> dict[str, Any]:
        with self._lock:
            event = self._event(event_type, payload)
            if self.store is not None:
                self.store.append_event(event)
            if self.stream is not None:
                self.stream.write(
                    json.dumps(
                        event,
                        ensure_ascii=self.stream_ensure_ascii,
                    )
                    + "\n"
                )
                self.stream.flush()
            return event

    def emit_stage_updates(
        self,
        chunk: dict[str, Any],
        seen: set[str],
        *,
        final: bool = False,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for update in stage_updates(chunk, seen, final=final):
            report = update.pop("report")
            events.append(
                self.emit(
                    EventType.STAGE_COMPLETED,
                    **update,
                    chars=len(report),
                    report=report,
                )
            )
        return events


def stdout_emitter(session_id: str, *, store: Any | None = None) -> EventEmitter:
    """An emitter for ``--json``: events are the only thing written to stdout."""
    return EventEmitter(
        session_id,
        store=store,
        stream=sys.stdout,
        stream_ensure_ascii=True,
    )


class NullEmitter(EventEmitter):
    """An emitter that discards events; useful for tests and optional paths."""

    def __init__(self) -> None:
        super().__init__("null")

    def emit(self, event_type: str, **payload: Any) -> dict[str, Any]:
        return {
            "v": EVENT_SCHEMA_VERSION,
            "seq": 0,
            "ts": utc_now(),
            "session": self.session_id,
            "type": event_type,
            "payload": payload,
        }
