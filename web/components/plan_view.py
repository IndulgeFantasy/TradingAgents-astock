"""Research-plan confirmation card shown before a Web analysis starts."""

from __future__ import annotations

from typing import Any, Callable

import streamlit as st


def _fmt_budget(plan: dict[str, Any]) -> str:
    budget = plan.get("budget") or {}
    timeout = budget.get("analysis_timeout_seconds")
    timeout_text = f"{timeout} 秒" if timeout else "未设置"
    tokens = budget.get("analysis_token_budget")
    tokens_text = f"{tokens} tokens" if tokens else "未设置"
    cost = budget.get("analysis_cost_budget_usd")
    cost_text = f"${cost}" if cost else "未设置"
    return (
        f"单分析师工具轮数 {budget.get('max_analyst_tool_rounds')} · "
        f"整次时间 {timeout_text} · "
        f"token {tokens_text} · 成本 {cost_text} · "
        f"多空 {budget.get('max_debate_rounds')} 轮 · "
        f"风控 {budget.get('max_risk_discuss_rounds')} 轮"
    )


def render_plan_confirmation(
    plan: dict[str, Any],
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
) -> None:
    st.markdown("## 🧭 研究计划确认")
    st.caption("确认后才会真正启动分析师、质量门控、辩论和最终决策。")

    ticker = plan.get("ticker", "")
    trade_date = plan.get("trade_date", "")
    st.markdown(f"**标的** `{ticker}` · **分析日期** `{trade_date}`")

    analysts = plan.get("analysts") or []
    chips = " ".join(
        f"{row.get('icon', '')} {row.get('name', row.get('id', ''))}"
        for row in analysts
    )
    st.markdown(f"**分析师**（{len(analysts)}）：{chips}")

    data = plan.get("data") or {}
    vendors = data.get("vendors") or {}
    vendor_text = "、".join(f"{key}={value}" for key, value in vendors.items())
    st.caption(
        f"数据源：{vendor_text or '默认'}"
        f" | 技术回溯：{data.get('lookback_days') or '工具默认（约 30 天）'}"
        f" | 输出语言：{data.get('output_language', '')}"
    )
    st.caption(f"预算：{_fmt_budget(plan)}")

    models = plan.get("models") or {}
    st.caption(
        f"模型：{models.get('provider') or '默认'} "
        f"(quick={models.get('quick') or '默认'}, "
        f"deep={models.get('deep') or '默认'})"
    )

    with st.expander("查看完整流程", expanded=False):
        for index, stage in enumerate(plan.get("pipeline") or [], start=1):
            st.markdown(
                f"{index}. {stage.get('icon', '')} {stage.get('name', stage.get('id', ''))}"
            )

    questions = plan.get("questions") or []
    if questions:
        st.warning("以下事项建议先确认：\n" + "\n".join(f"- {q}" for q in questions))

    col_confirm, col_cancel = st.columns(2)
    with col_confirm:
        if st.button("确认并开始分析", type="primary", use_container_width=True):
            on_confirm()
    with col_cancel:
        if st.button("取消", use_container_width=True):
            on_cancel()
