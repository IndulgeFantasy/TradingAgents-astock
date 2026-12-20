"""Context-window budget: shorten before the provider rejects the request."""

from __future__ import annotations

import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda

from tradingagents.llm_clients.budget import (
    BudgetedRunnable,
    ContextBudget,
    _shorten,
)
from tradingagents.llm_clients.runtime import ModelRuntime


class _RecordingModel:
    def __init__(self):
        self.inputs = []

    def invoke(self, input, config=None, **kwargs):
        self.inputs.append(input)
        return AIMessage(content="ok")

    def bind_tools(self, tools, **kwargs):
        return RunnableLambda(lambda value: value)


def _messages():
    return [
        SystemMessage(content="system instructions"),
        HumanMessage(content="old question " * 100),
        AIMessage(content="old answer " * 100),
        ToolMessage(content="tool data " * 1000, tool_call_id="c1"),
        HumanMessage(content="latest question"),
    ]


def test_budget_shortens_old_tool_outputs_without_dropping_messages():
    budget = ContextBudget(context_window=2_000, max_output_tokens=200, reserve_tokens=200)
    messages = _messages()
    fitted = budget.fit_messages(messages)

    assert len(fitted) == len(messages)
    assert all(type(a) is type(b) for a, b in zip(fitted, messages))
    assert isinstance(fitted[3], ToolMessage)
    assert fitted[3].tool_call_id == "c1"
    assert len(fitted[3].content) < len(messages[3].content)
    assert "shortened" in fitted[3].content
    assert sum(len(str(m.content)) for m in fitted) < sum(
        len(str(m.content)) for m in messages
    )
    # The original conversation is not mutated.
    assert len(messages[3].content) == len("tool data " * 1000)


def test_budget_keeps_evidence_header_when_shortening():
    budget = ContextBudget(context_window=1_200, max_output_tokens=200, reserve_tokens=100)
    messages = [
        SystemMessage(content="system"),
        ToolMessage(content="[e7] get_stock_kline_full | as of 2026-12-08\n" + "data " * 1000, tool_call_id="c1"),
        HumanMessage(content="latest"),
    ]
    fitted = budget.fit_messages(messages)
    assert fitted[1].content.startswith("[e7] get_stock_kline_full")
    assert "shortened" in fitted[1].content


def test_shorten_cuts_at_line_boundaries_for_tables():
    rows = "\n".join(f"row{i:<4} | {i:>6} | value" for i in range(200))
    text = "[e7] get_stock_data | as of 2026-01-05\n" + "date | close | volume\n" + rows

    shortened = _shorten(text, "\n[older tool result shortened to fit the context window]")

    assert shortened.startswith("[e7] get_stock_data")
    assert "date | close | volume" in shortened
    assert "[... " in shortened and "line(s) omitted]" in shortened
    # Every kept data row is whole: no row is cut in the middle.
    for line in shortened.splitlines():
        if line.startswith("row"):
            assert re.fullmatch(r"row\d+\s+\| +\d+ \| value", line), line


def test_shorten_keeps_a_single_long_line_as_prose():
    shortened = _shorten("x" * 1000, "\n[older message shortened to fit the context window]")
    assert shortened.startswith("x" * 240)
    assert "shortened" in shortened
    assert len(shortened) < 320


def test_shorten_uses_the_shared_budget_not_the_240_floor():
    rows = "\n".join(f"row{i} | value" for i in range(1_000))
    text = "[e7] get_stock_data | as of 2026-01-05\n" + rows
    shortened = _shorten(text, "\n[older tool result shortened]", limit=4_000)
    assert len(shortened) > 3_000
    assert "[... " in shortened


def test_fit_messages_keeps_more_than_240_chars_per_tool_result():
    budget = ContextBudget(
        context_window=10_000, max_output_tokens=1_000, reserve_tokens=1_000
    )
    rows = "\n".join(f"row{i} | value" for i in range(2_000))
    messages = [
        SystemMessage(content="system"),
        ToolMessage(content="[e7] older\n" + rows, tool_call_id="c1"),
        ToolMessage(content="[e8] latest\n" + rows, tool_call_id="c2"),
        HumanMessage(content="latest question"),
    ]
    fitted = budget.fit_messages(messages)

    assert len(fitted[1].content) > 2_000
    assert len(fitted[2].content) > 2_000
    assert sum(len(str(m.content)) for m in fitted) < 20_000


def test_fit_messages_waterfill_keeps_close_to_target_for_one_huge_tool():
    budget = ContextBudget(
        context_window=128_000, max_output_tokens=32_768, reserve_tokens=2_048
    )
    huge = "[e1] get_financial_quarterly | as of 2026-12-18\n" + (
        "row | value | note\n" * 40_000
    )
    small = "[e2] get_stock_holder | as of 2026-12-18\n" + ("small data\n" * 50)
    messages = [
        SystemMessage(content="system instructions"),
        ToolMessage(content=huge, tool_call_id="c1"),
        ToolMessage(content=small, tool_call_id="c2"),
        HumanMessage(content="latest question"),
    ]
    fitted = budget.fit_messages(messages)
    total = sum(len(str(message.content)) for message in fitted)
    assert total >= int(budget.target_chars() * 0.75)
    assert fitted[1].content.startswith("[e1] get_financial_quarterly")
    assert fitted[2].content == small
    assert len(fitted[1].content) > 100_000


def test_budget_without_window_returns_input_unchanged():
    budget = ContextBudget(context_window=None)
    messages = _messages()
    assert budget.fit_messages(messages) is messages


def test_budgeted_runnable_works_in_a_prompt_chain():
    budget = ContextBudget(context_window=1_000, max_output_tokens=100, reserve_tokens=100)
    seen = {}

    def echo(value):
        seen["value"] = value
        return value

    bound = BudgetedRunnable(RunnableLambda(echo), budget)
    prompt = ChatPromptTemplate.from_messages(
        [("system", "s"), ("human", "{question}")]
    )
    result = (prompt | bound).invoke({"question": "hello"})
    assert result is not None
    assert seen["value"][-1].content == "hello"


def test_runtime_applies_budget_before_invoke():
    model = _RecordingModel()
    runtime = ModelRuntime(
        provider="openai",
        model="gpt-5.4",
        langchain_model=model,
        budget=ContextBudget(
            context_window=2_000,
            max_output_tokens=200,
            reserve_tokens=200,
        ),
    )
    runtime.invoke(_messages())
    assert len(model.inputs) == 1
    assert (
        sum(len(str(m.content)) for m in model.inputs[0])
        <= runtime.budget.target_chars()
    )


def test_runtime_wraps_bound_tools_with_budget():
    model = _RecordingModel()
    runtime = ModelRuntime(
        provider="openai",
        model="gpt-5.4",
        langchain_model=model,
        budget=ContextBudget(context_window=2_000, max_output_tokens=200),
    )
    bound = runtime.bind_tools(["tool"])
    assert isinstance(bound, BudgetedRunnable)
