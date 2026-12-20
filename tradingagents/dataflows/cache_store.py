"""Lifecycle-separated SQLite cache stores.

Three databases live under ``<data_cache_dir>/sqlite``:

* ``ephemeral.sqlite3`` – TTL/quota-bound HTTP, rendered-text, F10, qfq and
  evaluation-tool caches.
* ``pit.sqlite3`` – immutable point-in-time snapshots keyed by
  ``(namespace, trade_date)``.
* ``state.sqlite3`` – small cross-process key/value state (search circuit
  breaker, maintenance metadata).

All writes use short transactions (``BEGIN IMMEDIATE``) with retry on
``SQLITE_BUSY``; network fetches and parsers must run outside transactions.
Large JSON values are gzip-compressed before storing in BLOBs.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA_VERSION = 1
COMPRESS_THRESHOLD = 4096
DEFAULT_BUSY_TIMEOUT_MS = 5000
_MAX_WRITE_RETRIES = 6

_EPHEMERAL_DDL = """
CREATE TABLE IF NOT EXISTS cache_entries (
    cache TEXT NOT NULL,
    namespace TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    key_json TEXT NOT NULL,
    value BLOB NOT NULL,
    encoding TEXT NOT NULL DEFAULT 'json',
    size INTEGER NOT NULL DEFAULT 0,
    raw_size INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    fetched_at REAL NOT NULL,
    expires_at REAL,
    PRIMARY KEY (cache, namespace, key_hash)
);
CREATE INDEX IF NOT EXISTS idx_cache_entries_expires
    ON cache_entries(cache, namespace, expires_at);
CREATE INDEX IF NOT EXISTS idx_cache_entries_fetched
    ON cache_entries(cache, namespace, fetched_at);
