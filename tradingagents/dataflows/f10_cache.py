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

# Endpoint payloads whose shape must be complete before we cache/trust them.
# A partial success dict (e.g. company_events with only ``events`` and
# ``research_visits``) would otherwise silently hide entire sections for an
# hour and poison every analyst in the same run.
_REQUIRED_LIST_FIELDS = {
    "company_events": (
        "events",
        "executive_changes",
        "shareholder_changes",
        "guarantees",
        "violations",
        "research_visits",
    ),
}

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


def _validate_result(endpoint: str, result: Any) -> str | None:
    """Return an error reason for a malformed success payload, else None.

    Failures (``success=False``) are handled by callers and are never cached.
    Valid success payloads must carry a non-empty dict ``data``; endpoints
    with list sections must include every section key with list values.
    """
    if not isinstance(result, dict):
        return "响应不是 JSON 对象"
    if not result.get("success"):
        return None
    data = result.get("data")
    if not isinstance(data, dict) or not data:
        return "data 缺失或为空"
    required = _REQUIRED_LIST_FIELDS.get(str(endpoint or ""))
    if required:
        missing = [key for key in required if key not in data]
        if missing:
            return f"缺少字段: {', '.join(missing)}"
        bad_types = [key for key in required if not isinstance(data.get(key), list)]
        if bad_types:
            return f"字段类型异常: {', '.join(bad_types)}"
    return None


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
            reason = _validate_result(str(endpoint), result)
            if reason is None and isinstance(result, dict):
                cached = json.loads(json.dumps(result, default=str))
                cached["cache_hit"] = True
                cached["fetched_at"] = payload.get("fetched_at")
                return cached
            logger.warning(
                "Ignoring invalid F10 cache %s: %s", path, reason or "无效 payload"
            )
            # Remove the poisoned cache file so the next request refetches
            # and overwrites it with a validated payload.
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to remove invalid F10 cache %s: %s", path, exc)

        result = loader()
        if not isinstance(result, dict) or not result.get("success"):
            return result if isinstance(result, dict) else {"success": False}
        reason = _validate_result(str(endpoint), result)
        if reason:
            logger.warning(
                "Refusing to cache invalid F10 result for %s: %s", key, reason
            )
            return {"success": False, "error": f"F10 数据校验失败: {reason}"}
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
