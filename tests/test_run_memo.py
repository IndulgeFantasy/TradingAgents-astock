"""Per-run tool memoization: same run reuses, different runs do not."""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import ToolMessage

from tradingagents.dataflows import run_memo
from tradingagents.dataflows.missing_data import make_tool_call_recorder


def _request(tool="get_market_context", args=None, run_id="run-1", call_id="call-1"):
    return SimpleNamespace(
        state={
            "company_of_interest": "600050",
            "trade_date": "2026-12-11",
            "evidence_run_id": run_id,
        },
        tool_call={
            "name": tool,
            "args": args or {"curr_date": "2026-12-11"},
            "id": call_id,
        },
    )


def test_set_get_clear_and_scope_isolation():
    run_memo.clear("run-a")
    run_memo.clear("run-b")
    run_memo.set("run-a", "tool", {"x": 1}, "content", "artifact")

    assert run_memo.get("run-a", "tool", {"x": 1}) == ("content", "artifact")
    assert run_memo.get("run-b", "tool", {"x": 1}) is None
    assert run_memo.get("run-a", "other", {"x": 1}) is None

    run_memo.clear("run-a")
    assert run_memo.get("run-a", "tool", {"x": 1}) is None


def test_wrapper_memoizes_same_run_and_preserves_artifact(monkeypatch):
    import tradingagents.dataflows.missing_data as missing

    monkeypatch.setattr(missing, "cached_retry_output", lambda **kwargs: None)
    monkeypatch.setattr(missing, "record_tool_evidence", lambda **kwargs: None)
    monkeypatch.setattr(missing, "record_tool_result", lambda **kwargs: None)
    monkeypatch.setattr(
        missing.ToolResultCache, "from_env", classmethod(lambda cls: None)
    )
    run_memo.clear("run-1")

    calls = []

    def execute(request):
        calls.append(request.tool_call["id"])
        return ToolMessage(
            content="tool output",
            name=request.tool_call["name"],
            tool_call_id=request.tool_call["id"],
            status="success",
            artifact={"rows": 1},
        )

    wrapper = make_tool_call_recorder("market")
    first = wrapper(_request(call_id="call-1"), execute)
    second = wrapper(_request(call_id="call-2"), execute)

    assert calls == ["call-1"]
    assert first.content == "tool output"
    assert second.content == "tool output"
    assert second.artifact == {"rows": 1}


def test_wrapper_does_not_share_across_runs(monkeypatch):
    import tradingagents.dataflows.missing_data as missing

    monkeypatch.setattr(missing, "cached_retry_output", lambda **kwargs: None)
    monkeypatch.setattr(missing, "record_tool_evidence", lambda **kwargs: None)
    monkeypatch.setattr(missing, "record_tool_result", lambda **kwargs: None)
    monkeypatch.setattr(
        missing.ToolResultCache, "from_env", classmethod(lambda cls: None)
    )
    run_memo.clear("run-1")
    run_memo.clear("run-2")

    calls = []

    def execute(request):
        calls.append(request.state["evidence_run_id"])
        return ToolMessage(
            content="tool output",
            name=request.tool_call["name"],
            tool_call_id=request.tool_call["id"],
            status="success",
        )

    wrapper = make_tool_call_recorder("market")
    wrapper(_request(run_id="run-1", call_id="call-1"), execute)
    wrapper(_request(run_id="run-2", call_id="call-2"), execute)

    assert calls == ["run-1", "run-2"]


def test_failure_is_not_cached(monkeypatch):
    import tradingagents.dataflows.missing_data as missing

    monkeypatch.setattr(missing, "cached_retry_output", lambda **kwargs: None)
    monkeypatch.setattr(missing, "record_tool_evidence", lambda **kwargs: None)
    monkeypatch.setattr(missing, "record_tool_result", lambda **kwargs: None)
    monkeypatch.setattr(
        missing.ToolResultCache, "from_env", classmethod(lambda cls: None)
    )
    run_memo.clear("run-1")

    calls = []

    def execute(request):
        calls.append(request.tool_call["id"])
        return ToolMessage(
            content="failed",
            name=request.tool_call["name"],
            tool_call_id=request.tool_call["id"],
            status="error",
        )

    wrapper = make_tool_call_recorder("market")
    wrapper(_request(call_id="call-1"), execute)
    wrapper(_request(call_id="call-2"), execute)

    assert calls == ["call-1", "call-2"]
