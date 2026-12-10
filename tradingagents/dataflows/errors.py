"""Why a data source could not answer, and whether the router may try another.

The vendor functions historically returned error prose or raised arbitrary
exceptions, so ``route_to_vendor`` could only fall back on one Alpha Vantage
exception and the model had to read Chinese error strings.  This module gives
the router a small vocabulary:

- kinds that mean "this source cannot answer now" are fallback-allowed
  (``not_configured`` / ``rejected`` / ``quota`` / ``rate_limited`` /
  ``unavailable`` / ``unsupported``);
- ``no_data`` is an answer about the market: another source will not make the
  data exist, so routing stops;
- ``invalid`` means the request itself must change, so routing stops too.

A source failure or a transport failure is never reported as a fact about the
market.
"""

from __future__ import annotations

from typing import Iterable


class ErrorKind:
    """One kind per way a caller reacts."""

    NOT_CONFIGURED = "not_configured"
    REJECTED = "rejected"
    QUOTA = "quota"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"
    NO_DATA = "no_data"
    INVALID = "invalid"


FALLBACK_KINDS = frozenset(
    {
        ErrorKind.NOT_CONFIGURED,
        ErrorKind.REJECTED,
        ErrorKind.QUOTA,
        ErrorKind.RATE_LIMITED,
        ErrorKind.UNAVAILABLE,
        ErrorKind.UNSUPPORTED,
    }
)
STOP_KINDS = frozenset({ErrorKind.NO_DATA, ErrorKind.INVALID})


class DataError(RuntimeError):
    """A classified data-source failure.

    ``source`` names the vendor that answered; ``after`` names the vendors that
    failed before it.  ``fallback`` overrides the kind's default when a caller
    knows better (a one-off request problem that still deserves another source,
    or a source-only answer that must stop).
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        source: str = "",
        after: Iterable[str] = (),
        fallback: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.source = source
        self.after = tuple(after)
        self._fallback = fallback

    @property
    def fallback_allowed(self) -> bool:
        if self._fallback is not None:
            return self._fallback
        return self.kind in FALLBACK_KINDS

    def with_source(self, source: str) -> "DataError":
        """The same failure, labelled with the vendor that raised it."""
        if source and not self.source:
            self.source = source
        return self

    def __repr__(self) -> str:
        return (
            f"DataError(kind={self.kind!r}, source={self.source!r}, "
            f"after={self.after!r}, message={str(self)!r})"
        )


def classify_error(exc: BaseException, *, source: str = "") -> DataError:
    """Turn a vendor exception into a :class:`DataError`.

    Transport failures and unreadable answers are ``unavailable`` (try the next
    source).  A request-level ``ValueError`` is ``invalid`` (stop).  A source
    that already raises :class:`DataError` is passed through.
    """
    if isinstance(exc, DataError):
        return exc.with_source(source)

    message = str(exc).strip() or exc.__class__.__name__

    # Imported lazily so this module stays cheap to import in tests and tools
    # that never touch the network.
    try:
        import requests
    except Exception:  # pragma: no cover - requests is a declared dependency
        requests = None  # type: ignore[assignment]

    if requests is not None and isinstance(
        exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
    ):
        return DataError(
            ErrorKind.UNAVAILABLE,
            f"source did not answer: {message}",
            source=source,
            fallback=True,
        )
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return DataError(
            ErrorKind.UNAVAILABLE,
            f"source did not answer: {message}",
            source=source,
            fallback=True,
        )
    if isinstance(exc, ValueError):
        return DataError(ErrorKind.INVALID, message, source=source, fallback=False)

    # A changed payload shape, a missing key or an unexpected type is the
    # source answering in a form we do not read: another source may be better.
    return DataError(ErrorKind.UNAVAILABLE, message, source=source, fallback=True)


__all__ = [
    "DataError",
    "ErrorKind",
    "FALLBACK_KINDS",
    "STOP_KINDS",
    "classify_error",
]
