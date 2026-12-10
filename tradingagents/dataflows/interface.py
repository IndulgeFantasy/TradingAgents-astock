from typing import Annotated

# Import from vendor-specific modules
from .y_finance import (
    get_YFin_data_online,
    get_stock_stats_indicators_window,
    get_fundamentals as get_yfinance_fundamentals,
    get_balance_sheet as get_yfinance_balance_sheet,
    get_cashflow as get_yfinance_cashflow,
    get_income_statement as get_yfinance_income_statement,
    get_company_events as get_yfinance_company_events,
)
from .yfinance_news import get_news_yfinance, get_global_news_yfinance
from .alpha_vantage import (
    get_stock as get_alpha_vantage_stock,
    get_indicator as get_alpha_vantage_indicator,
    get_fundamentals as get_alpha_vantage_fundamentals,
    get_balance_sheet as get_alpha_vantage_balance_sheet,
    get_cashflow as get_alpha_vantage_cashflow,
    get_income_statement as get_alpha_vantage_income_statement,
    get_company_events as get_alpha_vantage_company_events,
    get_news as get_alpha_vantage_news,
    get_global_news as get_alpha_vantage_global_news,
)
from .alpha_vantage_common import AlphaVantageRateLimitError
from .a_stock import (
    resolve_ticker,
    get_stock_data as get_astock_stock_data,
    get_indicators as get_astock_indicators,
    get_fundamentals as get_astock_fundamentals,
    get_balance_sheet as get_astock_balance_sheet,
    get_cashflow as get_astock_cashflow,
    get_income_statement as get_astock_income_statement,
    get_news as get_astock_news,
    get_global_news as get_astock_global_news,
    get_company_events as get_astock_company_events,
    get_profit_forecast as get_astock_profit_forecast,
    get_hot_stocks as get_astock_hot_stocks,
    get_northbound_flow as get_astock_northbound_flow,
    get_concept_blocks as get_astock_concept_blocks,
    get_fund_flow as get_astock_fund_flow,
    get_dragon_tiger_board as get_astock_dragon_tiger_board,
    get_lockup_expiry as get_astock_lockup_expiry,
    get_industry_comparison as get_astock_industry_comparison,
    get_astock_chip_distribution,
    get_astock_limit_up_pool,
)

# Configuration and routing logic
from .config import get_config
from .errors import DataError, ErrorKind, classify_error

# Tools organized by category
TOOLS_CATEGORIES = {
    "core_stock_apis": {
        "description": "OHLCV stock price data",
        "tools": [
            "get_stock_data"
        ]
    },
    "technical_indicators": {
        "description": "Technical analysis indicators",
        "tools": [
            "get_indicators"
        ]
    },
    "fundamental_data": {
        "description": "Company fundamentals",
        "tools": [
            "get_fundamentals",
            "get_balance_sheet",
            "get_cashflow",
            "get_income_statement"
        ]
    },
    "news_data": {
        "description": "News and insider data",
        "tools": [
            "get_news",
            "get_global_news",
            "get_company_events",
        ]
    },
    "signal_data": {
        "description": "A-stock signal layer (topic attribution, capital flow, consensus forecast)",
        "tools": [
            "get_profit_forecast",
            "get_hot_stocks",
            "get_northbound_flow",
            "get_concept_blocks",
            "get_fund_flow",
            "get_dragon_tiger_board",
            "get_lockup_expiry",
            "get_industry_comparison",
            "get_chip_distribution",
            "get_limit_up_pool",
        ]
    }
}

VENDOR_LIST = [
    "a_stock",
    "playwright",
    "yfinance",
    "alpha_vantage",
]

# Mapping of methods to their vendor-specific implementations
VENDOR_METHODS = {
    # core_stock_apis
    "get_stock_data": {
        "a_stock": get_astock_stock_data,
        "alpha_vantage": get_alpha_vantage_stock,
        "yfinance": get_YFin_data_online,
    },
    # technical_indicators
    "get_indicators": {
        "a_stock": get_astock_indicators,
        "alpha_vantage": get_alpha_vantage_indicator,
        "yfinance": get_stock_stats_indicators_window,
    },
    # fundamental_data
    "get_fundamentals": {
        "a_stock": get_astock_fundamentals,
        "alpha_vantage": get_alpha_vantage_fundamentals,
        "yfinance": get_yfinance_fundamentals,
    },
    "get_balance_sheet": {
        "a_stock": get_astock_balance_sheet,
        "alpha_vantage": get_alpha_vantage_balance_sheet,
        "yfinance": get_yfinance_balance_sheet,
    },
    "get_cashflow": {
        "a_stock": get_astock_cashflow,
        "alpha_vantage": get_alpha_vantage_cashflow,
        "yfinance": get_yfinance_cashflow,
    },
    "get_income_statement": {
        "a_stock": get_astock_income_statement,
        "alpha_vantage": get_alpha_vantage_income_statement,
        "yfinance": get_yfinance_income_statement,
    },
    # news_data
    "get_news": {
        "a_stock": get_astock_news,
        "alpha_vantage": get_alpha_vantage_news,
        "yfinance": get_news_yfinance,
    },
    "get_global_news": {
        "a_stock": get_astock_global_news,
        "yfinance": get_global_news_yfinance,
        "alpha_vantage": get_alpha_vantage_global_news,
    },
    "get_company_events": {
        "a_stock": get_astock_company_events,
        "alpha_vantage": get_alpha_vantage_company_events,
        "yfinance": get_yfinance_company_events,
    },
    # signal_data (A-stock only, with optional playwright enrichment)
    "get_profit_forecast": {
        "a_stock": get_astock_profit_forecast,
    },
    "get_hot_stocks": {
        "a_stock": get_astock_hot_stocks,
    },
    "get_northbound_flow": {
        "a_stock": get_astock_northbound_flow,
    },
    "get_concept_blocks": {
        "a_stock": get_astock_concept_blocks,
    },
    "get_fund_flow": {
        "a_stock": get_astock_fund_flow,
    },
    "get_dragon_tiger_board": {
        "a_stock": get_astock_dragon_tiger_board,
    },
    "get_lockup_expiry": {
        "a_stock": get_astock_lockup_expiry,
    },
    "get_industry_comparison": {
        "a_stock": get_astock_industry_comparison,
    },
    "get_chip_distribution": {
        "a_stock": get_astock_chip_distribution,
    },
    "get_limit_up_pool": {
        "a_stock": get_astock_limit_up_pool,
    },
}

