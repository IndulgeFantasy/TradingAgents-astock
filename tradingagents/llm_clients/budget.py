"""Context-window budgeting for chat-model calls.

Providers reject a request that exceeds their window, but the error arrives
after the expensive call.  This module estimates the request from its message
text and makes room *before* the call: old tool results are shortened first
(they stay as valid tool messages), then old assistant/user text.  It never
drops messages, because an assistant tool call without its tool result is an
invalid conversation.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable

from langchain_core.messages import (
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import Runnable

from tradingagents.contracts.limits import (
    CHARS_PER_TOKEN,
    DEFAULT_OUTPUT_TOKENS,
    MIN_TRUNCATED_CHARS,
    RESERVE_TOKENS,
)

logger = logging.getLogger(__name__)

# Room for the "[... N line(s) omitted]" / "shortened" suffix when computing
# how much text a message may keep.
_MARKER_ALLOWANCE = 80

# Market data tokenizes densely (digits/tables); two characters per token is
# deliberately conservative and matches the TS project's estimator.  The
# values themselves live in tradingagents/contracts/limits.py.


def _content_text(message: BaseMessage) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return str(content)


def _message_chars(message: BaseMessage) -> int:
    text = _content_text(message)
    tool_calls = getattr(message, "tool_calls", None) or []
    return len(text) + (len(str(tool_calls)) if tool_calls else 0) + 32


def estimate_chars(messages: Iterable[BaseMessage]) -> int:
    return sum(_message_chars(message) for message in messages)


def _with_content(message: BaseMessage, text: str) -> BaseMessage:
    if hasattr(message, "model_copy"):
        return message.model_copy(update={"content": text})
    clone = copy.copy(message)
    clone.content = text
    return clone


def _shorten(
    text: str, marker: str, limit: int = MIN_TRUNCATED_CHARS
) -> str:
    """Shorten a tool result without cutting a table row in half.

    The evidence header stays visible.  Multi-line output is cut at a line
    boundary and says how many lines were omitted; a single long line (prose)
    is cut at a character boundary as before.  ``limit`` is the per-message
    share of the request budget, not a global 240-char cap; using the minimum
    here for every message would throw away 99% of a large tool result even
    when the model window has room for it.
    """
    limit = max(1, int(limit))
    lines = text.split("\n")
    head = lines[0] if lines else ""
    has_header = bool(re.match(r"^\[e[1-9]\d*\]", head))
    prefix = f"{head}\n" if has_header else ""
    body = "\n".join(lines[1:]) if has_header else text
    body_lines = body.split("\n") if body else []

    if len(body_lines) <= 1:
        return f"{prefix}{body[:limit]}{marker}"

    kept: list[str] = []
    used = 0
    for line in body_lines:
        cost = len(line) + (1 if kept else 0)
        if not kept and cost > limit:
            # A first line longer than the budget: cut it, as for prose.
            kept.append(line[:limit])
            used = limit
            break
        if used + cost > limit:
            break
        kept.append(line)
        used += cost

    omitted = len(body_lines) - len(kept)
    suffix = f"\n[... {omitted} line(s) omitted]" if omitted > 0 else ""
    return f"{prefix}{chr(10).join(kept)}{suffix}{marker}"


@dataclass(frozen=True)
class ContextBudget:
    """How much of a model's window one request may use."""

    context_window: int | None = None
    max_output_tokens: int | None = None
    reserve_tokens: int = RESERVE_TOKENS
    chars_per_token: float = CHARS_PER_TOKEN

    @property
    def enabled(self) -> bool:
        return bool(self.context_window and self.context_window > 0)

    def target_chars(self) -> int:
        if not self.context_window:
            return 0
        output = self.max_output_tokens or DEFAULT_OUTPUT_TOKENS
        usable = self.context_window - output - self.reserve_tokens
        return max(0, int(usable * self.chars_per_token))

    def fit_input(self, input_: Any) -> Any:
        if not self.enabled:
            return input_
        messages = _messages_of(input_)
        if messages is None:
            return input_
        fitted = self.fit_messages(messages)
        return fitted

    def fit_messages(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        target = self.target_chars()
        if target <= 0 or estimate_chars(messages) <= target:
            return messages

        result = list(messages)
        last_human = max(
            (index for index, message in enumerate(result) if isinstance(message, HumanMessage)),
            default=-1,
        )
        last_tool = max(
            (index for index, message in enumerate(result) if isinstance(message, ToolMessage)),
            default=-1,
        )

        # Protect the system prompt and the current request; all other
        # messages participate in water-filling.  The latest tool result gets
        # a higher weight because it is usually the data just requested.
        candidates: list[int] = []
        weights: dict[int, float] = {}
        texts: dict[int, str] = {}
        for index, message in enumerate(result):
            if isinstance(message, SystemMessage) or index == last_human:
                continue
            text = _content_text(message)
            if not text:
                continue
            candidates.append(index)
            texts[index] = text
            if isinstance(message, ToolMessage):
                weights[index] = 2.0 if index == last_tool else 1.0
            else:
                weights[index] = 0.75

        if not candidates:
            return result

        def _marker_for(index: int) -> str:
            if isinstance(result[index], ToolMessage):
                if index != last_tool:
                    return "\n[older tool result shortened to fit the context window]"
            elif index != last_human:
                return "\n[older message shortened to fit the context window]"
            return "\n[message shortened to fit the context window]"

        def _waterfill(budget: int) -> dict[int, int]:
            caps: dict[int, int] = {}
            active = set(candidates)
            remaining = float(budget)
            while active:
                weight_total = sum(weights[index] for index in active)
                unit = remaining / weight_total if weight_total > 0 else 0.0
                keep = [
                    index for index in active
                    if len(texts[index]) <= unit * weights[index]
                ]
                if not keep:
                    for index in active:
                        caps[index] = max(0, int(unit * weights[index]))
                    break
                for index in keep:
                    caps[index] = len(texts[index])
                    remaining -= len(texts[index])
                    active.remove(index)
            return caps

        fixed_chars = estimate_chars(result) - sum(
            _message_chars(result[index]) for index in candidates
        )
        overhead_total = sum(
            _message_chars(result[index]) - len(texts[index])
            for index in candidates
        )
        text_budget = max(0, target - fixed_chars - overhead_total)

        # Water-fill: small messages keep their full text; the remaining
        # budget goes to the few oversized ones.  Reserve marker bytes for
        # messages that will actually be shortened and redistribute once.
        caps = _waterfill(text_budget)
        markers = {
            index: _marker_for(index)
            for index in candidates
            if len(texts[index]) > caps.get(index, 0)
        }
        marker_budget = sum(
            len(marker) + _MARKER_ALLOWANCE for marker in markers.values()
        )
        if marker_budget:
            caps = _waterfill(max(0, text_budget - marker_budget))
            markers = {
                index: _marker_for(index)
                for index in candidates
                if len(texts[index]) > caps.get(index, 0)
            }

        for index in sorted(candidates):
            cap = caps.get(index, len(texts[index]))
            if len(texts[index]) <= cap:
                continue
            marker = markers.get(index) or _marker_for(index)
            result[index] = _with_content(
                result[index],
                _shorten(texts[index], marker, max(1, cap)),
            )

        # Final safety for pathological cases (e.g. a giant system prompt
        # leaving no room for candidates): trim only the overflow amount.
        if estimate_chars(result) > target:
            for index, message in enumerate(result):
                if estimate_chars(result) <= target:
                    break
                if isinstance(message, SystemMessage):
                    continue
                text = _content_text(message)
                other = estimate_chars(result) - _message_chars(message)
                limit = max(
                    1, target - other - _MARKER_ALLOWANCE
                )
                if len(text) > limit:
                    result[index] = _with_content(
                        message,
                        _shorten(
                            text,
                            "\n[message shortened to fit the context window]",
                            limit,
                        ),
                    )

        logger.warning(
            "context budget: shortened a request from %d to %d characters "
            "(target %d, window %s, output %s)",
            estimate_chars(messages),
            estimate_chars(result),
            target,
            self.context_window,
            self.max_output_tokens,
        )
        return result


def _messages_of(input_: Any) -> list[BaseMessage] | None:
    if hasattr(input_, "to_messages"):
        try:
            messages = input_.to_messages()
        except Exception:  # noqa: BLE001 - not every runnable input is a prompt
            return None
        if isinstance(messages, list) and all(isinstance(m, BaseMessage) for m in messages):
            return messages
        return None
    if isinstance(input_, list) and input_ and all(isinstance(m, BaseMessage) for m in input_):
        return input_
    return None


class BudgetedRunnable(Runnable):
    """A Runnable wrapper that applies ``ContextBudget`` before delegation.

    LangChain's ``prompt | bound`` composition only needs ``invoke``; the
    streaming and async methods are provided so callbacks and ``astream`` keep
    working.
    """

    def __init__(self, bound: Any, budget: ContextBudget):
        self.bound = bound
        self.budget = budget

    def invoke(self, input, config=None, **kwargs):
        return self.bound.invoke(self.budget.fit_input(input), config, **kwargs)

    async def ainvoke(self, input, config=None, **kwargs):
        fitted = self.budget.fit_input(input)
        if hasattr(self.bound, "ainvoke"):
            return await self.bound.ainvoke(fitted, config, **kwargs)
        return self.bound.invoke(fitted, config, **kwargs)

    def stream(self, input, config=None, **kwargs):
        yield from self.bound.stream(self.budget.fit_input(input), config, **kwargs)

    async def astream(self, input, config=None, **kwargs):
        fitted = self.budget.fit_input(input)
        if hasattr(self.bound, "astream"):
            async for chunk in self.bound.astream(fitted, config, **kwargs):
                yield chunk
        else:
            yield self.bound.invoke(fitted, config, **kwargs)

    def batch(self, inputs, config=None, **kwargs):
        if hasattr(self.bound, "batch"):
            return self.bound.batch(
                [self.budget.fit_input(item) for item in inputs],
                config,
                **kwargs,
            )
        return [self.invoke(item, config, **kwargs) for item in inputs]

    def with_config(self, config=None, **kwargs):
        bound = self.bound.with_config(config, **kwargs) if hasattr(self.bound, "with_config") else self.bound
        return BudgetedRunnable(bound, self.budget)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.bound, name)
