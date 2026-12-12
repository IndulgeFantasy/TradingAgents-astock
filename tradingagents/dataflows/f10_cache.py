"""Application-level cache for 同花顺F10 snapshots.

Each F10 tool used to open its own page; several analysts ask for the same
company on the same day.  The playwright service already caches responses, but
that cache is per endpoint and per request.  This cache is per
``(endpoint, code, fetch_day)`` at the data layer, so a run's fundamentals /
hot-money / lockup analysts share one result.

The cached value is a current snapshot: callers must still filter it by
``curr_date`` (or omit it for a historical analysis).  The metadata marks it as
``as_of=<fetch day>`` and ``cache_hit`` so the rendered line does not pretend
the snapshot was fetched now.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.dataflows.utils import safe_ticker_component
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

logger = logging.getLogger(__name__)

F10_CACHE_VERSION = 1
F10_CACHE_TTL_SECONDS = 3_600

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.RLock()


def _lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _path(endpoint: str, code: str, fetch_day: str) -> Path:
    return (
        Path(get_data_cache_dir())
        / "f10"
        / endpoint
        / f"{safe_ticker_component(code)}-{fetch_day}.json"
    )


def _read(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path_for(path)
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    replace_with_retry(tmp, path)


def _fresh(payload: dict[str, Any]) -> bool:
    if payload.get("contract_version") != F10_CACHE_VERSION:
        return False
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return False
    return (datetime.now() - fetched).total_seconds() < F10_CACHE_TTL_SECONDS


def cached_f10(
    endpoint: str,
    code: str,
    loader: Callable[[], dict[str, Any]],
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    """Return a cached F10 result, or fetch and cache a successful one."""
    code = str(code or "").strip()
    fetch_day = date.today().isoformat()
    path = _path(str(endpoint), code, fetch_day)
    key = f"{endpoint}|{code}|{fetch_day}"

    with _lock_for(key):
        payload = None if refresh else _read(path)
        if payload and _fresh(payload):
            result = payload.get("payload")
            if isinstance(result, dict):
                cached = json.loads(json.dumps(result, default=str))
                cached["cache_hit"] = True
                cached["fetched_at"] = payload.get("fetched_at")
                return cached

        result = loader()
        if not isinstance(result, dict) or not result.get("success"):
            return result if isinstance(result, dict) else {"success": False}
        _write(
            path,
            {
                "contract_version": F10_CACHE_VERSION,
                "endpoint": endpoint,
                "code": code,
                "source": result.get("source") or "同花顺F10",
                "as_of": fetch_day,
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "payload": result,
            },
        )
        return result


def clear_cache() -> None:
    """Test/utility hook; the disk files are left for the next inspection."""
    with _LOCKS_GUARD:
        _LOCKS.clear()


__all__ = ["F10_CACHE_VERSION", "cached_f10", "clear_cache"]
