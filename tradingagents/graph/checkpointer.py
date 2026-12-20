"""LangGraph checkpoint support for resumable analysis runs.

Per-ticker SQLite databases so concurrent tickers don't contend.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from langgraph.checkpoint.sqlite import SqliteSaver

from tradingagents.dataflows.utils import safe_ticker_component


def _db_path(data_dir: str | Path, ticker: str) -> Path:
    """Return the SQLite checkpoint DB path for a ticker."""
    # Reject ticker values that would escape the checkpoints directory.
    safe = safe_ticker_component(ticker).upper()
    p = Path(data_dir) / "checkpoints"
    p.mkdir(parents=True, exist_ok=True)
    return p / f"{safe}.db"


def thread_id(ticker: str, date: str) -> str:
    """Deterministic thread ID for a ticker+date pair."""
    return hashlib.sha256(f"{ticker.upper()}:{date}".encode()).hexdigest()[:16]


@contextmanager
def get_checkpointer(data_dir: str | Path, ticker: str) -> Generator[SqliteSaver, None, None]:
    """Context manager yielding a SqliteSaver backed by a per-ticker DB."""
    db = _db_path(data_dir, ticker)
    conn = sqlite3.connect(str(db), check_same_thread=False)
    try:
        saver = SqliteSaver(conn)
        saver.setup()
        yield saver
    finally:
        conn.close()


def has_checkpoint(data_dir: str | Path, ticker: str, date: str) -> bool:
    """Check whether a resumable checkpoint exists for ticker+date."""
    return checkpoint_step(data_dir, ticker, date) is not None


def checkpoint_step(data_dir: str | Path, ticker: str, date: str) -> int | None:
    """Return the step number of the latest checkpoint, or None if none exists."""
    db = _db_path(data_dir, ticker)
    if not db.exists():
        return None
    tid = thread_id(ticker, date)
    with get_checkpointer(data_dir, ticker) as saver:
        config = {"configurable": {"thread_id": tid}}
        cp = saver.get_tuple(config)
        if cp is None:
            return None
        return cp.metadata.get("step")


def clear_all_checkpoints(data_dir: str | Path) -> int:
    """Remove all checkpoint DBs. Returns number of files deleted."""
    cp_dir = Path(data_dir) / "checkpoints"
    if not cp_dir.exists():
        return 0
    dbs = list(cp_dir.glob("*.db"))
    for db in dbs:
        db.unlink()
    return len(dbs)


def _vacuum_threshold_bytes() -> int:
    try:
        return max(
            0,
            int(
                os.getenv(
                    "TRADINGAGENTS_CHECKPOINT_VACUUM_BYTES", str(20 * 1024 * 1024)
                )
            ),
        )
    except (TypeError, ValueError):
        return 20 * 1024 * 1024


def _checkpoint_max_age_days() -> float:
    try:
        return max(
            0.0,
            float(os.getenv("TRADINGAGENTS_CHECKPOINT_MAX_AGE_DAYS", "14")),
        )
    except (TypeError, ValueError):
        return 14.0


def _remove_db_files(db: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(db) + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _vacuum_if_large(db: Path, *, force: bool = False) -> bool:
    threshold = _vacuum_threshold_bytes()
    try:
        size = db.stat().st_size
    except OSError:
        return False
    if not force and (threshold <= 0 or size <= threshold):
        return False
    conn = None
    try:
        conn = sqlite3.connect(str(db))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def clear_checkpoint(data_dir: str | Path, ticker: str, date: str) -> None:
    """Remove checkpoint rows and reclaim space / delete an empty DB."""
    db = _db_path(data_dir, ticker)
    if not db.exists():
        return
    tid = thread_id(ticker, date)
    remaining: int | None = None
    conn = sqlite3.connect(str(db))
    try:
        for table in ("writes", "checkpoints"):
            conn.execute(f"DELETE FROM {table} WHERE thread_id = ?", (tid,))
        conn.commit()
        row = conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()
        remaining = int(row[0]) if row else 0
    except sqlite3.OperationalError:
        remaining = None
    finally:
        conn.close()
    if remaining == 0:
        _remove_db_files(db)
    elif remaining is not None:
        _vacuum_if_large(db)


def maintenance_checkpoints(
    data_dir: str | Path,
    *,
    max_age_days: float | None = None,
) -> dict[str, int]:
    """Delete empty/expired checkpoint DBs and vacuum oversized ones."""
    cp_dir = Path(data_dir) / "checkpoints"
    result = {"removed_empty": 0, "removed_old": 0, "vacuumed": 0}
    if not cp_dir.exists():
        return result
    max_age = _checkpoint_max_age_days() if max_age_days is None else max(0.0, max_age_days)
    now = time.time()
    for db in list(cp_dir.glob("*.db")):
        try:
            age = now - db.stat().st_mtime
        except OSError:
            continue
        count: int | None = None
        conn = None
        try:
            conn = sqlite3.connect(str(db))
            row = conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()
            count = int(row[0]) if row else 0
        except sqlite3.Error:
            count = None
        finally:
            if conn is not None:
                conn.close()
        if count == 0:
            _remove_db_files(db)
            result["removed_empty"] += 1
            continue
        if count is not None and max_age > 0 and age >= max_age * 86_400:
            _remove_db_files(db)
            result["removed_old"] += 1
            continue
        if count is not None and _vacuum_if_large(db):
            result["vacuumed"] += 1
    return result


def checkpoint_stats(data_dir: str | Path) -> dict[str, int]:
    cp_dir = Path(data_dir) / "checkpoints"
    files = list(cp_dir.glob("*.db")) if cp_dir.exists() else []
    total = 0
    for db in files:
        try:
            total += db.stat().st_size
        except OSError:
            continue
    return {"files": len(files), "bytes": total}
