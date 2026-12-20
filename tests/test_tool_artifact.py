"""A content-and-artifact tool keeps its text and exposes structured provenance."""

from __future__ import annotations

from pathlib import Path

from langchain_core.messages import ToolMessage

from tradingagents.agents.utils import playwright_tools as pt
from tradingagents.contracts.tools import Provenance, ToolResult

GOLDEN = Path(__file__).parent / "golden" / "tools" / "get_stock_kline_full.txt"
QUARTERLY_GOLDEN = (
    Path(__file__).parent / "golden" / "tools" / "get_financial_quarterly.txt"
)


class _FakeClient:
    def stock_kline_full(self, code, days, fqt=None):
        return {"success": False, "error": "not used"}


def _fake_series():
    from tradingagents.dataflows.qfq_daily import QfqSeries

    return QfqSeries(
        code="688017",
        bars=[
            {
                "date": "2026-01-02",
                "open": 10.4,
                "high": 10.6,
                "low": 10.3,
                "close": 10.5,
                "pctChg": 1.2,
                "turnover": 2.3,
                "volume": 12345.0,
                "amplitude": 2.0,
            },
            {
                "date": "2026-01-05",
                "open": 10.6,
                "high": 10.9,
                "low": 10.5,
                "close": 10.8,
                "pctChg": 2.857,
                "turnover": 3.1,
                "volume": 23456.0,
                "amplitude": 2.0,
            },
        ],
        source="playwright/eastmoney",
        basis="qfq",
        as_of="2026-01-05",
        fetched_at="2026-01-05T15:00:00",
        revision="final",
        stock_name="测试股份",
        limit_prices={
            "limit_up": 11.88,
            "limit_down": 9.72,
            "price": 10.8,
            "last_close": 10.5,
        },
    )


def _invoke(monkeypatch, **args):
    from tradingagents.dataflows import qfq_daily

    monkeypatch.setattr(qfq_daily, "get_qfq_daily", lambda *a, **k: _fake_series())
    call = {
        "name": "get_stock_kline_full",
        "args": {"code": "688017", "curr_date": "2026-01-05", "days": 3, **args},
        "id": "call_1",
        "type": "tool_call",
    }
    return pt.get_stock_kline_full.invoke(call)


def test_kline_text_is_byte_identical_and_carries_an_artifact(monkeypatch):
    message = _invoke(monkeypatch)

    assert isinstance(message, ToolMessage)
    assert message.content == GOLDEN.read_text(encoding="utf-8")
    assert isinstance(message.artifact, ToolResult)
    assert message.artifact.text == message.content
    assert message.artifact.provenance.source == "playwright/eastmoney"
    assert message.artifact.provenance.as_of == "2026-01-05"
    assert message.artifact.provenance.revision == "final"
    assert message.artifact.provenance.subject == "688017"
    assert message.artifact.payload["records"][0]["close"] == 10.5


def test_tool_error_is_text_without_an_artifact(monkeypatch):
    monkeypatch.setattr(pt, "_get_client", lambda: _FakeClient())
    call = {
        "name": "get_stock_kline_full",
        "args": {"code": "688017", "curr_date": "not-a-date", "days": 3},
        "id": "call_2",
        "type": "tool_call",
    }
    message = pt.get_stock_kline_full.invoke(call)

    assert isinstance(message, ToolMessage)
    assert message.content.startswith("[K线增强] curr_date 格式错误")
    assert message.artifact is None


