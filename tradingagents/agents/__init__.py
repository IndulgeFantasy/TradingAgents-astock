"""Agent factories with lazy imports.

Importing any ``tradingagents.agents.*`` submodule executes this package file
first.  If it eagerly imported every analyst, quality gate and tool, then the
data layer or a single utility import would pull in the whole agent stack (and
risk circular imports).  Only lightweight state types are eager here; factory
functions are resolved on first access.
"""

from __future__ import annotations

import importlib
from typing import Any

from .utils.agent_states import AgentState, InvestDebateState, RiskDebateState

_LAZY_FACTORIES: dict[str, str] = {
    "create_msg_delete": ".utils.agent_utils",
    "create_market_analyst": ".analysts.market_analyst",
    "create_social_media_analyst": ".analysts.social_media_analyst",
    "create_news_analyst": ".analysts.news_analyst",
    "create_fundamentals_analyst": ".analysts.fundamentals_analyst",
    "create_policy_analyst": ".analysts.policy_analyst",
    "create_hot_money_tracker": ".analysts.hot_money_tracker",
    "create_lockup_watcher": ".analysts.lockup_watcher",
    "create_quality_gate": ".quality_gate",
    "create_bull_researcher": ".researchers.bull_researcher",
    "create_bear_researcher": ".researchers.bear_researcher",
    "create_research_manager": ".managers.research_manager",
    "create_trader": ".trader.trader",
    "create_aggressive_debator": ".risk_mgmt.aggressive_debator",
    "create_conservative_debator": ".risk_mgmt.conservative_debator",
    "create_neutral_debator": ".risk_mgmt.neutral_debator",
    "create_portfolio_manager": ".managers.portfolio_manager",
}

__all__ = [
    "AgentState",
    "InvestDebateState",
    "RiskDebateState",
    *_LAZY_FACTORIES,
]


def __getattr__(name: str) -> Any:
    module_name = _LAZY_FACTORIES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
