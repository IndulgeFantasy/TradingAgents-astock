"""Build and send TradingAgents notifications through WxPusher."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from tradingagents.agents.utils.rating import parse_position_views
from tradingagents.agents.utils.structured_memory import parse_decision_markdown
from tradingagents.utils.stock_names import extract_stock_name
from tradingagents.notifications.wxpuser import (
    WxPusherClient,
    WxPusherConfig,
    load_config,
)


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _join_action(action: str, size: str) -> str:
    parts = [part.strip() for part in (action, size) if str(part or "").strip()]
    return " / ".join(parts)


def _lookup_stock_name_safe(ticker: str) -> str:
    """Best-effort runtime name lookup when report text has no usable name."""
    try:
        from tradingagents.dataflows.a_stock import lookup_stock_name

        return lookup_stock_name(ticker)
    except Exception:
        return ""


@dataclass
class AnalysisNotification:
    ticker: str
    trade_date: str
    status: str = "completed"
    signal: str = ""
    stock_name: str = ""
    absolute_rating: str = ""
    relative_rating_20d: str = ""
    relative_rating_60d: str = ""
    position_rating_20d: str = ""
    position_action_20d: str = ""
    position_size_20d: str = ""
    position_rating_60d: str = ""
    position_action_60d: str = ""
    position_size_60d: str = ""
    thesis: str = ""
    quality_conflict_count: int = 0
    missing_data_count: int = 0
    session_id: str = ""
    result_path: str = ""
    error: str = ""


def build_analysis_notification(
    ticker: str,
    trade_date: str,
    final_state: dict[str, Any] | None = None,
    *,
    signal: str = "",
    status: str = "completed",
    error: str = "",
    session_id: str = "",
    result_path: str = "",
) -> AnalysisNotification:
    state = final_state if isinstance(final_state, dict) else {}
    decision = str(state.get("final_trade_decision") or "")
    parsed = parse_decision_markdown(decision) if decision else {}
    views = parse_position_views(decision) if decision else {}
    rating = str(signal or parsed.get("rating") or views.get("legacy_rating") or "").strip()
    conflicts = state.get("quality_conflicts")
    missing = state.get("missing_data_tasks") or state.get("missing_data") or []
    ticker_text = str(ticker or "").strip().upper()
    return AnalysisNotification(
        ticker=ticker_text,
        trade_date=str(trade_date or "")[:10],
        status=str(status or "completed"),
        signal=rating,
        stock_name=extract_stock_name(ticker_text, state),
        absolute_rating=str(views.get("absolute_rating") or ""),
        relative_rating_20d=str(views.get("relative_rating_20d") or ""),
        relative_rating_60d=str(views.get("relative_rating_60d") or ""),
        position_rating_20d=str(views.get("position_rating_20d") or ""),
        position_action_20d=str(views.get("position_action_20d") or ""),
        position_size_20d=str(views.get("position_size_20d") or ""),
        position_rating_60d=str(views.get("position_rating_60d") or ""),
        position_action_60d=str(views.get("position_action_60d") or ""),
        position_size_60d=str(views.get("position_size_60d") or ""),
        thesis=_clip(parsed.get("thesis") or "", 800),
        quality_conflict_count=len(conflicts) if isinstance(conflicts, list) else 0,
        missing_data_count=len(missing) if isinstance(missing, list) else 0,
        session_id=str(session_id or ""),
        result_path=str(result_path or ""),
        error=str(error or ""),
    )


def format_analysis_message(note: AnalysisNotification) -> tuple[str, str]:
    label = note.ticker
    if note.stock_name:
        label = f"{note.ticker} {note.stock_name}"
    if note.status == "error" or note.error:
        title = "分析失败"
        lines = [
            f"## TradingAgents {title}",
            "",
            f"**{label}** · {note.trade_date}",
            "",
            f"错误：{_clip(note.error or '未知错误', 500)}",
        ]
        return "\n".join(lines), _clip(
            f"{note.ticker} | {note.trade_date} | {title}", 100
        )
    if note.status == "cancelled":
        title = "分析已取消"
        lines = [
            f"## TradingAgents {title}",
            "",
            f"**{label}** · {note.trade_date}",
        ]
        return "\n".join(lines), _clip(
            f"{note.ticker} | {note.trade_date} | {title}", 100
        )

    lines = [
        "## TradingAgents 分析完成",
        "",
        f"**{label}** · {note.trade_date}",
        "",
        f"**综合评级**：{note.signal or 'N/A'}",
    ]
    if note.absolute_rating and note.absolute_rating != note.signal:
        lines.append(f"**绝对评级**：{note.absolute_rating}")
    if note.relative_rating_20d or note.relative_rating_60d:
        lines.append(
            f"**相对评级**：20日 {note.relative_rating_20d or 'N/A'} / "
            f"60日 {note.relative_rating_60d or 'N/A'}"
        )
    action_20 = _join_action(note.position_action_20d, note.position_size_20d)
    action_60 = _join_action(note.position_action_60d, note.position_size_60d)
    if note.position_rating_20d or action_20:
        lines.append(
            f"- 20日仓位：{note.position_rating_20d or 'N/A'}"
            + (f" / {_clip(action_20, 120)}" if action_20 else "")
        )
    if note.position_rating_60d or action_60:
        lines.append(
            f"- 60日仓位：{note.position_rating_60d or 'N/A'}"
            + (f" / {_clip(action_60, 120)}" if action_60 else "")
        )
    lines.append(
        f"- 质量门控：冲突 {note.quality_conflict_count} 项；"
        f"缺失 {note.missing_data_count} 项"
    )
    if note.thesis:
        lines.extend(["", f"**核心观点**：{_clip(note.thesis, 800)}"])
    lines.extend(["", "> 仅供研究参考，不构成投资建议"])
    name_part = f" {note.stock_name}" if note.stock_name else ""
    summary = _clip(
        f"{note.ticker}{name_part} | {note.trade_date} | "
        f"{note.signal or '完成'}".strip(),
        100,
    )
    return "\n".join(lines), summary


def notify_analysis_result(
    ticker: str,
    trade_date: str,
    final_state: dict[str, Any] | None = None,
    *,
    signal: str = "",
    status: str = "completed",
    error: str = "",
    session_id: str = "",
    result_path: str = "",
    config: WxPusherConfig | None = None,
    async_send: bool = False,
) -> bool:
    cfg = config or load_config()
    if not cfg.configured:
        return False
    event = {
        "completed": "success",
        "success": "success",
        "error": "error",
        "cancelled": "cancelled",
        "stopped": "cancelled",
    }.get(str(status or "completed").lower(), "success")
    if event not in cfg.push_on:
        return False
    note = build_analysis_notification(
        ticker,
        trade_date,
        final_state,
        signal=signal,
        status=status,
        error=error,
        session_id=session_id,
        result_path=result_path,
    )
    if not note.stock_name:
        note.stock_name = _lookup_stock_name_safe(note.ticker)
    content, summary = format_analysis_message(note)
    client = WxPusherClient(cfg)
    if async_send:
        threading.Thread(
            target=client.send,
            args=(content, summary, cfg.public_url),
            daemon=True,
            name="wxpusher-analysis-notify",
        ).start()
        return True
    return client.send(content, summary, cfg.public_url)


def format_queue_summary(state: dict[str, Any]) -> tuple[str, str]:
    items = list(state.get("items") or [])
    total = len(items)
    completed = sum(1 for item in items if item.get("status") == "completed")
    errors = sum(1 for item in items if item.get("status") == "error")
    cancelled = sum(1 for item in items if item.get("status") == "cancelled")
    title = "批量分析队列完成" if state.get("status") == "completed" else "批量分析队列已停止"
    lines = [
        f"## TradingAgents {title}",
        "",
        f"**完成**：{completed}/{total} · 失败 {errors} · 取消 {cancelled}",
    ]
    for item in items:
        ticker = str(item.get("ticker") or "")
        item_status = str(item.get("status") or "")
        if item_status == "completed":
            lines.append(f"- {ticker}：{item.get('signal') or '完成'}")
        elif item_status == "error":
            lines.append(f"- {ticker}：失败（{_clip(item.get('error') or '', 120)}）")
        elif item_status == "cancelled":
            lines.append(f"- {ticker}：已取消")
        elif item_status == "pending":
            lines.append(f"- {ticker}：未执行")
    summary = _clip(
        f"队列完成 {completed}/{total}" if state.get("status") == "completed"
        else f"队列停止 {completed}/{total}",
        100,
    )
    return "\n".join(lines), summary


def notify_queue_summary(
    state: dict[str, Any],
    *,
    config: WxPusherConfig | None = None,
    async_send: bool = False,
) -> bool:
    cfg = config or load_config()
    if not cfg.configured or not cfg.batch_summary:
        return False
    items = list(state.get("items") or [])
    if len(items) <= 1:
        return False
    status = str(state.get("status") or "")
    if status == "completed" and "success" not in cfg.push_on:
        return False
    if status != "completed" and not ({"error", "cancelled"} & cfg.push_on):
        return False
    content, summary = format_queue_summary(state)
    client = WxPusherClient(cfg)
    if async_send:
        threading.Thread(
            target=client.send,
            args=(content, summary, cfg.public_url),
            daemon=True,
            name="wxpusher-queue-notify",
        ).start()
        return True
    return client.send(content, summary, cfg.public_url)


__all__ = [
    "AnalysisNotification",
    "build_analysis_notification",
    "format_analysis_message",
    "format_queue_summary",
    "notify_analysis_result",
    "notify_queue_summary",
]
