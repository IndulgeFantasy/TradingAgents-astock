"""Research plan preview built before an analysis run starts.

The plan is deterministic: it summarises what the graph is about to do
(ticker, date, analysts, data sources, budget, models) and surfaces inputs
that deserve a human confirmation (weekend date, non-code ticker, partial
analyst set, missing lookback window).  It never calls an LLM.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Iterable

from tradingagents.analysis_stages import ANALYST_STAGES, PIPELINE_STAGES
from tradingagents.contracts.limits import DEFAULT_MAX_TOOL_ROUNDS


def _analyst_rows(analysts: Iterable[str]) -> list[dict[str, str]]:
    wanted = set(analysts)
    return [
        {"id": stage["id"], "name": stage["stage_name"], "icon": stage["icon"]}
        for stage in ANALYST_STAGES
        if stage["id"] in wanted
    ]


def _question_list(
    ticker: str,
    trade_date: str,
    analyst_rows: list[dict[str, str]],
    config: dict[str, Any],
) -> list[str]:
    questions: list[str] = []
    if not re.fullmatch(r"\d{6}", str(ticker).strip()):
        questions.append(
            f"输入 `{ticker}` 不是 6 位 A 股代码，启动时会尝试解析成代码；请确认。"
        )
    try:
        day = _dt.date.fromisoformat(str(trade_date))
        if day.weekday() >= 5:
            questions.append(
                f"{trade_date} 是周末，A 股不开盘；请确认要用该日期还是最近交易日。"
            )
    except ValueError:
        questions.append(f"分析日期 `{trade_date}` 不是 YYYY-MM-DD，启动前需要修正。")

    if len(analyst_rows) < len(ANALYST_STAGES):
        missing = [
            stage["stage_name"]
            for stage in ANALYST_STAGES
            if stage["id"] not in {row["id"] for row in analyst_rows}
        ]
        questions.append(
            f"本次只运行 {len(analyst_rows)}/{len(ANALYST_STAGES)} 个分析师，"
            f"缺少：{'、'.join(missing)}；确认接受不完整报告。"
        )
    if not config.get("market_lookback_days"):
        questions.append("未指定技术分析回溯窗口，将使用工具默认值（约 30 天）。")
    return questions


def build_research_plan(
    *,
    ticker: str,
    trade_date: str,
    analysts: Iterable[str],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a JSON-serialisable plan for the upcoming run."""
    config = config or {}
    analyst_rows = _analyst_rows(analysts)
    questions = _question_list(ticker, trade_date, analyst_rows, config)
    return {
        "ticker": str(ticker).strip(),
        "trade_date": str(trade_date).strip(),
        "analysts": analyst_rows,
        "pipeline": [
            {
                "id": stage["id"],
                "name": stage["name"],
                "icon": stage["icon"],
            }
            for stage in PIPELINE_STAGES
        ],
        "data": {
            "vendors": dict(config.get("data_vendors") or {}),
            "lookback_days": config.get("market_lookback_days"),
            "output_language": config.get("output_language", "Chinese"),
        },
        "budget": {
            "max_analyst_tool_rounds": config.get(
                "max_analyst_tool_rounds", DEFAULT_MAX_TOOL_ROUNDS
            ),
            "analysis_timeout_seconds": config.get("analysis_timeout"),
            "analysis_reserve_seconds": config.get("analysis_reserve_seconds"),
            "analysis_token_budget": config.get("analysis_token_budget"),
            "analysis_cost_budget_usd": config.get("analysis_cost_budget_usd"),
            "report_char_limit": config.get("report_char_limit"),
            "debate_char_limit": config.get("debate_char_limit"),
            "decision_char_limit": config.get("decision_char_limit"),
            "max_debate_rounds": config.get("max_debate_rounds", 1),
            "max_risk_discuss_rounds": config.get("max_risk_discuss_rounds", 1),
        },
        "models": {
            "provider": config.get("llm_provider"),
            "quick": config.get("quick_think_llm"),
            "deep": config.get("deep_think_llm"),
        },
        "questions": questions,
        "requires_confirmation": bool(questions),
    }


def format_plan_text(plan: dict[str, Any]) -> str:
    """Human-readable plan for the CLI and logs."""
    analysts = "、".join(
        f"{row.get('icon', '')}{row.get('name', row.get('id', ''))}"
        for row in plan.get("analysts", [])
    )
    vendors = plan.get("data", {}).get("vendors") or {}
    vendor_text = "、".join(f"{key}={value}" for key, value in vendors.items())
    budget = plan.get("budget", {})
    timeout = budget.get("analysis_timeout_seconds")
    timeout_text = f"{timeout} 秒" if timeout else "未设置"
    token_budget = budget.get("analysis_token_budget")
    token_text = f"{token_budget} tokens" if token_budget else "未设置"
    cost_budget = budget.get("analysis_cost_budget_usd")
    cost_text = f"${cost_budget}" if cost_budget else "未设置"
    models = plan.get("models", {})
    lines = [
        "研究计划",
        f"  标的: {plan.get('ticker', '')}",
        f"  分析日期: {plan.get('trade_date', '')}",
        f"  分析师: {analysts}",
        f"  数据源: {vendor_text or '默认'}",
        f"  技术回溯: {plan.get('data', {}).get('lookback_days') or '工具默认（约 30 天）'}",
        f"  预算: 单分析师工具轮数 {budget.get('max_analyst_tool_rounds')} | "
        f"整次时间 {timeout_text} | token {token_text} | 成本 {cost_text} | "
        f"报告≤{budget.get('report_char_limit') or '不限'}字 / "
        f"辩词≤{budget.get('debate_char_limit') or '不限'}字",
        f"  模型: {models.get('provider') or '默认'} "
        f"(quick={models.get('quick') or '默认'}, deep={models.get('deep') or '默认'})",
        f"  输出语言: {plan.get('data', {}).get('output_language', '')}",
    ]
    questions = plan.get("questions") or []
    if questions:
        lines.append("")
        lines.append("需要确认:")
        lines.extend(f"  - {question}" for question in questions)
    return "\n".join(lines)
