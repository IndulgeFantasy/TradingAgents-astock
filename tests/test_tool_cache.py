"""Opt-in tool-result cache used by the evaluation runner."""

from __future__ import annotations

from tradingagents.dataflows.missing_data import ToolResultCache


def test_cache_roundtrip_and_key_includes_args(tmp_path):
    cache = ToolResultCache(tmp_path)

    assert cache.get("get_stock_kline_full", {"code": "600519", "days": 60}) is None
    cache.set(
        "get_stock_kline_full",
        {"code": "600519", "days": 60},
        "cached rows",
    )

    assert (
        cache.get("get_stock_kline_full", {"code": "600519", "days": 60})
        == "cached rows"
    )
    assert cache.get("get_stock_kline_full", {"code": "600519", "days": 120}) is None
    assert cache.get("other_tool", {"code": "600519", "days": 60}) is None


def test_cache_version_invalidates_old_entries(monkeypatch, tmp_path):
    from tradingagents.dataflows import missing_data

    cache = ToolResultCache(tmp_path)
    cache.set("get_stock_kline_full", {"code": "600519"}, "raw rows")
    assert cache.get("get_stock_kline_full", {"code": "600519"}) == "raw rows"

    monkeypatch.setattr(missing_data, "_TOOL_CACHE_VERSION", 999)
    assert cache.get("get_stock_kline_full", {"code": "600519"}) is None


def test_from_env_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADINGAGENTS_TOOL_CACHE_DIR", raising=False)
    assert ToolResultCache.from_env() is None

    monkeypatch.setenv("TRADINGAGENTS_TOOL_CACHE_DIR", str(tmp_path))
    cache = ToolResultCache.from_env()

    assert cache is not None
    assert cache.root == tmp_path
