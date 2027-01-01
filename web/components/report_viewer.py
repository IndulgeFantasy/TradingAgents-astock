"""Render the completed analysis report with expandable sections and PDF download."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any

import streamlit as st

from tradingagents.analysis_stages import ANALYST_STAGES
from tradingagents.dataflows.missing_data import (
    get_missing_tasks,
    retry_missing_tasks,
)
from tradingagents.dataflows.evidence import get_evidence_content, source_line
from web.pdf_export import generate_markdown, generate_pdf
from web.position_views import extract_position_views
from web.stock_display import normalize_stock_mentions, stock_display_label


_SIGNAL_STYLE = {
    "BUY": ("#22c55e", "买入"),
    "OVERWEIGHT": ("#86efac", "增持"),
    "HOLD": ("#fbbf24", "持有"),
    "UNDERWEIGHT": ("#fb923c", "减持"),
    "SELL": ("#ef4444", "卖出"),
}
_ACTION_ZH = {
    "ADD": "加仓",
    "HOLD": "持有",
    "TRIM": "减仓",
    "EXIT": "退出",
    "AVOID": "回避",
}


def _signal_style(signal: str) -> tuple[str, str]:
    s = str(signal or "").strip().upper()
    if s in _SIGNAL_STYLE:
        return _SIGNAL_STYLE[s]
    if "买入" in s:
        return "#22c55e", "买入"
    if "增持" in s:
        return "#86efac", "增持"
    if "减持" in s:
        return "#fb923c", "减持"
    if "卖出" in s or "清仓" in s:
        return "#ef4444", "卖出"
    return "#fbbf24", "持有"


def _action_text(action: str, size: str = "") -> str:
    raw = str(action or "").strip()
    if not raw:
        return "未注明"
    zh = _ACTION_ZH.get(raw.upper())
    text = f"{zh} ({raw})" if zh else raw
    if size:
        text += f" / {size}"
    return text


def _position_card_html(
    title: str,
    rating: str,
    action: str,
    size: str,
    relative: str,
    *,
    compact: bool = False,
) -> str:
    color, cn = _signal_style(rating)
    rating_text = f"{cn} {str(rating).upper()}" if rating else "未提供"
    relative_line = (
        f'<div style="font-size:0.9rem; color:#888; margin-top:0.4rem;">'
        f"相对沪深300：{relative}</div>"
        if relative
        else ""
    )
    return f"""
    <div style="
        background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
        border: 1px solid #333;
        border-radius: 16px;
        padding: {1.3 if compact else 1.6}rem;
        text-align: center;
        margin: 0.6rem 0;
    ">
        <div style="font-size:0.85rem; color:#888; letter-spacing:1px;">{title}</div>
        <div style="font-size:{2.1 if compact else 2.6}rem; font-weight:900; color:{color}; margin:0.3rem 0;">
            {rating_text}
        </div>
        <div style="font-size:1rem; color:#f5f1eb;">
            动作：{_action_text(action, size)}
        </div>
        {relative_line}
    </div>
    """


def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL).strip()


_ANALYST_SECTIONS = [
    (s["report_key"], f"{s['icon']} {s['viewer_title']}")
    for s in ANALYST_STAGES
]


def _safe_filename_label(label: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", label).strip("_")
    return cleaned or "report"


def _metrics_tokens_unreliable(metrics: dict[str, Any]) -> bool:
    """Detect legacy reports whose saved token counters exceed context limits."""
    try:
        calls = int(metrics.get("llm_calls") or 0)
        tokens_in = int(metrics.get("tokens_in") or 0)
        tokens_out = int(metrics.get("tokens_out") or 0)
    except (TypeError, ValueError):
        return False
    if calls <= 0:
        return False
    model = str(metrics.get("default_model") or "")
    by_model = metrics.get("by_model")
    if not model and isinstance(by_model, dict) and by_model:
        model = str(next(iter(by_model)))
    provider = str(metrics.get("provider") or "")
    try:
        from tradingagents.llm_clients.registry import (
            context_window_for_model,
            model_context_window,
        )

        window = context_window_for_model(provider, model) if model else None
        if window is None and model:
            window = model_context_window(model)
    except Exception:
        window = None
    if not window:
        return False
    return tokens_in > calls * window or tokens_out > calls * max(window, 512_000)


def _display_report_text(text: Any, ticker: str, final_state: dict[str, Any]) -> str:
    cleaned = _strip_think(str(text))
    return normalize_stock_mentions(cleaned, ticker, final_state)


def _active_missing_tasks(
    final_state: dict[str, Any],
    ticker: str,
    trade_date: str,
) -> list[dict[str, Any]]:
    run_id = str(final_state.get("missing_data_run_id", "") or "")
    live_tasks = get_missing_tasks(
        ticker, trade_date, active_only=True, run_id=run_id
    )
    if live_tasks:
        return live_tasks

    tasks = final_state.get("missing_data_tasks")
    if not isinstance(tasks, list):
        return []
    return [
        task
        for task in tasks
        if isinstance(task, dict) and task.get("status", "active") == "active"
    ]


def _format_task_args(args: Any) -> str:
    if not isinstance(args, dict):
        return str(args)
    return ", ".join(f"{key}={value}" for key, value in args.items())


def _start_reanalysis_button(
    ticker: str,
    trade_date: str,
    key_suffix: str,
    label: str = "用补齐后的数据重新分析",
) -> None:
    if st.button(
        label,
        key=f"reanalyze_after_missing_{ticker}_{trade_date}_{key_suffix}",
        type="primary",
        use_container_width=True,
    ):
        st.session_state["start_analysis"] = {
            "ticker": ticker,
            "trade_date": trade_date,
            "fresh": True,
        }
        st.session_state["viewing_history"] = None
        st.rerun()


def _render_missing_data_panel(
    final_state: dict[str, Any],
    ticker: str,
    trade_date: str,
    key_suffix: str,
) -> None:
    tasks = _active_missing_tasks(final_state, ticker, trade_date)
    count = len(tasks)
    requires_reanalysis = bool(final_state.get("missing_data_requires_reanalysis"))

    if count == 0:
        if requires_reanalysis:
            st.info("缺失接口已经补到数据，但当前报告仍是补数前生成的。请重新分析一次，让分析师、辩论和最终决策使用补齐后的数据。")
            _start_reanalysis_button(ticker, trade_date, key_suffix)
        elif (
            final_state.get("missing_data_tasks") == []
            or final_state.get("missing_data_complete") is True
        ):
            st.success("缺失数据清单为空：当前没有记录到取数失败或必采项缺失。", icon="✅")
        return

    st.warning(
        f"当前报告仍有 {count} 个取数缺口。你仍可先下载按现有内容生成的 PDF；补齐后再重新分析，可得到吸收补齐数据的完整版。",
        icon="⚠️",
    )

    with st.expander(f"查看缺失/失败取数项（{count}）", expanded=False):
        retry_key = f"retry_missing_{ticker}_{trade_date}_{key_suffix}"
        if st.button("重新取数这些缺失项", key=retry_key, type="primary", use_container_width=True):
            with st.spinner("正在重新调用缺失数据接口..."):
                result = retry_missing_tasks(
                    ticker,
                    trade_date,
                    run_id=str(final_state.get("missing_data_run_id", "") or ""),
                )
            final_state["missing_data_tasks"] = result.get("remaining", [])
            final_state["missing_data_complete"] = result.get("remaining_count", 0) == 0
            if result.get("resolved_count", 0):
                final_state["missing_data_requires_reanalysis"] = True
            final_state["missing_data_updated_at"] = datetime.now().timestamp()
            st.session_state[f"{retry_key}_result"] = result
            st.rerun()

        retry_result = st.session_state.get(f"{retry_key}_result")
        if retry_result:
            resolved_count = retry_result.get("resolved_count", 0)
            remaining_count = retry_result.get("remaining_count", 0)
            if resolved_count:
                st.success(f"本次已补到 {resolved_count} 个缺失接口的数据。")
            if remaining_count:
                st.info(f"仍有 {remaining_count} 个缺失项没有补齐，可稍后继续重试。")
            else:
                st.success("所有缺失取数项都已补齐。现在可以重新分析，生成基于补齐数据的完整报告。")
                _start_reanalysis_button(ticker, trade_date, key_suffix)

        for idx, task in enumerate(tasks, start=1):
            stage = task.get("stage_label") or task.get("stage") or "未知分析段"
            tool = task.get("tool_label") or task.get("tool_name") or "未知接口"
            missing_items = task.get("missing_items") or []
            if isinstance(missing_items, list):
                missing_text = "、".join(str(item) for item in missing_items)
            else:
                missing_text = str(missing_items)
            st.markdown(f"**{idx}. {stage} · {tool}**")
            st.caption(f"调用参数：{_format_task_args(task.get('args', {}))}")
            if missing_text:
                st.markdown(f"- 缺失内容：{missing_text}")
            field_states = task.get("field_states") or []
            if isinstance(field_states, list):
                for state in field_states:
                    if not isinstance(state, dict):
                        continue
                    field_name = state.get("field", "")
                    reason = state.get("reason", "")
                    retryable = "可重试" if state.get("retryable") else "不可重试"
                    st.caption(f"- 字段 `{field_name}`：{reason}（{retryable}）")
            if task.get("source") or task.get("as_of") or task.get("revision") or task.get("fallback"):
                revision = task.get("revision")
                revision_text = (
                    "预估/快报" if revision == "provisional"
                    else "最终" if revision == "final"
                    else ""
                )
                parts = [
                    f"来源：{task.get('source') or '未知'}",
                    f"时点：{task.get('as_of') or '未知'}",
                ]
                if revision_text:
                    parts.append(f"版本：{revision_text}")
                if task.get("fallback"):
                    parts.append(f"兜底：{task['fallback']}")
                st.caption(" | ".join(parts))
            if task.get("message"):
                st.markdown(f"- 返回信息：{task['message']}")
            retry_attempts = int(task.get("retry_attempts", 0) or 0)
            if retry_attempts:
                st.caption(f"已重试 {retry_attempts} 次")


def render_report(
    final_state: dict[str, Any],
    ticker: str,
    trade_date: str,
    signal: str,
    elapsed: float | None = None,
) -> None:
    """Render the full analysis report."""

    ticker_label = stock_display_label(ticker, final_state)
    views = extract_position_views(final_state)

    stats_html = ""
    if elapsed is not None:
        m, s = divmod(int(elapsed), 60)
        stats_html = f'<div style="font-size:0.9rem; color:#888; margin-top:0.3rem;">耗时 {m}:{s:02d}</div>'

    if views.get("has_dual"):
        st.markdown(
            f"""
            <div style="text-align:center; margin:1rem 0 0.4rem;">
                <div style="font-size:0.95rem; color:#888; letter-spacing:2px;">DUAL-HORIZON POSITION VIEW</div>
                <div style="font-size:1.2rem; color:#f5f1eb; margin-top:0.3rem;">
                    {ticker_label} · {trade_date}
                </div>
                {stats_html}
            </div>
            """,
            unsafe_allow_html=True,
        )
        col_short, col_medium = st.columns(2)
        with col_short:
            st.markdown(
                _position_card_html(
                    "短期（20日）· 战术仓位",
                    str(views.get("position_rating_20d") or ""),
                    str(views.get("position_action_20d") or ""),
                    str(views.get("position_size_20d") or ""),
                    str(views.get("relative_rating_20d") or ""),
                    compact=True,
                ),
                unsafe_allow_html=True,
            )
        with col_medium:
            st.markdown(
                _position_card_html(
                    "中期（60日）· 中期仓位",
                    str(views.get("position_rating_60d") or ""),
                    str(views.get("position_action_60d") or ""),
                    str(views.get("position_size_60d") or ""),
                    str(views.get("relative_rating_60d") or ""),
                    compact=True,
                ),
                unsafe_allow_html=True,
            )
        if views.get("conflict") is True:
            note = str(views.get("conflict_note") or "").strip()
            st.warning(
                "20日与60日仓位观点存在冲突" + (f"：{note}" if note else "。")
            )
        st.caption(
            "短期=20个交易日战术仓位；中期=60个交易日中期仓位。"
            "两者可以不同，按各自动作与仓位执行。"
        )
    else:
        color, cn_signal = _signal_style(signal)
        st.markdown(
            f"""
            <div style="
                background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%);
                border: 1px solid #333;
                border-radius: 16px;
                padding: 2rem;
                text-align: center;
                margin: 1rem 0 2rem;
            ">
                <div style="font-size:0.9rem; color:#888; letter-spacing:2px;">TRADING SIGNAL</div>
                <div style="font-size:3.5rem; font-weight:900; color:{color}; margin:0.3rem 0;">
                    {signal.upper()}
                </div>
                <div style="font-size:1.2rem; color:#f5f1eb;">
                    {ticker_label} · {trade_date}
                </div>
                <div style="font-size:0.95rem; color:#aaa; margin-top:0.2rem;">
                    {cn_signal}（旧报告未提供 20日/60日拆分，以下为 60日兼容评级）
                </div>
                {stats_html}
            </div>
            """,
            unsafe_allow_html=True,
        )

    st.caption("⚠️ 本报告由 AI 自动生成，仅供学习研究，不构成投资建议。")

    missing_count = len(_active_missing_tasks(final_state, ticker, trade_date))
    requires_reanalysis = bool(final_state.get("missing_data_requires_reanalysis"))
    missing_panel_key = f"missing_panel_{ticker}_{trade_date}"

    col_md, col_pdf, col_missing, col_spacer = st.columns([1, 1, 1, 1])
    with col_md:
        md_text = generate_markdown(final_state, ticker, trade_date, signal)
        st.download_button(
            "📥 下载 Markdown",
            data=md_text.encode("utf-8"),
            file_name=f"TradingAgents-Astock_{_safe_filename_label(ticker_label)}_{trade_date}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    with col_pdf:
        try:
            pdf_bytes = generate_pdf(final_state, ticker, trade_date, signal)
            st.download_button(
                "📄 下载 PDF",
                data=pdf_bytes,
                file_name=f"TradingAgents-Astock_{_safe_filename_label(ticker_label)}_{trade_date}.pdf",
                mime="application/pdf",
                use_container_width=True,
            )
        except Exception as exc:  # noqa: BLE001 — never let PDF crash the page
            st.button(
                "📄 PDF 不可用",
                disabled=True,
                use_container_width=True,
                help=f"PDF 生成失败，请改用 Markdown 导出。原因：{exc}",
            )

    with col_missing:
        if missing_count:
            missing_label = f"取数缺口 ({missing_count})"
            disabled = False
        elif requires_reanalysis:
            missing_label = "需重新分析"
            disabled = False
        else:
            missing_label = "✅ 无取数缺口"
            disabled = True
        if st.button(
            missing_label,
            key=f"missing_toggle_{ticker}_{trade_date}",
            use_container_width=True,
            disabled=disabled,
        ):
            st.session_state[missing_panel_key] = not st.session_state.get(missing_panel_key, False)

    if missing_count:
        st.caption(f"⚠️ 仍有 {missing_count} 个取数缺口；PDF 会按当前已有内容生成，可能缺少部分分析。")
    elif requires_reanalysis:
        st.caption("✅ 缺失接口已补到数据；当前 PDF 仍基于旧报告内容，重新分析后可生成吸收补齐数据的完整版。")

    if st.session_state.get(missing_panel_key):
        _render_missing_data_panel(final_state, ticker, trade_date, missing_panel_key)

    st.markdown("---")

    final_decision = final_state.get("final_trade_decision", "")
    if final_decision:
        st.markdown("### 🎯 最终决策（组合经理 · 20日/60日）")
        st.markdown(_display_report_text(final_decision, ticker, final_state))
        st.markdown("---")

    inv_plan = final_state.get("investment_plan", "")
    if inv_plan:
        st.markdown("### 👔 研究经理投资计划")
        st.markdown(_display_report_text(inv_plan, ticker, final_state))
        st.markdown("---")

    st.markdown("### 📊 分析师报告")

    for key, title in _ANALYST_SECTIONS:
        content = final_state.get(key, "")
        if not content:
            continue
        with st.expander(title, expanded=False):
            st.markdown(_display_report_text(content, ticker, final_state))

    debate = final_state.get("investment_debate_state")
    if debate and isinstance(debate, dict):
        st.markdown("### ⚔️ 多空辩论")
        tab_bull, tab_bear, tab_judge = st.tabs(["多方", "空方", "研究经理"])
        with tab_bull:
            st.markdown(_display_report_text(debate.get("bull_history", "") or "无数据", ticker, final_state))
        with tab_bear:
            st.markdown(_display_report_text(debate.get("bear_history", "") or "无数据", ticker, final_state))
        with tab_judge:
            st.markdown(_display_report_text(debate.get("judge_decision", "") or "无数据", ticker, final_state))

    trader_decision = final_state.get("trader_investment_decision", "")
    if trader_decision:
        with st.expander("💹 交易员决策", expanded=False):
            st.markdown(_display_report_text(trader_decision, ticker, final_state))

    risk = final_state.get("risk_debate_state")
    if risk and isinstance(risk, dict):
        st.markdown("### 🛡️ 风控评估")
        tab_agg, tab_con, tab_neu, tab_rj = st.tabs(["激进", "保守", "中性", "风控决策"])
        with tab_agg:
            st.markdown(_display_report_text(risk.get("aggressive_history", "") or "无数据", ticker, final_state))
        with tab_con:
            st.markdown(_display_report_text(risk.get("conservative_history", "") or "无数据", ticker, final_state))
        with tab_neu:
            st.markdown(_display_report_text(risk.get("neutral_history", "") or "无数据", ticker, final_state))
        with tab_rj:
            st.markdown(_display_report_text(risk.get("judge_decision", "") or "无数据", ticker, final_state))

    evidence = final_state.get("evidence_sources") or []
    if evidence:
        with st.expander(f"🔗 证据来源（{len(evidence)}）", expanded=False):
            for source in evidence[:80]:
                if isinstance(source, dict):
                    st.markdown(f"- `{source_line(source)}`")
            if len(evidence) > 80:
                st.caption(f"另有 {len(evidence) - 80} 条证据未显示，详见导出文件/会话归档。")
            lookup = st.text_input(
                "查看证据全文（输入 eN）",
                key=f"evidence_lookup_{ticker}_{trade_date}",
                placeholder="例: e3",
            ).strip()
            if lookup:
                content = get_evidence_content(
                    ticker,
                    trade_date,
                    lookup,
                    str(final_state.get("evidence_run_id", "") or ""),
                )
                if content:
                    st.code(content, language="text")
                else:
                    st.warning(f"未找到证据 {lookup}")

    metrics = final_state.get("run_metrics") or {}
    if metrics:
        with st.expander("📈 运行指标", expanded=False):
            cost = metrics.get("estimated_cost_usd")
            cost_text = f"${cost:.4f}" if cost is not None else "未配置价格"
            tokens_unreliable = _metrics_tokens_unreliable(metrics)
            anomaly_count = int(metrics.get("usage_anomalies") or 0)
            if tokens_unreliable:
                tokens_line = (
                    "- Token：⚠️ 统计异常（上游 usage 超出模型上下文上限，已忽略）\n"
                )
            else:
                tokens_line = (
                    f"- Token：{metrics.get('tokens_in', 0):,}↑ "
                    f"{metrics.get('tokens_out', 0):,}↓ "
                    f"（合计 {metrics.get('tokens_total', 0):,}）\n"
                )
            anomaly_line = (
                f" · 已忽略异常 usage {anomaly_count} 次"
                if anomaly_count
                else ""
            )
            st.markdown(
                f"- LLM 调用：{metrics.get('llm_calls', 0)} 次"
                f"（失败 {metrics.get('llm_errors', 0)}{anomaly_line}）\n"
                + tokens_line
                + f"- 估算成本：{cost_text}\n"
                f"- 平均 / 最大延迟：{metrics.get('avg_llm_latency_ms', 0)}ms / "
                f"{metrics.get('max_llm_latency_ms', 0)}ms\n"
                f"- 证据：{metrics.get('evidence_count', 0)} 条 · "
                f"工具失败率：{metrics.get('tool_failure_rate', 0):.1%} · "
                f"缺失任务：{metrics.get('missing_task_count', 0)} · "
                f"缺失字段：{metrics.get('missing_field_count', 0)}"
            )
            if tokens_unreliable:
                st.warning(
                    "检测到异常的 Token 用量（上游 usage 字段超过模型上下文上限），本次报告不展示该计数。"
                )
            hits = metrics.get("budget_limits_hit") or []
            if hits:
                labels = {
                    "time": "时间",
                    "tokens": "token",
                    "cost": "成本",
                    "steps": "工具轮数",
                }
                st.warning(
                    "预算触发：" + "、".join(labels.get(hit, hit) for hit in hits)
                )
            by_model = metrics.get("by_model") or {}
            if by_model:
                st.markdown("**按模型**")
                for model, item in by_model.items():
                    if tokens_unreliable:
                        token_part = "token 统计异常"
                    else:
                        token_part = (
                            f"{(item.get('tokens_in', 0) + item.get('tokens_out', 0)):,} tokens"
                        )
                    st.caption(
                        f"`{model}`：{item.get('calls', 0)} 次 · "
                        f"{token_part} · {item.get('latency_ms', 0)}ms"
                    )

    dqs = final_state.get("data_quality_summary", "")
    if dqs:
        with st.expander("✅ 报告质量审核", expanded=False):
            st.markdown(_display_report_text(dqs, ticker, final_state))
    else:
        st.caption("ℹ️ 该报告没有质量审核摘要（旧版本生成时未保存，且找不到对应会话归档）。")
        st.caption(
            "这是旧版本生成的报告：建议重新分析一次，获取质量门控、证据引用审计与双周期仓位等新版能力。"
        )
        _start_reanalysis_button(
            ticker, trade_date, "legacy_report", label="重新分析旧报告"
        )
