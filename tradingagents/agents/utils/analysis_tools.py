"""K-line pattern recognition @tool.

The pure algorithm lives in ``tradingagents.compute.patterns``; this module
fetches K-lines and formats the report for the model.
"""

from __future__ import annotations

import logging
from typing import Annotated

from langchain_core.tools import tool

from tradingagents.compute.patterns import _detect_patterns

logger = logging.getLogger(__name__)


@tool("analyze_pattern")
def analyze_pattern(
    code: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；必须传当前分析日期，历史分析只使用该日及之前的K线",
    ],
    days: Annotated[int, "Number of K-line days to analyze (default 60)"] = 60,
) -> str:
    """识别K线形态：十字星/锤子线/吞没/早晨之星/双底/放量突破/箱体震荡等12种形态。
    数据源: 东财K线（复用 get_stock_kline_full）。curr_date 必传；历史复盘中
    只使用分析日及之前的 K 线，不把未来形态喂给模型。"""
    if not (curr_date or "").strip():
        return "[K线形态] 缺少 curr_date：请传当前分析日期（yyyy-mm-dd）后重试。"
    from tradingagents.agents.utils.playwright_tools import _parse_ymd

    if _parse_ymd(curr_date) is None:
        return f"[K线形态] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        from tradingagents.agents.utils.playwright_tools import (
            _fetch_days_covering,
            _filter_klines_as_of,
            _get_client,
        )
        client = _get_client()
        fetch_days = _fetch_days_covering(days, curr_date)
        # Keep the series forward-adjusted (same convention as the K-line tool).
        result = client.stock_kline_full(code, fetch_days, fqt=1)
        if not result.get("success"):
            return f"[K线形态] {code}: {result.get('error', '')}"
        records = _filter_klines_as_of(result.get("data", []), curr_date, days)
        if not records or len(records) < 3:
            return (
                f"[K线形态] {code}: 分析日 {curr_date} 及之前"
                f"K线数据不足({len(records) if records else 0}根)"
            )

        opens = [r.get("open", 0) for r in records]
        highs = [r.get("high", 0) for r in records]
        lows = [r.get("low", 0) for r in records]
        closes = [r.get("close", 0) for r in records]
        volumes = [r.get("volume", 0) for r in records]

        patterns = _detect_patterns(opens, highs, lows, closes, volumes)

        stock_name = result.get("stock_name", "")
        name_display = f" {stock_name}" if stock_name else ""
        lines = [
            f"# K线形态识别 {code}{name_display} | 近{len(records)}根K线",
            f"# 分析日: {str(curr_date)[:10]} | 仅使用该日及之前的K线",
            f"# 数据源: 东财push2his",
            "",
        ]

        if not patterns:
            lines.append("未发现明显K线形态")
        else:
            # Deduplicate by pattern name (keep most recent)
            seen = {}
            for p in patterns:
                name = p["pattern"]
                if name not in seen or p["day_offset"] > seen[name]["day_offset"]:
                    seen[name] = p
            unique = sorted(seen.values(), key=lambda x: x["day_offset"], reverse=True)

            lines.append(f"发现 {len(unique)} 个形态:")
            lines.append("")
            for p in unique:
                lines.append(f"  [{p['strength']}] {p['pattern']}")
                lines.append(f"    类型: {p['type']} | 偏移: {p['day_offset']}日 | {p['desc']}")

        return "\n".join(lines)
    except Exception as e:
        return f"[K线形态] 获取异常: {e}"
