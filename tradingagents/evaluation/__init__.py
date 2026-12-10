"""Point-in-time evaluation of the research pipeline.

This package answers one question: do the ratings carry information about
forward returns, beyond a naive baseline?  It is deliberately separate from
``performance.py`` (the memory-log scoreboard): evaluation runs a fixed grid of
historical dates and tickers, computes multiple forward horizons from one
price snapshot, and reports uncertainty instead of a single hit rate.
"""

__all__ = ["metrics", "outcomes", "report", "runner"]