def get_category_for_method(method: str) -> str:
    """Get the category that contains the specified method."""
    for category, info in TOOLS_CATEGORIES.items():
        if method in info["tools"]:
            return category
    raise ValueError(f"Method '{method}' not found in any category")

def get_vendor(category: str, method: str = None) -> str:
    """Get the configured vendor for a data category or specific tool method.
    Tool-level configuration takes precedence over category-level.
    """
    config = get_config()

    # Check tool-level configuration first (if method provided)
    if method:
        tool_vendors = config.get("tool_vendors", {})
        if method in tool_vendors:
            return tool_vendors[method]

    # Fall back to category-level configuration
    return config.get("data_vendors", {}).get(category, "default")

def route_to_vendor(method: str, *args, **kwargs):
    """Route a method to a vendor, with typed fallback between sources.

    A source that cannot answer *now* (no credential, quota, rate limit,
    transport failure, unreadable payload) is skipped for the next one.
    ``no_data`` stops routing because it is an answer about the market, and
    ``invalid`` stops it because the request itself must change.

    A vendor that returns an empty string or ``None`` is treated as a
    successful empty answer, not a failure: a legitimately empty result (no
    dragon-tiger board in 30 days) must not fan out into every source.
    """
    if method not in VENDOR_METHODS:
        raise ValueError(f"Method '{method}' not supported")

    category = get_category_for_method(method)
    vendor_config = get_vendor(category, method)
    primary_vendors = [v.strip() for v in vendor_config.split(",") if v.strip()]

    # Build fallback chain: primary vendors first, then remaining available vendors
    all_available_vendors = list(VENDOR_METHODS[method].keys())
    fallback_vendors = primary_vendors.copy()
    for vendor in all_available_vendors:
        if vendor not in fallback_vendors:
            fallback_vendors.append(vendor)

    failed: list[tuple[str, str]] = []
    last: DataError | None = None

    for vendor in fallback_vendors:
        if vendor not in VENDOR_METHODS[method]:
            continue

        vendor_impl = VENDOR_METHODS[method][vendor]
        impl_func = vendor_impl[0] if isinstance(vendor_impl, list) else vendor_impl

        cause: BaseException | None = None
        try:
            return impl_func(*args, **kwargs)
        except DataError as exc:
            # The failure explains itself; do not make it its own cause.
            failure = exc.with_source(vendor)
        except AlphaVantageRateLimitError as exc:
            failure = DataError(
                ErrorKind.RATE_LIMITED,
                str(exc).strip() or "Alpha Vantage rate limit",
                source=vendor,
            )
            cause = exc
        except Exception as exc:
            failure = classify_error(exc, source=vendor)
            cause = exc

        if not failure.fallback_allowed:
            if cause is None:
                raise failure
            raise failure from cause

        failed.append((vendor, failure.kind))
        last = failure

    detail = ", ".join(f"{vendor} ({kind})" for vendor, kind in failed)
    message = f"No available vendor for '{method}'"
    if detail:
        message = f"{message}: {detail}"
    raise DataError(
        last.kind if last is not None else ErrorKind.UNAVAILABLE,
        message,
        after=[vendor for vendor, _ in failed],
        fallback=False,
    ) from last


# ── Playwright vendor registration (data-layer implementations) ──
# These live under dataflows so the router does not import the agent layer.
from .playwright_vendor import (  # noqa: E402
    get_concept_blocks_playwright,
    get_fund_flow_playwright,
    get_profit_forecast_playwright,
)

VENDOR_METHODS["get_profit_forecast"]["playwright"] = get_profit_forecast_playwright
VENDOR_METHODS["get_concept_blocks"]["playwright"] = get_concept_blocks_playwright
VENDOR_METHODS["get_fund_flow"]["playwright"] = get_fund_flow_playwright