"""Playwright-backed vendor implementations used by the dataflow router.

These belong to the data layer: ``dataflows/interface.py`` can register them
without importing ``tradingagents.agents``.  The thin agent-facing re-exports
remain in ``agents/utils/playwright_tools.py`` for compatibility.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Annotated

logger = logging.getLogger(__name__)

_client = None


def _get_client():
    global _client
    if _client is None:
        from playwright_service.client import PlaywrightClient
        _client = PlaywrightClient()
    return _client


def _flow_num(value):
    """Parse Wencai numbers that may arrive as floats or formatted strings."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text in {"--", "-", "N/A", "—"}:
        return None
    if text.endswith("%"):
        text = text[:-1]
    try:
        return float(text)
    except (ValueError, TypeError):
        return None


def _flow_fmt_signed(value) -> str:
    num = _flow_num(value)
    if num is not None:
        return f"{num:+,.0f}"
    return str(value or "")


def _flow_fmt_int(value) -> str:
    num = _flow_num(value)
    if num is not None:
        return f"{num:,.0f}"
    return str(value or "")


def get_concept_blocks_playwright(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
) -> str:
    """概念板块归属（同花顺F10概念题材页）: 相关概念明细 + 上涨周期。

    数据源: 新版 F10 astockpc #/concept（问财通道概念数据不稳定，已切换）。
    上涨周期含: 概念组合上涨时间/区间涨幅/主力资金/区间换手 + 驱动逻辑(AI解读)。
    """
    try:
        client = _get_client()
        result = client.stock_concept(ticker)
        if not result.get("success"):
            return f"[概念板块] {ticker}: {result.get('error', '')}"
        data = result.get("data", {})
        concepts = data.get("concepts", [])
        rise_cycles = data.get("rise_cycles") or []
        if not concepts and not rise_cycles:
            return f"[概念板块] {ticker}: 未查询到概念归属"
        lines = [
            f"# 概念板块归属: {ticker}",
            f"# 数据源: 同花顺F10 (astockpc #/concept)",
            "",
        ]
        if concepts:
            lines.append(f"相关概念 ({len(concepts)} 个):")
            for i, c in enumerate(concepts, 1):
                name = c.get("name", "")
                tag = c.get("tag", "")
                stocks = c.get("leading_stocks", [])
                analysis = c.get("analysis", "")
                title = f"{i}. {name}"
                if tag:
                    title += f" [{tag}]"
                lines.append(f"\n{title}")
                if stocks:
                    lines.append(f"  龙头股: {'、'.join(stocks)}")
                if analysis:
                    lines.append(f"  概念解析: {analysis[:200]}")
        if rise_cycles:
            lines.append("\n## 上涨周期（概念组合走势与驱动逻辑）")
            for rc in rise_cycles:
                tags = rc.get("concepts", [])
                metrics = rc.get("metrics", {})
                interp = rc.get("interpretation", "")
                tag_str = " + ".join(tags) if tags else "—"
                lines.append(f"\n### {tag_str}")
                if metrics:
                    parts = []
                    for k in ("上涨时间", "区间涨幅", "区间涨跌", "主力资金", "区间换手"):
                        if metrics.get(k):
                            parts.append(f"{k}: {metrics[k]}")
                    if parts:
                        lines.append("  " + " | ".join(parts))
                if interp:
                    lines.append(f"  驱动逻辑: {interp[:300]}")
        return "\n".join(lines)
    except Exception as e:
        return f"[概念板块] 获取异常: {e}"


