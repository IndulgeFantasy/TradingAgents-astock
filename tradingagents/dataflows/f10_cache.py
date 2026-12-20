"""Application-level SQLite cache for 同花顺F10 snapshots.

Each F10 tool used to open its own page; several analysts ask for the same
company on the same day.  This cache is per ``(endpoint, code, fetch_day)`` at
the data layer, so a run's fundamentals / hot-money / lockup analysts share one
result.  Old JSON files are read lazily and migrated into the ephemeral SQLite
store.  Expired snapshots and over-quota endpoint rows are pruned on write.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows import cache_store
from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.dataflows.utils import safe_ticker_component

logger = logging.getLogger(__name__)

F10_CACHE_VERSION = 1
F10_CACHE_TTL_SECONDS = 3_600
CACHE_KIND = "f10"

# Endpoint payloads whose shape must be complete before we cache/trust them.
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
    """Legacy JSON cache path (read-only migration fallback)."""
    return (
        Path(get_data_cache_dir())
        / "f10"
        / endpoint
        / f"{safe_ticker_component(code)}-{fetch_day}.json"
    )


def _limits() -> tuple[int, int, float]:
    try:
        max_files = int(os.getenv("TRADINGAGENTS_F10_CACHE_MAX_FILES", "500"))
        max_bytes = int(
            os.getenv("TRADINGAGENTS_F10_CACHE_MAX_BYTES", "50000000")
        )
        max_age_days = float(
            os.getenv("TRADINGAGENTS_F10_CACHE_MAX_AGE_DAYS", "7")
        )
    except (TypeError, ValueError):
        max_files, max_bytes, max_age_days = 500, 50_000_000, 7.0
    return max_files, max_bytes, max(0.0, max_age_days) * 86_400.0


def _validate_result(endpoint: str, result: Any) -> str | None:
    """Return an error reason for a malformed success payload, else None."""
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


def _fresh_legacy(payload: dict[str, Any]) -> bool:
    if payload.get("contract_version") != F10_CACHE_VERSION:
        return False
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return False
    return (datetime.now() - fetched).total_seconds() < F10_CACHE_TTL_SECONDS


def _legacy_payload(endpoint: str, code: str, fetch_day: str) -> dict[str, Any] | None:
    path = _path(endpoint, code, fetch_day)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_sqlite(
    endpoint: str, code: str, fetch_day: str, cache_dir: str | Path
) -> dict[str, Any] | None:
    hit = cache_store.cache_get(
        cache_dir,
        CACHE_KIND,
        endpoint,
        [code, fetch_day],
        version=F10_CACHE_VERSION,
        ttl_seconds=F10_CACHE_TTL_SECONDS,
    )
    if hit is None or not isinstance(hit.value, dict):
        return None
    envelope = hit.value
    result = envelope.get("payload")
    if _validate_result(endpoint, result) is not None:
        cache_store.cache_delete(
            cache_dir, CACHE_KIND, endpoint, [code, fetch_day]
        )
        return None
    if not isinstance(result, dict):
        return None
    cached = json.loads(json.dumps(result, default=str))
    cached["cache_hit"] = True
    cached["fetched_at"] = hit.fetched_at_iso
    return cached


def _migrate_legacy(
    endpoint: str,
    code: str,
    fetch_day: str,
    cache_dir: str | Path,
) -> dict[str, Any] | None:
    path = _path(endpoint, code, fetch_day)
    payload = _legacy_payload(endpoint, code, fetch_day)
    if payload is None:
        return None
    if not _fresh_legacy(payload):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    result = payload.get("payload")
    reason = _validate_result(endpoint, result)
    if reason is not None or not isinstance(result, dict):
        logger.warning(
            "Ignoring invalid legacy F10 cache %s: %s", path, reason or "无效 payload"
        )
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    try:
        fetched_ts = datetime.fromisoformat(
            str(payload.get("fetched_at"))
        ).timestamp()
        cache_store.cache_put(
            cache_dir,
            CACHE_KIND,
            endpoint,
            [code, fetch_day],
            {
                "source": payload.get("source") or "同花顺F10",
                "as_of": payload.get("as_of") or fetch_day,
                "payload": result,
            },
            version=F10_CACHE_VERSION,
            ttl_seconds=F10_CACHE_TTL_SECONDS,
            fetched_at=fetched_ts,
        )
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    except Exception:
        pass
    cached = json.loads(json.dumps(result, default=str))
    cached["cache_hit"] = True
    cached["fetched_at"] = str(payload.get("fetched_at") or "")
    return cached


def migrate_legacy_cache(cache_dir: str | Path | None = None) -> int:
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    base = root / "f10"
    if not base.exists():
        return 0
    migrated = 0
    now = datetime.now().timestamp()
    for path in base.glob("*/*.json"):
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if not isinstance(payload, dict) or payload.get("contract_version") != F10_CACHE_VERSION:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        endpoint = str(payload.get("endpoint") or path.parent.name)
        code = str(payload.get("code") or "")
        as_of = str(payload.get("as_of") or "")
        result = payload.get("payload")
        if not code or not as_of or _validate_result(endpoint, result) is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        try:
            fetched = datetime.fromisoformat(str(payload.get("fetched_at"))).timestamp()
        except (TypeError, ValueError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if now - fetched >= F10_CACHE_TTL_SECONDS:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        try:
            cache_store.cache_put(
                root,
                CACHE_KIND,
                endpoint,
                [code, as_of],
                {
                    "source": payload.get("source") or "同花顺F10",
                    "as_of": as_of,
                    "payload": result,
                },
                version=F10_CACHE_VERSION,
                ttl_seconds=F10_CACHE_TTL_SECONDS,
                fetched_at=fetched,
            )
            path.unlink(missing_ok=True)
            migrated += 1
        except Exception:
            continue
    return migrated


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
    cache_dir = get_data_cache_dir()
    max_files, max_bytes, max_age = _limits()
    key = f"{endpoint}|{code}|{fetch_day}"

    with _lock_for(key):
        cached = None if refresh else _read_sqlite(endpoint, code, fetch_day, cache_dir)
        if cached is not None:
            return cached
        if not refresh:
            migrated = _migrate_legacy(endpoint, code, fetch_day, cache_dir)
            if migrated is not None:
                return migrated

        result = loader()
        if not isinstance(result, dict) or not result.get("success"):
            return result if isinstance(result, dict) else {"success": False}
        reason = _validate_result(str(endpoint), result)
        if reason:
            logger.warning(
                "Refusing to cache invalid F10 result for %s: %s", key, reason
            )
            return {"success": False, "error": f"F10 数据校验失败: {reason}"}
        try:
            cache_store.cache_put(
                cache_dir,
                CACHE_KIND,
                str(endpoint),
                [code, fetch_day],
                {
                    "source": result.get("source") or "同花顺F10",
                    "as_of": fetch_day,
                    "payload": result,
                },
                version=F10_CACHE_VERSION,
                ttl_seconds=F10_CACHE_TTL_SECONDS,
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age,
            )
        except Exception:
            pass
        return result


def clear_cache() -> None:
    """Test/utility hook; the disk files are left for the next inspection."""
    with _LOCKS_GUARD:
        _LOCKS.clear()


__all__ = [
    "F10_CACHE_VERSION",
    "cached_f10",
    "clear_cache",
    "migrate_legacy_cache",
]
