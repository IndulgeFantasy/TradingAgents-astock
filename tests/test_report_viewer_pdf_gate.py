"""Regression tests for report PDF controls with missing data."""

from __future__ import annotations

import importlib
import sys
import types
from typing import Any


class _Context:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeStreamlit:
    def __init__(self) -> None:
        self.session_state: dict[str, Any] = {}
        self.buttons: list[dict[str, Any]] = []
        self.downloads: list[dict[str, Any]] = []
        self.captions: list[str] = []
        self.markdowns: list[str] = []
        self.messages: list[tuple[str, str]] = []
        self.button_returns: dict[str, bool] = {}
        self.events: list[tuple[str, str]] = []

    def columns(self, spec):
        count = len(spec) if isinstance(spec, list) else int(spec)
        return [_Context() for _ in range(count)]

    def download_button(self, label: str, **kwargs):
        self.downloads.append({"label": label, **kwargs})
        return False

    def button(self, label: str, **kwargs):
        self.buttons.append({"label": label, **kwargs})
        self.events.append(("button", label))
        return self.button_returns.get(str(kwargs.get("key")), False)

    def caption(self, text: str):
        self.captions.append(text)
        self.events.append(("caption", text))

    def markdown(self, text: str, *args, **kwargs):
        self.markdowns.append(str(text))
        self.events.append(("markdown", str(text)))
        return None

    def error(self, text: str, **kwargs):
        self.messages.append(("error", text))

    def warning(self, text: str, **kwargs):
        self.messages.append(("warning", text))

    def success(self, text: str, **kwargs):
        self.messages.append(("success", text))

    def info(self, text: str, **kwargs):
        self.messages.append(("info", text))

    def expander(self, *args, **kwargs):
        return _Context()

    def spinner(self, *args, **kwargs):
        return _Context()

    def tabs(self, labels):
        return [_Context() for _ in labels]

    def rerun(self):
        raise AssertionError("rerun should not be triggered in this test")


def _load_report_viewer(monkeypatch, fake_st: _FakeStreamlit):
    # Import the real agent/dataflow packages before stubbing langchain_core:
    # importing ``tradingagents.agents`` pulls in langgraph, which needs the
    # real ``langchain_core.messages`` (missing when this file runs standalone).
    importlib.import_module("tradingagents.agents")
    importlib.import_module("tradingagents.dataflows")
    importlib.import_module("tradingagents.llm_clients.registry")

    streamlit_stub = types.ModuleType("streamlit")
    for name in (
        "button",
        "caption",
        "columns",
        "download_button",
        "error",
        "expander",
        "info",
        "markdown",
        "rerun",
        "spinner",
        "success",
        "tabs",
        "warning",
    ):
        setattr(streamlit_stub, name, getattr(fake_st, name))
    streamlit_stub.session_state = fake_st.session_state

    messages_stub = types.ModuleType("langchain_core.messages")
    messages_stub.ToolMessage = type("ToolMessage", (), {})
    langchain_stub = types.ModuleType("langchain_core")
    langchain_stub.messages = messages_stub
    pdf_export_stub = types.ModuleType("web.pdf_export")
    pdf_export_stub.generate_markdown = lambda *args, **kwargs: "markdown"
    pdf_export_stub.generate_pdf = lambda *args, **kwargs: b"%PDF-stub"
    missing_data_stub = types.ModuleType("tradingagents.dataflows.missing_data")
    missing_data_stub.get_missing_tasks = lambda *args, **kwargs: []
    missing_data_stub.retry_missing_tasks = lambda *args, **kwargs: {
        "attempted": 0,
        "resolved_count": 0,
        "remaining_count": 0,
        "remaining": [],
    }
    stock_display_stub = types.ModuleType("web.stock_display")
    stock_display_stub.normalize_stock_mentions = (
        lambda text, ticker, final_state=None: text
    )
    stock_display_stub.stock_display_label = (
        lambda ticker, final_state=None: str(ticker)
    )
    dataflow_utils_stub = types.ModuleType("tradingagents.dataflows.utils")
    dataflow_utils_stub.safe_ticker_component = lambda value: str(value).strip().upper()

    monkeypatch.setitem(sys.modules, "streamlit", streamlit_stub)
    monkeypatch.setitem(sys.modules, "langchain_core", langchain_stub)
    monkeypatch.setitem(sys.modules, "langchain_core.messages", messages_stub)
    monkeypatch.setitem(sys.modules, "web.pdf_export", pdf_export_stub)
    monkeypatch.setitem(sys.modules, "tradingagents.dataflows.missing_data", missing_data_stub)
    monkeypatch.setitem(sys.modules, "tradingagents.dataflows.utils", dataflow_utils_stub)
    monkeypatch.setitem(sys.modules, "web.stock_display", stock_display_stub)
    sys.modules.pop("web.components.report_viewer", None)
    return importlib.import_module("web.components.report_viewer")