def get_fund_flow_playwright(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format"] = None,
    include_history: Annotated[bool, "Include daily history"] = True,
    *args,
    **kwargs,
) -> str:
    """资金流向分析（问财版）: 30日主力资金时间序列 + DDE散户数量 + 所属概念。"""
    try:
        from tradingagents.dataflows.a_stock import _is_historical, _snapshot_notice

        historical = bool(curr_date and _is_historical(curr_date))
        client = _get_client()
        result = client.fund_flow(ticker)
        if not result.get("success"):
            return f"[资金流] {ticker}: {result.get('error', '')}"
        data = result.get("data", {})
        fund_flow = data.get("fund_flow", [])
        concepts = data.get("concepts", [])
        dde_qty = data.get("dde_retail_quantity", [])
        stock_name = data.get("stock_name", "") or ticker
        cutoff = str(curr_date or "")[:10]
        if historical:
            fund_flow = [
                item for item in fund_flow
                if str(item.get("date", ""))[:10] <= cutoff
            ]
            dde_qty = [
                item for item in dde_qty
                if str(item.get("date", ""))[:10] <= cutoff
            ]
            # Concept membership is a current snapshot with no as-of date.
            concepts = []

        lines = [
            f"# 资金流向分析: {stock_name} ({ticker})",
            f"# 数据源: 同花顺问财 (playwright)",
            "# 口径: 主力净流入/成交额单位=元；成交量(若提供)为问财原始口径，"
            "与K线成交量(手)不可直接比较",
        ]
        if historical:
            lines.append(_snapshot_notice(curr_date, "资金流实时/DDE/概念快照"))
            lines.append(
                "（已按日期截断主力资金与 DDE 历史；当前概念归属已略去。）"
            )
        lines.append("")

        # 最新收盘参考：问财 barline3 的“股价走势”列提供日收盘价
        price_by_date: dict[str, dict] = {}
        for source_rows in (dde_qty, fund_flow):
            for item in source_rows:
                day = str(item.get("date", ""))[:10]
                if not day:
                    continue
                close_val = _flow_num(item.get("close"))
                pct_val = _flow_num(item.get("pct_chg"))
                if close_val is not None:
                    prev = price_by_date.setdefault(day, {})
                    prev["close"] = close_val
                if pct_val is not None:
                    price_by_date.setdefault(day, {})["pct_chg"] = pct_val
        priced_days = sorted(day for day, vals in price_by_date.items() if "close" in vals)
        if priced_days:
            last_day = priced_days[-1]
            last_close = price_by_date[last_day]["close"]
            last_pct = price_by_date[last_day].get("pct_chg")
            if last_pct is None and len(priced_days) >= 2:
                prev_close = price_by_date[priced_days[-2]]["close"]
                if prev_close:
                    last_pct = (last_close / prev_close - 1) * 100
            price_line = f"最新交易日 {last_day}: 收盘参考 {last_close:.2f}"
            if last_pct is not None:
                price_line += f" | 涨跌幅 {last_pct:+.2f}%"
            lines.append(price_line)
            lines.append("")

        if fund_flow:
            has_amount = any(_flow_num(item.get("amount")) is not None for item in fund_flow)
            has_volume = any(_flow_num(item.get("volume")) is not None for item in fund_flow)
            shown = fund_flow[-20:]
            count_note = (
                f"（共{len(fund_flow)}日，显示最近{len(shown)}日）"
                if len(fund_flow) > len(shown)
                else ""
            )
            lines.append(f"近{len(fund_flow)}日主力资金净流入 (元){count_note}:")
            header = f"  {'日期':<12} {'主力净流入(元)':<18}"
            if has_amount:
                header += f" {'成交额(元)':<18}"
            if has_volume:
                header += f" {'成交量':<16}"
            lines.append(header)
            lines.append("  " + "-" * (len(header) - 2))
            for item in shown:
                d = item.get("date", "")
                mf_str = _flow_fmt_signed(item.get("main_force_net"))
                row = f"  {d:<12} {mf_str:<18}"
                if has_amount:
                    row += f" {_flow_fmt_int(item.get('amount')):<18}"
                if has_volume:
                    row += f" {_flow_fmt_int(item.get('volume')):<16}"
                lines.append(row)
            lines.append("")

            vals = []
            for item in fund_flow:
                raw = _flow_num(item.get("main_force_net"))
                if raw is not None:
                    vals.append(raw)
            if vals:
                positive = sum(1 for v in vals if v > 0)
                total = len(vals)
                ratio = positive / total * 100
                lines.append(f"趋势: {total}日中{positive}日主力净流入 ({ratio:.0f}%)")
        else:
            lines.append("资金流数据暂不可用")

        if dde_qty:
            lines.append("")
            lines.append("【散户情绪指标】DDE散户数量变化（正=散户增加，负=散户减少）:")
            shown_dde = dde_qty[-20:]
            count_note = (
                f"（仅显示最近{len(shown_dde)}日）"
                if len(dde_qty) > len(shown_dde)
                else ""
            )
            lines.append(f"  近{len(dde_qty)}日数据{count_note}:")
            lines.append(f"  {'日期':<12} {'DDE散户数量':<16}")
            lines.append("  " + "-" * 30)
            for item in shown_dde:
                d = item.get("date", "")
                val = _flow_num(item.get("dde_retail_qty"))
                if val is not None:
                    lines.append(f"  {d:<12} {val:+.2f}")
                else:
                    lines.append(f"  {d:<12} {item.get('dde_retail_qty', '')}")
            pv = [
                _flow_num(item.get("dde_retail_qty"))
                for item in dde_qty
                if _flow_num(item.get("dde_retail_qty")) is not None
            ]
            if pv:
                avg_retail = sum(pv) / len(pv)
                avg20 = sum(pv[-20:]) / min(20, len(pv))
                recent_avg = sum(pv[-5:]) / min(5, len(pv))
                lines.append("")
                lines.append(
                    f"  全样本({len(pv)}日)均值: {avg_retail:+.2f} | "
                    f"最近20日均值: {avg20:+.2f} | "
                    f"近5日均值: {recent_avg:+.2f}"
                )
                if recent_avg > 5:
                    lines.append("  解读: 散户近期持续流入，情绪偏乐观（可能为反向指标）")
                elif recent_avg < -5:
                    lines.append("  解读: 散户近期持续流出，情绪偏悲观（可能为反弹信号）")
                else:
                    lines.append("  解读: 散户情绪中性，无明显极端信号")

        if concepts:
            labels = [c.get("label", "") for c in concepts if c.get("category") == "股票特征"]
            if labels:
                lines.append("")
                lines.append(f"所属概念 ({len(labels)} 个):")
                for l in labels:
                    lines.append(f"  - {l}")

        return "\n".join(lines)
    except Exception as e:
        return f"[资金流] 获取异常: {e}"