def test_financial_quarterly_text_is_byte_identical_and_carries_an_artifact(
    monkeypatch,
):
    period = {
        "period": "2025-09-30",
        "report_date": "2025-09-30",
        "YOYNI_label": "10.0%",
        "YOYRevenue_label": "5.0%",
        "YOYCoreProfit_label": "8.0%",
        "ROE_label": "12.0%",
        "GrossMargin_label": "30.0%",
        "NetMargin_label": "15.0%",
        "DebtRatio_label": "40.0%",
        "ROEDiluted_label": "11.5%",
        "EPS": 1.23,
        "CFOToNP": 1.1,
        "Revenue": 100.0,
        "NetProfit": 15.0,
        "CoreProfit": 14.0,
        "BPS": 8.0,
        "CapitalReserve": 2.0,
        "RetainedEarning": 3.0,
        "CFPS": 1.05,
        "OperatingCycle": 120.0,
        "InventoryTurnover": 5.0,
        "InventoryDays": 72.0,
        "ReceivableDays": 48.0,
        "CurrentRatio": 1.8,
        "QuickRatio": 1.2,
        "ConservativeQuickRatio": 1.0,
        "EquityRatio": 0.6,
    }

    class _QuarterlyClient:
        def financial_quarterly(self, code):
            return {
                "success": True,
                "data": [period],
                "changes": [],
                "audit": [],
                "assets": [],
                "liabilities": [],
                "balance_sheet": {},
                "income_statement": {},
                "cash_flow": {},
            }

    monkeypatch.setattr(pt, "_get_client", lambda: _QuarterlyClient())
    message = pt.get_financial_quarterly.invoke(
        {
            "name": "get_financial_quarterly",
            "args": {"code": "688017", "curr_date": "2025-12-31"},
            "id": "call_3",
            "type": "tool_call",
        }
    )

    assert message.content == QUARTERLY_GOLDEN.read_text(encoding="utf-8")
    assert isinstance(message.artifact, ToolResult)
    assert message.artifact.provenance.source == "同花顺F10"
    assert message.artifact.provenance.as_of == "2025-12-31"
    assert message.artifact.provenance.revision == "final"
    assert message.artifact.payload["latest"]["period"] == "2025-09-30"


def test_routed_tools_keep_text_and_attach_provenance(monkeypatch):
    from tradingagents.agents.utils import core_stock_tools, signal_data_tools

    text = "Source: 东财push2his\nas of 2026-01-05\nclose 10.80"
    monkeypatch.setattr(core_stock_tools, "route_to_vendor", lambda *args: text)
    monkeypatch.setattr(signal_data_tools, "route_to_vendor", lambda *args: text)

    cases = [
        (
            core_stock_tools.get_stock_data,
            {"symbol": "688017", "start_date": "2026-01-01", "end_date": "2026-01-05"},
            "688017",
        ),
        (
            signal_data_tools.get_fund_flow,
            {"ticker": "688017", "curr_date": "2026-01-05", "include_history": False},
            "688017",
        ),
        (
            signal_data_tools.get_dragon_tiger_board,
            {"ticker": "688017", "curr_date": "2026-01-05", "look_back_days": 30},
            "688017",
        ),
    ]

    for tool, args, subject in cases:
        message = tool.invoke(
            {"name": tool.name, "args": args, "id": "call_x", "type": "tool_call"}
        )
        assert message.content == text
        assert isinstance(message.artifact, ToolResult)
        assert message.artifact.provenance.source == "东财push2his"
        assert message.artifact.provenance.as_of == "2026-01-05"
        assert message.artifact.provenance.subject == subject


def test_evidence_prefers_artifact_provenance(tmp_path, monkeypatch):
    from tradingagents.dataflows import evidence as evidence_module

    monkeypatch.setattr(evidence_module, "_EVIDENCE_DIR", tmp_path / "evidence")
    artifact = ToolResult(
        text="text without a source line",
        provenance=Provenance(
            source="artifact-source",
            as_of="2026-01-05",
            revision="final",
            fallback="artifact-fallback",
            subject="688017",
        ),
    )

    record = evidence_module.record_tool_evidence(
        ticker="688017",
        trade_date="2026-01-05",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="text without a source line",
        artifact=artifact,
    )

    assert record is not None
    assert record["source"] == "artifact-source"
    assert record["as_of"] == "2026-01-05"
    assert record["revision"] == "final"
    assert record["fallback"] == "artifact-fallback"


