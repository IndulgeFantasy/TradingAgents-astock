"""Small SQLite cache for rendered text results (news, market context).

The same news window or market snapshot is requested by several analysts in one
run and often again shortly after.  Callers pass an explicit TTL: current-day
news/market data gets minutes, a historical window gets a day.  The cache is
only for rendered strings, never for LLM output.  Writes prune expired entries
and enforce per-namespace quotas in the ephemeral SQLite store.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows import cache_store
from tradingagents.dataflows.config import get_data_cache_dir

logger = logging.getLogger(__name__)

TEXT_CACHE_VERSION = 2  # bump when rendered tool semantics change
CACHE_KIND = "text"


def _path(namespace: str, key_parts: Any) -> Path:
    """Legacy JSON cache path (read-only migration fallback)."""
    raw = json.dumps(key_parts, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return Path(get_data_cache_dir()) / "text" / namespace / f"{digest}.json"


def _limits() -> tuple[int, int, float]:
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
    return max_files, max_bytes, max(0.0, max_age_days) * 86_400.0


def _migrate_legacy(
    path: Path,
    *,
    cache_dir: str | Path,
    namespace: str,
    key_parts: Any,
    ttl_seconds: int,
    max_files: int,
    max_bytes: int,
    max_age: float,
) -> str | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("contract_version") != TEXT_CACHE_VERSION:
        return None
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return None
    expires_raw = payload.get("expires_at")
    expires: float | None = None
    if expires_raw:
        try:
            expires = datetime.fromisoformat(str(expires_raw)).timestamp()
        except (TypeError, ValueError):
            return None
    value = payload.get("value")
    if value is None:
        return None
    now = datetime.now().timestamp()
    if expires is not None and expires <= now:
        return None
    if expires is None and fetched.timestamp() + int(ttl_seconds) <= now:
        return None
    text = str(value)
    try:
        cache_store.cache_put(
            cache_dir,
            CACHE_KIND,
            namespace,
            key_parts,
            text,
            version=TEXT_CACHE_VERSION,
            ttl_seconds=ttl_seconds,
            expires_at=expires,
            fetched_at=fetched.timestamp(),
            max_files=max_files,
            max_bytes=max_bytes,
            max_age_seconds=max_age,
        )
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return text
    except Exception:
        return None


def migrate_legacy_cache(cache_dir: str | Path | None = None) -> int:
    """Best-effort import of legacy text JSON cache files."""
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    base = root / "text"
    if not base.exists():
        return 0
    max_files, max_bytes, max_age = _limits()
    now = datetime.now().timestamp()
    migrated = 0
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
        if not isinstance(payload, dict) or payload.get("contract_version") != TEXT_CACHE_VERSION:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        namespace = str(payload.get("namespace") or path.parent.name)
        key_parts = payload.get("key")
        if key_parts is None or payload.get("value") is None:
            continue
        try:
            fetched = datetime.fromisoformat(str(payload.get("fetched_at"))).timestamp()
        except (TypeError, ValueError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        expires = None
        if payload.get("expires_at"):
            try:
                expires = datetime.fromisoformat(str(payload["expires_at"])).timestamp()
            except (TypeError, ValueError):
                expires = None
        if (expires is not None and expires <= now) or (
            expires is None and max_age > 0 and fetched + max_age <= now
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        try:
            cache_store.cache_put(
                root,
                CACHE_KIND,
                namespace,
                key_parts,
                str(payload["value"]),
                version=TEXT_CACHE_VERSION,
                expires_at=expires,
                fetched_at=fetched,
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age,
            )
            path.unlink(missing_ok=True)
            migrated += 1
        except Exception:
            continue
    return migrated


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
    cache_dir = get_data_cache_dir()
    max_files, max_bytes, max_age = _limits()
    if not refresh:
        hit = cache_store.cache_get(
            cache_dir,
            CACHE_KIND,
            namespace,
            key_parts,
            version=TEXT_CACHE_VERSION,
            ttl_seconds=ttl_seconds,
        )
        if hit is not None and hit.value is not None:
            return str(hit.value)
        legacy_path = _path(namespace, key_parts)
        if legacy_path.exists():
            migrated = _migrate_legacy(
                legacy_path,
                cache_dir=cache_dir,
                namespace=namespace,
                key_parts=key_parts,
                ttl_seconds=ttl_seconds,
                max_files=max_files,
                max_bytes=max_bytes,
                max_age=max_age,
            )
            if migrated is not None:
                return migrated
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
            try:
                cache_store.cache_put(
                    cache_dir,
                    CACHE_KIND,
                    namespace,
                    key_parts,
                    value,
                    version=TEXT_CACHE_VERSION,
                    ttl_seconds=ttl_seconds,
                    max_files=max_files,
                    max_bytes=max_bytes,
                    max_age_seconds=max_age,
                )
            except Exception:
                pass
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


__all__ = [
    "TEXT_CACHE_VERSION",
    "cached_text",
    "migrate_legacy_cache",
    "text_cache_decorator",
]
