"""Application-level F10 cache: one fetch per endpoint/code/day."""

from __future__ import annotations

import pytest

from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import f10_cache


@pytest.fixture(autouse=True)
def temp_cache(tmp_path):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    f10_cache.clear_cache()
    yield
    data_config.set_config(old)


def test_same_endpoint_and_code_hits_once():
    calls = []

    def loader():
        calls.append(1)
        return {"success": True, "data": {"name": "测试"}}

    first = f10_cache.cached_f10("stock_basic", "600519", loader)
    second = f10_cache.cached_f10("stock_basic", "600519", loader)

    assert calls == [1]
    assert first["success"] is True
    assert second["success"] is True
    assert second.get("cache_hit") is True
    assert second.get("fetched_at")


def test_different_endpoint_or_code_does_not_share():
    calls = []

    def loader():
        calls.append(1)
        return {"success": True, "data": {}}

    f10_cache.cached_f10("stock_basic", "600519", loader)
    f10_cache.cached_f10("stock_holder", "600519", loader)
    f10_cache.cached_f10("stock_basic", "300750", loader)

    assert len(calls) == 3


def test_failure_is_not_cached():
    calls = []

    def loader():
        calls.append(1)
        return {"success": False, "error": "down"}

    f10_cache.cached_f10("stock_basic", "600519", loader)
    f10_cache.cached_f10("stock_basic", "600519", loader)

    assert len(calls) == 2


def test_contract_version_invalidates(monkeypatch):
    calls = []

    def loader():
        calls.append(1)
        return {"success": True, "data": {}}

    f10_cache.cached_f10("stock_basic", "600519", loader)
    monkeypatch.setattr(f10_cache, "F10_CACHE_VERSION", 999)
    f10_cache.cached_f10("stock_basic", "600519", loader)

    assert len(calls) == 2
