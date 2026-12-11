"""In-memory tool-result memoization for one analysis run.

A single run has several analysts; the same ``get_market_context``,
``get_company_events`` or ``get_stock_holder`` call is often made two or three
times with identical arguments.  Re-running the tool spends a page load or an
HTTP request and produces another large block of evidence text.

This cache is deliberately *not* persisted: live data must not cross run
boundaries.  It lives only for the run's ``evidence_run_id`` (or ticker/date
when that id is empty) and is cleared when the graph closes.
"""

from __future__ import annotations

import json
import threading
from typing import Any

_LOCK = threading.RLock()
_CACHE: dict[tuple[str, str, str], tuple[str, Any]] = {}
_STATS: dict[str, dict[str, int]] = {}
_MAX_ENTRIES_PER_SCOPE = 256


def scope_for(ticker: str, trade_date: str, run_id: str = "") -> str:
    """The isolation key shared by the tool wrapper and run cleanup."""
    run_id = str(run_id or "").strip()
    if run_id:
        return run_id
    return f"{str(ticker or '').strip().upper()}|{str(trade_date or '')[:10]}"


def _key(scope: str, tool_name: str, args: Any) -> tuple[str, str, str]:
    payload = json.dumps(
        args if isinstance(args, dict) else {"value": args},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return str(scope), str(tool_name), payload


def get(scope: str, tool_name: str, args: Any) -> tuple[str, Any] | None:
    key = _key(scope, tool_name, args)
    with _LOCK:
        entry = _CACHE.get(key)
        stats = _STATS.setdefault(scope, {"hits": 0, "misses": 0, "entries": 0})
        if entry is None:
            stats["misses"] += 1
        else:
            stats["hits"] += 1
        return entry


def set(
    scope: str,
    tool_name: str,
    args: Any,
    content: Any,
    artifact: Any = None,
) -> None:
    key = _key(scope, tool_name, args)
    with _LOCK:
        bucket = [item for item in _CACHE if item[0] == scope]
        if len(bucket) >= _MAX_ENTRIES_PER_SCOPE:
            # Drop the oldest entry in this run; insertion order is stable.
            _CACHE.pop(bucket[0], None)
        _CACHE[key] = (str(content or ""), artifact)
        stats = _STATS.setdefault(scope, {"hits": 0, "misses": 0, "entries": 0})
        stats["entries"] = sum(1 for item in _CACHE if item[0] == scope)


def clear(scope: str) -> None:
    scope = str(scope or "")
    with _LOCK:
        for key in [item for item in _CACHE if item[0] == scope]:
            _CACHE.pop(key, None)
        _STATS.pop(scope, None)


def stats(scope: str) -> dict[str, int]:
    with _LOCK:
        return dict(_STATS.get(str(scope or ""), {"hits": 0, "misses": 0, "entries": 0}))


__all__ = ["clear", "get", "scope_for", "set", "stats"]