def test_evidence_still_parses_text_without_an_artifact(tmp_path, monkeypatch):
    from tradingagents.dataflows import evidence as evidence_module

    monkeypatch.setattr(evidence_module, "_EVIDENCE_DIR", tmp_path / "evidence")

    record = evidence_module.record_tool_evidence(
        ticker="688017",
        trade_date="2026-01-05",
        stage="market",
        tool_name="get_stock_kline_full",
        args={},
        content="Source: 东财push2his\nas of 2026-01-05\nclose 10.80",
    )

    assert record is not None
    assert record["source"] == "东财push2his"
    assert record["as_of"] == "2026-01-05"


def test_financial_quarterly_slims_model_text_but_keeps_full_artifact(monkeypatch):
    from datetime import date

    periods = [
        "2024-12-31", "2024-09-30", "2024-06-30", "2024-03-31",
        "2023-12-31", "2023-09-30", "2023-06-30", "2022-12-31",
        "2022-09-30", "2022-06-30", "2022-03-31", "2021-12-31",
        "2021-09-30", "2021-06-30", "2021-03-31", "2020-12-31",
        "2020-09-30", "2020-06-30", "2020-03-31", "2019-12-31",
    ]
    period = {
        "period": "2024Q4",
        "report_date": "2024-12-31",
        "YOYNI_label": "10.0%",
        "YOYRevenue_label": "5.0%",
        "YOYCoreProfit_label": "8.0%",
        "ROE_label": "12.0%",
        "GrossMargin_label": "30.0%",
        "NetMargin_label": "15.0%",
        "DebtRatio_label": "40.0%",
        "ROEDiluted_label": "11.5%",
        "EPS": 1.23,
        "CFOToNP": 1.1,
        "Revenue": 100.0,
        "NetProfit": 15.0,
        "CoreProfit": 14.0,
        "BPS": 8.0,
        "CapitalReserve": 2.0,
        "RetainedEarning": 3.0,
        "CFPS": 1.05,
        "OperatingCycle": 120.0,
        "InventoryTurnover": 5.0,
        "InventoryDays": 72.0,
        "ReceivableDays": 48.0,
        "CurrentRatio": 1.8,
        "QuickRatio": 1.2,
        "ConservativeQuickRatio": 1.0,
        "EquityRatio": 0.6,
    }
    statement = {
        "periods": periods,
        "items": {
            "货币资金": [f"{i}.00" for i in range(len(periods))],
            "存货": [f"{i * 2}.00" for i in range(len(periods))],
        },
        "yoy": {"货币资金": [f"{i}%" for i in range(len(periods))]},
    }

    class _Client:
        def financial_quarterly(self, code):
            return {
                "success": True,
                "data": [period],
                "changes": [],
                "audit": [],
                "assets": [],
                "liabilities": [],
                "balance_sheet": statement,
                "income_statement": {},
                "cash_flow": {},
            }

    monkeypatch.setattr(pt, "_get_client", lambda: _Client())
    message = pt.get_financial_quarterly.invoke(
        {
            "name": "get_financial_quarterly",
            "args": {"code": "688017", "curr_date": date.today().isoformat()},
            "id": "call_q_slim",
            "type": "tool_call",
        }
    )
    text = message.content
    assert "显示第 1-8 期" in text
    assert "2024-12-31" in text
    assert "2022-09-30" not in text
    assert "2019-12-31" not in text
    artifact = message.artifact
    assert isinstance(artifact, ToolResult)
    assert "2022-09-30" in artifact.payload["full_content"]
    assert "2019-12-31" in artifact.payload["full_content"]
    assert artifact.payload["full_content_chars"] > len(text)
    paged = pt.get_financial_quarterly.invoke(
        {
            "name": "get_financial_quarterly",
            "args": {
                "code": "688017",
                "curr_date": date.today().isoformat(),
                "statement_offset": 8,
            },
            "id": "call_q_page2",
            "type": "tool_call",
        }
    )
    assert "显示第 9-16 期" in paged.content
    assert "2022-09-30" in paged.content
