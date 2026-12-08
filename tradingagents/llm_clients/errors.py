"""Provider-neutral exception classification.

The goal is not to replace SDK retries; it is to give callers one decision
surface (``kind`` / ``retryable``) while preserving each provider's own retry
policy.  Classification is deliberately conservative: an unknown failure is
``provider`` only when it looks transient, otherwise ``unknown``.
"""

from __future__ import annotations

from typing import Any

from tradingagents.utils.redaction import redact

from .contracts import ModelError, ModelErrorKind

_CONTEXT_MARKERS = (
    "context length",
    "context window",
    "maximum context",
    "max context",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "reduce the length",
    "context_length_exceeded",
)
_AUTH_MARKERS = (
    "authentication",
    "unauthorized",
    "invalid api key",
    "invalid x-api-key",
    "permission denied",
    "forbidden",
    "please run /login",
    "oauth access token",
)
_QUOTA_MARKERS = (
    "insufficient_quota",
    "quota exceeded",
    "quota exhausted",
    "billing",
    "credit balance",
    "out of quota",
)
_RATE_MARKERS = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "429",
    "concurrency limit",
)
_PROVIDER_MARKERS = (
    "connection reset",
    "connection refused",
    "connection aborted",
    "connection error",
    "timed out",
    "timeout",
    "temporarily unavailable",
    "server error",
    "bad gateway",
    "service unavailable",
    "502",
    "503",
    "504",
)
_ABORT_MARKERS = ("cancelled", "canceled", "aborted")
_AUTH_NAMES = (
    "authenticationerror",
    "permissiondeniederror",
    "permissionerror",
    "permissiondenied",
    "unauthenticated",
    "unauthorized",
)
_QUOTA_NAMES = (
    "quotaexceedederror",
    "insufficientquotaerror",
    "quotaexceeded",
)
_INVALID_NAMES = (
    "badrequesterror",
    "invalidrequesterror",
    "invalidargument",
    "failedprecondition",
    "unprocessableentity",
)
_RATE_NAMES = (
    "ratelimiterror",
    "resourceexhausted",
    "toomanyrequests",
)
_PROVIDER_NAMES = (
    "internalservererror",
    "serviceunavailableerror",
    "serviceunavailable",
    "unavailable",
    "deadlineexceeded",
    "apiconnectionerror",
    "apitimeouterror",
)


def _status_code(exc: BaseException) -> int | None:
    for attr in ("status_code", "status", "http_status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _message(exc: BaseException) -> str:
    return redact(str(exc))


def _contains(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in markers)


def classify_exception(
    exc: BaseException,
    *,
    provider: str = "",
    model: str = "",
) -> ModelError:
    """Map a provider exception to a stable kind and retry decision."""
    status = _status_code(exc)
    name = type(exc).__name__.lower()
    message = _message(exc)

    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        kind = ModelErrorKind.ABORTED
        retryable = False
    elif status in (401, 403) or name in _AUTH_NAMES or _contains(message, _AUTH_MARKERS):
        kind = ModelErrorKind.AUTH
        retryable = False
    elif _contains(message, _CONTEXT_MARKERS) or status == 413:
        kind = ModelErrorKind.CONTEXT
        retryable = False
    elif name in _QUOTA_NAMES or _contains(message, _QUOTA_MARKERS):
        kind = ModelErrorKind.QUOTA
        retryable = False
    elif status == 429 or name in _RATE_NAMES or _contains(message, _RATE_MARKERS):
        kind = ModelErrorKind.RATE_LIMITED
        retryable = True
    elif _contains(message, _ABORT_MARKERS):
        kind = ModelErrorKind.ABORTED
        retryable = False
    elif _contains(message, _PROVIDER_MARKERS):
        kind = ModelErrorKind.PROVIDER
        retryable = True
    elif status in (408, 409, 425) or (status is not None and status >= 500):
        kind = ModelErrorKind.PROVIDER
        retryable = True
    elif name in _PROVIDER_NAMES:
        kind = ModelErrorKind.PROVIDER
        retryable = True
    elif status in (400, 404, 405, 415, 422) or name in _INVALID_NAMES:
        kind = ModelErrorKind.INVALID_REQUEST
        retryable = False
    else:
        kind = ModelErrorKind.UNKNOWN
        retryable = False

    return ModelError(
        kind=kind,
        message=message,
        provider=provider,
        model=model,
        status_code=status,
        retryable=retryable,
    )


def is_retryable(exc: BaseException, *, provider: str = "", model: str = "") -> bool:
    return classify_exception(exc, provider=provider, model=model).retryable


def error_payload(exc: BaseException, *, provider: str = "", model: str = "") -> dict[str, Any]:
    return classify_exception(exc, provider=provider, model=model).to_dict()
