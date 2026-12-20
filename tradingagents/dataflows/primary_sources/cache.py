"""Structured disk cache for primary-source responses.

Official endpoints are network-bound and used by several analysts in one run.
Only validated ``ok`` / ``empty`` payloads are cached; transient failures are
never persisted as an authoritative empty answer.  Large values (such as
multi-page PDF text) are stored gzip+base64 inside the JSON envelope; the
envelope keeps expiry metadata readable so cleanup never decompresses payloads.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

CACHE_VERSION = 1
_COMPRESS_MIN_BYTES = 4096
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


def _read_json(path: Path) -> Any | None:
    """Read the plain JSON cache envelope (large values are gzip+base64 inside)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _read(path: Path, ttl_seconds: int) -> Any | None:
    payload = _read_json(path)
    if payload is None:
        return None
    if not isinstance(payload, dict) or payload.get("contract_version") != CACHE_VERSION:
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
    if payload.get("value_encoding") == "gzip":
        try:
            decoded = gzip.decompress(base64.b64decode(str(value or "")))
            value = json.loads(decoded.decode("utf-8"))
        except (
            OSError,
            EOFError,
            ValueError,
            TypeError,
            UnicodeDecodeError,
            binascii.Error,
        ):
            return None
    return value if isinstance(value, dict) else None


def _is_expired(path: Path) -> bool:
    payload = _read_json(path)
    if not isinstance(payload, dict):
        return True
    raw = payload.get("expires_at")
    if not raw:
        return False
    try:
        return datetime.fromisoformat(str(raw)) <= datetime.now()
    except (TypeError, ValueError):
        return True


def _prune_namespace(directory: Path, keep_path: Path) -> None:
    """Best-effort expired cleanup + cap for one cache namespace."""
    try:
        max_files = int(os.getenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_FILES", "500"))
        max_bytes = int(
            os.getenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_BYTES", "200000000")
        )
    except (TypeError, ValueError):
        max_files, max_bytes = 500, 200_000_000
    try:
        entries = []
        for item in directory.glob("*.json"):
            try:
                if item != keep_path and _is_expired(item):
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
    value: dict[str, Any],
    *,
    expires_at: str = "",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path_for(path)
    value_json = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
    payload = {
        "contract_version": CACHE_VERSION,
        "namespace": namespace,
        "key": key_parts,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }
    if expires_at:
        payload["expires_at"] = expires_at
    if len(value_json) >= _COMPRESS_MIN_BYTES:
        compressed = gzip.compress(value_json, compresslevel=6)
        if len(compressed) < len(value_json):
            payload["value_encoding"] = "gzip"
            payload["value"] = base64.b64encode(compressed).decode("ascii")
        else:
            payload["value"] = value
    else:
        payload["value"] = value
    raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    tmp.write_bytes(raw)
    replace_with_retry(tmp, path)
    _prune_namespace(path.parent, path)


def cached_payload(
    namespace: str,
    key_parts: Any,
    ttl_seconds: int,
    loader: Callable[[], dict[str, Any]],
    *,
    refresh: bool = False,
    validator: Callable[[dict[str, Any]], bool] | None = None,
    ttl_for_value: Callable[[dict[str, Any]], int] | None = None,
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
            effective_ttl = (
                int(ttl_for_value(value)) if ttl_for_value else ttl_seconds
            )
            if effective_ttl > 0:
                expires_at = (
                    (
                        datetime.now()
                        + timedelta(seconds=effective_ttl)
                    ).isoformat(timespec="seconds")
                    if ttl_for_value
                    else ""
                )
                try:
                    _write(
                        path,
                        namespace,
                        key_parts,
                        value,
                        expires_at=expires_at,
                    )
                except OSError:
                    pass
        return value


__all__ = ["CACHE_VERSION", "cached_payload"]
