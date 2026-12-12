"""Small disk cache for rendered text results (news, market context).

The same news window or market snapshot is requested by several analysts in one
run and often again shortly after.  Callers pass an explicit TTL: current-day
news/market data gets minutes, a historical window gets a day.  The cache is
only for rendered strings, never for LLM output.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

logger = logging.getLogger(__name__)

TEXT_CACHE_VERSION = 1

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


def _read(path: Path, ttl_seconds: int) -> str | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("contract_version") != TEXT_CACHE_VERSION:
        return None
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return None
    if (datetime.now() - fetched).total_seconds() >= ttl_seconds:
        return None
    value = payload.get("value")
    return str(value) if value is not None else None


def _write(path: Path, namespace: str, key_parts: Any, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path_for(path)
    tmp.write_text(
        json.dumps(
            {
                "contract_version": TEXT_CACHE_VERSION,
                "namespace": namespace,
                "key": key_parts,
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "value": value,
            },
            ensure_ascii=False,
            default=str,
        ),
        encoding="utf-8",
    )
    replace_with_retry(tmp, path)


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
                _write(path, namespace, key_parts, value)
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
