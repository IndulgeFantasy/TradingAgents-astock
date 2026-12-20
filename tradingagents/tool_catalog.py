"""Single source of truth for analyst tool names and retry labels.

The actual callables live in ``tradingagents.agents.utils.agent_utils``; this
module stays import-light so data-layer retry bookkeeping can read the names
without importing the whole agent package (and without a circular import).

Keep the order: it is also the order used by ``bind_tools`` and the ToolNode.
"""

from __future__ import annotations

from itertools import chain

ANALYST_TOOL_NAMES: dict[str, tuple[str, ...]] = {
    "market": (
        "get_stock_kline_full",
        "get_indicators",
        "get_market_context",
        "get_benchmark_context",
        "get_stock_levels",
        "get_chip_distribution",
        "get_industry_hotmap",
        "analyze_pattern",
    ),
    "social": (
        "get_news",
        "get_fund_flow",
        "get_market_context",
        "get_industry_hotmap",
    ),
    "news": (
        "get_news",
        "get_global_news",
        "get_web_search",
        "get_article_content",
        "get_stock_news",
        "get_f10_news",
        "get_company_announcements",
        "get_policy_documents",
    ),
    "fundamentals": (
        "get_fundamentals",
        "get_balance_sheet",
        "get_cashflow",
        "get_income_statement",
        "get_profit_forecast",
        "get_industry_comparison",
        "get_financial_quarterly",
        "get_f10_metrics",
        "get_historical_valuation",
        "get_stock_homepage",
        "get_stock_industry_peers",
        "get_industry_profile",
        "get_industry_valuation",
        "set_valuation_framework",
        "get_company_events",
        "get_stock_holder",
        "get_stock_dividend",
        "verify_stock_valuation",
    ),
    "policy": (
        "get_news",
        "get_global_news",
        "get_web_search",
        "get_article_content",
        "get_company_announcements",
        "get_policy_documents",
    ),
    "hot_money": (
        "get_stock_kline_full",
        "get_news",
        "get_company_events",
        "get_hot_stocks",
        "get_northbound_flow",
        "get_concept_blocks",
        "get_fund_flow",
        "get_dragon_tiger_board",
        "get_industry_comparison",
        "get_industry_hotmap",
        "get_stock_position",
        "get_stock_holder",
        "get_limit_up_pool",
    ),
    "lockup": (
        "get_company_events",
        "get_news",
        "get_company_announcements",
        "get_lockup_expiry",
        "get_stock_basic",
        "get_stock_holder",
        "get_stock_equity_history",
        "get_historical_valuation",
        "get_stock_dividend",
        "get_income_statement",
    ),
}

# Tools that are not bound to an analyst but still need a retry entry (for
# example the basic K-line tool used outside the seven analyst roles).
RETRY_ONLY_TOOL_NAMES: tuple[str, ...] = ("get_stock_data",)

REGISTERED_TOOL_NAMES: tuple[str, ...] = tuple(
    dict.fromkeys(
        chain(
            chain.from_iterable(ANALYST_TOOL_NAMES.values()),
            RETRY_ONLY_TOOL_NAMES,
        )
    )
)

TOOL_LABELS: dict[str, str] = {
    "get_stock_data": "K线行情",
    "get_indicators": "技术指标",
    "get_fundamentals": "综合基本面",
    "get_balance_sheet": "资产负债表",
    "get_cashflow": "现金流量表",
    "get_income_statement": "利润表",
    "get_news": "个股新闻",
    "get_global_news": "宏观新闻",
    "get_company_events": "公司大事/股东变动",
    "get_profit_forecast": "机构一致预期",
    "get_hot_stocks": "热门股题材",
    "get_northbound_flow": "北向资金",
    "get_concept_blocks": "概念板块",
    "get_fund_flow": "个股资金流",
    "get_dragon_tiger_board": "龙虎榜",
    "get_lockup_expiry": "限售解禁",
    "get_industry_comparison": "行业对比",
    "get_chip_distribution": "筹码分布",
    "get_limit_up_pool": "涨停池",
    "get_stock_basic": "个股基础信息",
    "get_stock_homepage": "综合概要",
    "get_stock_industry_peers": "同业对标",
    "get_industry_profile": "行业画像",
    "get_industry_valuation": "行业PE/PB分位",
    "set_valuation_framework": "估值框架校验",
    "get_stock_holder": "股东研究",
    "get_stock_dividend": "分红融资",
    "get_stock_equity_history": "股本历史",
    "get_stock_position": "个股持仓",
    "get_market_context": "大盘环境",
    "get_benchmark_context": "沪深300相对强弱",
    "get_stock_kline_full": "增强K线",
    "get_financial_quarterly": "季频财务",
    "get_f10_metrics": "F10全量指标",
    "get_historical_valuation": "历史PE/PB",
    "get_stock_levels": "支撑压力位",
    "get_industry_hotmap": "行业热力图",
    "get_web_search": "网页搜索",
    "get_article_content": "文章正文",
    "get_stock_news": "个股新闻（东财）",
    "get_f10_news": "F10新闻",
    "get_company_announcements": "巨潮公告",
    "get_policy_documents": "政策文件",
    "analyze_pattern": "K线形态",
    "verify_stock_valuation": "估值验算",
}

_missing_labels = [name for name in REGISTERED_TOOL_NAMES if name not in TOOL_LABELS]
if _missing_labels:
    raise RuntimeError(f"tool_catalog: missing labels for {', '.join(_missing_labels)}")
