"""Append-only session archive for analysis runs.

The archive is deliberately separate from LangGraph's checkpoint database:
checkpoints answer "where did the graph stop", while a session answers "what
was asked, what was found, what was decided, and what did the model cost".
The format is one JSON event per line, so it can be tailed, replayed, exported
or inspected without importing the application.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tradingagents.config.paths import resolve_paths
from tradingagents.events import EVENT_SCHEMA_VERSION, EventType, utc_now
from tradingagents.utils.file_lock import file_lock
from tradingagents.utils.redaction import redact_obj

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_SAFE_PART_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sessions_dir() -> Path:
    """Directory of the append-only session archives.

    Resolved per call so a caller that sets ``TRADINGAGENTS_SESSIONS_DIR``
    after import still sees it, as before.
    """
    return resolve_paths().sessions


def _safe_part(value: str) -> str:
    cleaned = _SAFE_PART_RE.sub("_", str(value).strip())
    return cleaned.strip("._-") or "untitled"


def _sanitize_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Keep the fields needed to resume; never archive credentials."""
    if not isinstance(config, dict):
        return {}
    keep = (
        "llm_provider",
        "quick_think_llm",
        "deep_think_llm",
        "backend_url",
        "max_debate_rounds",
        "max_risk_discuss_rounds",
        "max_recur_limit",
        "output_language",
        "market_lookback_days",
        "checkpoint_enabled",
        "max_analyst_tool_rounds",
        "analysis_timeout",
        "analysis_reserve_seconds",
        "analysis_token_budget",
        "analysis_cost_budget_usd",
        "report_char_limit",
        "debate_char_limit",
        "decision_char_limit",
        "model_pricing",
        "role_llms",
        "data_vendors",
        "tool_vendors",
    )
    payload = {key: config[key] for key in keep if key in config}
    # A backend URL may embed credentials (https://user:pass@host); redact it.
    return redact_obj(payload)


@dataclass(frozen=True)
class SessionInfo:
    id: str
    path: Path
    ticker: str
    trade_date: str
    created_at: str
    analysts: tuple[str, ...] = ()
    next_seq: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ticker": self.ticker,
            "trade_date": self.trade_date,
            "created_at": self.created_at,
            "analysts": list(self.analysts),
            "path": str(self.path),
        }


