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
