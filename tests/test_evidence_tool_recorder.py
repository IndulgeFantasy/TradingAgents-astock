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
