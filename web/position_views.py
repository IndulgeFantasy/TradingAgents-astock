"""Shared dual-horizon position view extraction for Web rendering/export."""

from __future__ import annotations

import re
from typing import Any

from tradingagents.agents.utils.rating import parse_position_views


def extract_position_views(state: dict[str, Any]) -> dict[str, Any]:
    """Extract the PM's 20d/60d position view from a final state dict.

    ``final_trade_decision`` is authoritative; legacy reports without explicit
    horizon fields keep their single 60d-compatible rating in
    ``position_rating_60d`` with ``has_dual=False``.
    """
    for field in (
        "final_trade_decision",
        "investment_plan",
        "trader_investment_decision",
    ):
        text = state.get(field, "")
        if not text:
            continue
        cleaned = re.sub(r"<think>.*?</think>", "", str(text), flags=re.DOTALL)
        views = parse_position_views(cleaned)
        if views.get("has_dual") or views.get("legacy_rating"):
            return views
    return parse_position_views("")


def position_views_summary(views: dict[str, Any]) -> list[str]:
    """Human-readable summary lines shared by Web/PDF/Markdown exports."""
    lines: list[str] = []
    if views.get("has_dual"):
        short = _view_line("短期（20日）", views, "20")
        medium = _view_line("中期（60日）", views, "60")
        lines.extend([short, medium])
    else:
        rating = str(views.get("position_rating_60d") or "")
        if rating:
            action = str(views.get("position_action_60d") or "")
            size = str(views.get("position_size_60d") or "")
            detail = f"仓位评级 {rating}"
            if action:
                detail += f" | 动作 {action}" + (f" / {size}" if size else "")
            lines.append(f"旧报告兼容（60日）：{detail}")
    conflict = views.get("conflict")
    if conflict is True:
        note = str(views.get("conflict_note") or "").strip()
        lines.append("冲突：是" + (f" — {note}" if note else ""))
    return lines


def _view_line(label: str, views: dict[str, Any], horizon: str) -> str:
    rating = str(views.get(f"position_rating_{horizon}d") or "-")
    action = str(views.get(f"position_action_{horizon}d") or "")
    size = str(views.get(f"position_size_{horizon}d") or "")
    detail = f"{label}：仓位评级 {rating}"
    if action:
        detail += f" | 动作 {action}" + (f" / {size}" if size else "")
    relative = str(views.get(f"relative_rating_{horizon}d") or "")
    if relative:
        detail += f" | 相对 {relative}"
    return detail
