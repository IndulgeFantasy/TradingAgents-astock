"""Batch-plan confirmation and live analysis queue panel."""

from __future__ import annotations

from typing import Any, Callable

import streamlit as st

_STATUS_LABEL = {
    "pending": "等待中",
    "running": "分析中",
    "completed": "已完成",
    "error": "失败",
    "cancelled": "已取消",
}
_STATUS_ICON = {
    "pending": "⏳",
    "running": "🔄",
    "completed": "✅",
    "error": "❌",
    "cancelled": "⏹️",
}
_QUEUE_STATUS_LABEL = {
    "running": "运行中",
    "completed": "已完成",
    "stopped": "已停止",
    "paused": "已暂停",
}


def render_batch_plan_confirmation(
    request: dict[str, Any],
    plan: dict[str, Any],
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
) -> None:
    st.markdown("## 🧭 批量研究计划确认")
    tickers = list(request.get("tickers") or [])
    trade_date = request.get("trade_date", "")
    st.caption("确认后会按以下顺序依次分析；每只完成后自动开始下一只。")
    st.markdown(
        f"**分析日期** `{trade_date}` · **股票数量** `{len(tickers)}`"
    )
    st.markdown("**分析顺序**：" + " → ".join(f"`{t}`" for t in tickers))
    models = plan.get("models") or {}
    st.caption(
        f"模型：{models.get('provider') or '默认'} "
        f"(quick={models.get('quick') or '默认'}, "
        f"deep={models.get('deep') or '默认'})"
    )
    questions = plan.get("questions") or []
    if questions:
        st.warning("以下事项建议先确认：\n" + "\n".join(f"- {q}" for q in questions))
    col_confirm, col_cancel = st.columns(2)
    with col_confirm:
        if st.button("确认并开始队列", type="primary", use_container_width=True):
            on_confirm()
    with col_cancel:
        if st.button("取消", use_container_width=True):
            on_cancel()


def render_queue_panel(
    state: dict[str, Any] | None,
    *,
    on_view_report: Callable[[str], None] | None = None,
) -> None:
    """Render queue status/actions and per-item controls."""
    if not state or not state.get("items"):
        return
    from web.analysis_queue import (
        cancel_item,
        clear_queue,
        is_queue_active,
        resume_queue,
        retry_item,
        stop_current,
        stop_queue,
    )

    items = list(state.get("items") or [])
    total = len(items)
    done = sum(
        1
        for item in items
        if item.get("status") in ("completed", "error", "cancelled")
    )
    has_running_item = any(item.get("status") == "running" for item in items)
    status = str(state.get("status") or "")
    st.markdown("## 📋 分析队列")
    status_label = _QUEUE_STATUS_LABEL.get(status, status)
    st.caption(f"队列状态：{status_label} · 进度 {done}/{total}")
    if total:
        st.progress(done / total, text=f"{done}/{total} 已结束")

    active = is_queue_active()
    if active:
        c1, c2 = st.columns(2)
        with c1:
            if st.button(
                "停止当前并继续下一只",
                key="queue_stop_current",
                use_container_width=True,
                disabled=not has_running_item,
            ):
                if stop_current(continue_next=True):
                    st.rerun()
                st.warning("当前没有正在运行的分析，无法停止当前项。")
        with c2:
            if st.button(
                "停止整个队列",
                key="queue_stop_all",
                use_container_width=True,
            ):
                if stop_queue():
                    st.rerun()
                st.warning("停止队列失败，请稍后重试。")
    else:
        if any(item.get("status") == "pending" for item in items):
            if st.button(
                "继续队列",
                key="queue_resume",
                type="primary",
                use_container_width=True,
            ):
                if resume_queue():
                    st.rerun()
                st.warning("继续队列失败：可能有其他分析正在运行。")
        if st.button(
            "清除队列",
            key="queue_clear",
            use_container_width=True,
        ):
            if clear_queue():
                st.rerun()
            st.warning("无法清除队列：队列可能仍在运行。")

    for item in items:
        item_id = str(item.get("id") or "")
        ticker = str(item.get("ticker") or "")
        item_status = str(item.get("status") or "pending")
        icon = _STATUS_ICON.get(item_status, "•")
        label = _STATUS_LABEL.get(item_status, item_status)
        signal = str(item.get("signal") or "")
        error = str(item.get("error") or "")
        line = f"{icon} `{ticker}` · {label}"
        if signal:
            line += f" · 信号 `{signal}`"
        if error:
            line += f" · {error[:120]}"
        cols = st.columns([5, 1, 1])
        cols[0].markdown(line)
        if item_status == "completed" and item.get("result_path"):
            path = str(item["result_path"])
            if cols[1].button("查看报告", key=f"queue_view_{item_id}"):
                if on_view_report is not None:
                    on_view_report(path)
                else:
                    st.session_state["viewing_history"] = path
                    st.session_state["start_analysis"] = None
                    st.rerun()
        elif item_status == "error":
            if cols[1].button("重试", key=f"queue_retry_{item_id}"):
                if retry_item(item_id):
                    st.rerun()
                st.warning("重试失败：可能有其他分析正在运行。")
        elif item_status == "pending":
            if cols[1].button("移除", key=f"queue_remove_{item_id}"):
                cancel_item(item_id)
                st.rerun()
