"""Same-day industry PE/PB median and percentile."""

from __future__ import annotations

from tradingagents.agents.utils import playwright_tools
from tradingagents.agents.utils.playwright_tools import get_industry_valuation


def _snapshot(code, pe, pb):
    return {
        "code": code,
        "raw_close": 100.0,
        "raw_date": "2026-08-24",
        "latest_period": "2026-06-30",
        "pe": pe,
        "pb": pb,
        "ttm_eps": 5.0,
        "bps": 16.0,
        "method": "ttm",
    }


def test_industry_valuation_computes_median_premium_and_percentile(monkeypatch):
    peers = [
        {"name": "600519", "股票简称": "贵州茅台", "排名": "1"},
        {"name": "600809", "股票简称": "山西汾酒", "排名": "2"},
        {"name": "000596", "股票简称": "古井贡酒", "排名": "3"},
        {"name": "000568", "股票简称": "泸州老窖", "排名": "4"},
        {"name": "000858", "股票简称": "五粮液", "排名": "5"},
    ]
    snapshots = {
        "600519": _snapshot("600519", 20.0, 6.0),
        "600809": _snapshot("600809", 10.0, 4.0),
        "000596": _snapshot("000596", 15.0, 5.0),
        "000568": _snapshot("000568", 25.0, 7.0),
        "000858": _snapshot("000858", None, 6.0),
    }
    monkeypatch.setattr(
        playwright_tools,
        "_load_industry_peers",
        lambda code: ("食品饮料 -- 白酒Ⅱ -- 白酒Ⅲ", "第1名", peers),
    )
    monkeypatch.setattr(
        playwright_tools,
        "_sina_valuation_snapshot",
        lambda code, curr_date: snapshots.get(code),
    )
    monkeypatch.setattr(
        playwright_tools,
        "cached_text",
        lambda namespace, key, ttl, loader: loader(),
    )

    text = get_industry_valuation.invoke(
        {"code": "600519", "curr_date": "2026-08-24", "max_peers": 5}
    )

    assert "行业 median: PE 15.00" in text
    assert "PB 5.50" in text
    assert "目标 vs median: PE +33.33%" in text
    assert "PE 75% (n=4)" in text
    assert "PB 80% (n=5)" in text
    assert "600809" in text
    assert "山西汾酒" in text
    assert "当前 F10" in text


def test_industry_valuation_fails_closed_without_target(monkeypatch):
    monkeypatch.setattr(
        playwright_tools,
        "_load_industry_peers",
        lambda code: ("银行", "第1名", [{"name": "600519", "排名": "1"}]),
    )
    monkeypatch.setattr(
        playwright_tools, "_sina_valuation_snapshot", lambda code, curr_date: None
    )
    monkeypatch.setattr(
        playwright_tools,
        "cached_text",
        lambda namespace, key, ttl, loader: loader(),
    )

    text = get_industry_valuation.invoke(
        {"code": "600519", "curr_date": "2026-08-24"}
    )
    assert "无法获取" in text
    assert "不要用当前快照替代" in text
