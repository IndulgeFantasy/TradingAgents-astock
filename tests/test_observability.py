"""Run metrics, cumulative token/cost budgets and final snapshots."""

from __future__ import annotations

import logging

from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, LLMResult

from tradingagents.agents.utils.run_budget import (
    PARTIAL_REPORT_MARKER,
    budget_exhausted_reason,
    force_partial_report,
    new_analysis_budget,
)
from tradingagents.observability import (
    RunMetrics,
    RunMetricsCallbackHandler,
    drop_run_metrics,
    finalize_run_metrics,
    get_run_metrics,
    register_run_metrics,
    run_limit_hit,
)


def _priced_metrics(**kwargs) -> RunMetrics:
    defaults = dict(
        run_id="run-1",
        token_budget=None,
        cost_budget_usd=None,
        model_pricing={
            "test-model": {
                "input_per_million": 1.0,
                "output_per_million": 2.0,
            }
        },
    )
    defaults.update(kwargs)
    return RunMetrics(**defaults)


def test_record_llm_accumulates_tokens_latency_and_cost():
    metrics = _priced_metrics()
    metrics.record_llm(
        model="test-model",
        input_tokens=1_000_000,
        output_tokens=500_000,
        latency_ms=120.0,
    )
    snapshot = metrics.snapshot()

    assert snapshot["llm_calls"] == 1
    assert snapshot["tokens_total"] == 1_500_000
    assert snapshot["estimated_cost_usd"] == 2.0
    assert snapshot["cost_complete"] is True
    assert snapshot["avg_llm_latency_ms"] == 120.0
    assert snapshot["by_model"]["test-model"]["estimated_cost_usd"] == 2.0


def test_unpriced_model_is_reported():
    metrics = RunMetrics(run_id="run-2", model_pricing={})
    metrics.record_llm(model="mystery", input_tokens=10, output_tokens=5)
    snapshot = metrics.snapshot()

    assert snapshot["estimated_cost_usd"] is None
    assert snapshot["cost_complete"] is False
    assert snapshot["unpriced_models"] == ["mystery"]


def test_token_budget_is_enforced_through_registry():
    register_run_metrics(
        "run-token",
        {"analysis_token_budget": 100, "quick_think_llm": "test-model"},
    )
    metrics = get_run_metrics("run-token")
    metrics.record_llm(model="test-model", input_tokens=60, output_tokens=10)
    assert run_limit_hit("run-token", "tokens") is False
    metrics.record_llm(model="test-model", input_tokens=40, output_tokens=0)
    assert run_limit_hit("run-token", "tokens") is True

    state = {
        "evidence_run_id": "run-token",
        "analysis_budget": new_analysis_budget({}),
        "messages": [],
    }
    assert budget_exhausted_reason(state, []) == "tokens"
    drop_run_metrics("run-token")


def test_cost_budget_is_enforced_through_registry():
    register_run_metrics(
        "run-cost",
        {
            "analysis_cost_budget_usd": 0.5,
            "model_pricing": {
                "test-model": {
                    "input_per_million": 1.0,
                    "output_per_million": 0.0,
                }
            },
        },
    )
    metrics = get_run_metrics("run-cost")
    metrics.record_llm(model="test-model", input_tokens=1_000_000)
    assert run_limit_hit("run-cost", "cost") is True

    state = {
        "evidence_run_id": "run-cost",
        "analysis_budget": new_analysis_budget({}),
        "messages": [],
    }
    assert budget_exhausted_reason(state, []) == "cost"
    drop_run_metrics("run-cost")


def test_finalize_attaches_artifact_counters_and_drops_registry():
    register_run_metrics("run-final", {"quick_think_llm": "test-model"})
    metrics = get_run_metrics("run-final")
    metrics.record_llm(model="test-model", input_tokens=10, output_tokens=5)

    state = {
        "evidence_records": [
            {"status": "error", "injection_flags": {"suspicious": True}},
            {"status": "success", "injection_flags": {"suspicious": False}},
        ],
        "missing_data_tasks": [
            {
                "field_states": [
                    {"state": "missing"},
                    {"state": "empty"},
                ]
            }
        ],
        "analysis_budget": {"limits_hit": ["steps"]},
    }
    snapshot = finalize_run_metrics("run-final", state)

    assert snapshot["evidence_count"] == 2
    assert snapshot["tool_failures"] == 1
    assert snapshot["tool_failure_rate"] == 0.5
    assert snapshot["injection_flagged_count"] == 1
    assert snapshot["missing_task_count"] == 1
    assert snapshot["missing_field_count"] == 1
    assert set(snapshot["budget_limits_hit"]) == {"steps"}
    assert snapshot["budget_limit_count"] == 1
    assert get_run_metrics("run-final") is None


