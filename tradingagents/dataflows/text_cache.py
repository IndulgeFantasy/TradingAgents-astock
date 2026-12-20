"""Small disk cache for rendered text results (news, market context).

The same news window or market snapshot is requested by several analysts in one
run and often again shortly after.  Callers pass an explicit TTL: current-day
news/market data gets minutes, a historical window gets a day.  The cache is
only for rendered strings, never for LLM output.  Writes opportunistically
prune expired entries and enforce file/byte quotas per namespace.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

logger = logging.getLogger(__name__)

TEXT_CACHE_VERSION = 2  # bump when rendered tool semantics change

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.RLock()


def _lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _path(namespace: str, key_parts: Any) -> Path:
    raw = json.dumps(key_parts, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return Path(get_data_cache_dir()) / "text" / namespace / f"{digest}.json"


def _read_payload(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("contract_version") != TEXT_CACHE_VERSION:
        return None
    return payload


def _read(path: Path, ttl_seconds: int) -> str | None:
    payload = _read_payload(path)
    if payload is None:
        return None
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return None
    expires_raw = payload.get("expires_at")
    if expires_raw:
        try:
            expires = datetime.fromisoformat(str(expires_raw))
        except (TypeError, ValueError):
            return None
        if datetime.now() >= expires:
            return None
    elif (datetime.now() - fetched).total_seconds() >= ttl_seconds:
        return None
    value = payload.get("value")
    return str(value) if value is not None else None


def _cache_limits() -> tuple[int, int, float]:
    try:
        max_files = int(os.getenv("TRADINGAGENTS_TEXT_CACHE_MAX_FILES", "1000"))
        max_bytes = int(
            os.getenv("TRADINGAGENTS_TEXT_CACHE_MAX_BYTES", "50000000")
        )
        max_age_days = float(
            os.getenv("TRADINGAGENTS_TEXT_CACHE_MAX_AGE_DAYS", "14")
        )
    except (TypeError, ValueError):
        max_files, max_bytes, max_age_days = 1000, 50_000_000, 14.0
    return max_files, max_bytes, max_age_days


def _is_expired(path: Path, max_age_days: float, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    payload = _read_payload(path)
    if payload is None:
        return True
    expires_raw = payload.get("expires_at")
    if expires_raw:
        try:
            return datetime.fromisoformat(str(expires_raw)) <= now
        except (TypeError, ValueError):
            return True
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return True
    if max_age_days <= 0:
        return False
    return (now - fetched) >= timedelta(days=max_age_days)


def _prune_namespace(directory: Path, keep_path: Path) -> None:
    """Best-effort expired cleanup + file/byte quota for one text namespace."""
    max_files, max_bytes, max_age_days = _cache_limits()
    try:
        entries = []
        for item in directory.glob("*.json"):
            try:
                if item != keep_path and _is_expired(item, max_age_days):
                    item.unlink(missing_ok=True)
                    continue
                entries.append((item.stat().st_mtime, item.stat().st_size, item))
            except OSError:
                continue
        entries.sort(key=lambda row: row[0])
        total = sum(size for _, size, _ in entries)
        count = len(entries)
        for _, size, item in entries:
            if item == keep_path:
                continue
            if (max_files <= 0 or count <= max_files) and (
                max_bytes <= 0 or total <= max_bytes
            ):
                break
            try:
                item.unlink(missing_ok=True)
            except OSError:
                continue
            count -= 1
            total -= size
    except OSError:
        return


def _write(
    path: Path,
    namespace: str,
    key_parts: Any,
    value: str,
    ttl_seconds: int,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path_for(path)
    now = datetime.now()
    tmp.write_text(
        json.dumps(
            {
                "contract_version": TEXT_CACHE_VERSION,
                "namespace": namespace,
                "key": key_parts,
                "fetched_at": now.isoformat(timespec="seconds"),
                "expires_at": (
                    now + timedelta(seconds=max(1, int(ttl_seconds)))
                ).isoformat(timespec="seconds"),
                "value": value,
            },
            ensure_ascii=False,
            default=str,
        ),
        encoding="utf-8",
    )
    replace_with_retry(tmp, path)
    _prune_namespace(path.parent, path)


def cached_text(
    namespace: str,
    key_parts: Any,
    ttl_seconds: int,
    loader: Callable[[], str],
    *,
    refresh: bool = False,
) -> str | None:
    if ttl_seconds <= 0:
        return loader()
    path = _path(namespace, key_parts)
    key = f"{namespace}|{path.name}"
    with _lock_for(key):
        if not refresh:
            cached = _read(path, ttl_seconds)
            if cached is not None:
                return cached
            if path.exists():
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        value = loader()
        if isinstance(value, str) and value.strip():
            # Do not turn a transient error into a cached "answer".
            head = value[:120]
            if not any(
                marker in head
                for marker in (
                    "获取失败",
                    "获取异常",
                    "获取错误",
                    "K线源不可用",
                    "Invalid ticker",
                    "无法获取",
                    "不可用",
                    "Error",
                )
            ):
                _write(path, namespace, key_parts, value, ttl_seconds)
        return value


def text_cache_decorator(
    namespace: str,
    key_func: Callable[..., Any],
    ttl_func: Callable[..., int],
):
    """Cache a text-returning tool under its rendered result."""

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            return cached_text(
                namespace,
                key_func(*args, **kwargs),
                int(ttl_func(*args, **kwargs)),
                lambda: func(*args, **kwargs),
            )

        return wrapper

    return decorator


__all__ = ["TEXT_CACHE_VERSION", "cached_text", "text_cache_decorator"]
