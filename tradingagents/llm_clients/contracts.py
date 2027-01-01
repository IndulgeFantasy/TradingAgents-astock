"""Provider-neutral contracts for the model adapter layer.

The LangChain chat-model classes stay the execution engine; these types give
callers one vocabulary for failures, usage and capabilities so they do not
have to import every provider SDK.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from .registry import context_window_for_model, model_context_window

logger = logging.getLogger(__name__)

_MAX_PLAUSIBLE_OUTPUT_TOKENS = 512_000

_USAGE_ANOMALY_LOGGED: set[tuple[str, str, str, str]] = set()
_USAGE_ANOMALY_LOCK = threading.Lock()
_MAX_ANOMALY_KEYS = 256


def log_usage_anomaly_once(
    *,
    provider: str = "",
    model: str = "",
    raw_input: Any = 0,
    raw_output: Any = 0,
) -> bool:
    """Log an implausible-usage warning once per distinct anomaly.

    Both the CLI stats handler and the run metrics callback see the same
    response; gateways that repeat a bad counter across calls would otherwise
    flood the log with identical warnings.  Counters still increment on every
    occurrence in the callers.
    """
    key = (str(provider or ""), str(model or ""), str(raw_input), str(raw_output))
    with _USAGE_ANOMALY_LOCK:
        if key in _USAGE_ANOMALY_LOGGED:
            return False
        if len(_USAGE_ANOMALY_LOGGED) >= _MAX_ANOMALY_KEYS:
            _USAGE_ANOMALY_LOGGED.clear()
        _USAGE_ANOMALY_LOGGED.add(key)
    logger.warning(
        "忽略异常的 LLM usage：model=%s input_tokens=%s output_tokens=%s",
        model or "unknown",
        raw_input,
        raw_output,
    )
    return True


def sanitize_usage(
    input_tokens: Any,
    output_tokens: Any,
    *,
    provider: str = "",
    model: str = "",
) -> tuple[int, int, bool]:
    """Reject implausible provider usage counters.

    Some OpenAI-compatible gateways occasionally report wildly inflated
    ``usage`` values (for example >100x the model context window), which
    would otherwise corrupt run metrics and token budgets.  Return
    ``(input, output, plausible)``; implausible calls become ``(0, 0, False)``
    so callers can flag the anomaly instead of surfacing impossible totals.
    """
    try:
        input_value = max(0, int(input_tokens or 0))
        output_value = max(0, int(output_tokens or 0))
    except (TypeError, ValueError):
        return 0, 0, False
    model_name = str(model or "").strip()
    window: Optional[int] = None
    if model_name:
        if str(provider or "").strip():
            window = context_window_for_model(str(provider), model_name)
        if window is None:
            window = model_context_window(model_name)
    if window:
        if input_value > window:
            return 0, 0, False
        if output_value > max(window, _MAX_PLAUSIBLE_OUTPUT_TOKENS):
            return 0, 0, False
    return input_value, output_value, True


class ModelErrorKind(str, Enum):
    AUTH = "auth"
    RATE_LIMITED = "rate_limited"
    CONTEXT = "context"
    QUOTA = "quota"
    INVALID_REQUEST = "invalid_request"
    PROVIDER = "provider"
    ABORTED = "aborted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ModelError:
    kind: ModelErrorKind
    message: str
    provider: str = ""
    model: str = ""
    status_code: Optional[int] = None
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "message": self.message,
            "provider": self.provider,
            "model": self.model,
            "status_code": self.status_code,
            "retryable": self.retryable,
        }


class ModelInvocationError(RuntimeError):
    """A normalized model failure that keeps the original exception chained."""

    def __init__(self, error: ModelError, original: BaseException | None = None):
        super().__init__(error.message)
        self.error = error
        self.original = original


@dataclass
class ModelUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def add(self, other: "ModelUsage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
        }

    @classmethod
    def from_message(cls, message: Any) -> "ModelUsage":
        metadata = getattr(message, "usage_metadata", None) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        return cls(
            input_tokens=int(metadata.get("input_tokens") or 0),
            output_tokens=int(metadata.get("output_tokens") or 0),
            reasoning_tokens=int(metadata.get("reasoning_tokens") or 0),
            cache_read_tokens=int(metadata.get("cache_read_tokens") or 0),
            cache_write_tokens=int(metadata.get("cache_write_tokens") or 0),
        )


@dataclass(frozen=True)
class ModelDescriptor:
    """What a runtime knows about its provider/model without calling it."""

    provider: str
    model: str
    base_url: Optional[str] = None
    context_window: Optional[int] = None
    max_output_tokens: Optional[int] = None
    supports_tools: bool = True
    supports_structured_output: bool = True
    supports_streaming: bool = True
    supports_reasoning: bool = False
    supports_replay: bool = False
    extra: dict[str, Any] = field(default_factory=dict)
