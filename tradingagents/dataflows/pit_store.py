"""Point-in-time snapshot store backed by SQLite.

Some sources (market overview, industry heatmap, analyst consensus) only expose
a "right now" snapshot.  We persist successful captures keyed by the trade date
so future historical reviews can read the latest snapshot whose date is not
after the analysis date.  Before collection coverage starts, callers must fall
back to an explicit missing-data notice rather than using the current snapshot.
Legacy per-date JSON snapshots are imported lazily.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from tradingagents.dataflows import cache_store
from tradingagents.dataflows.config import get_data_cache_dir

_PIT_VERSION = 1


def _safe_namespace(namespace: str) -> str:
    return "".join(
        ch for ch in str(namespace or "") if ch.isalnum() or ch in ("_", "-")
    ) or "default"


def _legacy_root(cache_dir: str | Path, namespace: str) -> Path:
    return Path(cache_dir) / "pit_snapshots" / _safe_namespace(namespace)


def _valid_day(value: Any) -> str | None:
    try:
        return date.fromisoformat(str(value or "")[:10]).isoformat()
    except ValueError:
        return None


def save_snapshot(
    namespace: str,
    trade_date: str,
    payload: dict[str, Any],
    *,
    source: str = "",
    captured_at: str | None = None,
    status: str = "ok",
) -> Path | None:
    """Persist one snapshot keyed by trade date; best-effort (never raises)."""
    day = _valid_day(trade_date)
    if not day or not isinstance(payload, dict):
        return None
    try:
        return cache_store.pit_save(
            get_data_cache_dir(),
            str(namespace),
            day,
            payload,
            source=source,
            captured_at=captured_at,
            status=status,
            version=_PIT_VERSION,
        )
    except Exception:
        return None


def _load_legacy(
    cache_dir: str | Path, namespace: str, cutoff: str
) -> dict[str, Any] | None:
    root = _legacy_root(cache_dir, namespace)
    if not root.exists():
        return None
    candidates: list[Path] = []
    for path in root.glob("*.json"):
        day = _valid_day(path.stem)
        if day and day <= cutoff:
            candidates.append(path)
    for path in sorted(candidates, key=lambda item: item.stem, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("version") != _PIT_VERSION:
            continue
        if data.get("namespace") != str(namespace):
            continue
        if str(data.get("trade_date") or "")[:10] != path.stem:
            continue
        payload = data.get("payload")
        if not isinstance(payload, dict):
            continue
        try:
            cache_store.pit_save(
                cache_dir,
                str(namespace),
                path.stem,
                payload,
                source=str(data.get("source") or ""),
                captured_at=str(data.get("captured_at") or ""),
                status=str(data.get("status") or "ok"),
                version=_PIT_VERSION,
            )
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        except Exception:
            pass
        return {
            "version": _PIT_VERSION,
            "namespace": str(namespace),
            "trade_date": path.stem,
            "captured_at": str(data.get("captured_at") or ""),
            "source": str(data.get("source") or ""),
            "status": str(data.get("status") or "ok"),
            "payload": payload,
        }
    return None


def load_snapshot(
    namespace: str,
    curr_date: str,
) -> dict[str, Any] | None:
    """Return the latest snapshot with trade_date <= curr_date, if any."""
    cutoff = _valid_day(curr_date)
    if not cutoff:
        return None
    cache_dir = get_data_cache_dir()
    try:
        record = cache_store.pit_load(cache_dir, str(namespace), cutoff)
    except Exception:
        record = None
    if record is not None:
        return record
    return _load_legacy(cache_dir, str(namespace), cutoff)


def migrate_legacy_cache(cache_dir: str | Path | None = None) -> int:
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    base = root / "pit_snapshots"
    if not base.exists():
        return 0
    migrated = 0
    for path in base.glob("*/*.json"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict) or data.get("version") != _PIT_VERSION:
            continue
        namespace = str(data.get("namespace") or path.parent.name)
        day = _valid_day(data.get("trade_date") or path.stem)
        payload = data.get("payload")
        if not day or not isinstance(payload, dict):
            continue
        try:
            cache_store.pit_save(
                root,
                namespace,
                day,
                payload,
                source=str(data.get("source") or ""),
                captured_at=str(data.get("captured_at") or ""),
                status=str(data.get("status") or "ok"),
                version=_PIT_VERSION,
            )
            path.unlink(missing_ok=True)
            migrated += 1
        except Exception:
            continue
    return migrated


__all__ = ["load_snapshot", "migrate_legacy_cache", "save_snapshot"]
