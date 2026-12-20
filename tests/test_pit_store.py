"""Point-in-time snapshot store: strict as-of reads and cache quota pruning."""

from __future__ import annotations

import json
from pathlib import Path

from tradingagents.dataflows import pit_store
from tradingagents.dataflows.primary_sources import cache


def test_pit_store_reads_latest_snapshot_not_after_curr_date(monkeypatch, tmp_path):
    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    pit_store.save_snapshot(
        "market_overview",
        "2026-12-15",
        {"text": "old snapshot"},
        source="test",
    )
    pit_store.save_snapshot(
        "market_overview",
        "2026-12-18",
        {"text": "new snapshot"},
        source="test",
    )
    old = pit_store.load_snapshot("market_overview", "2026-12-16")
    assert old is not None
    assert old["trade_date"] == "2026-12-15"
    assert old["payload"]["text"] == "old snapshot"

    same = pit_store.load_snapshot("market_overview", "2026-12-18")
    assert same is not None and same["payload"]["text"] == "new snapshot"

    assert pit_store.load_snapshot("market_overview", "2026-12-14") is None
    assert pit_store.load_snapshot("other", "2026-12-18") is None


def test_profit_forecast_historical_reads_pit_snapshot(monkeypatch, tmp_path):
    from tradingagents.dataflows import playwright_vendor as pv

    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    pit_store.save_snapshot(
        "eps_forecast_600519",
        "2025-12-31",
        {"text": "EPS一致预期 2026E: 2.5"},
        source="test",
    )
    text = pv.get_profit_forecast_playwright("600519", "2026-01-02")
    assert "历史 PIT 快照" in text
    assert "采集日 2025-12-31" in text
    assert "EPS一致预期 2026E: 2.5" in text


def test_market_context_historical_reads_pit_snapshot(monkeypatch, tmp_path):
    from tradingagents.agents.utils import playwright_tools as pt
    from tradingagents.dataflows import text_cache as tc

    monkeypatch.setattr(
        tc, "cached_text", lambda namespace, key, ttl, loader: loader()
    )
    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(pt, "_parse_ymd", pt._parse_ymd)
    pit_store.save_snapshot(
        "market_overview",
        "2025-12-31",
        {"text": "# 大盘环境参考\n上证指数: 4000"},
        source="test",
    )
    text = pt.get_market_context.invoke(
        {"curr_date": "2026-01-02"}
    )
    assert "历史 PIT 快照" in text
    assert "采集日 2025-12-31" in text
    assert "上证指数: 4000" in text


def test_market_context_historical_without_snapshot_keeps_notice(monkeypatch, tmp_path):
    from tradingagents.agents.utils import playwright_tools as pt
    from tradingagents.dataflows import text_cache as tc

    monkeypatch.setattr(
        tc, "cached_text", lambda namespace, key, ttl, loader: loader()
    )
    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(
        pt, "_reconstruct_historical_market_context", lambda curr_date: None
    )
    text = pt.get_market_context.invoke({"curr_date": "2026-01-02"})
    assert "当前大盘快照已略去" in text
    assert "本地尚无该日期的历史快照" in text


def test_market_context_historical_reconstructs_from_index_kline(monkeypatch, tmp_path):
    from datetime import date as _date, timedelta as _timedelta

    from tradingagents.agents.utils import playwright_tools as pt
    from tradingagents.dataflows import text_cache as tc

    monkeypatch.setattr(
        tc, "cached_text", lambda namespace, key, ttl, loader: loader()
    )
    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)

    rows = []
    start = _date(2025, 9, 1)
    price = 3000.0
    for i in range(70):
        day = (start + _timedelta(days=i)).isoformat()
        price += 1.5
        rows.append(
            {
                "date": day,
                "open": price - 2,
                "high": price + 5,
                "low": price - 5,
                "close": price,
                "volume": 100000 + i,
            }
        )

    def fake_loader(code, prefix, cutoff):
        if code == "000001":
            return [row for row in rows if row["date"] <= cutoff]
        return []

    monkeypatch.setattr(pt, "_load_index_kline_for_reconstruction", fake_loader)
    text = pt.get_market_context.invoke({"curr_date": "2026-01-02"})
    assert "历史大盘环境" in text
    assert "reconstructed_from_index_kline" in text
    assert "上证指数" in text
    assert "MACD(" in text
    assert "指数覆盖: 1/7" in text
    assert "[数据缺失: 大盘指数 000300:沪深300" in text
    assert "[数据缺失: 两市成交额" in text
    assert "3619.74" not in text


def test_primary_cache_prunes_files_when_over_quota(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "get_data_cache_dir", lambda: tmp_path)
    monkeypatch.setenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_FILES", "2")
    monkeypatch.setenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_BYTES", "0")
    for index in range(4):
        cache.cached_payload(
            "quota-test",
            [index],
            60,
            lambda i=index: {"status": "ok", "items": [i]},
        )
    directory = Path(tmp_path) / "primary_sources" / "quota-test"
    files = list(directory.glob("*.json"))
    assert len(files) == 2


def test_primary_cache_cleans_expired_entries_on_write(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "get_data_cache_dir", lambda: tmp_path)
    monkeypatch.setenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_FILES", "0")
    monkeypatch.setenv("TRADINGAGENTS_PRIMARY_CACHE_MAX_BYTES", "0")
    expired = cache._path("expired-test", [0])
    expired.parent.mkdir(parents=True, exist_ok=True)
    expired.write_text(
        json.dumps(
            {
                "contract_version": cache.CACHE_VERSION,
                "namespace": "expired-test",
                "key": [0],
                "fetched_at": "2020-01-01T00:00:00",
                "expires_at": "2020-01-02T00:00:00",
                "value": {"status": "ok"},
            }
        ),
        encoding="utf-8",
    )
    fresh = cache._path("expired-test", [1])
    fresh.parent.mkdir(parents=True, exist_ok=True)
    fresh.write_text(
        json.dumps(
            {
                "contract_version": cache.CACHE_VERSION,
                "namespace": "expired-test",
                "key": [1],
                "fetched_at": "2099-01-01T00:00:00",
                "expires_at": "2099-01-02T00:00:00",
                "value": {"status": "ok"},
            }
        ),
        encoding="utf-8",
    )
    new_path = cache._path("expired-test", [2])
    cache._write(new_path, "expired-test", [2], {"status": "ok"})
    assert not expired.exists()
    assert fresh.exists()
    assert new_path.exists()


def test_primary_cache_compresses_large_payloads_transparently(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "get_data_cache_dir", lambda: tmp_path)
    value = {
        "status": "ok",
        "pages": [
            {"page": i, "text": "公告正文内容重复。" * 200}
            for i in range(1, 4)
        ],
    }
    first = cache.cached_payload("compressed", ["doc"], 60, lambda: value)
    assert first == value
    path = cache._path("compressed", ["doc"])
    envelope = json.loads(path.read_text(encoding="utf-8"))
    assert envelope["value_encoding"] == "gzip"
    assert len(path.read_bytes()) < len(
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    ) // 4
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return value

    second = cache.cached_payload("compressed", ["doc"], 60, loader)
    assert second == value
    assert calls["n"] == 0