def test_implausible_usage_is_ignored_in_run_metrics():
    metrics = _priced_metrics(
        provider="opencodego", default_model="deepseek-v4.1-flash"
    )
    handler = RunMetricsCallbackHandler(metrics)
    message = AIMessage(
        content="ok",
        usage_metadata={
            "input_tokens": 338_551_926,
            "output_tokens": 25_623_611,
            "total_tokens": 364_175_537,
        },
        response_metadata={"model_name": "deepseek-v4.1-flash"},
    )
    response = LLMResult(generations=[[ChatGeneration(text="ok", message=message)]])

    handler.on_llm_start(
        {}, [], run_id="call-bad", invocation_params={"model": "deepseek-v4.1-flash"}
    )
    handler.on_llm_end(response, run_id="call-bad")

    snapshot = metrics.snapshot()
    assert snapshot["llm_calls"] == 1
    assert snapshot["tokens_in"] == 0
    assert snapshot["tokens_out"] == 0
    assert snapshot["usage_anomalies"] == 1


def test_stats_callback_ignores_implausible_usage():
    from tradingagents.utils.stats_handler import StatsCallbackHandler
    from langchain_core.messages import AIMessage as _Message

    stats = StatsCallbackHandler(
        provider="opencodego", model="deepseek-v4.1-flash"
    )
    bad_message = _Message(
        content="ok",
        usage_metadata={
            "input_tokens": 8_000_000,
            "output_tokens": 500_000,
            "total_tokens": 8_500_000,
        },
        response_metadata={"model_name": "deepseek-v4.1-flash"},
    )
    good_message = _Message(
        content="ok",
        usage_metadata={
            "input_tokens": 1_000,
            "output_tokens": 200,
            "total_tokens": 1_200,
        },
        response_metadata={"model_name": "deepseek-v4.1-flash"},
    )
    stats.on_chat_model_start({}, [[]], run_id="bad")
    stats.on_llm_end(
        LLMResult(
            generations=[[ChatGeneration(text="ok", message=bad_message)]]
        ),
        run_id="bad",
    )
    stats.on_chat_model_start({}, [[]], run_id="good")
    stats.on_llm_end(
        LLMResult(
            generations=[[ChatGeneration(text="ok", message=good_message)]]
        ),
        run_id="good",
    )

    result = stats.get_stats()
    assert result["llm_calls"] == 2
    assert result["tokens_in"] == 1_000
    assert result["tokens_out"] == 200
    assert result["usage_anomalies"] == 1


def test_callback_handler_records_usage_and_model():
    metrics = _priced_metrics()
    handler = RunMetricsCallbackHandler(metrics)
    message = AIMessage(
        content="ok",
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        response_metadata={"model_name": "test-model"},
    )
    response = LLMResult(
        generations=[[ChatGeneration(text="ok", message=message)]]
    )

    handler.on_llm_start({}, [], run_id="call-1", invocation_params={"model": "test-model"})
    handler.on_llm_end(response, run_id="call-1")

    snapshot = metrics.snapshot()
    assert snapshot["llm_calls"] == 1
    assert snapshot["tokens_in"] == 10
    assert snapshot["tokens_out"] == 5
    assert snapshot["by_model"]["test-model"]["calls"] == 1


def test_token_budget_stub_skips_llm_when_no_data():
    register_run_metrics("run-stub", {"analysis_token_budget": 1})
    get_run_metrics("run-stub").record_llm(model="m", input_tokens=2)

    called = {"llm": False}

    def fake_llm(value):
        called["llm"] = True
        return AIMessage(content="should not run")

    from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

    prompt = ChatPromptTemplate.from_messages(
        [("system", "system"), MessagesPlaceholder(variable_name="messages")]
    )
    state = {
        "evidence_run_id": "run-stub",
        "analysis_budget": new_analysis_budget({}),
        "messages": [],
    }
    _result, report, budget = force_partial_report(
        prompt, fake_llm, state, "market", "tokens"
    )

    assert called["llm"] is False
    assert report.startswith(PARTIAL_REPORT_MARKER)
    assert budget["limits_hit"] == ["tokens"]
    drop_run_metrics("run-stub")


def test_normalized_openai_stream_keeps_single_usage_chunk():
    from tradingagents.llm_clients.openai_client import _keep_first_stream_usage

    def chunk(text, usage):
        return ChatGenerationChunk(
            message=AIMessageChunk(content=text, usage_metadata=usage)
        )

    chunks = [
        chunk("a", None),
        chunk(
            "b",
            {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        ),
        chunk(
            "c",
            {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        ),
    ]

    out = list(_keep_first_stream_usage(iter(chunks)))

    usages = [c.message.usage_metadata for c in out if c.message.usage_metadata]
    assert usages == [{"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}]
    assert "".join(str(c.message.content) for c in out) == "abc"


def test_usage_anomaly_warning_is_logged_once(caplog):
    from tradingagents.llm_clients.contracts import log_usage_anomaly_once

    with caplog.at_level(logging.WARNING):
        assert log_usage_anomaly_once(
            provider="unit", model="unit-model", raw_input=987654321, raw_output=123456789
        ) is True
        assert log_usage_anomaly_once(
            provider="unit", model="unit-model", raw_input=987654321, raw_output=123456789
        ) is False
        assert log_usage_anomaly_once(
            provider="unit", model="unit-model", raw_input=987654322, raw_output=123456789
        ) is True

    messages = [
        record.getMessage()
        for record in caplog.records
        if "忽略异常的 LLM usage" in record.getMessage()
    ]
    assert len(messages) == 2
