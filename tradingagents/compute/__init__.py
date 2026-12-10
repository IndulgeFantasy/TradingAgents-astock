"""Pure calculations shared by data, tools and agents.

Submodules import only the standard library (``cyq`` also uses numpy) and
never import ``tradingagents.agents`` or ``tradingagents.dataflows``.
"""

__all__ = ["cyq", "patterns", "rigor"]
