"""Cache administration helpers for the lifecycle-separated SQLite stores."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tradingagents.dataflows import cache_store
from tradingagents.dataflows.config import get_data_cache_dir
from tradingagents.graph import checkpointer


def _legacy_file_stats(root: Path) -> dict[str, int]:
    legacy_dirs = ("primary_sources", "text", "f10", "qfq", "pit_snapshots")
    files = 0
    total = 0
    for name in legacy_dirs:
        base = root / name
        if not base.exists():
            continue
        for path in base.glob("*/*.json"):
            if not path.is_file():
                continue
            files += 1
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return {"files": files, "bytes": total}


def cache_stats(cache_dir: str | Path | None = None) -> dict[str, Any]:
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    return {
        "cache_dir": str(root),
        "databases": [
            cache_store.ephemeral_stats(root),
            cache_store.pit_stats(root),
            cache_store.state_stats(root),
        ],
        "checkpoints": checkpointer.checkpoint_stats(root),
        "legacy_json": _legacy_file_stats(root),
    }


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def prune_caches(
    cache_dir: str | Path | None = None,
    *,
    lifecycle: str = "all",
    namespace: str | None = None,
    max_age_days: float | None = None,
    max_files: int | None = None,
    max_bytes: int | None = None,
    vacuum: bool = False,
) -> dict[str, Any]:
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    lifecycle = str(lifecycle or "all").lower()
    age_days = (
        float(max_age_days)
        if max_age_days is not None
        else float(_env_int("TRADINGAGENTS_CACHE_PRUNE_MAX_AGE_DAYS", 14))
    )
    files_limit = (
        int(max_files)
        if max_files is not None
        else _env_int("TRADINGAGENTS_CACHE_PRUNE_MAX_FILES", 0)
    )
    bytes_limit = (
        int(max_bytes)
        if max_bytes is not None
        else _env_int("TRADINGAGENTS_CACHE_PRUNE_MAX_BYTES", 0)
    )
    result: dict[str, Any] = {}
    if lifecycle in ("all", "ephemeral"):
        result["ephemeral_removed"] = cache_store.cache_prune(
            root,
            namespace=namespace,
            max_files=files_limit,
            max_bytes=bytes_limit,
            max_age_seconds=max(0.0, age_days) * 86_400.0,
        )
    if lifecycle in ("all", "pit"):
        retention = int(age_days) if max_age_days is not None else 0
        result["pit_removed"] = cache_store.pit_prune(
            root, namespace=namespace, retention_days=retention
        )
    if lifecycle in ("all", "checkpoints"):
        result["checkpoints"] = checkpointer.maintenance_checkpoints(
            root, max_age_days=age_days
        )
    if vacuum:
        result["vacuumed"] = cache_store.vacuum_databases(root)
    return result


def migrate_legacy_caches(cache_dir: str | Path | None = None) -> dict[str, int]:
    from tradingagents.dataflows import f10_cache, pit_store, qfq_daily, text_cache
    from tradingagents.dataflows.primary_sources import cache as primary_cache

    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    return {
        "primary": primary_cache.migrate_legacy_cache(root),
        "text": text_cache.migrate_legacy_cache(root),
        "f10": f10_cache.migrate_legacy_cache(root),
        "qfq": qfq_daily.migrate_legacy_cache(root),
        "pit": pit_store.migrate_legacy_cache(root),
    }


def format_cache_stats(stats: dict[str, Any]) -> str:
    lines = [f"缓存目录: {stats.get('cache_dir', '')}"]
    for item in stats.get("databases", []):
        state = "exists" if item.get("exists") else "missing"
        lines.append(
            f"- {item.get('database', '?')}: {state} | entries={item.get('entries', 0)} "
            f"| bytes={item.get('bytes', 0)}"
        )
        for ns in item.get("namespaces", []):
            label = ns.get("cache") or ns.get("namespace") or ""
            if ns.get("cache") and ns.get("namespace"):
                label = f"{ns.get('cache')}/{ns.get('namespace')}"
            lines.append(
                f"    {label}: entries={ns.get('entries', 0)} "
                f"bytes={ns.get('bytes', 0)}"
                + (
                    f" expired={ns.get('expired', 0)}"
                    if "expired" in ns
                    else ""
                )
            )
    checkpoints = stats.get("checkpoints") or {}
    lines.append(
        f"- checkpoints: files={checkpoints.get('files', 0)} "
        f"bytes={checkpoints.get('bytes', 0)}"
    )
    legacy = stats.get("legacy_json") or {}
    lines.append(
        f"- legacy_json: files={legacy.get('files', 0)} bytes={legacy.get('bytes', 0)}"
    )
    return "\n".join(lines)


__all__ = [
    "cache_stats",
    "format_cache_stats",
    "migrate_legacy_caches",
    "prune_caches",
]
