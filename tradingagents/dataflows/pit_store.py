"""Local point-in-time snapshot store for current-only market data.

Some sources (market overview, industry heatmap, analyst consensus) only expose
a "right now" snapshot.  We persist successful captures keyed by the trade date
so future historical reviews can read the latest snapshot whose date is not
after the analysis date.  Before collection coverage starts, callers must fall
back to an explicit missing-data notice rather than using the current snapshot.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

_PIT_VERSION = 1


def _root(namespace: str) -> Path:
    safe = "".join(ch for ch in str(namespace or "") if ch.isalnum() or ch in ("_", "-"))
    return Path(get_data_cache_dir()) / "pit_snapshots" / (safe or "default")


def _path(namespace: str, day: str) -> Path:
    return _root(namespace) / f"{day}.json"


def _valid_day(value: Any) -> str | None:
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def save_snapshot(
    namespace: str,
    trade_date: str,
    payload: dict[str, Any],
    *,
    source: str = "",
    captured_at: str | None = None,
    status: str = "ok",
) -> Path | None:
    """Persist one snapshot keyed by trade date; best-effort (never raises)."""
    day = _valid_day(trade_date)
    if not day or not isinstance(payload, dict):
        return None
    path = _path(namespace, day)
    record = {
        "version": _PIT_VERSION,
        "namespace": str(namespace),
        "trade_date": day,
        "captured_at": captured_at
        or datetime.now().isoformat(timespec="seconds"),
        "source": str(source or ""),
        "status": str(status or "ok"),
        "payload": payload,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = temp_path_for(path)
        tmp.write_text(
            json.dumps(record, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        replace_with_retry(tmp, path)
        return path
    except OSError:
        return None


def load_snapshot(
    namespace: str,
    curr_date: str,
) -> dict[str, Any] | None:
    """Return the latest snapshot with trade_date <= curr_date, if any."""
    cutoff = _valid_day(curr_date)
    if not cutoff:
        return None
    root = _root(namespace)
    if not root.exists():
        return None
    candidates: list[Path] = []
    for path in root.glob("*.json"):
        day = _valid_day(path.stem)
        if day and day <= cutoff:
            candidates.append(path)
    for path in sorted(candidates, key=lambda item: item.stem, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("version") != _PIT_VERSION:
            continue
        if data.get("namespace") != str(namespace):
            continue
        if str(data.get("trade_date") or "")[:10] != path.stem:
            continue
        if not isinstance(data.get("payload"), dict):
            continue
        return data
    return None


__all__ = ["load_snapshot", "save_snapshot"]