def _normalize_report_date(value) -> str | None:
    text = str(value or "").strip()
    match = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if not match:
        return None
    year, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _render_historical_profit_forecast_samples(
    data: dict, ticker: str, curr_date: str
) -> str | None:
    """Render only dated research-report samples as a historical fallback.

    Consensus aggregates (eps_summary/np_summary/rating_distribution/summaries)
    have no historical version and must never leak into a historical run.  Only
    report rows whose own report date is on/before the analysis date are used.
    """
    cutoff = str(curr_date)[:10]
    rating_rows = []
    for row in data.get("rating_details") or []:
        if not isinstance(row, dict):
            continue
        day = _normalize_report_date(row.get("date"))
        if day and day <= cutoff:
            rating_rows.append({**row, "_report_date": day})
    forecast_rows = []
    for row in data.get("institution_forecasts") or []:
        if not isinstance(row, dict):
            continue
        day = _normalize_report_date(row.get("report_date") or row.get("date"))
        if day and day <= cutoff:
            forecast_rows.append({**row, "_report_date": day})
    if not rating_rows and not forecast_rows:
        return None
    rating_rows.sort(key=lambda item: item["_report_date"], reverse=True)
    forecast_rows.sort(key=lambda item: item["_report_date"], reverse=True)

    lines = [
        f"# 机构盈利预测历史降级: {ticker} | 分析日 {cutoff}",
        "# 数据源: 同花顺F10 历史研报样本（按报告日期截断）",
        "# ⚠️ 非一致预期：以下仅为截至分析日可确认发布日期的历史研报样本统计；",
        "# 当前 EPS/净利润一致预期、前向估值、聚合评级分布和研报摘要没有历史版本，已全部略去。",
        "",
    ]
    if rating_rows:
        counts: dict[str, int] = {}
        for row in rating_rows:
            rating = str(row.get("rating") or "未标注").strip() or "未标注"
            counts[rating] = counts.get(rating, 0) + 1
        summary = "，".join(f"{name}={count}" for name, count in counts.items())
        lines.append(
            f"## 历史研报评级样本 ({len(rating_rows)} 条；样本统计，非一致预期)"
        )
        lines.append(f"  样本评级分布: {summary}")
        lines.append(f"  {'评级':<6} {'机构':<16} {'报告日期':<12} {'标题'}")
        lines.append("  " + "-" * 80)
        for row in rating_rows[:20]:
            lines.append(
                f"  {str(row.get('rating') or ''):<6} "
                f"{str(row.get('institution') or '')[:14]:<16} "
                f"{row['_report_date']:<12} "
                f"{str(row.get('title') or '')[:50]}"
            )
        if len(rating_rows) > 20:
            lines.append(f"  ... (共 {len(rating_rows)} 条，仅显示前 20 条)")
    if forecast_rows:
        eps_keys = [
            key
            for key in ("eps_2026E", "eps_2027E", "eps_2028E")
            if any(str(row.get(key) or "").strip() for row in forecast_rows)
        ]
        np_keys = [
            key
            for key in ("np_2026E", "np_2027E", "np_2028E")
            if any(str(row.get(key) or "").strip() for row in forecast_rows)
        ]
        if rating_rows:
            lines.append("")
        lines.append(
            f"## 历史机构预测样本明细 ({len(forecast_rows)} 条；样本，非一致预期)"
        )
        header = ["机构", "研究员", *eps_keys, *np_keys, "报告日期"]
        lines.append("  " + " | ".join(header))
        lines.append("  " + "-" * 90)
        for row in forecast_rows[:20]:
            cells = [
                str(row.get("institution") or "")[:14],
                str(row.get("analyst") or "")[:8],
                *[str(row.get(key) or "")[:10] for key in eps_keys],
                *[str(row.get(key) or "")[:10] for key in np_keys],
                row["_report_date"],
            ]
            lines.append("  " + " | ".join(cells))
        if len(forecast_rows) > 20:
            lines.append(f"  ... (共 {len(forecast_rows)} 条，仅显示前 20 条)")
    return "\n".join(lines)


