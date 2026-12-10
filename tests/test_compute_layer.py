"""Pure calculations live in tradingagents.compute; old paths re-export them."""

from __future__ import annotations


def test_patterns_are_reexported_from_the_tool_module():
    from tradingagents.agents.utils.analysis_tools import (
        _detect_patterns as tool_patterns,
    )
    from tradingagents.compute.patterns import _detect_patterns as pure_patterns

    assert pure_patterns is tool_patterns


def test_rigor_functions_are_reexported_from_the_tool_module():
    from tradingagents.agents.utils import financial_rigor as wrapper
    from tradingagents.compute import rigor

    for name in (
        "_exact",
        "_fmt_number",
        "verify_market_cap",
        "verify_valuation",
        "cross_validate",
        "benford_check",
        "exact_calc",
        "three_scenario_valuation",
    ):
        assert getattr(wrapper, name) is getattr(rigor, name), name


def test_cyq_is_reexported_from_the_data_layer():
    from tradingagents.compute import cyq
    from tradingagents.dataflows import cyq as shim

    assert shim._compute_cyq is cyq._compute_cyq
    assert shim._CYQ_KLINE_COUNT == cyq._CYQ_KLINE_COUNT


def test_compute_functions_work_without_the_agent_layer():
    from tradingagents.compute.patterns import _detect_patterns
    from tradingagents.compute.rigor import verify_valuation

    assert _detect_patterns([], [], [], []) == []
    result = verify_valuation(price=50, eps=2.5)
    assert result["PE"] == 20.0
