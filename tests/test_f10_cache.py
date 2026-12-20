"""Application-level F10 cache: one fetch per endpoint/code/day."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import cache_store, f10_cache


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


def _valid_company_events():
    return {
        "code": "600360",
        "events": [{"date": "2026-12-09", "description": "公告"}],
        "executive_changes": [{"date": "2015-07-31", "person": "周兴"}],
        "shareholder_changes": [{"announcement_date": "2025-06-28", "shareholder": "李鹏"}],
        "guarantees": [{"amount": "4965.00万"}],
        "violations": [{"date": "2025-04-30", "fine": "500.0000万元"}],
        "research_visits": [{"date": "2026-11-25", "institutions": "机构A"}],
    }


def _write_fresh_cache(endpoint: str, code: str, result: dict):
    path = f10_cache._path(endpoint, code, date.today().isoformat())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "contract_version": f10_cache.F10_CACHE_VERSION,
                "endpoint": endpoint,
                "code": code,
                "source": "同花顺F10",
                "as_of": date.today().isoformat(),
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "payload": result,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_poisoned_company_events_cache_is_ignored_and_replaced():
    poisoned = {"success": True, "data": {"events": [], "research_visits": []}}
    path = _write_fresh_cache("company_events", "600360", poisoned)
    calls = []

    def loader():
        calls.append(1)
        return {"success": True, "data": _valid_company_events()}

    first = f10_cache.cached_f10("company_events", "600360", loader)
    second = f10_cache.cached_f10("company_events", "600360", loader)

    assert calls == [1]
    assert first["success"] is True
    assert "executive_changes" in first["data"]
    assert second.get("cache_hit") is True
    hit = cache_store.cache_get(
        data_config.get_data_cache_dir(),
        "f10",
        "company_events",
        ["600360", date.today().isoformat()],
        version=f10_cache.F10_CACHE_VERSION,
        ttl_seconds=f10_cache.F10_CACHE_TTL_SECONDS,
    )
    assert hit is not None
    assert "shareholder_changes" in hit.value["payload"]["data"]
    assert not path.exists()


def test_invalid_company_events_result_is_not_cached():
    calls = []

    def loader():
        calls.append(1)
        return {"success": True, "data": {"events": [], "research_visits": []}}

    first = f10_cache.cached_f10("company_events", "600360", loader)
    second = f10_cache.cached_f10("company_events", "600360", loader)

    assert len(calls) == 2
    assert first["success"] is False
    assert second["success"] is False
    assert "校验失败" in first["error"]
    assert not f10_cache._path(
        "company_events", "600360", date.today().isoformat()
    ).exists()


def test_invalid_cached_payload_is_deleted_even_if_loader_fails():
    poisoned = {"success": True, "data": {"events": [], "research_visits": []}}
    path = _write_fresh_cache("company_events", "600360", poisoned)

    result = f10_cache.cached_f10(
        "company_events",
        "600360",
        lambda: {"success": False, "error": "service down"},
    )

    assert result["success"] is False
    assert "service down" in result["error"]
    assert not path.exists()


def test_f10_cache_prunes_old_entries_and_enforces_quota(monkeypatch, tmp_path):
    from tradingagents.dataflows import cache_store

    monkeypatch.setenv("TRADINGAGENTS_F10_CACHE_MAX_FILES", "1")
    monkeypatch.setenv("TRADINGAGENTS_F10_CACHE_MAX_BYTES", "0")
    monkeypatch.setenv("TRADINGAGENTS_F10_CACHE_MAX_AGE_DAYS", "7")
    for code in ("600519", "600520", "600521"):
        f10_cache.cached_f10(
            "stock_basic",
            code,
            lambda c=code: {"success": True, "data": {"name": c}},
        )
    stats = cache_store.ephemeral_stats(tmp_path)
    ns = next(
        item
        for item in stats["namespaces"]
        if item["cache"] == "f10" and item["namespace"] == "stock_basic"
    )
    assert ns["entries"] == 1
    assert cache_store.cache_get(
        tmp_path,
        "f10",
        "stock_basic",
        ["600521", date.today().isoformat()],
        version=f10_cache.F10_CACHE_VERSION,
        ttl_seconds=f10_cache.F10_CACHE_TTL_SECONDS,
    ) is not None

    # A stale row older than max age is removed on the next write even if its
    # explicit TTL were absent.
    old_time = datetime.now().timestamp() - 8 * 86_400
    cache_store.cache_put(
        tmp_path,
        "f10",
        "stock_basic",
        ["600522", date.today().isoformat()],
        {
            "source": "test",
            "as_of": date.today().isoformat(),
            "payload": {"success": True, "data": {"name": "old"}},
        },
        version=f10_cache.F10_CACHE_VERSION,
        fetched_at=old_time,
    )
    f10_cache.cached_f10(
        "stock_basic",
        "600523",
        lambda: {"success": True, "data": {"name": "new"}},
    )
    assert cache_store.cache_get(
        tmp_path,
        "f10",
        "stock_basic",
        ["600522", date.today().isoformat()],
        version=f10_cache.F10_CACHE_VERSION,
        ttl_seconds=f10_cache.F10_CACHE_TTL_SECONDS,
    ) is None
