"""Secret redaction for logs, events and user-facing errors.

Provider keys must never reach a log file, a session archive or a JSON event
stream.  This module is deliberately dependency-free so every entry point can
use it without importing the LLM clients (which may not be installed).
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Iterable

# Environment variables that carry credentials.  Keep this list in sync with
# the registry; unknown names are still covered by the value-based pass.
SECRET_ENV_VARS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "OPENAI_COMPATIBLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "XAI_API_KEY",
    "DASHSCOPE_API_KEY",
    "ZHIPU_API_KEY",
    "MINIMAX_API_KEY",
    "OPENROUTER_API_KEY",
    "VOLCENGINE_API_KEY",
    "COMMANDCODE_API_KEY",
    "OPENCODEGO_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "ALPHA_VANTAGE_API_KEY",
    "TAURIC_API_KEY",
)

# Value-shaped patterns.  These catch keys pasted into an exception message
# when the environment value is not available (e.g. a proxy echoed it back).
_REDACTED = "***"

_PATTERNS: tuple[tuple[re.Pattern[str], Any], ...] = (
    (re.compile(r"(?i)\b(sk-[A-Za-z0-9_\-]{8,})\b"), _REDACTED),
    (
        re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=\-]{8,}"),
        lambda m: f"{m.group(1)}{_REDACTED}",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|token|authorization|password)"
            r"(\s*[:=]\s*[\"']?)([A-Za-z0-9._~+/=\-]{8,})"
        ),
        lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}",
    ),
    (
        re.compile(r"(?i)(https?://[^:\s/]+:)[^@\s]+@"),
        lambda m: f"{m.group(1)}{_REDACTED}@",
    ),
)


def _known_secrets(extra: Iterable[str] | None = None) -> list[str]:
    values = [
        os.environ.get(name, "")
        for name in SECRET_ENV_VARS
    ]
    if extra:
        values.extend(str(value) for value in extra)
    # Short values (e.g. "test") would redact ordinary words; only treat
    # credential-shaped values as secrets.
    return sorted({value for value in values if len(value) >= 8}, key=len, reverse=True)


def redact(text: Any, *, extra_secrets: Iterable[str] | None = None) -> str:
    """Return *text* with known credentials replaced by ``***``.

    The replacement is intentionally conservative: values shorter than eight
    characters are ignored, and only key-shaped patterns are matched.  This
    keeps normal report text (``token`` in a sentence) intact.
    """
    result = str(text)
    for secret in _known_secrets(extra_secrets):
        if secret in result:
            result = result.replace(secret, _REDACTED)
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_obj(value: Any, *, extra_secrets: Iterable[str] | None = None) -> Any:
    """Recursively redact strings in a JSON-like object."""
    if isinstance(value, str):
        return redact(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        return {
            str(key): redact_obj(item, extra_secrets=extra_secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_obj(item, extra_secrets=extra_secrets) for item in value]
    return value


class RedactingFormatter(logging.Formatter):
    """A formatter that scrubs credentials from every log record."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))
