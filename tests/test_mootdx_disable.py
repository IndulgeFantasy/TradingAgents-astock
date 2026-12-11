"""Evaluation escape hatch: mootdx must fail fast when disabled."""

from __future__ import annotations

import time

import pytest


def test_disabled_mootdx_fails_without_probing(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_DISABLE_MOOTDX", "1")
    from tradingagents.dataflows import a_stock

    a_stock.reset_mootdx_client()
    started = time.time()
    with pytest.raises(RuntimeError, match="disabled"):
        a_stock._get_mootdx_client()

    assert time.time() - started < 1.0


def test_default_mootdx_path_is_not_disabled(monkeypatch):
    monkeypatch.delenv("TRADINGAGENTS_DISABLE_MOOTDX", raising=False)
    from tradingagents.dataflows import a_stock

    assert a_stock._mootdx_disabled() is False
