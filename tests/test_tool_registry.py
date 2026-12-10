"""Single analyst tool registry: catalogs, bind_tools and ToolNode must agree."""

from __future__ import annotations

from tradingagents.agents.utils.agent_utils import ANALYST_TOOLSETS
from tradingagents.dataflows import missing_data
from tradingagents.tool_catalog import (
    ANALYST_TOOL_NAMES,
    REGISTERED_TOOL_NAMES,
    RETRY_ONLY_TOOL_NAMES,
    TOOL_LABELS,
)


def test_registry_covers_every_catalog_role():
    assert set(ANALYST_TOOLSETS) == set(ANALYST_TOOL_NAMES)
    for role, names in ANALYST_TOOL_NAMES.items():
        assert tuple(tool.name for tool in ANALYST_TOOLSETS[role]) == names


def test_registered_names_are_the_union_plus_retry_only_tools():
    assert set(missing_data._REGISTERED_TOOL_NAMES) == set(REGISTERED_TOOL_NAMES)
    assert missing_data.TOOL_LABELS == TOOL_LABELS
    assert set(RETRY_ONLY_TOOL_NAMES).isdisjoint(
        set().union(*ANALYST_TOOL_NAMES.values())
    )


def test_tool_node_is_built_from_the_same_registry():
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    nodes = graph._create_tool_nodes()

    assert set(nodes) == set(ANALYST_TOOLSETS)
    for role, tools in ANALYST_TOOLSETS.items():
        assert set(nodes[role].tools_by_name) == {tool.name for tool in tools}
