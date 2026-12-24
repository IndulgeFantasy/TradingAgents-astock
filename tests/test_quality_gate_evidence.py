"""Quality gate reports evidence coverage without replacing its existing grades."""

from __future__ import annotations

import types

from tradingagents.agents import quality_gate
from tradingagents.contracts.tools import Provenance, ToolResult
from tradingagents.dataflows import evidence


def test_quality_gate_review_prompt_includes_all_evidence_records(monkeypatch):
    records = [
        {
            "id": f"e{index}",
            "tool": "get_news",
            "source": "测试来源",
            "source_level": "media_report",
            "status": "success",
            "content": "# 共 1 条\n新闻",
        }
        for index in range(1, 46)
    ]
    monkeypatch.setattr(quality_gate, "get_evidence", lambda *a, **k: records)

    prompt = quality_gate._build_review_prompt({}, "2026-12-24", "600031")

    assert "[e1] get_news" in prompt
    assert "[e45] get_news" in prompt
    assert "[e45] get_news: 工具返回条数 1 条" in prompt


def test_quality_gate_includes_evidence_summary(monkeypatch, tmp_path):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600519", "2026-12-08")
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={"ticker": "600519"},
        content="数据源: 通达信\n分析日: 2026-12-08\nclose=10",
    )

    report = (
        "技术分析 [e1]\n\n"
        "| 指标 | 值 |\n|---|---|\n| close | 10 |\n\n"
        + "趋势说明。 " * 40
    )
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "market_report": report,
        "sentiment_report": report,
        "news_report": report,
        "fundamentals_report": report,
        "policy_report": report,
        "hot_money_report": report,
        "lockup_report": report,
    }

    gate = quality_gate.create_quality_gate(
        types.SimpleNamespace(invoke=lambda prompt: types.SimpleNamespace(content="review"))
    )
    result = gate(state)
    summary = result["data_quality_summary"]

    assert "### 证据引用" in summary
    assert "e1" in summary
    assert "证据记录: 1 条" in summary


def test_quality_gate_caps_uncited_numeric_report(monkeypatch, tmp_path):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600519", "2026-12-08")
    evidence.record_tool_evidence(
        ticker="600519",
        trade_date="2026-12-08",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="数据源: 通达信\n分析日: 2026-12-08\nclose=10",
    )
    report = (
        "技术分析\n\n| 指标 | 值 |\n|---|---|\n| close | 10 |\n| volume | 20 |\n\n"
        + "趋势说明。 " * 40
    )
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "market_report": report,
        "sentiment_report": report,
        "news_report": report,
        "fundamentals_report": report,
        "policy_report": report,
        "hot_money_report": report,
        "lockup_report": report,
    }
    gate = quality_gate.create_quality_gate(
        types.SimpleNamespace(invoke=lambda prompt: types.SimpleNamespace(content="review"))
    )
    summary = gate(state)["data_quality_summary"]
    assert "数字未引用证据" in summary


def test_quality_gate_summarizes_primary_source_status(monkeypatch, tmp_path):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600519", "2026-12-08")
    for status, content in [("empty", "无公告"), ("unavailable", "数据源不可用")]:
        evidence.record_tool_evidence(
            ticker="600519",
            trade_date="2026-12-08",
            stage="policy",
            tool_name="get_company_announcements",
            args={"ticker": "600519"},
            content=content,
            artifact=ToolResult(
                text=content,
                provenance=Provenance(
                    source="巨潮资讯网",
                    as_of="2026-12-08",
                    source_level="primary",
                    source_status=status,
                ),
            ),
        )
    report = (
        "政策分析 [e1]\n\n"
        "| 项目 | 值 |\n|---|---|\n| 测试 | 1 |\n\n"
        + "说明内容 " * 40
    )
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        **{field: report for field in quality_gate.REPORT_FIELDS.values()},
    }
    captured = {}

    def _invoke(prompt):
        captured["prompt"] = prompt
        return types.SimpleNamespace(content="review")

    gate = quality_gate.create_quality_gate(types.SimpleNamespace(invoke=_invoke))
    summary = gate(state)["data_quality_summary"]
    assert "官方一手空结果 1 条；官方一手不可用 1 条" in summary
    assert "⚠️ 官方源不可用" in summary
    assert "status: unavailable" in captured["prompt"]
    assert "primary_empty" in captured["prompt"] or "status: empty" in captured["prompt"]
    assert "确认不存在" in captured["prompt"]
