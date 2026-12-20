"""Rendered news/market text is cached for an explicit TTL."""

from __future__ import annotations

import pytest

from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import text_cache


@pytest.fixture(autouse=True)
def temp_cache(tmp_path):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    yield
    data_config.set_config(old)


def test_text_cache_roundtrip():
    calls = []

    def loader():
        calls.append(1)
        return "cached value"

    first = text_cache.cached_text("ns", {"a": 1}, 60, loader)
    second = text_cache.cached_text("ns", {"a": 1}, 60, loader)

    assert first == second == "cached value"
    assert calls == [1]


def test_ttl_zero_bypasses_cache():
    calls = []

    def loader():
        calls.append(1)
        return "value"

    text_cache.cached_text("ns", {"a": 1}, 0, loader)
    text_cache.cached_text("ns", {"a": 1}, 0, loader)
    assert len(calls) == 2


def test_error_text_is_not_cached():
    calls = []

    def loader():
        calls.append(1)
        return "[搜索] 获取失败: timeout"

    text_cache.cached_text("ns", {"q": "x"}, 60, loader)
    text_cache.cached_text("ns", {"q": "x"}, 60, loader)
    assert len(calls) == 2


def test_news_tool_uses_the_text_cache(monkeypatch):
    from tradingagents.agents.utils import news_data_tools

    calls = []

    def fake_route(*args):
        calls.append(args)
        return "news body"

    monkeypatch.setattr(news_data_tools, "route_to_vendor", fake_route)
    args = {
        "ticker": "600519",
        "start_date": "2026-12-01",
        "end_date": "2026-12-11",
    }
    first = news_data_tools.get_news.invoke(args)
    second = news_data_tools.get_news.invoke(args)

    assert first == second == "news body"
    assert len(calls) == 1


def test_text_cache_prunes_old_entries_over_quota(monkeypatch, tmp_path):
    from tradingagents.dataflows import cache_store

    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_FILES", "2")
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_BYTES", "0")
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_AGE_DAYS", "14")
    for index in range(4):
        text_cache.cached_text("quota", {"i": index}, 60, lambda i=index: f"v{i}")
    stats = cache_store.ephemeral_stats(tmp_path)
    ns = next(
        item
        for item in stats["namespaces"]
        if item["cache"] == "text" and item["namespace"] == "quota"
    )
    assert ns["entries"] == 2
    assert cache_store.cache_get(
        tmp_path,
        "text",
        "quota",
        {"i": 3},
        version=text_cache.TEXT_CACHE_VERSION,
        ttl_seconds=60,
    ) is not None
    assert cache_store.cache_get(
        tmp_path,
        "text",
        "quota",
        {"i": 0},
        version=text_cache.TEXT_CACHE_VERSION,
        ttl_seconds=60,
    ) is None


def test_text_cache_cleans_expired_entries_on_write(monkeypatch, tmp_path):
    import time

    from tradingagents.dataflows import cache_store

    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_FILES", "100")
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_BYTES", "1000000")
    now = time.time()
    cache_store.cache_put(
        tmp_path,
        "text",
        "expired",
        {"old": 1},
        "old",
        version=text_cache.TEXT_CACHE_VERSION,
        expires_at=now - 10,
        fetched_at=now - 20,
    )
    fresh = text_cache.cached_text("expired", {"new": 1}, 60, lambda: "new")
    assert fresh == "new"
    assert cache_store.cache_get(
        tmp_path,
        "text",
        "expired",
        {"old": 1},
        version=text_cache.TEXT_CACHE_VERSION,
        ttl_seconds=60,
    ) is None
    assert cache_store.cache_get(
        tmp_path,
        "text",
        "expired",
        {"new": 1},
        version=text_cache.TEXT_CACHE_VERSION,
        ttl_seconds=60,
    ) is not None


def test_text_cache_migrates_legacy_json_and_drops_stale(monkeypatch, tmp_path):
    from tradingagents.dataflows import cache_store

    legacy = text_cache._path("legacy", {"old": 1})
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        (
            '{"contract_version": 2, "namespace": "legacy", "key": {"old": 1}, '
            '"fetched_at": "2099-01-01T00:00:00", '
            '"expires_at": "2099-01-02T00:00:00", "value": "old"}'
        ),
        encoding="utf-8",
    )
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return "new"

    assert text_cache.cached_text("legacy", {"old": 1}, 60, loader) == "old"
    assert calls["n"] == 0
    assert not legacy.exists()
    assert cache_store.cache_get(
        tmp_path,
        "text",
        "legacy",
        {"old": 1},
        version=text_cache.TEXT_CACHE_VERSION,
        ttl_seconds=60,
    ) is not None

    stale = text_cache._path("legacy", {"stale": 1})
    stale.write_text(
        (
            '{"contract_version": 2, "namespace": "legacy", "key": {"stale": 1}, '
            '"fetched_at": "2020-01-01T00:00:00", '
            '"expires_at": "2020-01-02T00:00:00", "value": "old"}'
        ),
        encoding="utf-8",
    )
    assert text_cache.cached_text("legacy", {"stale": 1}, 60, lambda: "fresh") == "fresh"
