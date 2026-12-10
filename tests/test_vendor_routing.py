"""Vendor routing falls back on source failures but stops on market answers."""

from __future__ import annotations

import pytest
import requests

from tradingagents.dataflows import interface
from tradingagents.dataflows.alpha_vantage_common import AlphaVantageRateLimitError
from tradingagents.dataflows.errors import DataError, ErrorKind


@pytest.fixture
def route(monkeypatch):
    """A two-vendor method whose order the test controls."""

    def install(vendors, monkeypatch=monkeypatch):
        monkeypatch.setattr(interface, "VENDOR_METHODS", {"demo": vendors})
        monkeypatch.setattr(
            interface, "get_category_for_method", lambda method: "demo"
        )
        monkeypatch.setattr(
            interface,
            "get_vendor",
            lambda category, method=None: ",".join(vendors),
        )

    install({})
    return install


def test_transport_failure_falls_back(route):
    calls = []

    def primary():
        calls.append("primary")
        raise requests.exceptions.Timeout("slow")

    def secondary():
        calls.append("secondary")
        return "ok"

    route({"primary": primary, "secondary": secondary})
    assert interface.route_to_vendor("demo") == "ok"
    assert calls == ["primary", "secondary"]


def test_no_data_stops_routing(route):
    calls = []

    def primary():
        calls.append("primary")
        raise DataError(ErrorKind.NO_DATA, "近30日未上龙虎榜")

    def secondary():  # pragma: no cover - must not run
        calls.append("secondary")
        return "wrong"

    route({"primary": primary, "secondary": secondary})
    with pytest.raises(DataError) as caught:
        interface.route_to_vendor("demo")

    assert caught.value.kind == ErrorKind.NO_DATA
    assert calls == ["primary"]


def test_invalid_request_stops_routing(route):
    calls = []

    def primary():
        calls.append("primary")
        raise ValueError("bad date range")

    def secondary():  # pragma: no cover - must not run
        calls.append("secondary")
        return "wrong"

    route({"primary": primary, "secondary": secondary})
    with pytest.raises(DataError) as caught:
        interface.route_to_vendor("demo")

    assert caught.value.kind == ErrorKind.INVALID
    assert calls == ["primary"]


def test_empty_answer_is_not_a_failure(route):
    calls = []

    def primary():
        calls.append("primary")
        return ""

    def secondary():  # pragma: no cover - must not run
        calls.append("secondary")
        return "wrong"

    route({"primary": primary, "secondary": secondary})
    assert interface.route_to_vendor("demo") == ""
    assert calls == ["primary"]


def test_alpha_vantage_rate_limit_falls_back(route):
    calls = []

    def primary():
        calls.append("primary")
        raise AlphaVantageRateLimitError("slow down")

    def secondary():
        calls.append("secondary")
        return "ok"

    route({"primary": primary, "secondary": secondary})
    assert interface.route_to_vendor("demo") == "ok"
    assert calls == ["primary", "secondary"]


def test_all_sources_failing_keeps_the_chain(route):
    def primary():
        raise requests.exceptions.ConnectionError("down")

    def secondary():
        raise DataError(ErrorKind.UNAVAILABLE, "still down")

    route({"primary": primary, "secondary": secondary})
    with pytest.raises(DataError) as caught:
        interface.route_to_vendor("demo")

    failure = caught.value
    assert failure.kind == ErrorKind.UNAVAILABLE
    assert failure.after == ("primary", "secondary")
    assert "primary (unavailable)" in str(failure)
    assert "secondary (unavailable)" in str(failure)


def test_configured_order_is_honoured(route, monkeypatch):
    calls = []

    def first():
        calls.append("first")
        return "first-answer"

    def second():
        calls.append("second")
        return "second-answer"

    route({"first": first, "second": second})
    # The configured order decides, not the dictionary order.
    monkeypatch.setattr(
        interface, "get_vendor", lambda category, method=None: "second,first"
    )
    assert interface.route_to_vendor("demo") == "second-answer"
    assert calls == ["second"]


def test_data_error_rate_limit_falls_back(route):
    calls = []

    def primary():
        calls.append("primary")
        raise DataError(ErrorKind.RATE_LIMITED, "quota")

    def secondary():
        calls.append("secondary")
        return "ok"

    route({"primary": primary, "secondary": secondary})
    assert interface.route_to_vendor("demo") == "ok"
    assert calls == ["primary", "secondary"]
