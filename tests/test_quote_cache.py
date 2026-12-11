"""Tencent quotes are reused for a short window inside one process."""

from __future__ import annotations

import pytest

from tradingagents.dataflows import a_stock


@pytest.fixture(autouse=True)
def clear_quote_cache():
    a_stock._clear_quote_cache()
    yield
    a_stock._clear_quote_cache()


def test_quotes_reuse_within_ttl(monkeypatch):
    calls = []

    def fake_raw(codes):
        calls.append(tuple(codes))
        return {"600519": {"price": 1500.0}}

    monkeypatch.setattr(a_stock, "_tencent_quote_raw", fake_raw)
    first = a_stock._tencent_quote(["600519"])
    second = a_stock._tencent_quote(["600519"])

    assert calls == [("600519",)]
    assert first == second == {"600519": {"price": 1500.0}}


def test_zero_ttl_disables_cache(monkeypatch):
    calls = []

    def fake_raw(codes):
        calls.append(tuple(codes))
        return {"600519": {"price": 1500.0}}

    monkeypatch.setattr(a_stock, "_tencent_quote_raw", fake_raw)
    monkeypatch.setattr(a_stock, "_QUOTE_TTL", 0)
    a_stock._tencent_quote(["600519"])
    a_stock._tencent_quote(["600519"])

    assert len(calls) == 2


def test_different_code_batches_do_not_share(monkeypatch):
    calls = []

    def fake_raw(codes):
        calls.append(tuple(codes))
        return {code: {"price": 1.0} for code in codes}

    monkeypatch.setattr(a_stock, "_tencent_quote_raw", fake_raw)
    a_stock._tencent_quote(["600519"])
    a_stock._tencent_quote(["300750"])

    assert len(calls) == 2