class SessionStore:
    """Read and write session JSONL files (``TRADINGAGENTS_SESSIONS_DIR``)."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root).expanduser() if root is not None else sessions_dir()
        self._lock = threading.RLock()

    def path(self, session_id: str) -> Path:
        if not _SESSION_ID_RE.match(session_id):
            raise ValueError(f"invalid session id: {session_id!r}")
        return self.root / f"{session_id}.jsonl"

    def create(
        self,
        ticker: str,
        trade_date: str,
        *,
        analysts: list[str] | tuple[str, ...],
        provider: str = "",
        quick_model: str = "",
        deep_model: str = "",
        depth: int = 1,
        config: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> SessionInfo:
        ticker = str(ticker).strip()
        trade_date = str(trade_date).strip()
        sid = session_id or (
            f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-"
            f"{_safe_part(ticker)}-{uuid.uuid4().hex[:6]}"
        )
        if not _SESSION_ID_RE.match(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        path = self.path(sid)
        if path.exists():
            raise FileExistsError(f"session already exists: {sid}")
        payload = {
            "ticker": ticker,
            "trade_date": trade_date,
            "analysts": list(analysts),
            "provider": provider,
            "quick_model": quick_model,
            "deep_model": deep_model,
            "depth": depth,
            "config": _sanitize_config(config),
        }
        event = {
            "v": EVENT_SCHEMA_VERSION,
            "seq": 1,
            "ts": utc_now(),
            "session": sid,
            "type": EventType.SESSION_STARTED,
            "payload": redact_obj(payload),
        }
        with self._lock:
            with file_lock(path.with_suffix(".lock")):
                if path.exists():
                    raise FileExistsError(f"session already exists: {sid}")
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, ensure_ascii=False) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
        return SessionInfo(
            id=sid,
            path=path,
            ticker=ticker,
            trade_date=trade_date,
            created_at=event["ts"],
            analysts=tuple(analysts),
            next_seq=2,
        )

    def append_event(self, event: dict[str, Any]) -> None:
        session_id = str(event.get("session", ""))
        path = self.path(session_id)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with file_lock(path.with_suffix(".lock")):
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, ensure_ascii=False) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())

    def project_stages(self, session_id: str) -> dict[str, Any]:
        """Return the idempotent stage projection for an existing archive.

        Used by resume paths so already-completed stages are not re-emitted.
        Also tolerates legacy archives that contain duplicate starts/completions.
        """
        from tradingagents.analysis_stages import PIPELINE_STAGES

        events = self.load(session_id)
        completed: set[str] = set()
        started: set[str] = set()
        last_seq = 0
        for event in events:
            if not isinstance(event, dict):
                continue
            try:
                last_seq = max(last_seq, int(event.get("seq") or 0))
            except (TypeError, ValueError):
                pass
            event_type = str(event.get("type") or "")
            payload = event.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            stage_id = str(payload.get("id") or "")
            if not stage_id:
                continue
            if event_type == EventType.STAGE_COMPLETED:
                completed.add(stage_id)
            elif event_type == EventType.STAGE_STARTED:
                started.add(stage_id)
        ordered_completed = [
            stage["id"]
            for stage in PIPELINE_STAGES
            if stage["id"] in completed
        ]
        active = ""
        for stage in PIPELINE_STAGES:
            stage_id = stage["id"]
            if stage_id in completed:
                continue
            if stage_id in started:
                active = stage_id
            break
        return {
            "completed_stages": ordered_completed,
            "active_stage": active,
            "started_stages": [
                stage["id"]
                for stage in PIPELINE_STAGES
                if stage["id"] in started
            ],
            "last_seq": last_seq,
            "event_count": len(events),
        }

    def load(self, session_id: str) -> list[dict[str, Any]]:
        path = self.path(session_id)
        if not path.exists():
            return []
        events: list[dict[str, Any]] = []
        with self._lock:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        return events

    def summary(self, session_id: str) -> dict[str, Any] | None:
        path = self.path(session_id)
        events = self.load(session_id)
        if not events:
            return None
        started = next(
            (e for e in events if e.get("type") == EventType.SESSION_STARTED),
            {},
        )
        payload = started.get("payload") or {}
        last = events[-1]
        last_seq = max(
            (int(event.get("seq") or 0) for event in events if isinstance(event, dict)),
            default=0,
        )
        completed_events = [
            event
            for event in events
            if event.get("type") == EventType.ANALYSIS_COMPLETED
        ]
        has_completed = bool(completed_events)
        completed_at = (
            str(completed_events[-1].get("ts") or "") if completed_events else ""
        )
        last_attempt_status = "running"
        if last.get("type") == EventType.ANALYSIS_COMPLETED:
            last_attempt_status = "completed"
        elif last.get("type") == EventType.ANALYSIS_FAILED:
            last_attempt_status = "failed"
        elif last.get("type") == EventType.ANALYSIS_CANCELLED:
            last_attempt_status = "cancelled"
        # A completed report remains completed even if a later (now forbidden)
        # resume attempt appended a cancelled event to the same archive.
        status = "completed" if has_completed else last_attempt_status
        updated = datetime.fromtimestamp(
            path.stat().st_mtime, tz=timezone.utc
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        return {
            "id": session_id,
            "ticker": payload.get("ticker", ""),
            "trade_date": payload.get("trade_date", ""),
            "analysts": payload.get("analysts", []),
            "provider": payload.get("provider", ""),
            "quick_model": payload.get("quick_model", ""),
            "deep_model": payload.get("deep_model", ""),
            "depth": payload.get("depth", 1),
            "status": status,
            "last_attempt_status": last_attempt_status,
            "has_completed": has_completed,
            "completed_at": completed_at,
            "events": len(events),
            "created_at": started.get("ts", ""),
            "updated_at": updated,
            "path": str(path),
            "next_seq": last_seq + 1,
        }

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        if limit < 1 or not self.root.exists():
            return []
        entries: list[dict[str, Any]] = []
        for path in self.root.glob("*.jsonl"):
            session_id = path.stem
            if not _SESSION_ID_RE.match(session_id):
                continue
            summary = self.summary(session_id)
            if summary:
                entries.append(summary)
        entries.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
        return entries[:limit]

    def latest(
        self,
        *,
        ticker: str | None = None,
        incomplete: bool = False,
    ) -> dict[str, Any] | None:
        for entry in self.list():
            if ticker and str(entry.get("ticker", "")).upper() != ticker.upper():
                continue
            if incomplete and entry.get("status") not in ("running", "failed"):
                continue
            return entry
        return None

    def delete(self, session_id: str) -> bool:
        path = self.path(session_id)
        with self._lock:
            with file_lock(path.with_suffix(".lock")):
                if not path.exists():
                    return False
                path.unlink()
                return True

    def latest_incomplete(self, *, ticker: str | None = None) -> dict[str, Any] | None:
        return self.latest(ticker=ticker, incomplete=True)
