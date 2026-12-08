"""Evidence ledger: ids, provenance, citations and final-state snapshot."""

from __future__ import annotations

import pytest

from tradingagents.dataflows import evidence


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600519", "2026-12-08")
    yield
    evidence._EVIDENCE_CACHE.clear()


def test_record_ids_and_metadata(ledger):
    first = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="fundamentals",
        tool_name="get_fundamentals",
        args={"ticker": "600519"},
        content="# 基本面\n数据源: 东财\n分析日: 2026-12-08\n最终数据\n[数据缺失: ROE]",
    )
    second = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={"ticker": "600519", "curr_date": "2026-12-08"},
        content="# K线\n数据源: 通达信\n分析日: 2026-12-08",
    )

    assert first["id"] == "e1"
    assert second["id"] == "e2"
    assert first["source"] == "东财"
    assert first["as_of"] == "2026-12-08"
    assert first["revision"] == "final"
    assert first["missing_items"] == ["ROE"]
    assert first["field_states"][0]["field"] == "ROE"
    assert evidence.get_evidence("600519", "2026-12-08") == [first, second]


def test_evidence_header_and_sources(ledger):
    record = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={"ticker": "600519"},
        content="line 1\nline 2",
    )
    text = evidence.evidence_header(record, content="line 1\nline 2")
    assert text.startswith("[e1] get_stock_kline_full")
    assert "line 1" in text
    sources = evidence.evidence_sources([record])
    assert sources[0]["id"] == "e1"
    assert "[e1] get_stock_kline_full" in evidence.source_line(sources[0])


def test_citation_summary_detects_known_unknown_and_uncited(ledger):
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="kline",
    )
    summary = evidence.citation_summary(
        "600519",
        "2026-12-08",
        {
            "market_report": "价格 [e1] 与 [e99]",
            "news_report": "没有引用",
        },
    )
    assert summary["cited_count"] == 1
    assert summary["cited_ids"] == ["e1"]
    assert summary["unknown_ids"] == ["e99"]
    assert summary["uncited_reports"] == ["news_report"]


def test_attach_snapshot_omits_full_content(ledger):
    record = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="x" * 1000,
    )
    state = {}
    evidence.attach_evidence_snapshot(state, "600519", "2026-12-08")
    assert state["evidence_count"] == 1
    assert state["evidence_sources"][0]["id"] == record["id"]
    assert "content" not in state["evidence_records"][0]
    assert state["evidence_records"][0]["preview"]
