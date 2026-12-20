"""@tool wrapper for the exact-decimal financial rigor toolkit.

The pure calculations live in ``tradingagents.compute.rigor``; this module
fetches A-share valuation inputs and exposes ``verify_stock_valuation``.
"""

from __future__ import annotations

import logging
import re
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


def _float_or_none(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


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
            lines.append(mc_result["text"])

        lines.append(
            "# 注: 同花顺F10首页 PE/PB/总市值快照通常截至上一交易日；"
            "下方验算按实时股价与财报重算"
        )

        if pe_s is not None and pb is not None:
            # Cross-check PE and PB.  PE = P/EPS, PB = P/BPS, so
            # ROE = EPS/BPS = (P/BPS)/(P/EPS) = PB/PE (not PE/PB).
            try:
                pe_val = float(pe_s) if not isinstance(pe_s, str) else float(pe_s)
                pb_val = float(pb) if not isinstance(pb, str) else float(pb)
                lines.append(f"报告PE(静态): {pe_val:.2f}x")
                lines.append(f"报告PB: {pb_val:.2f}x")
                if pe_val > 0 and pb_val > 0:
                    implied_roe = (pb_val / pe_val) * 100
                    lines.append(f"隐含ROE = PB/PE = {implied_roe:.2f}%（近似）")
                    if implied_roe > 30:
                        lines.append("  (ROE>30%, 较高)")
                    elif implied_roe > 15:
                        lines.append("  (ROE 15-30%, 良好)")
                    elif implied_roe > 8:
                        lines.append("  (ROE 8-15%, 一般)")
                    else:
                        lines.append("  (ROE<8%, 较低)")
            except (ValueError, TypeError):
                lines.append(f"PE={pe_s}, PB={pb} (无法计算隐含ROE)")

        # Get financial quarterly for EPS/BPS and TTM EPS
        fq = client.financial_quarterly(code)
        if fq.get("success"):
            data = fq.get("data", [])
            if data:
                latest = data[0]
                eps = latest.get("EPS")
                bps = latest.get("BPS")
                period = str(latest.get("period") or "")
                eps_num = _float_or_none(eps)
                bps_num = _float_or_none(bps)
                ttm_eps = None
                ttm_note = ""
                match = re.fullmatch(r"(\d{4})Q([1-4])", period)
                if eps_num is not None and match:
                    year, quarter = int(match.group(1)), int(match.group(2))
                    if quarter == 4:
                        ttm_eps = eps_num
                        ttm_note = f"{period} 年报 EPS"
                    else:
                        by_period = {
                            str(item.get("period")): item
                            for item in data
                            if item.get("period")
                        }
                        annual = _float_or_none(
                            (by_period.get(f"{year - 1}Q4") or {}).get("EPS")
                        )
                        same = _float_or_none(
                            (by_period.get(f"{year - 1}Q{quarter}") or {}).get("EPS")
                        )
                        if annual is not None and same is not None:
                            ttm_eps = round(eps_num + annual - same, 4)
                            ttm_note = (
                                f"TTM EPS={ttm_eps:g} = {period} {eps_num:g} "
                                f"+ {year - 1}Q4 {annual:g} - {year - 1}Q{quarter} {same:g}"
                            )
                if eps_num is not None and bps_num:
                    if price is not None:
                        calc_eps = ttm_eps if ttm_eps is not None else eps_num
                        val_result = verify_valuation(
                            price=price,
                            eps=calc_eps,
                            bvps=bps_num,
                        )
                        if "PE" in val_result:
                            pe_label = "验算PE(TTM)" if ttm_eps is not None else "验算PE(最新报告期累计EPS,未年化)"
                            lines.append(
                                f"{pe_label} = 股价/EPS = {val_result['PE']:.2f}x"
                                + (f" [{ttm_note}]" if ttm_note else "")
                            )
                        if "PB" in val_result:
                            lines.append(f"验算PB = 股价/BPS = {val_result['PB']:.2f}x")
                        if "ROE" in val_result:
                            roe_label = "验算ROE(TTM)" if ttm_eps is not None else "验算ROE(最新报告期累计)"
                            lines.append(
                                f"{roe_label} = EPS/BPS = {val_result['ROE']:.2f}%"
                            )
                        if ttm_eps is not None and abs(calc_eps - eps_num) > 1e-9:
                            lines.append(
                                f"最新报告期({period}) 累计EPS={eps_num:g} | BPS={bps_num:g}"
                            )
                    else:
                        lines.append("无法验算 PE/PB: 腾讯行情与市值推算股价均不可用")

        return "\n".join(lines)
    except Exception as e:
        return f"[估值验算] {code}: 获取异常: {type(e).__name__}: {e}"
