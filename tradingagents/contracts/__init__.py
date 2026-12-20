"""Shared, dependency-free contracts.

``limits`` holds the engineering bounds every layer shares.  User-facing
limits (tool rounds, analysis timeout, token/cost budgets) are resolved from
config instead; see :mod:`tradingagents.contracts.limits` for the distinction.
"""

from .tools import Provenance, ToolResult  # noqa: F401
from .limits import (  # noqa: F401
    ANALYSIS_RESERVE_SECONDS,
    ANALYSIS_RESERVE_SHARE,
    CHARS_PER_TOKEN,
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_RETRY_DELAY_SECONDS,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_MAX_RECUR_LIMIT,
    DEFAULT_MAX_TOOL_ROUNDS,
    DEFAULT_OUTPUT_TOKENS,
    EM_MIN_INTERVAL_SECONDS,
    EVIDENCE_MAX_CONTENT_CHARS,
    EVIDENCE_MAX_FULL_CONTENT_CHARS,
    MIN_TRUNCATED_CHARS,
    MODEL_TOOL_MESSAGE_MAX_CHARS,
    MOOTDX_RETRY_AFTER_SECONDS,
    RESERVE_TOKENS,
)

__all__ = [
    "Provenance",
    "ToolResult",
    "ANALYSIS_RESERVE_SECONDS",
    "ANALYSIS_RESERVE_SHARE",
    "CHARS_PER_TOKEN",
    "DEFAULT_LLM_MAX_RETRIES",
    "DEFAULT_LLM_RETRY_DELAY_SECONDS",
    "DEFAULT_LLM_TIMEOUT_SECONDS",
    "DEFAULT_MAX_RECUR_LIMIT",
    "DEFAULT_MAX_TOOL_ROUNDS",
    "DEFAULT_OUTPUT_TOKENS",
    "EM_MIN_INTERVAL_SECONDS",
    "EVIDENCE_MAX_CONTENT_CHARS",
    "EVIDENCE_MAX_FULL_CONTENT_CHARS",
    "MIN_TRUNCATED_CHARS",
    "MODEL_TOOL_MESSAGE_MAX_CHARS",
    "MOOTDX_RETRY_AFTER_SECONDS",
    "RESERVE_TOKENS",
]
