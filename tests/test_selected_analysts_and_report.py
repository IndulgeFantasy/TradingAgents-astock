"""Selected-analyst quality semantics and empty evaluation-report sections."""

from __future__ import annotations

from types import SimpleNamespace

from tradingagents.agents import quality_gate as qg
from tradingagents.agents.utils.decision_guard import parse_quality_grades
from tradingagents.evaluation.metrics import summarize
from tradingagents.evaluation.report import render_report


def _patch_empty_evidence(monkeypatch):
    monkeypatch.setattr(qg, "get_evidence", lambda *args, **kwargs: [])
    monkeypatch.setattr(qg, "evidence_sources", lambda records: [])
    monkeypatch.setattr(qg, "evidence_tool_counts", lambda records: [])
    monkeypatch.setattr(
        qg,
        "source_level_summary",
        lambda records: {
            "primary_verified": 0,
            "primary_empty": 0,
            "primary_unavailable": 0,
            "media_report": 0,
            "secondary": 0,
            "unknown": 0,
        },
    )
    monkeypatch.setattr(
        qg,
        "citation_summary",
        lambda *args, **kwargs: {
            "evidence_count": 0,
            "cited_count": 0,
            "cited_ids": [],
            "unknown_ids": [],
            "uncited_reports": [],
        },
    )


def test_review_prompt_only_lists_selected_analysts():
    prompt = qg._build_review_prompt(
        {"market_report": "市场报告内容"},
        "2026-12-08",
        "600519",
        selected_analysts=["market", "fundamentals", "news"],
    )
    assert "以下是 3 位分析师" in prompt
    assert "### 技术分析师 (market)" in prompt
    assert "情绪分析师" not in prompt
    assert "解禁监控师" not in prompt


def test_quality_gate_marks_unselected_analysts_not_run(monkeypatch):
    _patch_empty_evidence(monkeypatch)
    captured = {}

    class FakeLLM:
        def invoke(self, prompt):
            captured["prompt"] = prompt
            return SimpleNamespace(content="## 数据质量审核报告\n整体评级: B")

    report = "# 技术分析报告\n\n| 项目 | 数值 |\n|---|---|\n" + "内容" * 120
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "selected_analysts": ["market", "fundamentals", "news"],
        "market_report": report,
        "fundamentals_report": report,
        "news_report": report,
        "sentiment_report": "",
        "policy_report": "",
        "hot_money_report": "",
        "lockup_report": "",
    }
    result = qg.create_quality_gate(FakeLLM())(state)
    summary = result["data_quality_summary"]
    assert "- 情绪分析师: [未运行]" in summary
    assert "- 政策分析师: [未运行]" in summary
    grades = parse_quality_grades(summary)
    assert "market" in grades and "fundamentals" in grades and "news" in grades
    assert "social" not in grades and "policy" not in grades
    assert "情绪分析师" not in captured["prompt"]


def test_initial_state_records_selected_analysts():
    from tradingagents.graph.propagation import Propagator

    state = Propagator().create_initial_state(
        "600519", "2026-12-08", selected_analysts=["market", "news"]
    )
    assert state["selected_analysts"] == ["market", "news"]
    assert (
        Propagator().create_initial_state("600519", "2026-12-08")[
            "selected_analysts"
        ]
        == ["market", "social", "news", "fundamentals", "policy", "hot_money", "lockup"]
    )


def test_report_omits_empty_calibration_and_cost_sections():
    summary = summarize([], horizons=(5, 20, 60))
    report = render_report(
        eval_id="empty",
        dates=["2026-01-05"],
        tickers=["600519"],
        mode="pipeline",
        summary=summary,
        records=[],
        pipeline="market + fundamentals + news",
        model="test/model",
        horizons=(5, 20, 60),
    )
    assert "## Calibration & confidence" not in report
    assert "## Cost sensitivity & portfolio proxy" not in report
