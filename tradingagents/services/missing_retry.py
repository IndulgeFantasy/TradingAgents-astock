"""Service-layer bridge for retrying data tools.

``dataflows`` owns missing-data bookkeeping; resolving the actual ``@tool``
callables belongs above it.  Keeping the import here means the data layer no
longer imports ``tradingagents.agents`` directly, which was the remaining
reverse dependency and a circular-import hazard.
"""

from __future__ import annotations

from typing import Any

from tradingagents.tool_catalog import REGISTERED_TOOL_NAMES


def build_tool_registry() -> dict[str, Any]:
    """Return ``tool_name -> callable`` for the retry registry."""
    from tradingagents.agents.utils import agent_utils

    missing = [
        name for name in REGISTERED_TOOL_NAMES if not hasattr(agent_utils, name)
    ]
    if missing:
        raise ImportError(
            "missing_data tool registry references names not exported by "
            f"agent_utils: {', '.join(missing)}"
        )
    return {name: getattr(agent_utils, name) for name in REGISTERED_TOOL_NAMES}
