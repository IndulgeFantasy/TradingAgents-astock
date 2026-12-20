"""Structured SQLite cache for primary-source responses.

Official endpoints are network-bound and used by several analysts in one run.
Only validated ``ok`` / ``empty`` payloads are cached; transient failures are
never persisted as an authoritative empty answer.  Values live in the
lifecycle-separated ephemeral SQLite store; legacy JSON cache files are read
lazily and migrated on access.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from tradingagents.dataflows import cache_store
from tradingagents.dataflows.config import get_data_cache_dir

CACHE_VERSION = 1
CACHE_KIND = "primary"


def _path(namespace: str, key_parts: Any) -> Path:
    """Legacy JSON cache path (read-only migration fallback)."""
    raw = json.dumps(key_parts, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return Path(get_data_cache_dir()) / "primary_sources" / namespace / f"{digest}.json"


def _limits() -> tuple[int, int, float]:
    try:
        max_files = int(os.getenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_FILES", "500"))
        max_bytes = int(
            os.getenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_BYTES", "200000000")
        )
        max_age_days = float(
            os.getenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_AGE_DAYS", "14")
        )
    except (TypeError, ValueError):
        max_files, max_bytes, max_age_days = 500, 200_000_000, 14.0
    return max_files, max_bytes, max_age_seconds(max_age_days)


def max_age_seconds(days: float) -> float:
    return max(0.0, float(days)) * 86_400.0


def _parse_legacy(path: Path) -> tuple[dict[str, Any], float, float | None] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("contract_version") != CACHE_VERSION:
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
    if not isinstance(value, dict):
        return None
    return value, fetched.timestamp(), expires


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
) -> dict[str, Any] | None:
    parsed = _parse_legacy(path)
    if parsed is None:
        return None
    value, fetched_at, expires_at = parsed
    now = datetime.now().timestamp()
    if expires_at is not None and expires_at <= now:
        return None
    if expires_at is None and fetched_at + int(ttl_seconds) <= now:
        return None
    try:
        cache_store.cache_put(
            cache_dir,
            CACHE_KIND,
            namespace,
            key_parts,
            value,
            version=CACHE_VERSION,
            ttl_seconds=ttl_seconds,
            expires_at=expires_at,
            fetched_at=fetched_at,
            max_files=max_files,
            max_bytes=max_bytes,
            max_age_seconds=max_age,
        )
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return value
    except Exception:
        return None


def migrate_legacy_cache(cache_dir: str | Path | None = None) -> int:
    """Best-effort one-time import of legacy primary JSON files."""
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    base = root / "primary_sources"
    if not base.exists():
        return 0
    max_files, max_bytes, max_age = _limits()
    now = datetime.now().timestamp()
    migrated = 0
    for path in base.glob("*/*.json"):
        if not path.is_file():
            continue
        parsed = _parse_legacy(path)
        if parsed is None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        value, fetched_at, expires_at = parsed
        if (expires_at is not None and expires_at <= now) or (
            expires_at is None
            and max_age > 0
            and fetched_at + max_age <= now
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        namespace = path.parent.name
        try:
            raw_payload = json.loads(path.read_text(encoding="utf-8"))
            key_parts = raw_payload.get("key")
            namespace = str(raw_payload.get("namespace") or namespace)
        except (OSError, ValueError, UnicodeDecodeError):
            key_parts = None
        if key_parts is None:
            continue
        try:
            cache_store.cache_put(
                root,
                CACHE_KIND,
                namespace,
                key_parts,
                value,
                version=CACHE_VERSION,
                expires_at=expires_at,
                fetched_at=fetched_at,
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age,
            )
            path.unlink(missing_ok=True)
            migrated += 1
        except Exception:
            continue
    return migrated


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
    cache_dir = get_data_cache_dir()
    max_files, max_bytes, max_age = _limits()

    if not refresh:
        hit = cache_store.cache_get(
            cache_dir,
            CACHE_KIND,
            namespace,
            key_parts,
            version=CACHE_VERSION,
            ttl_seconds=ttl_seconds,
        )
        if hit is not None:
            cached = hit.value
            if isinstance(cached, dict) and (
                validator is None or validator(cached)
            ):
                return cached
            cache_store.cache_delete(
                cache_dir, CACHE_KIND, namespace, key_parts
            )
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
            if migrated is not None and (
                validator is None or validator(migrated)
            ):
                return migrated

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
            try:
                cache_store.cache_put(
                    cache_dir,
                    CACHE_KIND,
                    namespace,
                    key_parts,
                    value,
                    version=CACHE_VERSION,
                    ttl_seconds=effective_ttl,
                    max_files=max_files,
                    max_bytes=max_bytes,
                    max_age_seconds=max_age,
                )
            except Exception:
                pass
    return value


__all__ = ["CACHE_VERSION", "cached_payload", "migrate_legacy_cache"]
