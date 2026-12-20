"""ToolNode wrapper prefixes evidence ids without changing missing-data behavior."""

from __future__ import annotations

import types

import pytest
from langchain_core.messages import ToolMessage

from tradingagents.dataflows import evidence, missing_data


@pytest.fixture()
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    monkeypatch.setattr(missing_data, "_MISSING_DATA_TASKS_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(missing_data, "_MISSING_DATA_CACHE_DIR", tmp_path / "cache")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600519", "2026-12-08")
    yield


def test_wrapper_prefixes_tool_message(stores):
    request = types.SimpleNamespace(
        state={"company_of_interest": "600519", "trade_date": "2026-12-08"},
        tool_call={"name": "get_stock_kline_full", "args": {"ticker": "600519"}, "id": "call-1"},
    )

    def execute(_request):
        return ToolMessage(
            content="# K线\n数据源: 通达信\n分析日: 2026-12-08\nclose=10",
            name="get_stock_kline_full",
            tool_call_id="call-1",
        )

    response = missing_data.make_tool_call_recorder("market")(request, execute)

    assert isinstance(response, ToolMessage)
    assert response.content.startswith("[e1] get_stock_kline_full")
    assert "source: 通达信" in response.content
    assert response.tool_call_id == "call-1"
    records = evidence.get_evidence("600519", "2026-12-08")
    assert records[0]["tool"] == "get_stock_kline_full"
    assert records[0]["source"] == "通达信"


def test_wrapper_soft_caps_model_content_but_keeps_full_ledger(stores, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_TOOL_MESSAGE_MAX_CHARS", "1000")
    from tradingagents.dataflows import run_memo

    run_memo.clear(run_memo.scope_for("600519", "2026-12-08", ""))
    request = types.SimpleNamespace(
        state={"company_of_interest": "600519", "trade_date": "2026-12-08"},
        tool_call={
            "name": "get_stock_kline_full",
            "args": {"ticker": "600519"},
            "id": "call-big",
        },
    )
    big = "# K线\n" + "\n".join(f"row{i:04d} | " + "x" * 60 for i in range(500))

    def execute(_request):
        return ToolMessage(
            content=big,
            name="get_stock_kline_full",
            tool_call_id="call-big",
        )

    response = missing_data.make_tool_call_recorder("market")(request, execute)

    assert isinstance(response, ToolMessage)
    assert response.content.startswith("[e1] get_stock_kline_full")
    assert "模型侧输出已截断" in response.content
    assert "证据记录 [e1]" in response.content
    assert len(response.content) <= 1200
    assert len(response.content) < len(big)
    record = evidence.get_evidence("600519", "2026-12-08")[0]
    assert record["content"] == big
    assert record["chars"] == len(big)
