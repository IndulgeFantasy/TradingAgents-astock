"""Provider-shaped exceptions map to the same model error kinds."""

from __future__ import annotations

import pytest

from tradingagents.llm_clients.contracts import ModelErrorKind
from tradingagents.llm_clients.errors import classify_exception, is_retryable


class AuthenticationError(Exception):
    pass


class PermissionDeniedError(Exception):
    pass


class ResourceExhausted(Exception):
    pass


class DeadlineExceeded(Exception):
    pass


class InvalidArgument(Exception):
    pass


class BadRequestError(Exception):
    status_code = 400


class APIStatusError(Exception):
    status_code = 529


class QuotaExceededError(Exception):
    pass


@pytest.mark.parametrize(
    "exc,kind,retryable",
    [
        (AuthenticationError("bad token"), ModelErrorKind.AUTH, False),
        (PermissionDeniedError("no access"), ModelErrorKind.AUTH, False),
        (ResourceExhausted("slow down"), ModelErrorKind.RATE_LIMITED, True),
        (DeadlineExceeded("deadline"), ModelErrorKind.PROVIDER, True),
        (InvalidArgument("bad symbol"), ModelErrorKind.INVALID_REQUEST, False),
        (BadRequestError("bad body"), ModelErrorKind.INVALID_REQUEST, False),
        (APIStatusError("upstream exploded"), ModelErrorKind.PROVIDER, True),
        (QuotaExceededError("daily pool spent"), ModelErrorKind.QUOTA, False),
    ],
)
def test_provider_shapes(exc, kind, retryable):
    classified = classify_exception(exc, provider="p", model="m")
    assert classified.kind is kind, classified.to_dict()
    assert classified.retryable is retryable


def test_status_code_wins_for_auth_and_rate_limit():
    class Err(Exception):
        def __init__(self, status):
            self.status_code = status

    assert classify_exception(Err(401)).kind is ModelErrorKind.AUTH
    assert classify_exception(Err(429)).kind is ModelErrorKind.RATE_LIMITED
    assert is_retryable(Err(429))
    assert not is_retryable(Err(401))


def test_context_marker_wins_over_400_invalid():
    class Err(Exception):
        status_code = 400

    classified = classify_exception(
        Err("maximum context length exceeded"), provider="anthropic"
    )
    assert classified.kind is ModelErrorKind.CONTEXT
    assert not classified.retryable
