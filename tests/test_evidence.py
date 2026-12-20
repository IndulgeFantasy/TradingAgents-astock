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


def test_source_level_and_status_from_artifact(ledger):
    from tradingagents.contracts.tools import Provenance, ToolResult

    primary = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="policy",
        tool_name="get_company_announcements",
        args={"ticker": "600519"},
        content="公告",
        artifact=ToolResult(
            text="公告",
            provenance=Provenance(
                source="巨潮资讯网",
                as_of="2026-12-08",
                source_level="primary",
                source_status="ok",
            ),
        ),
    )
    empty = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="policy",
        tool_name="get_policy_documents",
        args={"query": "半导体"},
        content="无政策",
        artifact=ToolResult(
            text="无政策",
            provenance=Provenance(
                source="中国政府网政策文件库",
                as_of="2026-12-08",
                source_level="primary",
                source_status="empty",
            ),
        ),
    )
    unavailable = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="policy",
        tool_name="get_policy_documents",
        args={"query": "半导体"},
        content="数据源不可用",
        artifact=ToolResult(
            text="数据源不可用",
            provenance=Provenance(
                source="中国政府网政策文件库",
                as_of="2026-12-08",
                source_level="primary",
                source_status="unavailable",
            ),
        ),
    )
    media = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="news",
        tool_name="get_news",
        args={"ticker": "600519"},
        content="媒体新闻",
    )
    other = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="kline",
    )

    assert primary["source_level"] == "primary"
    assert primary["source_status"] == "ok"
    assert empty["source_status"] == "empty"
    assert unavailable["source_status"] == "unavailable"
    assert media["source_level"] == "media_report"
    assert other["source_level"] == "secondary"
    assert "level: primary" in evidence.source_line(
        evidence.evidence_sources([primary])[0]
    )
    assert "status: unavailable" in evidence.source_line(
        evidence.evidence_sources([unavailable])[0]
    )
    counts = evidence.source_level_summary(
        [primary, empty, unavailable, media, other]
    )
    assert counts == {
        "primary_verified": 1,
        "primary_empty": 1,
        "primary_unavailable": 1,
        "media_report": 1,
        "secondary": 1,
        "unknown": 0,
    }
    state = {}
    evidence.attach_evidence_snapshot(state, "600519", "2026-12-08")
    assert state["evidence_records"][0]["source_level"] == "primary"
    assert state["evidence_sources"][0]["source_status"] == "ok"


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
    assert state["evidence_run_id"] == ""
    assert state["evidence_sources"][0]["id"] == record["id"]
    assert "content" not in state["evidence_records"][0]
    assert state["evidence_records"][0]["preview"]


def test_propagator_carries_evidence_run_id():
    from tradingagents.graph.propagation import Propagator

    state = Propagator().create_initial_state(
        "600519", "2026-12-08", evidence_run_id="run-a"
    )
    assert state["evidence_run_id"] == "run-a"



def test_evidence_content_can_be_read_back(ledger):
    record = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="[e1] header\nfull content",
    )
    assert evidence.get_evidence_record("600519", "2026-12-08", "E1")["id"] == "e1"
    assert "full content" in evidence.get_evidence_content("600519", "2026-12-08", record["id"])
    assert evidence.get_evidence_content("600519", "2026-12-08", "e99") is None


def test_evidence_runs_are_isolated(ledger, tmp_path):
    first = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="run a",
        run_id="run-a",
    )
    second = evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="run b",
        run_id="run-b",
    )
    assert first["id"] == second["id"] == "e1"
    assert evidence.get_evidence("600519", "2026-12-08", "run-a")[0]["content"] == "run a"
    assert evidence.get_evidence("600519", "2026-12-08", "run-b")[0]["content"] == "run b"
    assert evidence.evidence_path("600519", "2026-12-08", "run-a") != evidence.evidence_path(
        "600519", "2026-12-08", "run-b"
    )


def test_reset_run_does_not_delete_other_run(ledger):
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="a",
        args={},
        content="a",
        run_id="run-a",
    )
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="b",
        args={},
        content="b",
        run_id="run-b",
    )
    evidence.reset_evidence_for_run("600519", "2026-12-08", "run-a")
    assert evidence.get_evidence("600519", "2026-12-08", "run-a") == []
    assert len(evidence.get_evidence("600519", "2026-12-08", "run-b")) == 1


def test_run_reads_legacy_evidence_as_fallback(ledger):
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="legacy",
        args={},
        content="legacy content",
    )
    assert evidence.get_evidence("600519", "2026-12-08", "new-run")[0]["content"] == "legacy content"



def test_parse_metadata_extracts_table_missing_fields():
    metadata = evidence.parse_metadata(
        "数据源: 东财\n分析日: 2026-12-08\n"
        "| 字段 | 值 |\n|---|---|\n| ROE | -- |\n| PE | 12.3 |\n| EPS | 缺失 |"
    )
    assert metadata["source"] == "东财"
    assert metadata["as_of"] == "2026-12-08"
    assert [state["field"] for state in metadata["field_states"]] == ["ROE", "EPS"]
    assert metadata["missing_items"] == ["EPS", "ROE"]


def test_audit_report_citations_flags_uncited_numbers(ledger):
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="kline",
    )
    audit = evidence.audit_report_citations(
        "收盘 10.5 元 [e1]，成交额 2.3 亿，日期 2026-12-08，PE 12 倍。",
        known_ids={"e1"},
    )
    assert audit["numbers"] >= 3
    assert audit["cited_numbers"] >= 1
    assert audit["uncited_numbers"] >= 1
    assert 0 < audit["coverage"] < 1


def test_audit_skips_dates_and_times(ledger):
    audit = evidence.audit_report_citations(
        "2026-12-08 12:30 发布，2026 年数据。",
        known_ids={"e1"},
    )
    assert audit["numbers"] == 0
    assert audit["coverage"] == 1.0