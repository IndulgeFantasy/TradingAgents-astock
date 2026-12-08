"""Model adapter contracts, registry and error normalization."""

from __future__ import annotations

import types

import pytest

from tradingagents.llm_clients.contracts import (
    ModelErrorKind,
    ModelInvocationError,
    ModelUsage,
)
from tradingagents.llm_clients.errors import classify_exception
from tradingagents.llm_clients.factory import _OPENAI_COMPATIBLE
from tradingagents.llm_clients.openai_client import _PROVIDER_CONFIG
from tradingagents.llm_clients.registry import (
    PROVIDER_SPECS,
    context_window_for_model,
    get_provider_spec,
)
from tradingagents.llm_clients.runtime import ModelRuntime


class _FakeModel:
    def __init__(self, *, fail: Exception | None = None):
        self.fail = fail
        self.bound = None
        self.schema = None

    def invoke(self, input, config=None, **kwargs):
        if self.fail:
            raise self.fail
        return types.SimpleNamespace(
            content="answer",
            usage_metadata={"input_tokens": 5, "output_tokens": 2},
        )

    def stream(self, input, config=None, **kwargs):
        if self.fail:
            raise self.fail
        for text in ("a", "b"):
            yield types.SimpleNamespace(content=text)

    def bind_tools(self, tools, **kwargs):
        self.bound = tools
        return self

    def with_structured_output(self, schema, **kwargs):
        self.schema = schema
        return self


def test_registry_covers_factory_and_default_endpoints():
    assert "openai_compatible" in _OPENAI_COMPATIBLE
    assert set(_PROVIDER_CONFIG) == {
        name
        for name, spec in PROVIDER_SPECS.items()
        if spec.kind == "openai_compatible" and spec.default_base_url
    }
    assert get_provider_spec(" DeepSeek ").name == "deepseek"
    with pytest.raises(ValueError, match="Unsupported"):
        get_provider_spec("nope")


def test_context_window_known_unknown_and_override(monkeypatch):
    assert context_window_for_model("openai", "gpt-5.4") == 1_000_000
    assert context_window_for_model("openai", "unknown-model") is None
    monkeypatch.setenv("TRADINGAGENTS_CONTEXT_WINDOW", "64000")
    assert context_window_for_model("openai", "unknown-model") == 64_000


def test_runtime_invoke_usage_and_capabilities():
    runtime = ModelRuntime(
        provider="openai",
        model="gpt-5.4",
        langchain_model=_FakeModel(),
        context_window=1_000_000,
    )
    result = runtime.invoke("hi")
    assert result.content == "answer"
    assert runtime.usage_from_message(result).to_dict() == {
        "input_tokens": 5,
        "output_tokens": 2,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    assert runtime.descriptor.context_window == 1_000_000
    assert runtime.descriptor.supports_structured_output


def test_runtime_bind_tools_and_structured_output_delegate():
    fake = _FakeModel()
    runtime = ModelRuntime(provider="openai", model="gpt-5.4", langchain_model=fake)
    runtime.bind_tools(["tool"])
    runtime.with_structured_output("schema")
    assert fake.bound == ["tool"]
    assert fake.schema == "schema"


def test_runtime_normalizes_provider_error():
    runtime = ModelRuntime(
        provider="openai",
        model="gpt-5.4",
        langchain_model=_FakeModel(fail=RuntimeError("429 rate limit exceeded")),
    )
    with pytest.raises(ModelInvocationError) as caught:
        runtime.invoke("hi")
    assert caught.value.error.kind is ModelErrorKind.RATE_LIMITED
    assert caught.value.error.retryable


@pytest.mark.parametrize(
    "exc,kind,retryable",
    [
        (RuntimeError("invalid api key"), ModelErrorKind.AUTH, False),
        (RuntimeError("maximum context length exceeded"), ModelErrorKind.CONTEXT, False),
        (RuntimeError("insufficient_quota"), ModelErrorKind.QUOTA, False),
        (RuntimeError("connection reset"), ModelErrorKind.PROVIDER, True),
        (ValueError("bad request"), ModelErrorKind.UNKNOWN, False),
    ],
)
def test_error_classification_matrix(exc, kind, retryable):
    classified = classify_exception(exc, provider="x", model="y")
    assert classified.kind is kind
    assert classified.retryable is retryable


def test_usage_from_message_tolerates_missing_metadata():
    assert ModelUsage.from_message(types.SimpleNamespace()).to_dict() == {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
