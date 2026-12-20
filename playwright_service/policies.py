"""Shared route limits and page-pool policy for the Playwright service.

Both the server and client import this module so client timeouts stay strictly
larger than the server's route deadline (avoiding "server succeeded after the
client already gave up" behavior).
"""

from __future__ import annotations

import os
from typing import Any


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


POOL_SIZES: dict[str, int] = {
    "interactive": _int_env("AKD_POOL_INTERACTIVE_SIZE", 3),
    "external": _int_env("AKD_POOL_EXTERNAL_SIZE", 2),
}
QUEUE_TIMEOUT = _float_env("AKD_QUEUE_TIMEOUT", 15.0)

# server_timeout is the hard budget for queue wait + execution inside the
# server. client_timeout is the HTTP client socket timeout and should leave
# at least a couple of seconds of margin so the server can return cleanly.
ROUTE_LIMITS: dict[str, dict[str, Any]] = {
    # Interactive browser work (F10, quotes, K-line, financials, market pages).
    "/api/fund-flow": {"pool": "interactive", "server_timeout": 35.0, "client_timeout": 50.0},
    "/api/stock-basic": {"pool": "interactive", "server_timeout": 25.0, "client_timeout": 40.0},
    "/api/stock-homepage": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/stock-holder": {"pool": "interactive", "server_timeout": 40.0, "client_timeout": 60.0},
    "/api/stock-equity-history": {"pool": "interactive", "server_timeout": 25.0, "client_timeout": 40.0},
    "/api/stock-industry-peers": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/market-overview": {"pool": "interactive", "server_timeout": 90.0, "client_timeout": 120.0},
    "/api/stock-position": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/stock-kline-full": {"pool": "interactive", "server_timeout": 60.0, "client_timeout": 80.0},
    "/api/financial-quarterly": {"pool": "interactive", "server_timeout": 80.0, "client_timeout": 105.0},
    "/api/f10-snapshot": {"pool": "interactive", "server_timeout": 120.0, "client_timeout": 150.0},
    "/api/concept-blocks": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/stock-concept": {"pool": "interactive", "server_timeout": 35.0, "client_timeout": 50.0},
    "/api/stock-levels": {"pool": "interactive", "server_timeout": 25.0, "client_timeout": 40.0},
    "/api/wencai-all": {"pool": "interactive", "server_timeout": 45.0, "client_timeout": 65.0},
    "/api/eps-forecast": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/executive-changes": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/company-events": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/stock-dividend": {"pool": "interactive", "server_timeout": 35.0, "client_timeout": 50.0},
    "/api/stock-news-f10": {"pool": "interactive", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/industry-hotmap": {"pool": "interactive", "server_timeout": 35.0, "client_timeout": 50.0},
    "/api/industry-board": {"pool": "interactive", "server_timeout": 35.0, "client_timeout": 50.0},
    # External web pages / search engines: isolated so a slow search/news page
    # can never block F10 or market-data calls.
    "/api/stock-news-em": {"pool": "external", "server_timeout": 30.0, "client_timeout": 45.0},
    "/api/global-news-cls": {"pool": "external", "server_timeout": 25.0, "client_timeout": 40.0},
    "/api/global-news-em": {"pool": "external", "server_timeout": 25.0, "client_timeout": 40.0},
    "/api/search-bing": {"pool": "external", "server_timeout": 35.0, "client_timeout": 50.0},
    "/api/search-quark": {"pool": "external", "server_timeout": 75.0, "client_timeout": 90.0},
    "/api/fetch-article": {"pool": "external", "server_timeout": 35.0, "client_timeout": 50.0},
}

DEFAULT_LIMIT: dict[str, Any] = {
    "pool": "interactive",
    "server_timeout": 60.0,
    "client_timeout": 90.0,
}


def get_route_limit(path: str) -> dict[str, Any]:
    return dict(ROUTE_LIMITS.get(path, DEFAULT_LIMIT))


__all__ = [
    "DEFAULT_LIMIT",
    "POOL_SIZES",
    "QUEUE_TIMEOUT",
    "ROUTE_LIMITS",
    "get_route_limit",
]
