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


def test_text_cache_prunes_old_files_over_quota(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_FILES", "2")
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_BYTES", "0")
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_AGE_DAYS", "14")
    import os
    import time

    base = time.time() - 1000
    for index in range(4):
        text_cache.cached_text("quota", {"i": index}, 60, lambda i=index: f"v{i}")
        path = text_cache._path("quota", {"i": index})
        os.utime(path, (base + index, base + index))
    directory = (
        text_cache._path("quota", {"i": 0}).parent
    )
    files = list(directory.glob("*.json"))
    assert len(files) == 2
    assert text_cache._path("quota", {"i": 3}).exists()
    assert not text_cache._path("quota", {"i": 0}).exists()


def test_text_cache_cleans_expired_entries_on_write(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "tradingagents.dataflows.text_cache.get_data_cache_dir",
        lambda: tmp_path,
    )
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_FILES", "100")
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_BYTES", "1000000")
    expired = text_cache._path("expired", {"old": 1})
    expired.parent.mkdir(parents=True, exist_ok=True)
    expired.write_text(
        (
            '{"contract_version": 1, "namespace": "expired", "key": {"old": 1}, '
            '"fetched_at": "2020-01-01T00:00:00", '
            '"expires_at": "2020-01-02T00:00:00", "value": "old"}'
        ),
        encoding="utf-8",
    )
    fresh = text_cache.cached_text("expired", {"new": 1}, 60, lambda: "new")
    assert fresh == "new"
    assert not expired.exists()
    assert text_cache._path("expired", {"new": 1}).exists()


def test_text_cache_prunes_files_older_than_max_age(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "tradingagents.dataflows.text_cache.get_data_cache_dir",
        lambda: tmp_path,
    )
    monkeypatch.setenv("TRADINGAGENTS_TEXT_CACHE_MAX_AGE_DAYS", "1")
    legacy = text_cache._path("legacy", {"old": 1})
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        (
            '{"contract_version": 1, "namespace": "legacy", "key": {"old": 1}, '
            '"fetched_at": "2020-01-01T00:00:00", "value": "old"}'
        ),
        encoding="utf-8",
    )
    text_cache.cached_text("legacy", {"new": 1}, 60, lambda: "new")
    assert not legacy.exists()
