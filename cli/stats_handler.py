"""Compatibility shim.

The callback handler is shared by the CLI and Web runner, so its canonical
implementation lives in ``tradingagents.utils.stats_handler``.  Keep this
module so older imports do not break.
"""

from tradingagents.utils.stats_handler import StatsCallbackHandler

__all__ = ["StatsCallbackHandler"]
