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

        def _share(indices: list[int]) -> int:
            count = max(1, len(indices))
            return max(MIN_TRUNCATED_CHARS, target // count)

        # Pass 1: shorten old tool output.  Keep the most recent tool result
        # intact for as long as possible; it is usually the data the model
        # asked for.  Each message gets a fair share of the window instead of
        # the 240-char floor: a 300k-char request must not collapse to 6k just
        # because every tool message was cut to the minimum.
        last_tool = max(
            (index for index, message in enumerate(result) if isinstance(message, ToolMessage)),
            default=-1,
        )
        old_tools = [
            index
            for index, message in enumerate(result)
            if isinstance(message, ToolMessage) and index != last_tool
        ]
        tool_limit = _share(old_tools)
        for index in old_tools:
            if estimate_chars(result) <= target:
                break
            message = result[index]
            text = _content_text(message)
            if len(text) > tool_limit:
                result[index] = _with_content(
                    message,
                    _shorten(
                        text,
                        "\n[older tool result shortened to fit the context window]",
                        tool_limit,
                    ),
                )

        # Pass 2: shorten old assistant/user prose, keeping the latest human
        # message intact (it carries the actual request).
        last_human = max(
            (index for index, message in enumerate(result) if isinstance(message, HumanMessage)),
            default=-1,
        )
        prose = [
            index
            for index, message in enumerate(result)
            if not isinstance(message, (SystemMessage, ToolMessage))
            and index != last_human
        ]
        prose_limit = _share(prose)
        for index in prose:
            if estimate_chars(result) <= target:
                break
            message = result[index]
            text = _content_text(message)
            if len(text) > prose_limit:
                result[index] = _with_content(
                    message,
                    _shorten(
                        text,
                        "\n[older message shortened to fit the context window]",
                        prose_limit,
                    ),
                )

        # Pass 3: last resort for every remaining oversized message.  Allocate
        # the room left after fixed (small/system) messages evenly, so one huge
        # tool result cannot starve the rest down to the 240-char floor.
        if estimate_chars(result) > target:
            oversized = [
                index
                for index, message in enumerate(result)
                if not isinstance(message, SystemMessage)
                and len(_content_text(message)) > MIN_TRUNCATED_CHARS
            ]
            fixed = estimate_chars(result) - sum(
                _message_chars(result[index]) for index in oversized
            )
            available = max(0, target - fixed)
            per_message = max(
                MIN_TRUNCATED_CHARS, available // max(1, len(oversized))
            )
            for index in oversized:
                if estimate_chars(result) <= target:
                    break
                message = result[index]
                text = _content_text(message)
                if len(text) > per_message:
                    result[index] = _with_content(
                        message,
                        _shorten(
                            text,
                            "\n[message shortened to fit the context window]",
                            per_message,
                        ),
                    )

        # Final safety: if the fair-share passes still do not fit, trim only
        # enough from each message to close the gap.  A fixed 240-char cut here
        # would throw away a whole tool result for a few dozen characters of
        # marker overhead.
        if estimate_chars(result) > target:
            for index, message in enumerate(result):
                if estimate_chars(result) <= target:
                    break
                if isinstance(message, SystemMessage):
                    continue
                text = _content_text(message)
                other = estimate_chars(result) - _message_chars(message)
                limit = max(
                    MIN_TRUNCATED_CHARS, target - other - _MARKER_ALLOWANCE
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
