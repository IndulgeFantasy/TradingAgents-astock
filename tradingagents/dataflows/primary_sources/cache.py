"""Structured disk cache for primary-source responses.

Official endpoints are network-bound and used by several analysts in one run.
Only validated ``ok`` / ``empty`` payloads are cached; transient failures are
never persisted as an authoritative empty answer.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

CACHE_VERSION = 1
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
    return Path(get_data_cache_dir()) / "primary_sources" / namespace / f"{digest}.json"


def _read(path: Path, ttl_seconds: int) -> Any | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("contract_version") != CACHE_VERSION:
        return None
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return None
    if (datetime.now() - fetched).total_seconds() >= ttl_seconds:
        return None
    value = payload.get("value")
    return value if isinstance(value, dict) else None


def _write(path: Path, namespace: str, key_parts: Any, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path_for(path)
    tmp.write_text(
        json.dumps(
            {
                "contract_version": CACHE_VERSION,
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


def cached_payload(
    namespace: str,
    key_parts: Any,
    ttl_seconds: int,
    loader: Callable[[], dict[str, Any]],
    *,
    refresh: bool = False,
    validator: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    if ttl_seconds <= 0:
        return loader()
    path = _path(namespace, key_parts)
    key = f"{namespace}|{path.name}"
    with _lock_for(key):
        if not refresh:
            cached = _read(path, ttl_seconds)
            if cached is not None and (
                validator is None or validator(cached)
            ):
                return cached
            if path.exists():
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        value = loader()
        if (
            isinstance(value, dict)
            and value.get("status") in ("ok", "empty")
            and (validator is None or validator(value))
        ):
            try:
                _write(path, namespace, key_parts, value)
            except OSError:
                pass
        return value


__all__ = ["CACHE_VERSION", "cached_payload"]
