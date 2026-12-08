"""Quality gate reports evidence coverage without replacing its existing grades."""

from __future__ import annotations

import types

from tradingagents.agents import quality_gate
from tradingagents.dataflows import evidence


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