"""

_PIT_DDL = """
CREATE TABLE IF NOT EXISTS pit_snapshots (
    namespace TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    payload BLOB NOT NULL,
    encoding TEXT NOT NULL DEFAULT 'json',
    size INTEGER NOT NULL DEFAULT 0,
    raw_size INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    captured_at TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    checksum TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (namespace, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_pit_namespace_date
    ON pit_snapshots(namespace, trade_date DESC);
"""

_STATE_DDL = """
CREATE TABLE IF NOT EXISTS kv_state (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (namespace, key)
);
"""


def sqlite_dir(cache_dir: str | Path) -> Path:
    return Path(cache_dir) / "sqlite"


def ephemeral_db_path(cache_dir: str | Path) -> Path:
    return sqlite_dir(cache_dir) / "ephemeral.sqlite3"


def pit_db_path(cache_dir: str | Path) -> Path:
    return sqlite_dir(cache_dir) / "pit.sqlite3"


def state_db_path(cache_dir: str | Path) -> Path:
    return sqlite_dir(cache_dir) / "state.sqlite3"


def busy_timeout_ms() -> int:
    raw = os.getenv("TRADINGAGENTS_SQLITE_BUSY_TIMEOUT_MS", "").strip()
    if raw:
        try:
            return max(100, int(raw))
        except ValueError:
            pass
    return DEFAULT_BUSY_TIMEOUT_MS


def _is_locked_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _connect(db_path: Path, kind: str) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    timeout_s = busy_timeout_ms() / 1000.0
    conn = sqlite3.connect(
        str(db_path),
        timeout=timeout_s,
        isolation_level=None,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms()}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA journal_mode=WAL")
        _ensure_schema(conn, kind)
        return conn
    except Exception:
        conn.close()
        raise


def _connect_with_retry(db_path: Path, kind: str) -> sqlite3.Connection:
    last_exc: Exception | None = None
    for attempt in range(_MAX_WRITE_RETRIES):
        try:
            return _connect(db_path, kind)
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if _is_locked_error(exc) and attempt < _MAX_WRITE_RETRIES - 1:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    raise last_exc or sqlite3.OperationalError("cache database unavailable")


def _ensure_schema(conn: sqlite3.Connection, kind: str) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        return
    if version == 0:
        try:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        except sqlite3.Error:
            pass
    if kind == "ephemeral":
        conn.executescript(_EPHEMERAL_DDL)
    elif kind == "pit":
        conn.executescript(_PIT_DDL)
    elif kind == "state":
        conn.executescript(_STATE_DDL)
    else:
        raise ValueError(f"unknown cache database kind: {kind}")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _run_read(
    db_path: Path, kind: str, callback: Callable[[sqlite3.Connection], Any]
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(_MAX_WRITE_RETRIES):
        conn = None
        try:
            conn = _connect_with_retry(db_path, kind)
            return callback(conn)
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if _is_locked_error(exc) and attempt < _MAX_WRITE_RETRIES - 1:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
        finally:
            if conn is not None:
                conn.close()
    raise last_exc or sqlite3.OperationalError("cache database unavailable")


def _run_write(
    db_path: Path, kind: str, callback: Callable[[sqlite3.Connection], Any]
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(_MAX_WRITE_RETRIES):
        conn = None
        try:
            conn = _connect_with_retry(db_path, kind)
            conn.execute("BEGIN IMMEDIATE")
            result = callback(conn)
            conn.execute("COMMIT")
            if kind in ("ephemeral", "pit"):
                try:
                    conn.execute("PRAGMA incremental_vacuum(64)")
                except sqlite3.Error:
                    pass
            return result
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if _is_locked_error(exc) and attempt < _MAX_WRITE_RETRIES - 1:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
        except Exception:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            if conn is not None:
                conn.close()
    raise last_exc or sqlite3.OperationalError("cache database unavailable")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")


def _encode_value(value: Any) -> tuple[bytes, str, int, int]:
    raw = _json_bytes(value)
    raw_size = len(raw)
    if raw_size >= COMPRESS_THRESHOLD:
        compressed = gzip.compress(raw, compresslevel=6)
        if len(compressed) < raw_size:
            return compressed, "gzip", len(compressed), raw_size
    return raw, "json", raw_size, raw_size


def _decode_value(blob: Any, encoding: str) -> Any:
    raw = bytes(blob)
    if str(encoding or "json") == "gzip":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _key_parts(key_parts: Any) -> tuple[str, str]:
    raw = json.dumps(
        key_parts, sort_keys=True, ensure_ascii=False, default=str
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest(), raw


@dataclass(frozen=True)
class CacheHit:
    value: Any
    fetched_at: float
    expires_at: float | None
    version: int

    @property
    def fetched_at_iso(self) -> str:
        return datetime.fromtimestamp(self.fetched_at).isoformat(timespec="seconds")


def cache_get(
    cache_dir: str | Path,
    cache: str,
    namespace: str,
    key_parts: Any,
    *,
    version: int,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> CacheHit | None:
    digest, _ = _key_parts(key_parts)
    db_path = ephemeral_db_path(cache_dir)
    if not db_path.exists():
        return None

    def _read(conn: sqlite3.Connection) -> CacheHit | None:
        row = conn.execute(
            "SELECT value, encoding, version, fetched_at, expires_at "
            "FROM cache_entries WHERE cache=? AND namespace=? AND key_hash=?",
            (str(cache), str(namespace), digest),
        ).fetchone()
        if row is None:
            return None
        blob, encoding, stored_version, fetched_at, expires_at = row
        if int(stored_version or 0) != int(version):
            return None
        current = time.time() if now is None else float(now)
        if expires_at is not None and float(expires_at) <= current:
            return None
        if (
            expires_at is None
            and ttl_seconds is not None
            and float(fetched_at) + max(0, int(ttl_seconds)) <= current
        ):
            return None
        try:
            value = _decode_value(blob, str(encoding or "json"))
        except Exception:
            return None
        return CacheHit(
            value=value,
            fetched_at=float(fetched_at),
            expires_at=float(expires_at) if expires_at is not None else None,
            version=int(stored_version or 0),
        )

    try:
        return _run_read(db_path, "ephemeral", _read)
    except sqlite3.Error:
        return None


def _prune_conn(
    conn: sqlite3.Connection,
    cache: str,
    namespace: str,
    *,
    now: float,
    max_files: int = 0,
    max_bytes: int = 0,
    max_age_seconds: float = 0.0,
    keep_hash: str = "",
) -> int:
    removed = 0
    cur = conn.execute(
        "DELETE FROM cache_entries WHERE cache=? AND namespace=? "
        "AND key_hash<>? AND expires_at IS NOT NULL AND expires_at <= ?",
        (str(cache), str(namespace), keep_hash, now),
    )
    removed += int(cur.rowcount or 0)
    if max_age_seconds > 0:
        cutoff = now - float(max_age_seconds)
        cur = conn.execute(
            "DELETE FROM cache_entries WHERE cache=? AND namespace=? "
            "AND key_hash<>? AND fetched_at < ?",
            (str(cache), str(namespace), keep_hash, cutoff),
        )
        removed += int(cur.rowcount or 0)
    if max_files > 0 or max_bytes > 0:
        rows = conn.execute(
            "SELECT key_hash, size FROM cache_entries "
            "WHERE cache=? AND namespace=? ORDER BY fetched_at ASC",
            (str(cache), str(namespace)),
        ).fetchall()
        total = sum(int(size or 0) for _, size in rows)
        count = len(rows)
        for key_hash, size in rows:
            if str(key_hash) == keep_hash:
                continue
            if (max_files <= 0 or count <= max_files) and (
                max_bytes <= 0 or total <= max_bytes
            ):
                break
            conn.execute(
                "DELETE FROM cache_entries "
                "WHERE cache=? AND namespace=? AND key_hash=?",
                (str(cache), str(namespace), str(key_hash)),
            )
            removed += 1
            count -= 1
            total -= int(size or 0)
    return removed


def cache_put(
    cache_dir: str | Path,
    cache: str,
    namespace: str,
    key_parts: Any,
    value: Any,
    *,
    version: int,
    ttl_seconds: int | None = None,
    expires_at: float | None = None,
    fetched_at: float | None = None,
    max_files: int = 0,
    max_bytes: int = 0,
    max_age_seconds: float = 0.0,
    prune: bool = True,
) -> None:
    digest, key_json = _key_parts(key_parts)
    blob, encoding, size, raw_size = _encode_value(value)
    fetched = time.time() if fetched_at is None else float(fetched_at)
    if expires_at is not None:
        expires = float(expires_at)
    elif ttl_seconds is not None and int(ttl_seconds) > 0:
        expires = fetched + int(ttl_seconds)
    else:
        expires = None
    db_path = ephemeral_db_path(cache_dir)

    def _write(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO cache_entries "
            "(cache, namespace, key_hash, key_json, value, encoding, size, "
            "raw_size, version, fetched_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(cache, namespace, key_hash) DO UPDATE SET "
            "key_json=excluded.key_json, value=excluded.value, "
            "encoding=excluded.encoding, size=excluded.size, "
            "raw_size=excluded.raw_size, version=excluded.version, "
            "fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
            (
                str(cache),
                str(namespace),
                digest,
                key_json,
                sqlite3.Binary(blob),
                encoding,
                int(size),
                int(raw_size),
                int(version),
                fetched,
                expires,
            ),
        )
        if prune:
            _prune_conn(
                conn,
                str(cache),
                str(namespace),
                now=time.time(),
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age_seconds,
                keep_hash=digest,
            )

    _run_write(db_path, "ephemeral", _write)


def cache_delete(
    cache_dir: str | Path,
    cache: str,
    namespace: str,
    key_parts: Any,
) -> None:
    digest, _ = _key_parts(key_parts)
    db_path = ephemeral_db_path(cache_dir)
    if not db_path.exists():
        return

    def _delete(conn: sqlite3.Connection) -> None:
        conn.execute(
            "DELETE FROM cache_entries WHERE cache=? AND namespace=? AND key_hash=?",
            (str(cache), str(namespace), digest),
        )

    try:
        _run_write(db_path, "ephemeral", _delete)
    except sqlite3.Error:
        return


def cache_prune(
    cache_dir: str | Path,
    *,
    cache: str | None = None,
    namespace: str | None = None,
    max_files: int = 0,
    max_bytes: int = 0,
    max_age_seconds: float = 0.0,
    now: float | None = None,
) -> int:
    db_path = ephemeral_db_path(cache_dir)
    if not db_path.exists():
        return 0
    current = time.time() if now is None else float(now)

    def _prune(conn: sqlite3.Connection) -> int:
        clauses = []
        params: list[Any] = []
        if cache is not None:
            clauses.append("cache=?")
            params.append(str(cache))
        if namespace is not None:
            clauses.append("namespace=?")
            params.append(str(namespace))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            "SELECT DISTINCT cache, namespace FROM cache_entries" + where,
            tuple(params),
        ).fetchall()
        removed = 0
        for cache_name, ns in rows:
            removed += _prune_conn(
                conn,
                str(cache_name),
                str(ns),
                now=current,
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age_seconds,
            )
        return removed

    try:
        return int(_run_write(db_path, "ephemeral", _prune) or 0)
    except sqlite3.Error:
        return 0


def ephemeral_stats(cache_dir: str | Path) -> dict[str, Any]:
    db_path = ephemeral_db_path(cache_dir)
    if not db_path.exists():
        return {"database": "ephemeral", "path": str(db_path), "exists": False, "entries": 0, "bytes": 0, "namespaces": []}

    def _stats(conn: sqlite3.Connection) -> dict[str, Any]:
        now = time.time()
        rows = conn.execute(
            "SELECT cache, namespace, COUNT(*), COALESCE(SUM(size), 0), "
            "COALESCE(SUM(CASE WHEN expires_at IS NOT NULL AND expires_at <= ? "
            "THEN 1 ELSE 0 END), 0), MIN(fetched_at), MAX(fetched_at) "
            "FROM cache_entries GROUP BY cache, namespace ORDER BY cache, namespace",
            (now,),
        ).fetchall()
        namespaces = [
            {
                "cache": str(cache),
                "namespace": str(ns),
                "entries": int(count),
                "bytes": int(total),
                "expired": int(expired),
                "oldest_fetched_at": float(oldest) if oldest is not None else None,
                "newest_fetched_at": float(newest) if newest is not None else None,
            }
            for cache, ns, count, total, expired, oldest, newest in rows
        ]
        return {
            "database": "ephemeral",
            "path": str(db_path),
            "exists": True,
            "bytes": db_path.stat().st_size if db_path.exists() else 0,
            "entries": sum(item["entries"] for item in namespaces),
            "expired": sum(item["expired"] for item in namespaces),
            "namespaces": namespaces,
        }

    try:
        return _run_read(db_path, "ephemeral", _stats)
    except sqlite3.Error:
        return {"database": "ephemeral", "path": str(db_path), "exists": False, "error": "read failed", "entries": 0, "bytes": 0, "namespaces": []}


# ── PIT snapshots ──────────────────────────────────────────────────────────


def pit_save(
    cache_dir: str | Path,
    namespace: str,
    trade_date: str,
    payload: dict[str, Any],
    *,
    source: str = "",
    captured_at: str | None = None,
    status: str = "ok",
    version: int = 1,
) -> Path | None:
    try:
        day = date.fromisoformat(str(trade_date)[:10]).isoformat()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    raw = _json_bytes(payload)
    blob, encoding, size, raw_size = _encode_value(payload)
    checksum = hashlib.sha256(raw).hexdigest()
    captured = captured_at or datetime.now().isoformat(timespec="seconds")
    db_path = pit_db_path(cache_dir)

    def _write(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO pit_snapshots "
            "(namespace, trade_date, payload, encoding, size, raw_size, source, "
            "status, captured_at, version, checksum) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(namespace, trade_date) DO UPDATE SET "
            "payload=excluded.payload, encoding=excluded.encoding, "
            "size=excluded.size, raw_size=excluded.raw_size, "
            "source=excluded.source, status=excluded.status, "
            "captured_at=excluded.captured_at, version=excluded.version, "
            "checksum=excluded.checksum",
            (
                str(namespace),
                day,
                sqlite3.Binary(blob),
                encoding,
                int(size),
                int(raw_size),
                str(source or ""),
                str(status or "ok"),
                captured,
                int(version),
                checksum,
            ),
        )

    try:
        _run_write(db_path, "pit", _write)
        return db_path
    except sqlite3.Error:
        return None


def pit_load(
    cache_dir: str | Path,
    namespace: str,
    curr_date: str,
) -> dict[str, Any] | None:
    try:
        cutoff = date.fromisoformat(str(curr_date)[:10]).isoformat()
    except ValueError:
        return None
    db_path = pit_db_path(cache_dir)
    if not db_path.exists():
        return None

    def _read(conn: sqlite3.Connection) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT trade_date, payload, encoding, source, status, captured_at, "
            "version FROM pit_snapshots WHERE namespace=? AND trade_date<=? "
            "ORDER BY trade_date DESC LIMIT 1",
            (str(namespace), cutoff),
        ).fetchone()
        if row is None:
            return None
        day, blob, encoding, source, status, captured_at, version = row
        try:
            payload = _decode_value(blob, str(encoding or "json"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        return {
            "version": int(version or 1),
            "namespace": str(namespace),
            "trade_date": str(day),
            "captured_at": str(captured_at or ""),
            "source": str(source or ""),
            "status": str(status or "ok"),
            "payload": payload,
        }

    try:
        return _run_read(db_path, "pit", _read)
    except sqlite3.Error:
        return None


def pit_prune(
    cache_dir: str | Path,
    *,
    namespace: str | None = None,
    retention_days: int = 0,
) -> int:
    if retention_days <= 0:
        return 0
    db_path = pit_db_path(cache_dir)
    if not db_path.exists():
        return 0
    cutoff = (date.today() - timedelta(days=int(retention_days))).isoformat()

    def _prune(conn: sqlite3.Connection) -> int:
        if namespace:
            cur = conn.execute(
                "DELETE FROM pit_snapshots WHERE namespace=? AND trade_date<?",
                (str(namespace), cutoff),
            )
        else:
            cur = conn.execute(
                "DELETE FROM pit_snapshots WHERE trade_date<?", (cutoff,)
            )
        return int(cur.rowcount or 0)

    try:
        return int(_run_write(db_path, "pit", _prune) or 0)
    except sqlite3.Error:
        return 0


def pit_stats(cache_dir: str | Path) -> dict[str, Any]:
    db_path = pit_db_path(cache_dir)
    if not db_path.exists():
        return {"database": "pit", "path": str(db_path), "exists": False, "entries": 0, "bytes": 0, "namespaces": []}

    def _stats(conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT namespace, COUNT(*), COALESCE(SUM(size), 0), "
            "MIN(trade_date), MAX(trade_date) "
            "FROM pit_snapshots GROUP BY namespace ORDER BY namespace"
        ).fetchall()
        namespaces = [
            {
                "namespace": str(ns),
                "entries": int(count),
                "bytes": int(total),
                "oldest_trade_date": str(oldest or ""),
                "newest_trade_date": str(newest or ""),
            }
            for ns, count, total, oldest, newest in rows
        ]
        return {
            "database": "pit",
            "path": str(db_path),
            "exists": True,
            "bytes": db_path.stat().st_size if db_path.exists() else 0,
            "entries": sum(item["entries"] for item in namespaces),
            "namespaces": namespaces,
        }

    try:
        return _run_read(db_path, "pit", _stats)
    except sqlite3.Error:
        return {"database": "pit", "path": str(db_path), "exists": False, "entries": 0, "bytes": 0, "namespaces": []}


# ── Small cross-process state ──────────────────────────────────────────────


def state_get(
    cache_dir: str | Path,
    namespace: str,
    key: str,
    default: Any = None,
) -> Any:
    db_path = state_db_path(cache_dir)
    if not db_path.exists():
        return default

    def _read(conn: sqlite3.Connection) -> Any:
        row = conn.execute(
            "SELECT value_json FROM kv_state WHERE namespace=? AND key=?",
            (str(namespace), str(key)),
        ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(str(row[0]))
        except (TypeError, ValueError):
            return default

    try:
        return _run_read(db_path, "state", _read)
    except sqlite3.Error:
        return default


def state_set(
    cache_dir: str | Path,
    namespace: str,
    key: str,
    value: Any,
) -> None:
    db_path = state_db_path(cache_dir)
    raw = json.dumps(value, ensure_ascii=False, default=str)
    now = time.time()

    def _write(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO kv_state (namespace, key, value_json, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(namespace, key) DO UPDATE SET "
            "value_json=excluded.value_json, updated_at=excluded.updated_at",
            (str(namespace), str(key), raw, now),
        )

    _run_write(db_path, "state", _write)


def state_mutate(
    cache_dir: str | Path,
    namespace: str,
    key: str,
    default: Any,
    mutator: Callable[[Any], Any],
) -> Any:
    db_path = state_db_path(cache_dir)

    def _mutate(conn: sqlite3.Connection) -> Any:
        row = conn.execute(
            "SELECT value_json FROM kv_state WHERE namespace=? AND key=?",
            (str(namespace), str(key)),
        ).fetchone()
        current = default
        if row is not None:
            try:
                current = json.loads(str(row[0]))
            except (TypeError, ValueError):
                current = default
        updated = mutator(current)
        raw = json.dumps(updated, ensure_ascii=False, default=str)
        conn.execute(
            "INSERT INTO kv_state (namespace, key, value_json, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(namespace, key) DO UPDATE SET "
            "value_json=excluded.value_json, updated_at=excluded.updated_at",
            (str(namespace), str(key), raw, time.time()),
        )
        return updated

    return _run_write(db_path, "state", _mutate)


def state_delete(cache_dir: str | Path, namespace: str, key: str) -> None:
    db_path = state_db_path(cache_dir)
    if not db_path.exists():
        return

    def _delete(conn: sqlite3.Connection) -> None:
        conn.execute(
            "DELETE FROM kv_state WHERE namespace=? AND key=?",
            (str(namespace), str(key)),
        )

    try:
        _run_write(db_path, "state", _delete)
    except sqlite3.Error:
        return


def state_stats(cache_dir: str | Path) -> dict[str, Any]:
    db_path = state_db_path(cache_dir)
    if not db_path.exists():
        return {"database": "state", "path": str(db_path), "exists": False, "entries": 0, "bytes": 0, "namespaces": []}

    def _stats(conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT namespace, COUNT(*) FROM kv_state GROUP BY namespace ORDER BY namespace"
        ).fetchall()
        namespaces = [{"namespace": str(ns), "entries": int(count)} for ns, count in rows]
        return {
            "database": "state",
            "path": str(db_path),
            "exists": True,
            "bytes": db_path.stat().st_size if db_path.exists() else 0,
            "entries": sum(item["entries"] for item in namespaces),
            "namespaces": namespaces,
        }

    try:
        return _run_read(db_path, "state", _stats)
    except sqlite3.Error:
        return {"database": "state", "path": str(db_path), "exists": False, "entries": 0, "bytes": 0, "namespaces": []}


def vacuum_databases(cache_dir: str | Path) -> dict[str, bool]:
    """Best-effort VACUUM for the three cache databases."""
    results: dict[str, bool] = {}
    for name, db_path, kind in (
        ("ephemeral", ephemeral_db_path(cache_dir), "ephemeral"),
        ("pit", pit_db_path(cache_dir), "pit"),
        ("state", state_db_path(cache_dir), "state"),
    ):
        if not db_path.exists():
            results[name] = False
            continue
        conn = None
        try:
            conn = _connect_with_retry(db_path, kind)
            conn.execute("VACUUM")
            results[name] = True
        except sqlite3.Error:
            results[name] = False
        finally:
            if conn is not None:
                conn.close()
    return results


__all__ = [
    "COMPRESS_THRESHOLD",
    "CacheHit",
    "SCHEMA_VERSION",
    "busy_timeout_ms",
    "cache_delete",
    "cache_get",
    "cache_prune",
    "cache_put",
    "ephemeral_db_path",
    "ephemeral_stats",
    "pit_db_path",
    "pit_load",
    "pit_prune",
    "pit_save",
    "pit_stats",
    "sqlite_dir",
    "state_db_path",
    "state_delete",
    "state_get",
    "state_mutate",
    "state_set",
    "state_stats",
    "vacuum_databases",
]