def get_profit_forecast_playwright(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format"] = None,
) -> str:
    """机构盈利预测（同花顺F10详细版）: EPS/净利润一致预期 + 机构预测明细 + 详细指标 + 研报观点。

    注意: 签名与 a_stock 实现一致（ticker, curr_date）——经 route_to_vendor 以
    双参调用；历史日期在正文顶部加未来函数告警。
    """
    if curr_date:
        from tradingagents.dataflows.a_stock import _is_historical, _snapshot_notice

        if _is_historical(curr_date):
            from tradingagents.dataflows.pit_store import load_snapshot

            snapshot = load_snapshot(
                f"eps_forecast_{str(ticker).strip()}", str(curr_date)[:10]
            )
            payload = (snapshot or {}).get("payload") or {}
            snapshot_text = str(payload.get("text") or "").strip()
            if snapshot and snapshot_text:
                return (
                    f"# 机构盈利预测历史 PIT 快照: {ticker} | 分析日 {str(curr_date)[:10]} | "
                    f"采集日 {snapshot.get('trade_date', '')}\n"
                    f"# 来源: 同花顺F10（本地历史快照，采集日期不晚于分析日）\n\n"
                    f"{snapshot_text}"
                )
            try:
                client = _get_client()
                result = client.eps_forecast(ticker)
                if result.get("success"):
                    sample_text = _render_historical_profit_forecast_samples(
                        result.get("data") or {}, str(ticker), str(curr_date)[:10]
                    )
                    if sample_text:
                        return (
                            _snapshot_notice(curr_date, "分析师一致预期")
                            + "\n"
                            + sample_text
                        )
            except Exception as exc:
                logger.warning(
                    "Historical research-report sample fallback failed for %s: %s",
                    ticker,
                    exc,
                )
            return (
                _snapshot_notice(curr_date, "分析师一致预期")
                + "\n（当前 EPS/净利润一致预期、前向估值、机构评级与研报列表均为"
                "此刻快照，已略去；历史分析没有该时点的一致预期版本，"
                "本地尚无该日期的历史快照，且未找到截至分析日可确认发布日期的历史研报样本。）"
            )

    try:
        client = _get_client()
        result = client.eps_forecast(ticker)
        if not result.get("success"):
            return f"[数据获取失败] EPS预测 {ticker}: {result.get('error', '')}"
        data = result.get("data", {})
        stock_name = data.get("stock_name", "")
        ic = data.get("institution_count")
        st = data.get("summary_text", "")

        header = f"# 机构盈利预测: {ticker}"
        if stock_name:
            header += f" ({stock_name})"
        lines = [header, "# 数据源: 同花顺F10", ""]
        # 一致预期只有"当前"版本，没有历史时点值——复盘历史时必须明说
        if curr_date:
            from tradingagents.dataflows.a_stock import _is_historical, _snapshot_notice

            if _is_historical(curr_date):
                lines.insert(0, _snapshot_notice(curr_date, "分析师一致预期"))

        if ic:
            lines.append(f"覆盖机构数: {ic} 家")
        if st:
            lines.append(st)

        eps_sum = data.get("eps_summary", [])
        if eps_sum:
            lines.append("")
            lines.append("EPS一致预期 (元):")
            lines.append(f"  {'年度':<6} {'机构数':<6} {'最小值':<10} {'均值':<10} {'最大值':<10} {'行业均值':<10}")
            lines.append("  " + "-" * 56)
            for r in eps_sum:
                lines.append(f"  {r.get('year',''):<6} {r.get('institution_count',''):<6} {r.get('min',''):<10} {r.get('avg',''):<10} {r.get('max',''):<10} {r.get('industry_avg',''):<10}")

            # Forward PE / PEG / PE digestion（从 eps_summary 提取年度 EPS 均值 + 腾讯实时价）
            try:
                eps_by_year = {}
                for r in eps_sum:
                    year = str(r.get("year", ""))
                    avg_val = r.get("avg")
                    try:
                        mean_eps = float(avg_val)
                    except (ValueError, TypeError):
                        continue
                    if year:
                        eps_by_year[year] = mean_eps

                if eps_by_year:
                    from tradingagents.dataflows.a_stock import _tencent_quote
                    tq = _tencent_quote([ticker])
                    if ticker in tq:
                        price = tq[ticker]["price"]
                        pe_ttm = tq[ticker].get("pe_ttm", 0)
                        years_sorted = sorted(eps_by_year.keys())
                        lines.append("")
                        lines.append(f"=== 预期估值（前瞻，基于机构一致预测EPS） ===")
                        lines.append(f"当前: price={price}, PE(TTM)={pe_ttm}")

                        if years_sorted and eps_by_year.get(years_sorted[0], 0) > 0:
                            eps_cur = eps_by_year[years_sorted[0]]
                            fwd_pe = price / eps_cur
                            lines.append(
                                f"Forward PE (FY{years_sorted[0]}): "
                                f"{fwd_pe:.1f}x (price={price}, EPS={eps_cur})"
                            )
                            if (
                                len(years_sorted) >= 2
                                and eps_by_year.get(years_sorted[1], 0) > 0
                            ):
                                eps_next = eps_by_year[years_sorted[1]]
                                cagr = eps_next / eps_cur - 1
                                if cagr > 0:
                                    peg = fwd_pe / (cagr * 100)
                                    lines.append(
                                        f"PEG: {peg:.2f} "
                                        f"(EPS CAGR={cagr * 100:.0f}%)"
                                    )
                                    if fwd_pe > 30:
                                        digest = math.log(fwd_pe / 30) / math.log(
                                            1 + cagr
                                        )
                                        lines.append(
                                            f"PE Digestion to 30x: {digest:.1f} years"
                                        )
                                    else:
                                        lines.append("PE already below 30x target")
                                else:
                                    lines.append(
                                        f"EPS declining ({cagr * 100:.0f}%), "
                                        f"PEG not applicable"
                                    )
            except Exception as e:
                logger.warning("Forward PE calc failed in playwright forecast for %s: %s", ticker, e)

        np_sum = data.get("np_summary", [])
        if np_sum:
            lines.append("")
            lines.append("净利润一致预期 (亿元):")
            lines.append(f"  {'年度':<6} {'机构数':<6} {'最小值':<10} {'均值':<10} {'最大值':<10} {'行业均值':<10}")
            lines.append("  " + "-" * 56)
            for r in np_sum:
                lines.append(f"  {r.get('year',''):<6} {r.get('institution_count',''):<6} {r.get('min',''):<10} {r.get('avg',''):<10} {r.get('max',''):<10} {r.get('industry_avg',''):<10}")

        insts = data.get("institution_forecasts", [])
        valid_insts = [x for x in insts if x.get("institution")]
        if valid_insts:
            lines.append("")
            lines.append("机构预测明细:")
            lines.append(f"  {'机构':<14} {'研究员':<8} {'EPS-26E':<10} {'EPS-27E':<10} {'EPS-28E':<10} {'NP-26E':<10} {'NP-27E':<10} {'NP-28E':<10} {'日期':<12}")
            lines.append("  " + "-" * 106)
            for x in valid_insts[:15]:
                def _adj(val, key):
                    v = x.get(key, '')
                    a = x.get(f"{key}_adj", '')
                    marker = '↑' if a == '调高' else ('↓' if a == '调低' else '')
                    return f"{v}{marker}" if v else ''
                lines.append(f"  {x.get('institution',''):<14} {x.get('analyst',''):<8} {_adj(x,'eps_2026E'):<10} {_adj(x,'eps_2027E'):<10} {_adj(x,'eps_2028E'):<10} {_adj(x,'np_2026E'):<10} {_adj(x,'np_2027E'):<10} {_adj(x,'np_2028E'):<10} {x.get('report_date',''):<12}")
            if len(valid_insts) > 15:
                lines.append(f"  ... (共 {len(valid_insts)} 家机构)")
            lines.append("  注: ↑=调高 ↓=调低 无标记=不变/首次")

        indicators = data.get("indicators", [])
        if indicators:
            lines.append("")
            lines.append("详细指标预测 (实际值 vs 预测均值):")
            lines.append(f"  {'指标':<16} {'2023':<12} {'2024':<12} {'2025':<12} {'2026E':<12} {'2027E':<12} {'2028E':<12}")
            lines.append("  " + "-" * 86)
            for ind in indicators:
                name = ind.get("name", "")
                lines.append(f"  {name:<16} {ind.get('2023',''):<12} {ind.get('2024',''):<12} {ind.get('2025',''):<12} {ind.get('2026E',''):<12} {ind.get('2027E',''):<12} {ind.get('2028E',''):<12}")

        summaries = data.get("research_summaries", [])
        if summaries:
            lines.append("")
            lines.append("机构观点摘要:")
            for s in summaries[:5]:
                if s.strip():
                    lines.append(f"  {s.strip()[:250]}")

        # 评级分布统计
        rating_dist = data.get("rating_distribution", [])
        if rating_dist:
            lines.append("")
            lines.append("## 机构评级分布" + (f"（{data.get('rating_period','')}）" if data.get("rating_period") else ""))
            dist_str = " | ".join(f"{r['rating']}({r['count']})" for r in rating_dist)
            lines.append(f"  {dist_str}")
            total = sum(r["count"] for r in rating_dist)
            buy_count = sum(r["count"] for r in rating_dist if r["rating"] in ("买入", "增持"))
            if total > 0:
                lines.append(f"  看多占比: {buy_count}/{total} = {buy_count/total*100:.0f}%")

        # 逐条研报评级
        rating_details = data.get("rating_details", [])
        if rating_details:
            lines.append(f"\n## 研报评级明细 ({len(rating_details)} 条)")
            lines.append(f"  {'评级':<6} {'机构':<16} {'日期':<12} {'标题'}")
            lines.append("  " + "-" * 80)
            for r in rating_details[:15]:
                lines.append(f"  {r.get('rating',''):<6} {r.get('institution','')[:14]:<16} {r.get('date',''):<12} {r.get('title','')[:50]}")
            if len(rating_details) > 15:
                lines.append(f"  ... (共 {len(rating_details)} 条，仅显示前 15 条)")

        # 各指标机构明细+评级
        indicator_ratings = data.get("indicator_ratings", [])
        if indicator_ratings:
            lines.append(f"\n## 营收预测机构明细+评级 ({len(indicator_ratings)} 家)")
            lines.append(f"  {'机构':<16} {'研究员':<8} {'预测值':<14} {'评级'}")
            lines.append("  " + "-" * 50)
            for r in indicator_ratings[:10]:
                lines.append(f"  {r.get('institution','')[:14]:<16} {r.get('analyst','')[:6]:<8} {r.get('value','')[:12]:<14} {r.get('rating','')}")

        if not valid_insts and not indicators and not summaries and not rating_dist and not rating_details:
            lines.append("暂无盈利预测数据")
        text = "\n".join(lines)
        try:
            from datetime import date as _date

            from tradingagents.dataflows.pit_store import save_snapshot

            save_snapshot(
                f"eps_forecast_{str(ticker).strip()}",
                _date.today().isoformat(),
                {"text": text},
                source="同花顺F10",
            )
        except Exception:
            pass
        return text
    except Exception as e:
        return f"[数据获取失败] EPS预测获取异常: {e}"
