"""Where the application keeps its files.

One :class:`Paths` object names every directory and file the app owns, so a
module never rebuilds ``~/.tradingagents/...`` on its own.
"""

from .paths import Paths, resolve_paths, tradingagents_home  # noqa: F401

__all__ = ["Paths", "resolve_paths", "tradingagents_home"]
