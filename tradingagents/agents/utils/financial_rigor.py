"""@tool wrapper for the exact-decimal financial rigor toolkit.

The pure calculations live in ``tradingagents.compute.rigor``; this module
fetches A-share valuation inputs and exposes ``verify_stock_valuation``.
"""

from __future__ import annotations

import logging
from typing import Annotated

from langchain_core.tools import tool

from tradingagents.compute.rigor import (  # noqa: F401
    _exact,
    _fmt_number,
    benford_check,
    cross_validate,
    exact_calc,
    three_scenario_valuation,
    verify_market_cap,
    verify_valuation,
)

logger = logging.getLogger(__name__)

@tool("verify_stock_valuation")
def verify_stock_valuation(
    code: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析只返回告警并略去当前快照"],
) -> str:
    """验算个股估值指标（PE/PB/ROE/市值），使用精确十进制计算避免浮点误差。
    自动从 playwright_service 获取总股本/EPS/每股净资产，从腾讯行情获取实时股价后验算。"""
    from tradingagents.dataflows.a_stock import _is_historical, _snapshot_notice

    if _is_historical(curr_date):
        return (
            _snapshot_notice(curr_date, "估值验算(当前 PE/PB/市值/股价)")
            + "\n（当前估值与实时股价快照已略去；历史分析请用已披露财报和 K 线自行验算。）"
        )
    try:
        from tradingagents.agents.utils.playwright_tools import _get_client
        client = _get_client()

        # Get homepage data (PE/PB/market cap/shares)
        hp = client.stock_homepage(code)
        if not hp.get("success"):
            return f"[估值验算] {code}: 无法获取首页数据 - {hp.get('error', '')}"
        d = hp.get("data", {})

        pe_d = d.get("pe_dynamic")
        pe_s = d.get("pe_static")
        pb = d.get("pb")
        mcap_yi = d.get("total_mcap_yi")
        ts = d.get("total_shares_yi")
        fs = d.get("float_shares_yi")

        # Get precise real-time price from Tencent (avoid precision loss
        # from dividing market_cap_yi / shares_yi which are both in 亿 unit)
        price = None
        price_source = ""
        try:
            from tradingagents.dataflows.a_stock import _tencent_quote
            tq = _tencent_quote([code])
            if code in tq:
                price = tq[code].get("price")
                price_source = "腾讯行情"
        except Exception as e:
            logger.warning("Tencent quote failed in verify_stock_valuation for %s: %s", code, str(e)[:200])

        # Fallback 1: playwright_service 最新 K 线收盘价（浏览器通道，规避东财 push2his 直连风控）
        if price is None:
            try:
                from tradingagents.agents.utils.playwright_tools import _get_client
                res = _get_client().stock_kline_full(code, 5)
                if res.get("success") and res.get("data"):
                    price = res["data"][-1].get("close")
                    price_source = "东财行情(playwright最新收盘价)"
            except Exception as e:
                logger.warning("Playwright kline fallback failed for %s: %s", code, str(e)[:200])

        # Fallback 2: derive price from market_cap / shares (least precise, both in 亿)
        if price is None and mcap_yi and ts and ts > 0:
            price = mcap_yi / ts
            price_source = "市值/股本推算(低精度)"
            logger.info("Using fallback price %.4f (mcap/shares) for %s", price, code)

        lines = [f"# 估值验算 | {code}", "# 使用 Decimal 精确十进制计算", ""]

        if price is not None:
            lines.append(f"股价: {price:.2f} 元 ({price_source})")
        if ts is not None:
            lines.append(f"总股本: {ts:.4f}亿 | 流通A股: {fs:.4f}亿" if fs else f"总股本: {ts:.4f}亿")
        if mcap_yi is not None:
            lines.append(f"总市值: {mcap_yi:.2f}亿")

        # Verify market cap = price * shares (cross-check reported vs calculated)
        if price is not None and ts is not None and mcap_yi is not None:
            mc_result = verify_market_cap(
                price=price,
                shares=ts * 1e8,  # convert 亿 to 股
                reported_cap=mcap_yi * 1e8,  # convert 亿 to 元
            )
            lines.append(f"市值验算: {mc_result['text']} [{mc_result['status']}]")

        if pe_s is not None and pb is not None:
            # Cross-check PE and PB
            try:
                pe_val = float(pe_s) if not isinstance(pe_s, str) else float(pe_s)
                pb_val = float(pb) if not isinstance(pb, str) else float(pb)
                lines.append(f"报告PE(静态): {pe_val:.2f}x")
                lines.append(f"报告PB: {pb_val:.2f}x")
                if pe_val > 0 and pb_val > 0:
                    implied_roe = (pe_val / pb_val) * 100
                    lines.append(f"隐含ROE = PE/PB = {implied_roe:.2f}%")
                    if implied_roe > 30:
                        lines.append("  (ROE>30%, 优质企业)")
                    elif implied_roe > 15:
                        lines.append("  (ROE 15-30%, 良好)")
                    elif implied_roe > 8:
                        lines.append("  (ROE 8-15%, 一般)")
                    else:
                        lines.append("  (ROE<8%, 较低)")
            except (ValueError, TypeError):
                lines.append(f"PE={pe_s}, PB={pb} (无法计算隐含ROE)")

        # Get financial quarterly for EPS/BPS
        fq = client.financial_quarterly(code)
        if fq.get("success"):
            data = fq.get("data", [])
            if data:
                latest = data[0]
                eps = latest.get("EPS")
                bps = latest.get("BPS")
                if eps and bps:
                    if price is not None:
                        val_result = verify_valuation(
                            price=price,
                            eps=eps,
                            bvps=bps,
                        )
                        if "PE" in val_result:
                            lines.append(f"验算PE = 股价/EPS = {val_result['PE']:.2f}x")
                        if "PB" in val_result:
                            lines.append(f"验算PB = 股价/BPS = {val_result['PB']:.2f}x")
                        if "ROE" in val_result:
                            lines.append(f"验算ROE = EPS/BPS = {val_result['ROE']:.2f}%")
                    else:
                        lines.append("无法验算 PE/PB: 腾讯行情与市值推算股价均不可用")

        return "\n".join(lines)
    except Exception as e:
        return f"[估值验算] {code}: 获取异常: {type(e).__name__}: {e}"