def _install_report_viewer_fakes(monkeypatch, report_viewer, pdf_calls: list[tuple[Any, ...]]) -> None:
    monkeypatch.setattr(report_viewer, "generate_markdown", lambda *args: "markdown")
    monkeypatch.setattr(
        report_viewer,
        "generate_pdf",
        lambda *args: pdf_calls.append(args) or b"%PDF-current-report",
    )
    monkeypatch.setattr(
        report_viewer,
        "get_missing_tasks",
        lambda ticker, trade_date, active_only=True, run_id="": [
            {
                "status": "active",
                "stage_label": "基本面",
                "tool_label": "综合基本面",
                "missing_items": ["ROE"],
            }
        ],
    )


def _install_report_viewer_fakes_without_missing(
    monkeypatch,
    report_viewer,
    pdf_calls: list[tuple[Any, ...]],
) -> None:
    _install_report_viewer_fakes(monkeypatch, report_viewer, pdf_calls)
    monkeypatch.setattr(
        report_viewer,
        "get_missing_tasks",
        lambda ticker, trade_date, active_only=True, run_id="": [],
    )


def test_pdf_is_generated_and_downloadable_when_missing_data_remains(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes(monkeypatch, report_viewer, pdf_calls)

    report_viewer.render_report(
        {"missing_data_complete": False},
        ticker="300476",
        trade_date="2026-06-04",
        signal="HOLD",
    )

    assert len(pdf_calls) == 1
    assert any(
        download["label"] == "📄 下载 PDF"
        and download["data"] == b"%PDF-current-report"
        for download in fake_st.downloads
    )
    missing_buttons = [button for button in fake_st.buttons if button["label"] == "取数缺口 (1)"]
    assert missing_buttons
    assert missing_buttons[0].get("disabled") is False
    assert any("PDF 会按当前已有内容生成" in caption for caption in fake_st.captions)


def test_requires_reanalysis_keeps_current_pdf_downloadable(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes_without_missing(monkeypatch, report_viewer, pdf_calls)

    report_viewer.render_report(
        {"missing_data_requires_reanalysis": True},
        ticker="300476",
        trade_date="2026-06-04",
        signal="HOLD",
    )

    assert len(pdf_calls) == 1
    assert any(download["label"] == "📄 下载 PDF" for download in fake_st.downloads)
    assert any(
        button["label"] == "需重新分析" and button.get("disabled") is False
        for button in fake_st.buttons
    )
    assert any("当前 PDF 仍基于旧报告内容" in caption for caption in fake_st.captions)


def test_no_missing_data_shows_disabled_clean_status(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes_without_missing(monkeypatch, report_viewer, pdf_calls)

    report_viewer.render_report(
        {"missing_data_complete": True, "missing_data_tasks": []},
        ticker="300476",
        trade_date="2026-06-04",
        signal="HOLD",
    )

    assert any(
        button["label"] == "✅ 无取数缺口" and button.get("disabled") is True
        for button in fake_st.buttons
    )
    assert any(download["label"] == "📄 下载 PDF" for download in fake_st.downloads)


def test_retry_missing_button_is_above_missing_task_details(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes(monkeypatch, report_viewer, pdf_calls)

    report_viewer._render_missing_data_panel(
        {"missing_data_complete": False},
        ticker="300476",
        trade_date="2026-06-04",
        key_suffix="missing-panel",
    )

    retry_index = fake_st.events.index(("button", "重新取数这些缺失项"))
    first_task_index = fake_st.events.index(("markdown", "**1. 基本面 · 综合基本面**"))

    assert retry_index < first_task_index


def test_reanalysis_starts_a_fresh_run(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    key = "reanalyze_after_missing_300476_2026-06-04_panel"
    fake_st.button_returns[key] = True

    try:
        report_viewer._start_reanalysis_button(
            "300476", "2026-06-04", "panel"
        )
    except AssertionError as exc:
        assert str(exc) == "rerun should not be triggered in this test"

    assert fake_st.session_state["start_analysis"] == {
        "ticker": "300476",
        "trade_date": "2026-06-04",
        "fresh": True,
    }


def test_render_report_flags_implausible_legacy_token_metrics(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes_without_missing(monkeypatch, report_viewer, pdf_calls)

    report_viewer.render_report(
        {
            "final_trade_decision": "Hold",
            "run_metrics": {
                "provider": "opencodego",
                "default_model": "deepseek-v4.1-flash",
                "llm_calls": 41,
                "llm_errors": 0,
                "tokens_in": 338_551_926,
                "tokens_out": 25_623_611,
                "tokens_total": 364_175_537,
                "estimated_cost_usd": None,
                "avg_llm_latency_ms": 14178.0,
                "max_llm_latency_ms": 48575.5,
                "evidence_count": 78,
                "tool_failure_rate": 0.0,
                "missing_task_count": 0,
                "missing_field_count": 0,
                "by_model": {
                    "deepseek-v4.1-flash": {
                        "calls": 41,
                        "tokens_in": 338_551_926,
                        "tokens_out": 25_623_611,
                        "latency_ms": 581297.0,
                    }
                },
            },
        },
        ticker="601898",
        trade_date="2026-12-22",
        signal="Underweight",
    )

    joined = "\n".join(fake_st.markdowns)
    assert "统计异常" in joined
    assert "338,551,926" not in joined
    assert any("异常的 Token 用量" in text for _, text in fake_st.messages)


def test_render_report_shows_quality_review_when_present(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes_without_missing(monkeypatch, report_viewer, pdf_calls)

    report_viewer.render_report(
        {
            "final_trade_decision": "Hold",
            "data_quality_summary": "质量门控摘要：冲突 0 项",
        },
        ticker="300476",
        trade_date="2026-06-04",
        signal="Hold",
    )

    assert any("质量门控摘要" in text for text in fake_st.markdowns)


def test_render_report_notes_missing_quality_review_for_old_reports(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes_without_missing(monkeypatch, report_viewer, pdf_calls)

    report_viewer.render_report(
        {"final_trade_decision": "Hold"},
        ticker="300476",
        trade_date="2026-06-04",
        signal="Hold",
    )

    assert any("没有质量审核摘要" in caption for caption in fake_st.captions)
    assert any("建议重新分析" in caption for caption in fake_st.captions)
    assert any(button["label"] == "重新分析旧报告" for button in fake_st.buttons)


def test_render_report_shows_dual_horizon_and_final_decision(monkeypatch):
    fake_st = _FakeStreamlit()
    report_viewer = _load_report_viewer(monkeypatch, fake_st)
    pdf_calls: list[tuple[Any, ...]] = []
    _install_report_viewer_fakes_without_missing(monkeypatch, report_viewer, pdf_calls)

    state = {
        "final_trade_decision": (
            "**Rating**: Overweight\n\n"
            "**Position Rating (20d)**: Underweight\n"
            "**Position Action (20d)**: Trim / 1/3\n"
            "**Position Rating (60d)**: Overweight\n"
            "**Position Action (60d)**: Hold / cap at 3%\n"
            "**Conflict**: Yes\n"
            "**Conflict Note**: 短期技术面偏弱。\n"
        ),
        "investment_plan": "**Recommendation**: Overweight",
        "market_report": "市场报告",
    }

    report_viewer.render_report(
        state,
        ticker="300476",
        trade_date="2026-06-04",
        signal="Overweight",
    )

    joined = "\n".join(fake_st.markdowns)
    assert "短期（20日）" in joined
    assert "中期（60日）" in joined
    assert "最终决策（组合经理 · 20日/60日）" in joined
    assert "研究经理投资计划" in joined
    assert "短期技术面偏弱" in "\n".join(text for _, text in fake_st.messages)
