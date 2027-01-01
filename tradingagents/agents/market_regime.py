"""Deterministic Market Regime graph node.

Runs once before the analyst chain: computes the point-in-time market regime
from index daily bars (plus same-day breadth/liquidity extras when available)
and stores both the rendered baseline and structured data in graph state.
Fail-open: data errors become an explicit unavailable notice instead of
blocking the analysis.
"""

from __future__ import annotations

from typing import Any


def create_market_regime_node():
    def market_regime_node(state) -> dict[str, Any]:
        from tradingagents.dataflows.market_regime import build_market_regime

        curr_date = str((state or {}).get("trade_date") or "").strip()
        try:
            payload = build_market_regime(curr_date)
            text = str((payload or {}).get("text") or "").strip()
            data = (payload or {}).get("data")
            if not isinstance(data, dict):
                data = {}
            if not text:
                raise ValueError("empty market regime text")
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            data = {"available": False, "source": "error", "error": reason}
            text = (
                "## 市场状态（确定性计算）\n"
                f"- 状态: 不可用（计算异常: {reason}）\n"
                "- 说明: [数据缺失: 市场状态基线]；不得用当前快照补造历史状态，"
                "个股判断须明确标注缺少统一市场状态基准。"
            )
        return {"market_regime": text, "market_regime_data": data}

    return market_regime_node
