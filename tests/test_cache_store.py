"""Lifecycle-separated SQLite cache store and maintenance helpers."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from tradingagents.dataflows import cache_admin, cache_store
from tradingagents.graph import checkpointer


def test_lifecycle_databases_are_separate(tmp_path):
    cache_store.cache_put(
        tmp_path,
        "text",
        "ns",
        {"k": 1},
        "v",
        version=1,
        ttl_seconds=60,
    )
    cache_store.pit_save(tmp_path, "market", "2026-12-15", {"text": "pit"})
    cache_store.state_set(tmp_path, "search_engine", "state", {"ok": True})
    assert cache_store.ephemeral_db_path(tmp_path).exists()
    assert cache_store.pit_db_path(tmp_path).exists()
    assert cache_store.state_db_path(tmp_path).exists()
    assert cache_store.ephemeral_db_path(tmp_path) != cache_store.pit_db_path(tmp_path)


def test_ephemeral_compression_expiry_and_quota(tmp_path):
    value = {"status": "ok", "text": "重复内容" * 2000}
    cache_store.cache_put(
        tmp_path,
        "primary",
        "doc",
        [1],
        value,
        version=1,
        ttl_seconds=60,
    )
    hit = cache_store.cache_get(
        tmp_path, "primary", "doc", [1], version=1, ttl_seconds=60
    )
    assert hit is not None and hit.value == value
    conn = sqlite3.connect(str(cache_store.ephemeral_db_path(tmp_path)))
    try:
        encoding, size, raw_size = conn.execute(
            "SELECT encoding, size, raw_size FROM cache_entries "
            "WHERE cache='primary' AND namespace='doc'"
        ).fetchone()
    finally:
        conn.close()
    assert encoding == "gzip"
    assert size < raw_size // 4

    now = time.time()
    cache_store.cache_put(
        tmp_path,
        "text",
        "quota",
        [0],
        "old",
        version=1,
        expires_at=now - 10,
        fetched_at=now - 20,
    )
    cache_store.cache_put(
        tmp_path,
        "text",
        "quota",
        [1],
        "v1",
        version=1,
        ttl_seconds=60,
        max_files=2,
    )
    cache_store.cache_put(
        tmp_path,
        "text",
        "quota",
        [2],
        "v2",
        version=1,
        ttl_seconds=60,
        max_files=2,
    )
    stats = cache_store.ephemeral_stats(tmp_path)
    ns = next(
        item
        for item in stats["namespaces"]
        if item["cache"] == "text" and item["namespace"] == "quota"
    )
    assert ns["entries"] == 2
    assert cache_store.cache_get(
        tmp_path, "text", "quota", [0], version=1
    ) is None


def test_pit_snapshot_ordering_overwrite_and_legacy_import(monkeypatch, tmp_path):
    cache_store.pit_save(
        tmp_path,
        "market_overview",
        "2026-12-15",
        {"text": "old", "blob": "重复" * 3000},
        source="test",
    )
    cache_store.pit_save(
        tmp_path,
        "market_overview",
        "2026-12-18",
        {"text": "new"},
        source="test",
    )
    old = cache_store.pit_load(tmp_path, "market_overview", "2026-12-16")
    assert old is not None and old["trade_date"] == "2026-12-15"
    assert old["payload"]["text"] == "old"
    assert cache_store.pit_load(tmp_path, "market_overview", "2026-12-14") is None
    cache_store.pit_save(
        tmp_path,
        "market_overview",
        "2026-12-18",
        {"text": "overwritten"},
        source="test",
    )
    same = cache_store.pit_load(tmp_path, "market_overview", "2026-12-18")
    assert same is not None and same["payload"]["text"] == "overwritten"

    legacy = tmp_path / "pit_snapshots" / "legacy_ns" / "2026-12-01.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "version": 1,
                "namespace": "legacy_ns",
                "trade_date": "2026-12-01",
                "captured_at": "2026-12-01T10:00:00",
                "source": "legacy",
                "status": "ok",
                "payload": {"text": "legacy"},
            }
        ),
        encoding="utf-8",
    )
    from tradingagents.dataflows import pit_store

    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    loaded = pit_store.load_snapshot("legacy_ns", "2026-12-02")
    assert loaded is not None and loaded["payload"]["text"] == "legacy"
    assert not legacy.exists()


def test_state_mutate_is_atomic_across_threads(tmp_path):
    def worker():
        for _ in range(10):
            cache_store.state_mutate(
                tmp_path,
                "counter",
                "n",
                0,
                lambda value: int(value or 0) + 1,
            )

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert cache_store.state_get(tmp_path, "counter", "n", 0) == 40


def test_cache_admin_stats_prune_and_migrate(tmp_path):
    cache_store.cache_put(
        tmp_path,
        "text",
        "ns",
        [1],
        "v",
        version=1,
        ttl_seconds=60,
    )
    stats = cache_admin.cache_stats(tmp_path)
    assert stats["cache_dir"] == str(tmp_path)
    assert stats["databases"][0]["entries"] == 1
    assert "ephemeral" in cache_admin.format_cache_stats(stats)

    result = cache_admin.prune_caches(
        tmp_path, lifecycle="ephemeral", max_age_days=0, vacuum=True
    )
    assert "ephemeral_removed" in result

    legacy = tmp_path / "text" / "legacy" / "x.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "contract_version": 2,
                "namespace": "legacy",
                "key": {"a": 1},
                "fetched_at": "2099-01-01T00:00:00",
                "expires_at": "2099-01-02T00:00:00",
                "value": "legacy value",
            }
        ),
        encoding="utf-8",
    )
    migrated = cache_admin.migrate_legacy_caches(tmp_path)
    assert migrated["text"] == 1
    assert not legacy.exists()


def test_checkpoint_clear_removes_empty_db_and_maintenance_cleans_old(tmp_path):
    import os

    db = checkpointer._db_path(tmp_path, "TEST")
    tid = checkpointer.thread_id("TEST", "2026-04-20")
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS writes (thread_id TEXT, value TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints (thread_id TEXT, value TEXT)"
        )
        conn.execute("INSERT INTO checkpoints VALUES (?, 'v')", (tid,))
        conn.commit()
    finally:
        conn.close()
    checkpointer.clear_checkpoint(tmp_path, "TEST", "2026-04-20")
    assert not db.exists()

    old = checkpointer._db_path(tmp_path, "OLD")
    conn = sqlite3.connect(str(old))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS writes (thread_id TEXT, value TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints (thread_id TEXT, value TEXT)"
        )
        conn.execute("INSERT INTO checkpoints VALUES ('tid-old', 'v')")
        conn.commit()
    finally:
        conn.close()
    stale = time.time() - 30 * 86_400
    os.utime(old, (stale, stale))
    result = checkpointer.maintenance_checkpoints(tmp_path, max_age_days=14)
    assert result["removed_old"] >= 1
    assert not old.exists()
