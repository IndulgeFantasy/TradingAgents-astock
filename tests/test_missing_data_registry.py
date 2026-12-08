"""Regression tests for the single missing-data tool registry list."""

from __future__ import annotations

from tradingagents.dataflows import missing_data


def test_registered_names_are_unique_and_labeled():
    names = missing_data._REGISTERED_TOOL_NAMES
    assert len(names) == len(set(names))
    assert set(names) <= set(missing_data.TOOL_LABELS)


def test_registry_matches_declared_names():
    registry = missing_data._tool_registry()
    assert set(registry) == set(missing_data._REGISTERED_TOOL_NAMES)
    assert len(registry) == len(missing_data._REGISTERED_TOOL_NAMES)


def test_registry_values_are_tools():
    registry = missing_data._tool_registry()
    assert all(hasattr(tool, "invoke") for tool in registry.values())


def test_local_tool_names_are_registered():
    names = set(missing_data._REGISTERED_TOOL_NAMES)
    assert "get_company_events" in names
    assert "get_insider_transactions" not in names
    assert "get_stock_kline_full" in names
    assert "get_financial_quarterly" in names
    assert "get_industry_hotmap" in names
    assert "analyze_pattern" in names
    assert "verify_stock_valuation" in names
