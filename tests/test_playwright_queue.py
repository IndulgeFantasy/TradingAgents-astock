"""Queue/scheduling tests for the playwright service and route timeouts."""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import threading
import time
from pathlib import Path

import pytest

import playwright_service.client as pw_client
from playwright_service import policies


def _load_server():
    path = Path(__file__).resolve().parent.parent / "playwright_service" / "server.py"
    spec = importlib.util.spec_from_file_location("pw_server_queue_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SERVER = _load_server()


def test_every_route_has_policy_with_client_margin():
    assert set(SERVER.ROUTES)
    for path in SERVER.ROUTES:
        limit = policies.ROUTE_LIMITS.get(path)
        assert limit is not None, path
        assert limit["client_timeout"] > limit["server_timeout"], path
        assert limit["pool"] in ("interactive", "external"), path
        assert limit["server_timeout"] > 0, path


def test_interactive_timeout_budgets_leave_client_margin():
    for path in (
        "/api/stock-position",
        "/api/stock-concept",
        "/api/industry-board",
        "/api/fetch-article",
    ):
        limit = policies.ROUTE_LIMITS[path]
        assert limit["client_timeout"] >= limit["server_timeout"] + 10, path


def test_cached_cache_if_skips_partial_results():
    SERVER._cache.clear()
    calls = {"n": 0}

    @SERVER.cached(ttl=60, cache_if=lambda r: not r.get("partial"))
    def fake_overview():
        calls["n"] += 1
        return {"success": True, "partial": calls["n"] == 1, "n": calls["n"]}

    try:
        first = fake_overview()
        second = fake_overview()
        third = fake_overview()
    finally:
        SERVER._cache.clear()
    assert first["partial"] is True
    assert second["partial"] is False
    assert third["n"] == 2
    assert calls["n"] == 2


def test_pools_are_split_and_bounded():
    assert set(SERVER._POOLS) == {"interactive", "external"}
    assert policies.ROUTE_LIMITS["/api/search-quark"]["pool"] == "external"
    assert policies.ROUTE_LIMITS["/api/global-news-cls"]["pool"] == "external"
    assert policies.ROUTE_LIMITS["/api/stock-basic"]["pool"] == "interactive"
    assert policies.ROUTE_LIMITS["/api/f10-snapshot"]["pool"] == "interactive"


def test_page_pool_queue_wait_timeout_and_release():
    pool = SERVER.PagePool("test", 1)
    assert pool.acquire(timeout=0.1)
    started = time.monotonic()
    assert not pool.acquire(timeout=0.03)
    assert time.monotonic() - started < 1.0
    stats = pool.stats()
    assert stats["active"] == 1
    assert stats["waiting"] == 0
    pool.release()
    assert pool.acquire(timeout=0.1)
    pool.release()
    assert pool.stats()["active"] == 0


def test_run_async_timeout_cancels_and_cleans_up():
    cleaned = threading.Event()

    async def slow():
        try:
            await asyncio.sleep(5)
            return {"success": True}
        finally:
            cleaned.set()

    SERVER._begin_request_context("/api/stock-basic", client_timeout_ms=1000)
    try:
        started = time.monotonic()
        result = SERVER._run_async(slow)
        elapsed = time.monotonic() - started
    finally:
        SERVER._clear_request_context()

    assert result["success"] is False
    assert result["error_code"] == "timeout"
    assert result["retryable"] is True
    assert result["route"] == "/api/stock-basic"
    assert elapsed < 1.5
    assert cleaned.wait(timeout=0.5)


def test_single_flight_returns_busy_when_pool_is_full(monkeypatch):
    pool = SERVER._POOLS["interactive"]
    acquired = []
    try:
        for _ in range(pool.max_size):
            assert pool.acquire(timeout=0.1)
            acquired.append(True)
        monkeypatch.setattr(SERVER, "_route_path_for_func", lambda func: "/api/stock-basic")
        monkeypatch.setattr(SERVER, "QUEUE_TIMEOUT", 0.03)
        SERVER._begin_request_context("/api/stock-basic", client_timeout_ms=10000)
        started = time.monotonic()

        def fake_route():
            return {"success": True}

        result = SERVER._single_flight_fetch(fake_route, ("busy-test",), {}, 0)
        elapsed = time.monotonic() - started
    finally:
        SERVER._clear_request_context()
        for _ in acquired:
            pool.release()

    assert result["success"] is False
    assert result["error_code"] == "busy"
    assert result["retryable"] is True
    assert elapsed < 1.0


def test_client_sends_route_timeout_and_request_id(monkeypatch):
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"success": true}'

    def fake_urlopen(request, timeout=None):
        calls.append((request, timeout))
        return FakeResponse()

    monkeypatch.setattr(pw_client, "urlopen", fake_urlopen)
    monkeypatch.setattr(pw_client, "PW_MIN_INTERVAL", 0.0)
    client = pw_client.PlaywrightClient()

    assert client.stock_basic("600050")["success"] is True
    assert client.search_quark("test", 5)["success"] is True

    first_req, first_timeout = calls[0]
    assert first_timeout == 40.0
    headers0 = {k.lower(): v for k, v in first_req.headers.items()}
    assert headers0["x-client-timeout-ms"] == "40000"
    assert headers0["x-request-id"]

    second_req, second_timeout = calls[1]
    assert second_timeout == 90.0
    headers1 = {k.lower(): v for k, v in second_req.headers.items()}
    assert headers1["x-client-timeout-ms"] == "90000"


def test_playwright_timeout_errors_are_diagnosed_as_retryable():
    from tradingagents.dataflows.missing_diagnosis import _diagnose_result

    for text in (
        "[概念板块] 600050: TimeoutError: timed out",
        "[概念板块] 600050: route timeout after 30.0s",
        "[概念板块] 600050: Playwright interactive pool busy (waited 15.0s)",
    ):
        diagnosis = _diagnose_result(text, status="success", tool_name="get_concept_blocks")
        assert diagnosis is not None, text
        assert diagnosis["severity"] == "failed", text
        assert any(state["retryable"] for state in diagnosis["field_states"]), text


def test_client_timeout_does_not_trip_circuit_breaker(monkeypatch):
    monkeypatch.setattr(pw_client, "PW_MIN_INTERVAL", 0.0)

    def fake_timeout(*args, **kwargs):
        raise socket.timeout("timed out")

    monkeypatch.setattr(pw_client, "urlopen", fake_timeout)
    client = pw_client.PlaywrightClient()
    result = client.stock_basic("600050")
    assert result["success"] is False
    assert result["error_code"] == "timeout"
    assert result["retryable"] is True
    assert client._fail_count == 0
