"""Reasoning capture and replay-scope isolation."""

from __future__ import annotations

from langchain_core.messages import AIMessage

from tradingagents.llm_clients.base_client import normalize_content
from tradingagents.llm_clients.reasoning import (
    capture_reasoning,
    reasoning_text,
    replay_blocks,
    replay_scope,
)
from tradingagents.llm_clients.runtime import ModelRuntime


def test_capture_reasoning_keeps_text_and_opaque_blocks():
    response = AIMessage(
        content=[
            {"type": "thinking", "thinking": "check the cash flow", "signature": "sig-1"},
            {"type": "text", "text": "answer"},
        ]
    )
    captured = capture_reasoning(response)
    normalized = normalize_content(captured)

    assert normalized.content == "answer"
    assert normalized.additional_kwargs["reasoning_content"] == "check the cash flow"
    blocks = replay_blocks(normalized)
    assert blocks == (
        {"type": "thinking", "thinking": "check the cash flow", "signature": "sig-1"},
    )
    assert reasoning_text(normalized) == "check the cash flow"


def test_capture_reasoning_leaves_plain_text_alone():
    response = AIMessage(content="plain answer")
    capture_reasoning(response)
    assert "reasoning_content" not in response.additional_kwargs
    assert replay_blocks(response) == ()


def test_reasoning_text_reads_deepseek_additional_kwargs():
    message = AIMessage(
        content="answer",
        additional_kwargs={"reasoning_content": "deepseek chain"},
    )
    assert reasoning_text(message) == "deepseek chain"


def test_replay_scope_is_provider_endpoint_model_specific():
    a = replay_scope("openai", "https://relay.example/v1/", "gpt-5.4")
    b = replay_scope("openai", "https://relay.example/v1", "gpt-5.4")
    c = replay_scope("anthropic", "https://relay.example/v1", "gpt-5.4")
    d = replay_scope("openai", "https://relay.example/v1", "gpt-5.4-mini")
    assert a == b
    assert a != c
    assert a != d


def test_runtime_annotates_and_checks_replay_scope():
    runtime = ModelRuntime(
        provider="anthropic",
        model="claude-sonnet-4-6",
        base_url="https://api.anthropic.com",
        langchain_model=object(),
    )
    message = AIMessage(content="answer")
    runtime._annotate(message)
    assert message.response_metadata["_replay_scope"] == runtime.replay_scope
    assert runtime.replay_compatible_with(message)
    other = AIMessage(content="answer")
    other.response_metadata["_replay_scope"] = replay_scope(
        "openai", "https://api.openai.com/v1", "gpt-5.4"
    )
    assert not runtime.replay_compatible_with(other)
