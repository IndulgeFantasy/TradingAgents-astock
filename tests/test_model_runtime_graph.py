"""The graph wires normalized runtimes without changing the LangChain surface."""

from __future__ import annotations

import types

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph import trading_graph as tg


class _FakeModel:
    def bind_tools(self, tools, **kwargs):
        return self

    def with_structured_output(self, schema, **kwargs):
        return self

    def invoke(self, *args, **kwargs):
        return types.SimpleNamespace(content="ok")


class _FakeClient:
    def get_llm(self, **kwargs):
        return _FakeModel()


def test_runtime_works_on_the_right_of_a_prompt_pipe():
    from langchain_core.messages import AIMessage
    from langchain_core.prompts import ChatPromptTemplate

    from tradingagents.llm_clients.runtime import ModelRuntime

    class _Model:
        def invoke(self, input, config=None, **kwargs):
            return AIMessage(content="ok")

    runtime = ModelRuntime(provider="fake", model="fake", langchain_model=_Model())
    chain = ChatPromptTemplate.from_messages([("human", "{q}")]) | runtime

    assert chain.invoke({"q": "hello"}).content == "ok"


def test_graph_builds_runtimes_for_quick_deep_and_roles(monkeypatch, tmp_path):
    monkeypatch.setattr(tg, "create_llm_client", lambda *args, **kwargs: _FakeClient())
    config = {
        **DEFAULT_CONFIG,
        "data_cache_dir": str(tmp_path / "cache"),
        "results_dir": str(tmp_path / "results"),
        "memory_log_path": str(tmp_path / "memory.md"),
        "llm_provider": "openai",
        "quick_think_llm": "gpt-5.4-mini",
        "deep_think_llm": "gpt-5.4",
        "role_llms": {"bull": {"provider": "openai", "model": "gpt-5.4"}},
    }

    graph = tg.TradingAgentsGraph(["market"], config=config)

    assert graph.runtime_for("market").provider == "openai"
    assert graph.runtime_for("market").model == "gpt-5.4-mini"
    assert graph.runtime_for("portfolio_manager").model == "gpt-5.4"
    assert graph.runtime_for("bull").model == "gpt-5.4"
    assert graph.deep_runtime.context_window == 1_000_000
    graph.close_graph_run()
