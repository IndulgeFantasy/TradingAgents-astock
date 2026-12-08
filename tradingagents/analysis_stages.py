"""Single source of truth for the seven analyst stages.

`quality_gate`, `missing_data`, the Web progress panel, report viewer, PDF
exporter and stock display all need the same id → report key / label mapping.
Keeping it here prevents one of them from drifting when an analyst is renamed
or added.
"""

from __future__ import annotations

from typing import Any


ANALYST_STAGES: tuple[dict[str, Any], ...] = (
    {
        "id": "market",
        "stage_name": "技术分析",
        "report_key": "market_report",
        "quality_label": "技术分析师",
        "viewer_title": "技术分析",
        "pdf_title": "技术分析报告",
        "icon": "📊",
    },
    {
        "id": "social",
        "stage_name": "情绪分析",
        "report_key": "sentiment_report",
        "quality_label": "情绪分析师",
        "viewer_title": "市场情绪",
        "pdf_title": "市场情绪报告",
        "icon": "💬",
    },
    {
        "id": "news",
        "stage_name": "新闻舆情",
        "report_key": "news_report",
        "quality_label": "新闻分析师",
        "viewer_title": "新闻舆情",
        "pdf_title": "新闻舆情报告",
        "icon": "📰",
    },
    {
        "id": "fundamentals",
        "stage_name": "基本面",
        "report_key": "fundamentals_report",
        "quality_label": "基本面分析师",
        "viewer_title": "基本面",
        "pdf_title": "基本面报告",
        "icon": "📋",
    },
    {
        "id": "policy",
        "stage_name": "政策分析",
        "report_key": "policy_report",
        "quality_label": "政策分析师",
        "viewer_title": "政策分析",
        "pdf_title": "政策分析报告",
        "icon": "🏛️",
    },
    {
        "id": "hot_money",
        "stage_name": "游资追踪",
        "report_key": "hot_money_report",
        "quality_label": "游资追踪师",
        "viewer_title": "游资追踪",
        "pdf_title": "游资追踪报告",
        "icon": "🔥",
    },
    {
        "id": "lockup",
        "stage_name": "解禁监控",
        "report_key": "lockup_report",
        "quality_label": "解禁监控师",
        "viewer_title": "解禁/减持",
        "pdf_title": "解禁/减持报告",
        "icon": "🔒",
    },
)

ANALYST_STAGE_IDS: tuple[str, ...] = tuple(s["id"] for s in ANALYST_STAGES)
ANALYST_REPORT_KEYS: tuple[str, ...] = tuple(s["report_key"] for s in ANALYST_STAGES)
ANALYST_STAGE_BY_ID: dict[str, dict[str, Any]] = {s["id"]: s for s in ANALYST_STAGES}
REPORT_KEY_TO_ANALYST: dict[str, dict[str, Any]] = {
    s["report_key"]: s for s in ANALYST_STAGES
}

# The full pipeline shown by the Web progress panel, the CLI event stream and
# the session archive. Analyst stages come from ANALYST_STAGES; the five fixed
# stages stay here so every consumer agrees on ids and labels.
PIPELINE_STAGES: tuple[dict[str, str], ...] = tuple(
    {
        "id": s["id"],
        "name": s["stage_name"],
        "icon": s["icon"],
        "report_key": s["report_key"],
    }
    for s in ANALYST_STAGES
) + (
    {
        "id": "quality_gate",
        "name": "质量门控",
        "icon": "✅",
        "report_key": "data_quality_summary",
    },
    {
        "id": "debate",
        "name": "多空辩论",
        "icon": "⚔️",
        "report_key": "investment_plan",
    },
    {
        "id": "trader",
        "name": "交易决策",
        "icon": "💹",
        "report_key": "trader_investment_plan",
    },
    {
        "id": "risk",
        "name": "风控评估",
        "icon": "🛡️",
        "report_key": "risk_debate_state",
    },
    {
        "id": "pm",
        "name": "最终决策",
        "icon": "👔",
        "report_key": "final_trade_decision",
    },
)

PIPELINE_STAGE_IDS: tuple[str, ...] = tuple(s["id"] for s in PIPELINE_STAGES)
PIPELINE_STAGE_BY_ID: dict[str, dict[str, str]] = {
    s["id"]: s for s in PIPELINE_STAGES
}
