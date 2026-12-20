"""Playwright-based A-stock data tools.

Tools that fetch data via an external playwright HTTP service
(playwright_service/server.py running in worktrade2 env).
All data is scraped from 同花顺F10/问财/东财行情 via Chrome CDP.

Two categories:
1. Standalone tools (9): only available via playwright service, no a_stock equivalent.
2. Vendor-routed tools (3): registered as "playwright" vendor in VENDOR_METHODS,
   providing richer data than the a_stock direct-HTTP implementations.
"""

from __future__ import annotations

import logging
import re
import statistics
import threading
import time
from datetime import date, timedelta
from typing import Annotated

from langchain_core.tools import tool

from tradingagents.contracts.tools import Provenance, ToolResult
from tradingagents.dataflows.f10_cache import cached_f10
from tradingagents.dataflows.text_cache import cached_text, text_cache_decorator
from tradingagents.dataflows.news_time import (
    as_of_notice,
    filter_news_as_of,
    infer_publish_date_from_url,
    parse_publish_date,
)

logger = logging.getLogger(__name__)

_F10_SNAPSHOT_CACHE: dict[tuple[str, str], tuple[str, dict]] = {}
_F10_SNAPSHOT_LOCK = threading.Lock()
_SEARCH_ENGINE_LOCK = threading.Lock()
_SEARCH_ENGINE_FAILURES: dict[str, int] = {}
_SEARCH_ENGINE_COOLDOWN_UNTIL: dict[str, float] = {}
_SEARCH_ENGINE_FAILURE_THRESHOLD = 2
_SEARCH_ENGINE_COOLDOWN_SECONDS = float(
    __import__("os").getenv("TRADINGAGENTS_SEARCH_ENGINE_COOLDOWN", "120")
)


def _search_state_path():
    from pathlib import Path

    from tradingagents.dataflows.config import get_data_cache_dir

    return Path(get_data_cache_dir()) / "search_engine_state.json"


def _read_search_state_file() -> tuple[dict[str, int], dict[str, float]]:
    import json

    try:
        data = json.loads(_search_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}, {}
    if not isinstance(data, dict):
        return {}, {}
    failures: dict[str, int] = {}
    cooldowns: dict[str, float] = {}
    raw_failures = data.get("failures")
    if isinstance(raw_failures, dict):
        for name, value in raw_failures.items():
            try:
                failures[str(name)] = int(value)
            except (TypeError, ValueError):
                continue
    raw_cooldowns = data.get("cooldown_until")
    if isinstance(raw_cooldowns, dict):
        for name, value in raw_cooldowns.items():
            try:
                cooldowns[str(name)] = float(value)
            except (TypeError, ValueError):
                continue
    return failures, cooldowns


def _merge_search_state_from_disk_locked() -> None:
    failures, cooldowns = _read_search_state_file()
    for name, count in failures.items():
        if not _SEARCH_ENGINE_FAILURES.get(name):
            _SEARCH_ENGINE_FAILURES[name] = count
    for name, until in cooldowns.items():
        if until > _SEARCH_ENGINE_COOLDOWN_UNTIL.get(name, 0.0):
            _SEARCH_ENGINE_COOLDOWN_UNTIL[name] = until


def _persist_search_state_locked() -> None:
    import json

    from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

    path = _search_state_path()
    payload = {
        "version": 1,
        "failures": dict(_SEARCH_ENGINE_FAILURES),
        "cooldown_until": dict(_SEARCH_ENGINE_COOLDOWN_UNTIL),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = temp_path_for(path)
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        replace_with_retry(tmp, path)
    except OSError:
        return


def _search_engine_cooling(engine: str) -> bool:
    with _SEARCH_ENGINE_LOCK:
        _merge_search_state_from_disk_locked()
        return time.time() < _SEARCH_ENGINE_COOLDOWN_UNTIL.get(engine, 0.0)


def _mark_search_engine_failure(engine: str) -> None:
    with _SEARCH_ENGINE_LOCK:
        _merge_search_state_from_disk_locked()
        count = _SEARCH_ENGINE_FAILURES.get(engine, 0) + 1
        _SEARCH_ENGINE_FAILURES[engine] = count
        if count >= _SEARCH_ENGINE_FAILURE_THRESHOLD:
            _SEARCH_ENGINE_COOLDOWN_UNTIL[engine] = (
                time.time() + _SEARCH_ENGINE_COOLDOWN_SECONDS
            )
            _SEARCH_ENGINE_FAILURES[engine] = 0
        _persist_search_state_locked()


def _mark_search_engine_success(engine: str) -> None:
    with _SEARCH_ENGINE_LOCK:
        _merge_search_state_from_disk_locked()
        changed = bool(
            _SEARCH_ENGINE_FAILURES.pop(engine, 0)
            or _SEARCH_ENGINE_COOLDOWN_UNTIL.pop(engine, None)
        )
        if changed:
            _persist_search_state_locked()
_F10_SNAPSHOT_PAGES = (
    "finance",
    "operate",
    "worth",
    "holder",
    "company",
    "event",
    "position",
    "news",
    "concept",
)
_F10_PAGE_ALIASES = {
    "财务": "finance",
    "财务分析": "finance",
    "经营": "operate",
    "经营分析": "operate",
    "估值": "worth",
    "盈利预测": "worth",
    "业绩预测": "worth",
    "研报": "worth",
    "股东": "holder",
    "股东研究": "holder",
    "公司": "company",
    "公司资料": "company",
    "大事": "event",
    "公司大事": "event",
    "事件": "event",
    "持仓": "position",
    "主力持仓": "position",
    "新闻": "news",
    "资讯": "news",
    "公告": "news",
    "概念": "concept",
    "概念题材": "concept",
}
_F10_QUERY_ALIASES = {
    "ev": ("内含价值",),
    "nbv": ("新业务价值",),
    "pev": ("内含价值", "p/ev"),
}

from tradingagents.agents.utils.playwright_common import (
    _data_time_line,
    _fetch_days_covering,
    _filter_klines_as_of,
    _filter_quarterly_as_of,
    _filter_statement_periods_as_of,
    _fmt_num,
    _historical_notice,
    _now,
    _parse_ymd,
    _statement_deadline,
)


# The vendor implementations live in dataflows; keep these names importable
# from playwright_tools for compatibility with existing callers/tests.
from tradingagents.dataflows.playwright_vendor import (  # noqa: E402
    get_concept_blocks_playwright,
    get_fund_flow_playwright,
    get_profit_forecast_playwright,
)

_client = None


def _get_client():
    global _client
    if _client is None:
        from playwright_service.client import PlaywrightClient
        _client = PlaywrightClient()
    return _client


_CN_PERIOD_ENDS = {
    "一季报": "03-31",
    "中报": "06-30",
    "三季报": "09-30",
    "年报": "12-31",
    "Q1": "03-31",
    "Q2": "06-30",
    "Q3": "09-30",
    "Q4": "12-31",
}


def _date_le(value, cutoff: str) -> bool:
    """True when a source date is a real YYYY-MM-DD not after ``cutoff``.

    Also accepts Chinese report-period labels such as ``2026三季报`` used by
    the F10 stock-position table and normalizes them to quarter end.
    """
    raw = str(value or "").strip()
    text = raw[:10]
    if not (
        len(text) == 10
        and text[4] == "-"
        and text[7] == "-"
    ):
        match = re.match(r"^(\d{4})\s*年?\s*(一季报|中报|三季报|年报|Q[1-4])$", raw)
        if not match:
            return False
        suffix = _CN_PERIOD_ENDS.get(match.group(2))
        if not suffix:
            return False
        text = f"{match.group(1)}-{suffix}"
    return text <= str(cutoff)[:10]


def _current_text_ttl(
    curr_date: str, *, current: int = 300, historical: int = 86_400
) -> int:
    return current if str(curr_date)[:10] >= date.today().isoformat() else historical


def _search_engine_key() -> str:
    from tradingagents.dataflows.config import get_config

    return str(get_config().get("search_engine") or "quark").strip().lower()


def _asof_notice(curr_date: str, what: str) -> str:
    """Notice for a tool that can keep dated records as of the analysis day."""
    cutoff = _parse_ymd(curr_date)
    if cutoff is None or cutoff >= date.today():
        return ""
    return (
        f"# 历史分析：{what}仅保留 {curr_date} 及之前的记录；"
        "无日期的当前快照已略去。\n"
    )


@tool("get_stock_basic")
def get_stock_basic(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析按该日截断"],
) -> str:
    """获取股本结构（总股本、流通股本、限售股、多期历史变化）。数据源: 同花顺F10"""
    if _parse_ymd(curr_date) is None:
        return f"[股本结构] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_basic", code, lambda: client.stock_basic(code)
        )
        if not result.get("success"):
            return f"[股本结构] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        cutoff = str(curr_date)[:10]
        notice = _asof_notice(curr_date, "股本结构")
        lines = [
            f"# 股本结构: {data.get('name', code)} ({code})",
            f"# 数据源: 同花顺F10",
            _data_time_line(result),
            notice,
            "",
        ]
        has_content = False
        if not notice:
            ts = data.get("总股本")
            fs = data.get("流通股本")
            rs = data.get("限售A股")
            if ts:
                lines.append(f"A股总股本: {_fmt_num(ts, '.2f')}亿")
                has_content = True
            if fs:
                pct = _fmt_num(fs / ts * 100, '.1f') if ts else "N/A"
                lines.append(f"流通A股:   {_fmt_num(fs, '.2f')}亿 ({pct})")
                has_content = True
            if rs:
                lines.append(f"限售A股:   {_fmt_num(rs, '.4f')}亿")
                has_content = True
        history = data.get("shareHistory", [])
        if notice:
            history = [h for h in history if _date_le(h.get("date"), cutoff)]
        if history:
            # 表格中“总股本”和“A股总股本”两行会生成同一日期的重复记录
            deduped = {}
            for h in history:
                date_key = str(h.get("date", ""))[:10]
                if date_key and date_key not in deduped:
                    deduped[date_key] = h
            sorted_hist = sorted(deduped.values(), key=lambda h: h.get("date", ""))
            lines.append(f"\n多期总股本变化 ({len(sorted_hist)} 期):")
            for h in sorted_hist:
                lines.append(f"  {h.get('date','')}: {_fmt_num(h.get('totalShares'), '.2f')}亿")
            has_content = True
            vals = [h.get("totalShares") for h in sorted_hist if h.get("totalShares") is not None]
            if len(set(str(v) for v in vals)) > 1:
                changes = sum(1 for i in range(1, len(vals)) if vals[i] != vals[i-1])
                oldest, newest = vals[0], vals[-1]
                if newest > oldest:
                    pct = (newest - oldest) / oldest * 100
                    lines.append(f"\n趋势: 近{len(vals)}期有{changes}次变化, 股本扩张 {pct:.2f}%（定增/送转可能）")
                elif newest < oldest:
                    pct = (oldest - newest) / oldest * 100
                    lines.append(f"\n趋势: 近{len(vals)}期有{changes}次变化, 股本缩减 {pct:.2f}%（回购注销可能）")
                else:
                    lines.append(f"\n趋势: 近{len(vals)}期有{changes}次变化, 整体波动")
        if notice and not has_content:
            lines.append("分析日及之前没有可确认的股本历史；当前股本快照已略去。")
        if not has_content and not notice:
            return f"[股本结构] {code}: 无数据"
        return "\n".join(lines)
    except Exception as e:
        return f"[股本结构] 获取异常: {e}"


@tool("get_stock_homepage")
def get_stock_homepage(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析略去当前估值快照"],
) -> str:
    """获取同花顺F10首页综合信息（PE/PB/总市值/质押比例/大盘股分类）"""
    if _parse_ymd(curr_date) is None:
        return f"[首页] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_homepage", code, lambda: client.stock_homepage(code)
        )
        if not result.get("success"):
            return f"[首页] {code}: {result.get('error', '')}"
        d = result.get("data", {})
        notice = _historical_notice(curr_date, "综合概要(PE/PB/市值/质押)")
        if notice:
            return (
                f"# 综合概要: {d.get('name', code)} ({code})\n"
                f"# 数据源: 同花顺F10\n"
                f"{_data_time_line(result)}\n"
                f"{notice}\n"
                "（当前估值与质押快照已略去；历史分析请使用已截断的财报和 K 线数据。）"
            )
        lines = [
            f"# 综合概要: {d.get('name', code)} ({code})",
            f"# 数据源: 同花顺F10",
            _data_time_line(result),
            "# 注: 同花顺F10首页 PE/PB/总市值快照通常截至上一交易日，不是实时收盘口径",
            "",
        ]
        pe_d = d.get("pe_dynamic", "N/A")
        pe_s = d.get("pe_static", "N/A")
        pb = d.get("pb", "N/A")
        mcap = d.get("total_mcap_yi", "N/A")
        category = d.get("category", "")
        lines.append(
            f"F10估值快照(通常截至上一交易日): PE(动态): {pe_d}  "
            f"PE(静态): {pe_s}  PB: {pb}  总市值快照: {mcap}亿  {category}"
        )
        lines.append(
            "  提示: 上述 PE/PB/总市值来自 F10 上一交易日快照；"
            "与当日实时 PE/PB 或按当日收盘价×总股本计算的市值不可直接混用。"
        )
        ts = d.get("total_shares_yi")
        fs = d.get("float_shares_yi")
        if ts is not None:
            lines.append(f"总股本: {_fmt_num(ts, '.2f')}亿  流通A股: {_fmt_num(fs, '.2f')}亿" if fs is not None else f"总股本: {_fmt_num(ts, '.2f')}亿")
        pledge = d.get("pledge_shares")
        pledge_pct = d.get("pledge_ratio")
        if pledge is not None or pledge_pct is not None:
            if pledge is not None:
                pct_str = f" ({_fmt_num(pledge_pct, '.2f')}%)" if isinstance(pledge_pct, (int, float)) else ""
                lines.append(f"质押: {_fmt_num(pledge, '.4f')}亿股{pct_str}")
            else:
                lines.append(f"质押比例: {_fmt_num(pledge_pct, '.2f')}%")
        return "\n".join(lines)
    except Exception as e:
        return f"[首页] 获取异常: {e}"


@tool("get_stock_dividend")
def get_stock_dividend(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析只保留该日及之前的方案"],
) -> str:
    """获取分红融资数据（分红方案历史+分红诊断+增发/配股/增发获配明细），数据源: 同花顺F10 (astockpc #/bonus)"""
    if _parse_ymd(curr_date) is None:
        return f"[分红融资] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_dividend", code, lambda: client.stock_dividend(code)
        )
        if not result.get("success"):
            return f"[分红融资] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        lines = [
            f"# 分红融资: {code}",
            f"# 数据源: 同花顺F10 (astockpc)",
            _data_time_line(result),
            "",
        ]

        notice = _asof_notice(curr_date, "分红方案")
        if notice:
            cutoff = str(curr_date)[:10]
            prog = data.get("programme") or {}
            items = (((prog.get("data") or {}).get("page_result") or {}).get("data") or [])
            kept = []
            for it in items:
                exd = it.get("ex_dividend_date")
                reg = it.get("equity_registration_date")
                report = it.get("date")
                if _date_le(exd, cutoff):
                    kept.append(it)
                elif str(exd or "").strip() in ("", "--"):
                    if _date_le(reg, cutoff):
                        kept.append(it)
                    elif (
                        str(reg or "").strip() in ("", "--")
                        and _date_le(report, cutoff)
                    ):
                        kept.append(it)
            lines.append(notice)
            if kept:
                lines.append(f"\n## 分红方案历史 (分析日及之前，{len(kept)} 期)")
                lines.append(f"  {'报告期':<12} {'方案':<24} {'登记日':<12} {'除息日':<12} {'总额(亿)':<10} {'支付率':<8} {'进度'}")
                lines.append("  " + "-" * 96)
                for it in kept[:10]:
                    date = (it.get("date") or "")[:10]
                    plan = (it.get("dividend_plan") or "")[:22]
                    reg = it.get("equity_registration_date") or "--"
                    exd = it.get("ex_dividend_date") or "--"
                    total = it.get("stock_dividend_total")
                    try:
                        total_yi = f"{float(total) / 1e8:.2f}" if total else "--"
                    except (TypeError, ValueError):
                        total_yi = "--"
                    pay = it.get("payment_rate")
                    try:
                        pay_s = f"{float(pay) * 100:.1f}%" if pay else "--"
                    except (TypeError, ValueError):
                        pay_s = "--"
                    progress = it.get("progress_name") or "--"
                    lines.append(
                        f"  {date:<12} {plan:<24} {reg:<12} {exd:<12} "
                        f"{total_yi:<10} {pay_s:<8} {progress}"
                    )
            else:
                lines.append("分析日及之前没有可确认的分红方案。")
            lines.append(
                "\n（当前分红诊断、增发/配股、获配机构与累计派现快照已略去；"
                "历史分析请使用已截断的财报和公告数据。）"
            )
            return "\n".join(lines)

        # 1. 分红方案历史
        prog = data.get("programme") or {}
        if prog.get("status_code") == 0:
            pdata = prog.get("data", {})
            total_cash = pdata.get("total_cash_dividend") or pdata.get("stock_cash_dividend")
            if total_cash:
                try:
                    lines.append(f"上市后累计派现: {float(total_cash) / 1e8:.2f}亿元")
                except (TypeError, ValueError):
                    lines.append(f"上市后累计派现: {total_cash}元")
            page_result = pdata.get("page_result") or {}
            items = page_result.get("data") or []
            if items:
                lines.append(f"\n## 分红方案历史 ({page_result.get('total', len(items))} 期，最新 {min(10, len(items))} 期)")
                lines.append(f"  {'报告期':<12} {'方案':<24} {'登记日':<12} {'除息日':<12} {'总额(亿)':<10} {'支付率':<8} {'进度'}")
                lines.append("  " + "-" * 96)
                for it in items[:10]:
                    date = (it.get("date") or "")[:10]
                    plan = (it.get("dividend_plan") or "")[:22]
                    reg = it.get("equity_registration_date") or "--"
                    exd = it.get("ex_dividend_date") or "--"
                    total = it.get("stock_dividend_total")
                    try:
                        total_yi = f"{float(total) / 1e8:.2f}" if total else "--"
                    except (TypeError, ValueError):
                        total_yi = "--"
                    pay = it.get("payment_rate")
                    try:
                        pay_s = f"{float(pay) * 100:.1f}%" if pay else "--"
                    except (TypeError, ValueError):
                        pay_s = "--"
                    progress = it.get("progress_name") or "--"
                    lines.append(f"  {date:<12} {plan:<24} {reg:<12} {exd:<12} {total_yi:<10} {pay_s:<8} {progress}")

        # 2. 分红诊断
        labels = data.get("label") or {}
        if labels.get("status_code") == 0 and labels.get("data"):
            names = [str(x.get("name", "")) for x in labels["data"] if x.get("name")]
            if names:
                lines.append(f"\n## 分红诊断: {' / '.join(names)}")

        # 3. 增发
        add = data.get("additional") or {}
        if add.get("status_code") == 0:
            stats = add.get("data", {}).get("additional_statistics", {})
            details = add.get("data", {}).get("additional_details", [])
            if stats:
                lines.append(
                    f"\n## 增发概况: 共{stats.get('issue_num', '--')}次"
                    f"(成功{stats.get('issue_success_num', '--')}次)"
                )
            if details:
                latest = details[0]
                lines.append(
                    f"  最近一次: {latest.get('date') or '--'} | 发行价 {latest.get('price')}元"
                    f" | 募资 {float(latest.get('total_cash') or 0) / 1e8:.2f}亿"
                )

        # 4. 配股
        allot = data.get("allotment") or {}
        if allot.get("status_code") == 0:
            stats = allot.get("data", {}).get("allotment_statistics", {})
            details = allot.get("data", {}).get("allotment_details", [])
            if stats:
                lines.append(
                    f"\n## 配股概况: 共{stats.get('issue_num', '--')}次"
                    f"(成功{stats.get('issue_success_num', '--')}次)"
                )
            if details:
                latest = details[0]
                lines.append(
                    f"  最近一次: {latest.get('allotment_name') or latest.get('date') or '--'}"
                    f" | 配售比例 {latest.get('allotment_ratio')}"
                )

        # 5. 增发获配机构
        org = data.get("org_allocated_detail") or {}
        if org.get("status_code") == 0:
            od = org.get("data", {})
            stats = od.get("allocated_statistics", {})
            if stats.get("allocated_org_num"):
                lines.append(
                    f"\n## 增发获配机构: {stats.get('allocated_org_num')}家"
                    f" | 发行价 {stats.get('allocated_price', {}).get('value', '--')}元"
                )
            detail = od.get("allocated_detail", {})
            orgs = detail.get("data") or []
            if orgs:
                lines.append("  机构: " + "、".join(str(o.get("org_name", "")) for o in orgs[:5]))

        # 6. 分红比率（F10 的 divided_result 是三年累计分红/三年年均净利润，
        #    不是单一年度分红率/股息率；必须按真实口径标注并列出分子分母。）
        ratio = data.get("dividend_ratio") or {}
        if ratio.get("status_code") == 0:
            rd = ratio.get("data", {})
            try:
                ratio_pct = float(rd.get("divided_result")) * 100
            except (TypeError, ValueError):
                ratio_pct = None
            if ratio_pct is not None:
                lines.append(
                    "\n## 近三年累计现金分红 / 年均归母净利润: "
                    f"{ratio_pct:.2f}%"
                )
                accumulated = rd.get("accumulated_cash_dividend")
                try:
                    if accumulated is not None and str(accumulated).strip():
                        lines.append(
                            f"- 近三年累计现金分红: {float(accumulated) / 1e8:.2f}亿元"
                        )
                except (TypeError, ValueError):
                    pass
                avg_profit = rd.get("parent_holder_net_profit_avg")
                try:
                    if avg_profit is not None and str(avg_profit).strip():
                        lines.append(
                            f"- 近三年年均归母净利润: {float(avg_profit) / 1e8:.2f}亿元"
                        )
                except (TypeError, ValueError):
                    pass
                lines.append(
                    "- 口径说明: 三年累计现金分红 ÷ 三年年均归母净利润（三年累计口径）；"
                    "不是单一年度分红率，也不是股息率。单年度分红率请看分红方案表中各期"
                    "“支付率”。"
                )

        return "\n".join(lines)
    except Exception as e:
        return f"[分红融资] 获取异常: {e}"


@tool("get_stock_industry_peers")
def get_stock_industry_peers(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析略去当前对标快照"],
) -> str:
    """获取同行业公司财务指标对标（排名/每股收益/ROE/毛利率等）"""
    if _parse_ymd(curr_date) is None:
        return f"[行业对标] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_industry_peers",
            code,
            lambda: client.stock_industry_peers(code),
        )
        if not result.get("success"):
            return f"[行业对标] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        notice = _historical_notice(curr_date, "行业对标")
        if notice:
            return (
                f"# 同行业对标: {data.get('industry', 'N/A')}\n"
                f"# 数据源: 同花顺F10\n"
                f"{_data_time_line(result)}\n"
                f"{notice}\n"
                "（当前行业排名与同行财务对标快照已略去；历史分析请使用已截断的财报数据。）"
            )
        lines = [
            f"# 同行业对标: {data.get('industry', 'N/A')}",
            f"# 数据源: 同花顺F10",
            _data_time_line(result),
            "",
        ]
        level = data.get("industry_level")
        universe = data.get("peer_universe_count")
        period = data.get("period")
        if level or universe or period:
            meta = []
            if level:
                meta.append(f"行业层级: {level} 级")
            if universe:
                meta.append(f"所属行业公司数: {universe} 家（含目标）")
            if period:
                meta.append(f"报告期: {period}")
            lines.append(" | ".join(meta))
        if data.get("companyRank"):
            lines.append(f"本公司排名: {data['companyRank']}")
        peers = data.get("peers", [])
        if peers:
            universe_note = (
                f"，所属行业共 {universe} 家（含目标）"
                if universe else ""
            )
            lines.append(
                f"\n同行业公司 ({len(peers)} 家，不含目标公司{universe_note}):"
            )
            for p in peers[:15]:
                items = [f"{k}={v}" for k, v in p.items() if k not in ("name", "股票简称")]
                lines.append(f"  {p.get('name', p.get('股票简称', '?')):<12} {'|'.join(items[:4])}")
        return "\n".join(lines)
    except Exception as e:
        return f"[行业对标] 获取异常: {e}"


def _load_industry_peers(code: str) -> tuple[str, str, list[dict]] | None:
    """Load the F10 industry path, rank and peer rows (cached)."""
    try:
        client = _get_client()
        result = cached_f10(
            "stock_industry_peers",
            code,
            lambda: client.stock_industry_peers(code),
        )
    except Exception as exc:  # noqa: BLE001 - caller returns a readable error
        logger.warning("industry peers fetch failed for %s: %s", code, str(exc)[:200])
        return None
    if not result.get("success"):
        return None
    data = result.get("data", {})
    peers = [
        p
        for p in (data.get("peers") or [])
        if isinstance(p, dict) and p.get("name")
    ]
    return (
        str(data.get("industry") or "N/A"),
        str(data.get("companyRank") or "N/A"),
        peers,
    )


@tool("get_industry_profile")
def get_industry_profile(
    code: str,
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；历史分析只返回行业分类和同行代码/名称，不返回当前财务快照",
    ],
) -> str:
    """行业路径 + 同行代码/名称，用于选择估值原型。

    复用 ``get_stock_industry_peers`` 的 F10 缓存，不额外抓取。历史日期下同行
    财务指标全部略去，只保留当前 F10 行业分类和同行身份；该分类不是历史成分，
    只用于选择估值框架，不能当作严格的历史行业分位。
    """
    if _parse_ymd(curr_date) is None:
        return f"[行业画像] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    loaded = _load_industry_peers(code)
    if loaded is None:
        return f"[行业画像] {code}: F10 行业画像不可用（服务或缓存失败）"
    industry, rank, peers = loaded
    historical = str(curr_date)[:10] < date.today().isoformat()
    depth = len([p for p in re.split(r"\s*(?:--|—|–|->|＞|>|/)\s*", industry) if p.strip()])
    lines = [
        f"# 行业画像 {code} | 分析日 {str(curr_date)[:10]}",
        "# 数据源: 同花顺F10（行业分类为当前分类，不是历史成分）",
        f"行业路径: {industry}（{depth} 级行业）",
        f"公司排名: {rank}",
        f"同行数量: {len(peers)}（不含目标公司；所属行业共 {len(peers) + 1} 家）",
    ]
    if peers:
        lines.append("同行代码/名称（用于同日 PE/PB 对比）:")
        for peer in peers[:8]:
            peer_code = str(peer.get("name") or "")
            peer_name = str(peer.get("股票简称") or "")
            peer_rank = str(peer.get("排名") or "")
            lines.append(
                f"  {peer_code} {peer_name}"
                + (f"（排名 {peer_rank}）" if peer_rank else "")
            )
    if historical:
        lines.append(
            "历史分析：同行财务快照已略去；只保留行业分类与同行身份。"
            "行业分类是当前 F10 口径，严格历史行业分位需要历史成分数据。"
        )
    lines.append(
        "用途：先按行业路径选估值原型（bank/insurer/cyclical/utility/"
        "stable_growth/high_growth 等），再用同日 PE/PB 对比；"
        "不要因为行业名就直接套一个固定 PE。"
    )
    return "\n".join(lines)


@tool("get_stock_holder")
def get_stock_holder(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析按报告期截断"],
) -> str:
    """获取股东研究数据（股东人数时序+前十大流通股东+前十大股东+退出股东+同业对比）"""
    if _parse_ymd(curr_date) is None:
        return f"[股东研究] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_holder", code, lambda: client.stock_holder(code)
        )
        if not result.get("success"):
            return f"[股东研究] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        notice = _asof_notice(curr_date, "股东研究")
        cutoff = str(curr_date)[:10]
        if notice:
            data["shareHolderCount"] = [
                s for s in data.get("shareHolderCount", [])
                if _date_le(s.get("date"), cutoff)
            ]
            data["top10Holders"] = [
                t for t in data.get("top10Holders", [])
                if _date_le(t.get("period"), cutoff)
            ]
            data["top10Shareholders"] = [
                t for t in data.get("top10Shareholders", [])
                if _date_le(t.get("period"), cutoff)
            ]
            # These sections carry no as-of date in the payload.
            data["exitedFloatHolders"] = []
            data["exitedShareholders"] = []
            data["peerComparison"] = {}
        lines = [
            f"# 股东研究: {code}",
            f"# 数据源: 同花顺F10",
            _data_time_line(result),
            notice,
            "",
        ]

        # 1. 股东人数时序（完整字段：股东总人数/较上期变化/行业平均/人均流通股/人均流通变化/人均持股金额）
        sc = data.get("shareHolderCount", [])
        if sc:
            lines.append(f"## 股东人数变化 ({len(sc)} 期)")
            lines.append(f"  {'日期':<12} {'股东总人数':<12} {'较上期变化':<10} {'行业平均':<10} {'人均流通股':<12} {'人均流通变化':<10} {'人均持股金额':<12}")
            lines.append("  " + "-" * 86)
            for s in sc:
                date = s.get("date", "")
                count = next((v for k, v in s.items() if "人数" in k and "行业" not in k and "平均" not in k), "?")
                change = next((v for k, v in s.items() if "变化" in k and "行业" not in k and "人均" not in k), "?")
                ind_avg = next((v for k, v in s.items() if "行业" in k and "平均" in k), "N/A")
                per_share = next((v for k, v in s.items() if "人均" in k and "流通股" in k and "变化" not in k), "N/A")
                per_share_chg = next((v for k, v in s.items() if "人均" in k and "流通变化" in k), "N/A")
                per_amount = next((v for k, v in s.items() if "人均" in k and "持股金额" in k), "N/A")
                lines.append(f"  {date:<12} {count:<12} {change:<10} {ind_avg:<10} {per_share:<12} {per_share_chg:<10} {per_amount:<12}")

        # 2. 前十大流通股东（多期，全 10 名）
        th = data.get("top10Holders", [])
        if th:
            lines.append(f"\n## 前十大流通股东 ({len(th)} 期)")
            for t in th:
                period = t.get("period", "")
                summary = t.get("summary", "")
                holders = t.get("holders", [])
                if not holders:
                    continue
                lines.append(f"\n### {period}" + (f"  | {summary}" if summary else ""))
                lines.append(f"  {'股东名称':<28} {'持股数':<14} {'增减':<16} {'占流通比':<8} {'变动比例':<8} {'质押比':<8}")
                lines.append("  " + "-" * 90)
                for h in holders[:10]:
                    name = h.get("name", "")[:26]
                    lines.append(
                        f"  {name:<28} {h.get('shares',''):<14} "
                        f"{h.get('change','')[:14]:<16} {h.get('ratio',''):<8} "
                        f"{h.get('changePct','N/A'):<8} {h.get('pledgeRatio','N/A'):<8}"
                    )

        # 3. 前十大股东（按总股本，非流通股）
        ts = data.get("top10Shareholders", [])
        if ts:
            lines.append(f"\n## 前十大股东-按总股本 ({len(ts)} 期)")
            for t in ts[:2]:  # 只渲染最近 2 期避免过长
                period = t.get("period", "")
                summary = t.get("summary", "")
                holders = t.get("holders", [])
                if not holders:
                    continue
                lines.append(f"\n### {period}" + (f"  | {summary}" if summary else ""))
                lines.append(f"  {'股东名称':<28} {'持股数':<14} {'增减':<16} {'占总股比':<8} {'变动比例':<8} {'质押比':<8}")
                lines.append("  " + "-" * 90)
                for h in holders[:10]:
                    name = h.get("name", "")[:26]
                    lines.append(
                        f"  {name:<28} {h.get('shares',''):<14} "
                        f"{h.get('change','')[:14]:<16} {h.get('ratio',''):<8} "
                        f"{h.get('changePct','N/A'):<8} {h.get('pledgeRatio','N/A'):<8}"
                    )

        # 4. 退出前十大流通股东（重要减持信号）
        ef = data.get("exitedFloatHolders", [])
        if ef:
            lines.append(f"\n## 退出前十大流通股东 ({len(ef)} 家)")
            for h in ef[:5]:
                lines.append(f"  - {h.get('name','')}: 末持 {h.get('shares','')} 占比 {h.get('ratio','')}")

        # 5. 退出前十大股东
        es = data.get("exitedShareholders", [])
        if es:
            lines.append(f"\n## 退出前十大股东 ({len(es)} 家)")
            for h in es[:5]:
                lines.append(f"  - {h.get('name','')}: 末持 {h.get('shares','')} 占比 {h.get('ratio','')}")

        # 6. 同业股东人数变化对比
        pc = data.get("peerComparison", {})
        ti = pc.get("topIncrease", [])
        td = pc.get("topDecrease", [])
        if ti or td:
            lines.append("\n## 同业股东人数变化对比")
            if ti:
                lines.append("  增加最多 top 5:")
                for p in ti[:5]:
                    lines.append(f"    {p.get('name',''):<12} 人数={p.get('count','')} 变化={p.get('change','')}")
            if td:
                lines.append("  减少最多 top 5:")
                for p in td[:5]:
                    lines.append(f"    {p.get('name',''):<12} 人数={p.get('count','')} 变化={p.get('change','')}")

        has_content = any(
            data.get(key)
            for key in (
                "shareHolderCount",
                "top10Holders",
                "top10Shareholders",
                "exitedFloatHolders",
                "exitedShareholders",
            )
        )
        if not has_content and notice:
            return (
                f"# 股东研究: {code}\n"
                f"{notice}\n"
                "（分析日及之前没有可确认的股东数据；当前快照已略去。）"
            )
        if not has_content:
            return f"[股东研究] {code}: 无数据"
        return "\n".join(lines)
    except Exception as e:
        return f"[股东研究] 获取异常: {e}"


@tool("get_stock_equity_history")
def get_stock_equity_history(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析按变动日期截断"],
) -> str:
    """获取股本历史变动（多期股本结构+历次变动原因）"""
    if _parse_ymd(curr_date) is None:
        return f"[股本历史] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_equity_history",
            code,
            lambda: client.stock_equity_history(code),
        )
        if not result.get("success"):
            return f"[股本历史] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        notice = _asof_notice(curr_date, "股本历史变动")
        cutoff = str(curr_date)[:10]
        ss = data.get("shareStructure", [])
        hc = data.get("historicalChanges", [])
        if notice:
            ss = [s for s in ss if _date_le(s.get("date"), cutoff)]
            hc = [h for h in hc if _date_le(h.get("date"), cutoff)]
        # 同花顺表格首行是“股份构成”日期占位行（value 等于 date），
        # 不是指标；去掉后再按指标聚合，避免只展示占位行。
        ss = [
            s for s in ss
            if str(s.get("label") or "").strip() not in {"股份构成", ""}
            and str(s.get("value") or "").strip()[:10] != str(s.get("date") or "")[:10]
        ]
        lines = [
            f"# 股本历史变动: {code}",
            f"# 数据源: 同花顺F10",
            _data_time_line(result),
            notice,
            "",
        ]
        if ss:
            periods = sorted({str(s.get("date") or "")[:10] for s in ss}, reverse=True)
            lines.append(f"股本结构 ({len(periods)} 期):")
            grouped: dict[str, dict[str, str]] = {}
            for s in ss:
                label = str(s.get("label") or "").strip()
                day = str(s.get("date") or "")[:10]
                if not label or not day:
                    continue
                grouped.setdefault(label, {})[day] = str(s.get("value") or "")
            for label, values in grouped.items():
                cells = " | ".join(
                    f"{day}: {values[day]}" for day in sorted(values, reverse=True)
                )
                lines.append(f"  {label}: {cells}")
        if hc:
            lines.append(f"\n历次股本变动 ({len(hc)} 次):")
            for h in hc[:10]:
                lines.append(f"  {h.get('date','')} {h.get('reason','')} -> 总股本={h.get('totalAfter','')}")
        if not ss and not hc and notice:
            return (
                f"# 股本历史变动: {code}\n"
                f"{notice}\n"
                "（分析日及之前没有可确认的股本变动记录。）"
            )
        if not ss and not hc:
            return f"[股本历史] {code}: 无数据"
        return "\n".join(lines)
    except Exception as e:
        return f"[股本历史] 获取异常: {e}"


@tool("get_stock_position")
def get_stock_position(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必填，历史分析按报告期截断"],
) -> str:
    """获取主力持仓/机构持股数据（机构持股汇总5期+机构持股明细）"""
    if _parse_ymd(curr_date) is None:
        return f"[主力持仓] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = cached_f10(
            "stock_position", code, lambda: client.stock_position(code)
        )
        if not result.get("success"):
            return f"[主力持仓] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        notice = _asof_notice(curr_date, "机构持股")
        cutoff = str(curr_date)[:10]
        if notice:
            data["institutionSummary"] = [
                s for s in data.get("institutionSummary", [])
                if _date_le(s.get("period"), cutoff)
            ]
            detail_period = str(data.get("institutionDetailPeriod") or "")
            if not detail_period or not _date_le(detail_period, cutoff):
                # Only omit detail when its report period is unknown or later
                # than the analysis date.
                data["institutionDetail"] = []
        lines = [
            f"# 主力持仓: {code}",
            f"# 数据源: 同花顺F10",
            _data_time_line(result),
            notice,
            "",
        ]
        sm = data.get("institutionSummary", [])
        if sm:
            lines.append("机构持股汇总 (5期):")
            for label in ["机构数量(家)", "持仓比例", "累计持有数量(股)"]:
                vals = [f"{s.get('period','')}={s.get('value','')}" for s in sm if s.get("label") == label]
                if vals:
                    lines.append(f"  {label}: {' -> '.join(vals[:5])}")
        dt = data.get("institutionDetail", [])
        if notice and not dt:
            lines.append("\n（机构持股明细无分析日可确认的报告期，历史分析已略去。）")
        if dt:
            lines.append(f"\n机构持股明细 ({len(dt)} 家):")
            for d in dt[:8]:
                change = d.get("change", "")
                marker = "+" if "新进" in change or change.startswith("+") else ("-" if change.startswith("-") else "*")
                lines.append(f"  {marker} {d.get('name',''):<16} 持股={d.get('shares','')} 占比={d.get('ratio','')} 增减={change}")
        if not sm and not dt and notice:
            return (
                f"# 主力持仓: {code}\n"
                f"{notice}\n"
                "（分析日及之前没有可确认的机构持股报告期；当前明细已略去。）"
            )
        if not sm and not dt:
            return f"[主力持仓] {code}: 无数据"
        return "\n".join(lines)
    except Exception as e:
        return f"[主力持仓] 获取异常: {e}"


_MARKET_INDEX_SPECS = (
    ("上证指数", "000001", "sh"),
    ("沪深300", "000300", "sh"),
    ("深证成指", "399001", "sz"),
    ("创业板指", "399006", "sz"),
    ("科创50", "000688", "sh"),
    ("中证500", "000905", "sh"),
    ("国证2000", "399303", "sz"),
)


def _ema_series(values: list[float], span: int) -> list[float]:
    alpha = 2.0 / (span + 1.0)
    out: list[float] = []
    previous: float | None = None
    for value in values:
        previous = value if previous is None else alpha * value + (1.0 - alpha) * previous
        out.append(previous)
    return out


def _load_index_kline_for_reconstruction(
    code: str, prefix: str, cutoff: str
) -> list[dict]:
    """Fetch index daily bars up to cutoff (Tencent qfq first, Sina fallback)."""
    from tradingagents.dataflows import a_stock

    frame = None
    for loader in (
        lambda: a_stock._tencent_qfq_kline(
            code, end_date=cutoff, prefix=prefix, datalen=120
        ),
        lambda: a_stock._sina_kline_fallback(
            code, end_date=cutoff, prefix=prefix, datalen=120
        ),
    ):
        try:
            candidate = loader()
        except Exception:
            continue
        if candidate is not None and not getattr(candidate, "empty", True):
            frame = candidate
            break
    if frame is None:
        return []
    try:
        raw_rows = frame.to_dict("records")
    except Exception:
        return []
    records: list[dict] = []
    seen: set[str] = set()
    for row in raw_rows:
        try:
            day = str(row.get("Date", row.get("date", "")))[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day > cutoff:
                continue
            if day in seen:
                continue
            close = float(row.get("Close", row.get("close")))
            open_ = float(row.get("Open", row.get("open", close)))
            high = float(row.get("High", row.get("high", close)))
            low = float(row.get("Low", row.get("low", close)))
            volume_raw = row.get("Volume", row.get("volume", 0)) or 0
            volume = float(volume_raw)
        except (TypeError, ValueError):
            continue
        seen.add(day)
        records.append(
            {
                "date": day,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            }
        )
    records.sort(key=lambda item: item["date"])
    return records


def _reconstruct_historical_market_context(curr_date: str) -> str | None:
    """Rebuild historical market context from index K-lines up to curr_date.

    Fields available from daily OHLCV are reconstructed deterministically; fields
    that require an intraday/full-market snapshot are explicitly listed as
    missing instead of being filled with today's values.
    """
    cutoff = str(curr_date)[:10]
    index_lines: list[str] = []
    covered = 0
    missing_indices: list[str] = []
    for name, code, prefix in _MARKET_INDEX_SPECS:
        try:
            records = _load_index_kline_for_reconstruction(code, prefix, cutoff)
        except Exception:
            records = []
        if len(records) < 2:
            missing_indices.append(f"{code}:{name}")
            continue
        covered += 1
        closes = [item["close"] for item in records]
        last = records[-1]
        prev_close = records[-2]["close"]
        day_chg = (last["close"] / prev_close - 1.0) * 100.0 if prev_close else None
        ret_60 = (
            (last["close"] / records[-61]["close"] - 1.0) * 100.0
            if len(records) > 60 and records[-61]["close"]
            else None
        )
        ma = {
            label: (
                sum(closes[-sessions:]) / sessions
                if len(closes) >= sessions
                else None
            )
            for label, sessions in (
                ("MA5", 5),
                ("MA10", 10),
                ("MA20", 20),
                ("MA60", 60),
            )
        }
        if all(ma[key] is not None for key in ("MA5", "MA10", "MA20", "MA60")):
            if ma["MA5"] > ma["MA10"] > ma["MA20"] > ma["MA60"]:
                arrangement = "多头排列"
            elif ma["MA5"] < ma["MA10"] < ma["MA20"] < ma["MA60"]:
                arrangement = "空头排列"
            else:
                arrangement = "均线交织"
            ma_text = (
                f" MA5={ma['MA5']:.2f} MA10={ma['MA10']:.2f} "
                f"MA20={ma['MA20']:.2f} MA60={ma['MA60']:.2f} ({arrangement})"
            )
        else:
            ma_text = " " + " ".join(
                f"{label}={'N/A' if value is None else f'{value:.2f}'}"
                for label, value in ma.items()
            ) + " (样本不足)"
        ema12 = _ema_series(closes, 12)
        ema26 = _ema_series(closes, 26)
        dif = [fast - slow for fast, slow in zip(ema12, ema26)]
        dea = _ema_series(dif, 9)
        macd_hist = (dif[-1] - dea[-1]) * 2.0
        chg_text = "N/A" if day_chg is None else f"{day_chg:+.2f}%"
        ret_text = "N/A" if ret_60 is None else f"{ret_60:+.2f}%"
        index_lines.append(
            f"  {name} ({code}): {last['close']:.2f} "
            f"(当日{chg_text}, 近60日{ret_text}){ma_text} "
            f"MACD(DIF={dif[-1]:.3f},DEA={dea[-1]:.3f},柱={macd_hist:.3f})"
        )
        index_lines.append("    近5日K线（由指数日K重建）:")
        index_lines.append(
            f"      {'日期':<12} {'开盘':<10} {'收盘':<10} {'最高':<10} "
            f"{'最低':<10} {'涨跌幅':<8} {'成交量(源单位)':<14}"
        )
        index_lines.append("      " + "-" * 92)
        start_index = max(1, len(records) - 5)
        for i in range(start_index, len(records)):
            item = records[i]
            previous = records[i - 1]["close"]
            pct = (item["close"] / previous - 1.0) * 100.0 if previous else None
            pct_text = "N/A" if pct is None else f"{pct:+.2f}%"
            index_lines.append(
                f"      {item['date']:<12} {item['open']:<10.2f} "
                f"{item['close']:<10.2f} {item['high']:<10.2f} "
                f"{item['low']:<10.2f} {pct_text:<8} {item['volume']:<14.0f}"
            )
    if not covered:
        return None
    lines = [
        "# ⚠️ 历史大盘环境（基于指数日K线重建，非当时完整快照）",
        f"# 分析日: {cutoff} | 数据截止: 不晚于分析日 | 指数覆盖: {covered}/7",
        "# 来源状态: reconstructed_from_index_kline",
        "# 说明: 指数点位/涨跌幅/均线/MACD/近5日K线由截至分析日的指数日K线重建；"
        "换手率、两市成交额、涨跌家数、北向南向资金、融资余额、领涨板块无法从指数日K重建，"
        "已明确列为缺失，不得用当前快照补造。",
    ]
    if missing_indices:
        lines.append(f"[数据缺失: 大盘指数 {'、'.join(missing_indices)}]")
    lines.append("")
    lines.extend(index_lines)
    lines.extend(
        [
            "",
            "## 数据缺失（无法由指数日K重建）",
            "  [数据缺失: 两市成交额、涨跌家数、换手率、北向/南向资金、融资余额、领涨板块]",
            "  # 北向净买入自 2024-08-16 起已停止发布；历史分析不得用当前快照填补。",
            "  # 可另用 get_benchmark_context(code, curr_date) 获取沪深300相对强弱与均线。",
        ]
    )
    return "\n".join(lines)


@tool("get_market_context")
@text_cache_decorator(
    "market_context",
    lambda curr_date: (curr_date,),
    lambda curr_date: _current_text_ttl(curr_date, current=300),
)
def get_market_context(curr_date: str) -> str:
    """获取主要大盘指数概况（上证/沪深300/深证成指/创业板指/科创50/中证500/国证2000，含均线/MACD/换手率/近5日K线(开盘/收盘/最高/最低/涨跌幅/成交量/成交额/换手率)+两市成交额+涨跌家数+北向南向资金+融资余额+领涨板块）。

    curr_date 必须传当前分析日期（yyyy-mm-dd）。历史分析时该数据源只有“当前”
    快照，没有历史时点值；工具会明确告警并略去快照，避免把今天的大盘当成分析日事实。
    """
    if _parse_ymd(curr_date) is None:
        return f"[大盘数据] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    notice = _historical_notice(curr_date, "大盘环境")
    if notice:
        from tradingagents.dataflows.pit_store import load_snapshot

        snapshot = load_snapshot("market_overview", curr_date)
        payload = (snapshot or {}).get("payload") or {}
        snapshot_text = str(payload.get("text") or "").strip()
        if snapshot and snapshot_text:
            return (
                f"# 大盘环境历史 PIT 快照 | 分析日 {str(curr_date)[:10]} | "
                f"采集日 {snapshot.get('trade_date', '')}\n"
                f"{snapshot_text}\n\n"
                "# 说明: 使用本地历史快照（采集日期不晚于分析日），非当前实时数据。"
            )
        reconstructed = _reconstruct_historical_market_context(curr_date)
        if reconstructed:
            return reconstructed
        return (
            notice
            + "\n（当前大盘快照已略去：均线/MACD/近5日K线/资金流均为今天的数据，"
            "不能作为分析日当天的事实；本地尚无该日期的历史快照，"
            "指数日K重建也不可用。历史复盘请改用 get_news / get_global_news "
            "检索当日宏观与市场新闻。）"
        )
    try:
        client = _get_client()
        result = client.market_overview(timeout=120)
        if not result.get("success"):
            err = result.get("error", "")
            if "熔断" in err:
                return f"[大盘数据] 获取失败: {err}"
            from time import sleep
            sleep(1)
            result = client.market_overview(timeout=120)
        if not result.get("success"):
            details = result.get("details", [])
            if details:
                return f"[大盘数据] 获取失败:\n" + "\n".join(f"  {d}" for d in details)
            return f"[大盘数据] 获取失败: {result.get('error', '')}"
        data = result.get("data", {}) or {}
        partial = bool(result.get("partial"))
        missing_indices = [str(item) for item in (result.get("missing_indices") or [])]
        details = result.get("details") or []
        lines = []
        if partial:
            lines.append(
                "# ⚠️ 数据不完整: 指数覆盖 "
                f"{len(data)}/7"
                + (f"，缺失: {', '.join(missing_indices)}" if missing_indices else "")
            )
            lines.append("# 来源状态: partial")
        lines.extend(["# 大盘环境参考 (东财行情)", ""])
        if partial and missing_indices:
            lines.append(f"[数据缺失: 大盘指数 {'、'.join(missing_indices)}]")
            lines.append("")
        if details:
            lines.append("# 抓取详情: " + "; ".join(str(item) for item in details[:8]))
        for name, info in data.items():
            latest = info.get("最新")
            chg = info.get("涨跌幅")
            period = info.get("近60日涨跌幅")
            if latest:
                chg_str = _fmt_num(chg, '+.4f', "N/A") + "%" if chg is not None else "N/A"
                period_str = _fmt_num(period, '+.2f', "N/A") + "%" if period is not None else "N/A"
                line = f"  {name}: {_fmt_num(latest, '.2f')} (当日{chg_str}, 近60日{period_str})"
                ma = info.get("均线")
                if ma:
                    line += f" MA5={ma['MA5']} MA10={ma['MA10']} MA20={ma['MA20']} MA60={ma['MA60']} ({ma['排列']})"
                vp = info.get("量价")
                if vp:
                    line += f" 量价={vp}"
                turnover = info.get("换手率")
                if turnover is not None:
                    line += f" 换手率={turnover}%"
                macd = info.get("MACD")
                if macd:
                    line += f" MACD(DIF={macd['DIF']},DEA={macd['DEA']},柱={macd['MACD']})"
                lines.append(line)
                # 近5日K线
                recent = info.get("近5日", [])
                if recent:
                    lines.append(f"    近5日K线:")
                    lines.append(f"      {'日期':<12} {'开盘':<10} {'收盘':<10} {'最高':<10} {'最低':<10} {'涨跌幅':<8} {'成交量(万手)':<12} {'成交额(亿)':<10} {'换手率':<8}")
                    lines.append("      " + "-" * 100)
                    for k in recent:
                        dt = k.get("date", "")
                        op = _fmt_num(k.get("open"), '.2f')
                        cl = _fmt_num(k.get("close"), '.2f')
                        hi = _fmt_num(k.get("high"), '.2f')
                        lo = _fmt_num(k.get("low"), '.2f')
                        pc = _fmt_num(k.get("pctChg"), '+.2f') + "%"
                        vol = _fmt_num(k.get("volume", 0) and k.get("volume") / 10000, '.0f')
                        amt = _fmt_num(k.get("amount", 0) and k.get("amount") / 1e8, '.2f')
                        tr = _fmt_num(k.get("turnover"), '.2f') + "%"
                        lines.append(f"      {dt:<12} {op:<10} {cl:<10} {hi:<10} {lo:<10} {pc:<8} {vol:<12} {amt:<10} {tr:<8}")

        extra = result.get("extra", {})
        if extra:
            _NORTH_KEYS = {"北向资金(沪股通)净买入(亿)", "北向资金(深股通)净买入(亿)",
                           "北向资金净买入合计(亿)", "北向资金成交额合计(亿)",
                           "北向资金净买入"}
            _SOUTH_KEYS = {"南向资金(沪港通)净买入(亿)", "南向资金(深港通)净买入(亿)",
                           "南向资金净买入合计(亿)", "南向资金成交额合计(亿)"}
            north_items = {k: v for k, v in extra.items() if k in _NORTH_KEYS}
            south_items = {k: v for k, v in extra.items() if k in _SOUTH_KEYS}
            other_items = {k: v for k, v in extra.items() if k not in _NORTH_KEYS and k not in _SOUTH_KEYS}

            if north_items:
                lines.append("")
                lines.append("## 北向资金（外资通过港股通买A股，正=净流入，负=净流出）")
                for k, v in north_items.items():
                    lines.append(f"  {k}: {v}")
            if south_items:
                lines.append("")
                lines.append("## 南向资金（内资通过港股通买港股，正=净流入港股，负=净流出港股）")
                for k, v in south_items.items():
                    lines.append(f"  {k}: {v}")
            if other_items:
                lines.append("")
                lines.append("## 其他大盘指标")
                for k, v in other_items.items():
                    if isinstance(v, list):
                        lines.append(f"  {k}: {', '.join(str(x) for x in v)}")
                    else:
                        lines.append(f"  {k}: {v}")
        text = "\n".join(lines)
        try:
            from tradingagents.dataflows.pit_store import save_snapshot

            save_snapshot(
                "market_overview",
                date.today().isoformat(),
                {"text": text},
                source="东财行情",
            )
        except Exception:
            pass
        return text
    except Exception as e:
        return f"[大盘数据] 获取异常: {e}"


@tool("get_stock_kline_full", response_format="content_and_artifact")
def get_stock_kline_full(
    code: str,
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；必须传当前分析日期。历史分析只返回该日及之前的K线",
    ],
    days: int = 120,
) -> tuple[str, ToolResult | None]:
    """获取个股完整K线数据（含换手率、涨跌幅、成交量）。数据源: 东财 push2his

    curr_date 必须传当前分析日期；历史复盘时只返回该日及之前的 K 线，
    不会把分析日之后的价格/涨跌停快照喂给模型。
    """
    if not (curr_date or "").strip():
        return "[K线增强] 缺少 curr_date：请传当前分析日期（yyyy-mm-dd）后重试。", None
    if _parse_ymd(curr_date) is None:
        return f"[K线增强] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd", None
    try:
        from tradingagents.dataflows.qfq_daily import get_qfq_daily

        days = max(1, int(days))
        series = get_qfq_daily(
            code, curr_date, min_bars=days, require_turnover=True
        )
        if series is None:
            return (
                f"[K线增强] {code}: K线源不可用"
                "（playwright/腾讯 qfq 均失败）；未返回未复权兜底数据。",
                None,
            )
        records = series.bars[-days:]
        if not records:
            return (
                f"[K线增强] {code}: 分析日 {curr_date} 及之前没有K线数据",
                None,
            )
        turn_values = [
            float(r["turnover"])
            for r in records
            if r.get("turnover") is not None
        ]
        avg_turn = (
            sum(turn_values) / len(turn_values) if turn_values else None
        )
        historical = str(curr_date)[:10] < date.today().isoformat()
        stock_name = series.stock_name
        warning = series.warning
        source_label = (
            "东财push2his"
            if series.source.startswith("playwright")
            else "腾讯qfq"
        )
        name_display = f" {stock_name}" if stock_name else ""
        lines = [
            f"# 完整K线数据 {code}{name_display} ({source_label}) | "
            f"{'截至 ' + str(curr_date)[:10] + ' 近' if historical else '近'}{days}日 | "
            f"{len(records)}条",
            "",
        ]
        if historical:
            lines.extend([
                f"# 分析日: {str(curr_date)[:10]} | 仅使用该日及之前的K线",
                "# 历史分析：已略去当前涨跌停价/最新价快照，请勿当作分析日事实",
                "",
            ])
        lines.extend([
            "# 字段说明: 换手率(turnover)判断筹码活跃度(>5%活跃,<1%低迷)",
            "# volume 单位: 手 (1手=100股)，用于计算近5日/近20日平均成交量",
            "",
            (
                f"  日均换手率: {avg_turn:.2f}%"
                if avg_turn is not None
                else "  日均换手率: N/A（源未提供）"
            ),
        ])
        # Deterministic price/volume statistics: keep the denominator explicit
        # so reports do not mix "latest/20d" with "5d/20d" or invent streaks.
        vol_values = [
            float(r["volume"])
            for r in records
            if r.get("volume") is not None
        ]
        if vol_values:
            last_vol = vol_values[-1]
            avg5 = (
                sum(vol_values[-5:]) / min(5, len(vol_values))
                if vol_values else None
            )
            avg20 = (
                sum(vol_values[-20:]) / min(20, len(vol_values))
                if vol_values else None
            )
            parts = []
            if avg20:
                parts.append(f"当日成交量/20日均量 = {last_vol / avg20:.2f} 倍")
            if avg5 and avg20:
                parts.append(f"5日均量/20日均量 = {avg5 / avg20:.2f} 倍")
            if parts:
                lines.append("  量能统计: " + " | ".join(parts))
                lines.append(
                    f"    （最新成交量 {_fmt_num(last_vol, '.0f')} 手；"
                    f"5日均量 {_fmt_num(avg5, '.0f')} 手；"
                    f"20日均量 {_fmt_num(avg20, '.0f')} 手）"
                )
        if records:
            streak_dir = 0
            streak_len = 0
            for idx in range(len(records) - 1, -1, -1):
                row = records[idx]
                close = row.get("close")
                change = row.get("pctChg")
                if change is None and close is not None and idx > 0:
                    prev_close = records[idx - 1].get("close")
                    if prev_close not in (None, 0):
                        change = (float(close) / float(prev_close) - 1) * 100
                if change is None:
                    break
                try:
                    value = float(change)
                except (TypeError, ValueError):
                    break
                if value > 0:
                    if streak_dir < 0:
                        break
                    streak_dir = 1
                    streak_len += 1
                elif value < 0:
                    if streak_dir > 0:
                        break
                    streak_dir = -1
                    streak_len += 1
                else:
                    break
            if streak_len and streak_dir:
                label = "上涨" if streak_dir > 0 else "下跌"
                lines.append(
                    f"  连续{label}天数: {streak_len} 日（截至最新数据日，平盘中断）"
                )
        lines.append("")
        # 涨停价/跌停价状态判断（涨停价已四舍五入到分，不能用涨幅==10%判断）
        # 历史分析不能用当前快照，直接跳过。
        lp = {} if historical else series.limit_prices
        if lp:
            lu = lp.get("limit_up")
            ld = lp.get("limit_down")
            lprice = lp.get("price")
            lclose = lp.get("last_close")
            if lu and ld:
                lines.append(f"  涨停价: {lu:.2f}  跌停价: {ld:.2f}", )
                if lprice:
                    if abs(lprice - lu) < 0.001:
                        lines.append(f"  ⚠️ 已涨停 (最新价 {lprice:.2f} == 涨停价 {lu:.2f})")
                    elif abs(lprice - ld) < 0.001:
                        lines.append(f"  ⚠️ 已跌停 (最新价 {lprice:.2f} == 跌停价 {ld:.2f})")
                    elif lclose and lu > lclose:
                        # 计算距涨停还有多少空间
                        gap_pct = (lu - lprice) / lprice * 100
                        lines.append(f"  距涨停: {gap_pct:+.2f}% (最新价 {lprice:.2f} -> 涨停价 {lu:.2f})")
                lines.append("")
        if warning:
            lines.append(f"  ⚠️ {warning}")
            lines.append("")
        header = f"  {'日期':<12} {'收盘':<10} {'涨跌幅':<10} {'换手率':<8} {'成交量(手)':<12}"
        lines.append(header)
        lines.append("  " + "-" * (len(header) - 2))
        for r in records[-60:]:
            close = r.get("close")
            chg = r.get("pctChg")
            turn = r.get("turnover")
            vol = r.get("volume")
            date_str = r.get("date", "")
            chg_str = _fmt_num(chg, '+.2f') + "%" if chg is not None else "N/A"
            turn_str = _fmt_num(turn, '.2f') + "%" if turn is not None else "N/A"
            vol_str = _fmt_num(vol, '.0f') if vol is not None else "N/A"
            close_str = _fmt_num(close, '.2f') if close is not None else "N/A"
            lines.append(f"  {date_str:<12} {close_str:<10} {chg_str:<10} {turn_str:<8} {vol_str:<12}")
        text = "\n".join(lines)
        fallback_parts = []
        if historical:
            fallback_parts.append("历史分析：已略去当前涨跌停价/最新价快照")
        if series.source != "playwright/eastmoney":
            fallback_parts.append(series.source)
        provenance = Provenance(
            source=series.source,
            as_of=str(curr_date)[:10],
            revision=series.revision,
            fallback="; ".join(fallback_parts),
            subject=code,
            notes=tuple(item for item in (warning,) if item),
        )
        payload = {
            "code": code,
            "name": stock_name,
            "days": days,
            "as_of": str(curr_date)[:10],
            "historical": historical,
            "records": records,
            "limit_prices": lp,
            "warning": warning,
            "source": series.source,
            "basis": series.basis,
        }
        return text, ToolResult(text=text, provenance=provenance, payload=payload)
    except Exception as e:
        return f"[K线增强] 获取异常: {e}", None


def _valuation_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _period_end(period: str) -> str | None:
    match = re.match(r"(\d{4})Q([1-4])", str(period or ""))
    if not match:
        return None
    year, quarter = int(match.group(1)), int(match.group(2))
    month, day = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[quarter]
    return date(year, month, day).isoformat()


def _ttm_eps(
    by_period: dict[str, dict], latest: dict
) -> tuple[float | None, str]:
    period = str(latest.get("period") or "")
    match = re.match(r"(\d{4})Q([1-4])", period)
    if not match:
        return None, "unknown_period"
    year, quarter = int(match.group(1)), int(match.group(2))
    eps = _valuation_float(latest.get("EPS"))
    if eps is None:
        return None, "missing_eps"
    if quarter == 4:
        return eps, "annual"
    annual = _valuation_float((by_period.get(f"{year - 1}Q4") or {}).get("EPS"))
    same = _valuation_float(
        (by_period.get(f"{year - 1}Q{quarter}") or {}).get("EPS")
    )
    if annual is None or same is None:
        return None, "missing_prior_period"
    return annual + eps - same, "ttm"


def _raw_close_as_of(code: str, curr_date: str) -> tuple[float, str, list[dict]] | None:
    """Unadjusted close and bars up to ``curr_date``.

    PE/PB must use the actual traded price; qfq prices are adjusted for
    dividends and would understate historical valuation ratios.
    """
    cutoff = _parse_ymd(curr_date)
    if cutoff is None:
        return None
    days = max(600, min(1_500, int((date.today() - cutoff).days * 0.8) + 60))
    result = _get_client().stock_kline_full(code, days, fqt=0)
    bars = (
        [
            bar
            for bar in (result.get("data") or [])
            if str(bar.get("date"))[:10] <= str(curr_date)[:10]
        ]
        if result.get("success")
        else []
    )
    if not bars:
        # Playwright raw K-line can time out under concurrent runs; Tencent
        # bfq is the same-day unadjusted fallback (never qfq for valuation).
        try:
            from tradingagents.dataflows.a_stock import _tencent_raw_kline

            frame = _tencent_raw_kline(code, datalen=days)
            bars = [
                {
                    "date": str(row.get("Date"))[:10],
                    "close": float(row.get("Close")),
                }
                for _, row in frame.iterrows()
                if row.get("Close") is not None
                and str(row.get("Date"))[:10] <= str(curr_date)[:10]
            ]
        except Exception as exc:  # noqa: BLE001 - caller returns readable N/A
            logger.warning(
                "raw K-line fallback failed for %s: %s", code, str(exc)[:200]
            )
            return None
    if not bars:
        return None
    return float(bars[-1]["close"]), str(bars[-1]["date"])[:10], bars


def _find_statement_column(frame, names: tuple[str, ...]):
    for name in names:
        if name in frame.columns:
            return name
    for column in frame.columns:
        text = str(column)
        for name in names:
            if name in text:
                return column
    return None


def _sina_valuation_rows(code: str, curr_date: str) -> list[dict]:
    """Published net profit / EPS / equity rows from Sina, newest first.

    Sina filters by actual publication/update dates, so an H1 report published
    on 2026-08-15 is visible on 2026-08-24 even though its statutory deadline is
    2026-08-31.  The quarterly F10 endpoint uses the deadline and would lag.
    """
    try:
        from tradingagents.dataflows.a_stock import _get_financial_report_sina
    except Exception:  # pragma: no cover - import guard
        return []
    try:
        income = _get_financial_report_sina(code, "利润表", "quarterly", curr_date)
        balance = _get_financial_report_sina(code, "资产负债表", "quarterly", curr_date)
    except Exception as exc:  # noqa: BLE001 - fall back to F10 path
        logger.warning("sina valuation fetch failed for %s: %s", code, str(exc)[:200])
        return []
    if income is None or income.empty or balance is None or balance.empty:
        return []
    ni_col = _find_statement_column(
        income, ("归属于母公司所有者的净利润", "净利润")
    )
    eps_col = _find_statement_column(
        income, ("基本每股收益", "稀释每股收益")
    )
    eq_col = _find_statement_column(
        balance,
        (
            "归属于母公司所有者权益合计",
            "归属于母公司股东权益合计",
            "归属于母公司所有者权益",
            "归属于母公司股东权益",
            "所有者权益（或股东权益）合计",
            "所有者权益(或股东权益)合计",
            "所有者权益合计",
            "股东权益合计",
        ),
    )
    if not ni_col or not eps_col or not eq_col:
        return []
    share_cap_col = _find_statement_column(
        balance, ("实收资本(或股本)", "实收资本（或股本）", "实收资本", "股本")
    )
    equity_by_date = {}
    share_cap_by_date = {}
    for _, row in balance.iterrows():
        day = str(row.get("报告日"))[:10]
        equity = _valuation_float(row.get(eq_col))
        if day and equity is not None:
            equity_by_date[day] = equity
        if day and share_cap_col:
            share_cap = _valuation_float(row.get(share_cap_col))
            if share_cap and share_cap > 0:
                share_cap_by_date[day] = share_cap
    rows = []
    for _, row in income.iterrows():
        day = str(row.get("报告日"))[:10]
        ni = _valuation_float(row.get(ni_col))
        eps = _valuation_float(row.get(eps_col))
        equity = equity_by_date.get(day)
        if not day or ni is None or eps is None or equity is None:
            continue
        rows.append({
            "date": day,
            "ni": ni,
            "eps": eps,
            "equity": equity,
            "share_capital": share_cap_by_date.get(day),
        })
    rows.sort(key=lambda item: item["date"], reverse=True)
    return rows


def _valuation_shares(row: dict) -> float | None:
    """Share count for per-share ratios.

    ``ni / rounded_eps`` is noisy (0.17 rounding moves shares by >1%).
    Prefer balance-sheet paid-in capital (par value 1 yuan) when it is close
    to the EPS-implied share count, otherwise keep the legacy fallback.
    """
    implied = row["ni"] / row["eps"] if row.get("eps") else None
    share_cap = _valuation_float(row.get("share_capital"))
    if share_cap and share_cap > 0:
        if implied is None or 0.5 * implied <= share_cap <= 2 * implied:
            return share_cap
    return implied


def _ttm_net_profit(rows: list[dict]) -> tuple[float | None, str]:
    if not rows:
        return None, "empty"
    latest = rows[0]
    day = latest["date"]
    month = int(day[5:7])
    if month == 12:
        return latest["ni"], "annual"
    year = int(day[:4])
    annual = next(
        (r for r in rows if r["date"][:4] == str(year - 1) and r["date"][5:7] == "12"),
        None,
    )
    same = next(
        (
            r
            for r in rows
            if r["date"][:4] == str(year - 1)
            and r["date"][5:7] == day[5:7]
        ),
        None,
    )
    if annual is None or same is None:
        return None, "missing_prior_period"
    return annual["ni"] + latest["ni"] - same["ni"], "ttm"


def _render_sina_valuation(
    code: str,
    curr_date: str,
    raw_close: float,
    raw_date: str,
    raw_bars: list[dict],
) -> str | None:
    rows = _sina_valuation_rows(code, curr_date)
    if not rows:
        return None
    latest = rows[0]
    shares = _valuation_shares(latest)
    if not shares or shares <= 0:
        return None
    ttm_ni, method = _ttm_net_profit(rows)
    ttm_eps = ttm_ni / shares if ttm_ni and ttm_ni > 0 else None
    bps = latest["equity"] / shares if shares else None
    pe = raw_close / ttm_eps if ttm_eps and ttm_eps > 0 else None
    pb = raw_close / bps if bps and bps > 0 else None
    annual_pe = None
    annual_eps = None
    if ttm_eps is None:
        annual = next((r for r in rows if r["date"][5:7] == "12"), None)
        if annual and annual["eps"] > 0:
            annual_eps = annual["ni"] / shares
            annual_pe = raw_close / annual_eps
    if ttm_ni is not None and ttm_ni <= 0:
        pe_reason = "亏损/负净利，PE 不适用"
    elif ttm_eps is None:
        pe_reason = f"TTM 净利不可用（{method}）"
    else:
        pe_reason = ""

    lines = [
        f"# 历史估值 {code} | 分析日 {str(curr_date)[:10]}",
        f"# 未复权收盘: {raw_close:.2f} ({raw_date}) | 最新可见报告期: {latest['date']}",
        "# 口径: PE(TTM)=未复权价/TTM EPS；PB=未复权价/最新BPS；"
        "财报按新浪实际公布/入库时间截断",
        "",
        "## 当前估值",
        f"- PE(TTM): {_fmt_num(pe)}"
        + (f"（{pe_reason}）" if pe_reason else ""),
        f"- PB: {_fmt_num(pb)}",
        f"- TTM EPS: {_fmt_num(ttm_eps)} | 最新 BPS: {_fmt_num(bps)}",
        f"- 方法: {method}",
    ]
    if annual_pe is not None:
        lines.append(
            f"- PE(最近年报): {_fmt_num(annual_pe)}"
            f"（TTM 不可用，使用最近年报 EPS {_fmt_num(annual_eps)}；"
            "这是降级锚，不是 TTM）"
        )
    lines.extend(
        [
            "",
            "## 近几期估值（期末未复权收盘）",
            "| 期间 | 期末收盘 | EPS(累计) | BPS | PE(TTM) | PB |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    raw_by_date = {
        str(bar.get("date"))[:10]: float(bar["close"])
        for bar in raw_bars
        if bar.get("close") is not None
    }
    for index, row in enumerate(rows[:6]):
        dates = [d for d in raw_by_date if d <= row["date"]]
        if not dates:
            continue
        period_close = raw_by_date[max(dates)]
        period_ttm, _ = _ttm_net_profit(rows[index:])
        period_shares = _valuation_shares(row)
        if not period_shares or period_shares <= 0:
            continue
        period_eps = (
            period_ttm / period_shares
            if period_ttm and period_ttm > 0
            else None
        )
        period_bps = row["equity"] / period_shares
        period_pe = (
            period_close / period_eps
            if period_eps and period_eps > 0
            else None
        )
        period_pb = (
            period_close / period_bps
            if period_bps and period_bps > 0
            else None
        )
        lines.append(
            f"| {row['date']} | {period_close:.2f} | "
            f"{_fmt_num(row['eps'])} | {_fmt_num(period_bps)} | "
            f"{_fmt_num(period_pe)} | {_fmt_num(period_pb)} |"
        )
    lines.extend(
        [
            "",
            "注意：未复权价仅用于 PE/PB；收益/形态/指标仍必须用 qfq。"
            "TTM 不可用时 PE 显示 N/A，不要用单季 EPS 年化冒充 TTM。",
        ]
    )
    return "\n".join(lines)


@tool("get_historical_valuation")
def get_historical_valuation(
    code: str,
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；必须传当前分析日期，只用该日已披露财报和当日未复权收盘价",
    ],
) -> str:
    """Point-in-time PE(TTM) / PB from published financials and raw close.

    ``get_fundamentals`` is a current snapshot and is omitted for historical
    dates.  This tool reconstructs the valuation anchor from:
    - unadjusted (bfq) close on ``curr_date`` — valuation must not use qfq;
    - the latest financial report published before ``curr_date``;
    - TTM EPS = prior annual EPS + current cumulative EPS - prior same-period EPS.

    It also shows the last few report periods at their period-end raw close so
    the model can see whether the current multiple is high or low.  Raw prices
    are used **only** for valuation; returns/patterns must keep using qfq.
    """
    if not (curr_date or "").strip():
        return "[历史估值] 缺少 curr_date：请传当前分析日期（yyyy-mm-dd）。"
    if _parse_ymd(curr_date) is None:
        return f"[历史估值] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd。"
    code = str(code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return f"[历史估值] 需要 6 位 A 股代码，收到 {code!r}。"

    raw = _raw_close_as_of(code, curr_date)
    if raw is None:
        return (
            f"[历史估值] {code}: 无法取得 {curr_date} 的未复权收盘价"
            "（playwright fqt=0 失败或该日早于可用窗口）；"
            "不要用当前快照或前复权价替代 PE/PB。"
        )
    raw_close, raw_date, raw_bars = raw

    # Prefer Sina's actual publication dates: F10 quarterly data filters by the
    # statutory deadline, so an H1 report published on 08-15 is invisible until
    # 08-31 and the valuation would lag by one quarter.
    sina_text = _render_sina_valuation(
        code, curr_date, raw_close, raw_date, raw_bars
    )
    if sina_text:
        return sina_text

    try:
        result = _get_client().financial_quarterly(code)
    except Exception as exc:  # noqa: BLE001 - tool must fail readable
        return f"[历史估值] {code}: 季频财务获取异常: {exc}"
    if not result.get("success"):
        return f"[历史估值] {code}: 季频财务不可用: {result.get('error', '')}"

    data = _filter_quarterly_as_of(result.get("data", []), curr_date)
    if not data:
        return (
            f"[历史估值] {code}: 分析日 {curr_date} 及之前没有已披露的财务数据"
            "（按法定披露截止日保守过滤）。"
        )
    by_period = {str(entry.get("period")): entry for entry in data}
    latest = data[0]
    latest_period = str(latest.get("period") or "N/A")
    eps_ttm, method = _ttm_eps(by_period, latest)
    bps = _valuation_float(latest.get("BPS"))

    pe = raw_close / eps_ttm if eps_ttm and eps_ttm > 0 else None
    pb = raw_close / bps if bps and bps > 0 else None
    annual_eps = None
    annual_pe = None
    if eps_ttm is None:
        match = re.match(r"(\d{4})Q([1-4])", latest_period)
        if match:
            year = int(match.group(1))
            annual_entry = by_period.get(f"{year - 1}Q4") or by_period.get(
                f"{year - 2}Q4"
            )
            annual_eps = _valuation_float((annual_entry or {}).get("EPS"))
            if annual_eps and annual_eps > 0:
                annual_pe = raw_close / annual_eps
    if eps_ttm is not None and eps_ttm <= 0:
        pe_reason = "亏损/负 EPS，PE 不适用"
    elif eps_ttm is None:
        pe_reason = f"TTM EPS 不可用（{method}）"
    else:
        pe_reason = ""

    lines = [
        f"# 历史估值 {code} | 分析日 {str(curr_date)[:10]}",
        f"# 未复权收盘: {raw_close:.2f} ({raw_date}) | 最新可见报告期: {latest_period}",
        "# 口径: PE(TTM)=未复权价/TTM EPS；PB=未复权价/最新BPS；"
        "财报按法定披露截止日截断",
        "",
        "## 当前估值",
        f"- PE(TTM): {_fmt_num(pe)}"
        + (f"（{pe_reason}）" if pe_reason else ""),
        f"- PB: {_fmt_num(pb)}",
        f"- TTM EPS: {_fmt_num(eps_ttm)} | 最新 BPS: {_fmt_num(bps)}",
        f"- 方法: {method}",
    ]
    if annual_pe is not None:
        lines.append(
            f"- PE(最近年报): {_fmt_num(annual_pe)}"
            f"（TTM 不可用，使用 {latest_period[:4]} 年之前最近年报 EPS "
            f"{_fmt_num(annual_eps)}；这是降级锚，不是 TTM）"
        )
    lines.extend(
        [
            "",
            "## 近几期估值（期末未复权收盘）",
            "| 期间 | 期末收盘 | EPS(累计) | BPS | PE(TTM) | PB |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )

    raw_by_date = {
        str(bar.get("date"))[:10]: float(bar["close"])
        for bar in raw_bars
        if bar.get("close") is not None
    }
    for entry in data[:6]:
        period = str(entry.get("period") or "")
        end = _period_end(period)
        if not end:
            continue
        dates = [d for d in raw_by_date if d <= end]
        if not dates:
            continue
        period_close = raw_by_date[max(dates)]
        period_eps, _ = _ttm_eps(by_period, entry)
        period_bps = _valuation_float(entry.get("BPS"))
        period_pe = (
            period_close / period_eps
            if period_eps and period_eps > 0
            else None
        )
        period_pb = (
            period_close / period_bps
            if period_bps and period_bps > 0
            else None
        )
        lines.append(
            f"| {period} | {period_close:.2f} | "
            f"{_fmt_num(entry.get('EPS'))} | {_fmt_num(period_bps)} | "
            f"{_fmt_num(period_pe)} | {_fmt_num(period_pb)} |"
        )

    lines.extend(
        [
            "",
            "注意：未复权价仅用于 PE/PB；收益/形态/指标仍必须用 qfq。"
            "TTM 不可用时 PE 显示 N/A，不要用单季 EPS 年化冒充 TTM。",
        ]
    )
    return "\n".join(lines)


def _sina_valuation_snapshot(code: str, curr_date: str) -> dict | None:
    """PE/PB for one code at ``curr_date`` from raw close + Sina financials."""
    raw = _raw_close_as_of(code, curr_date)
    if raw is None:
        return None
    raw_close, raw_date, _ = raw
    rows = _sina_valuation_rows(code, curr_date)
    if not rows:
        return None
    latest = rows[0]
    shares = _valuation_shares(latest)
    if not shares or shares <= 0:
        return None
    ttm_ni, method = _ttm_net_profit(rows)
    ttm_eps = ttm_ni / shares if ttm_ni and ttm_ni > 0 else None
    bps = latest["equity"] / shares
    return {
        "code": code,
        "raw_close": raw_close,
        "raw_date": raw_date,
        "latest_period": latest["date"],
        "pe": raw_close / ttm_eps if ttm_eps else None,
        "pb": raw_close / bps if bps and bps > 0 else None,
        "ttm_eps": ttm_eps,
        "bps": bps,
        "method": method,
    }


def _peer_rank(peer: dict) -> int:
    match = re.search(r"\d+", str(peer.get("排名") or ""))
    return int(match.group()) if match else 999


def _peer_sort_key(peer: dict):
    rank = _peer_rank(peer)
    if rank != 999:
        return (0, rank, 0.0)
    try:
        eps = float(
            str(peer.get("每股收益(元)") or peer.get("每股收益") or "").replace(",", "")
        )
    except (TypeError, ValueError):
        eps = float("-inf")
    return (1, 0, -eps)


def _industry_valuation_text(
    code: str, curr_date: str, max_peers: int
) -> str:
    loaded = _load_industry_peers(code)
    if loaded is None:
        return f"[行业估值] {code}: F10 行业画像无法获取，不能计算行业 PE/PB。"
    industry, rank, peers = loaded
    sorted_peers = sorted(
        [p for p in peers if str(p.get("name")) != code],
        key=_peer_sort_key,
    )
    peer_rows = sorted_peers[: max(1, min(8, int(max_peers)))]

    target = _sina_valuation_snapshot(code, curr_date)
    if target is None:
        return (
            f"[行业估值] {code}: 目标公司 {curr_date} 的 PE/PB 无法获取"
            "（未复权价或已披露财报缺失）；不要用当前快照替代。"
        )

    snapshots = []
    for peer in peer_rows:
        peer_code = str(peer.get("name") or "")
        snap = _sina_valuation_snapshot(peer_code, curr_date)
        if snap is None:
            snapshots.append(
                {
                    "code": peer_code,
                    "name": str(peer.get("股票简称") or ""),
                    "pe": None,
                    "pb": None,
                    "latest_period": "",
                }
            )
        else:
            snap["name"] = str(peer.get("股票简称") or "")
            snapshots.append(snap)

    pe_values = [s["pe"] for s in snapshots if s.get("pe") is not None]
    pb_values = [s["pb"] for s in snapshots if s.get("pb") is not None]
    median_pe = statistics.median(pe_values) if pe_values else None
    median_pb = statistics.median(pb_values) if pb_values else None

    def _premium(value: float | None, median: float | None) -> str:
        if value is None or median is None or median == 0:
            return "N/A"
        return f"{(value / median - 1.0):+.2%}"

    def _percentile(value: float | None, peers_values: list[float]) -> str:
        if value is None or not peers_values:
            return "N/A"
        sample = peers_values + [value]
        pct = sum(1 for item in sample if item <= value) / len(sample)
        return f"{pct:.0%} (n={len(sample)})"

    depth = len([p for p in re.split(r"\s*(?:--|—|–|->|＞|>|/)\s*", industry) if p.strip()])
    lines = [
        f"# 行业估值 {code} | 分析日 {str(curr_date)[:10]}",
        f"# 行业: {industry}（{depth} 级行业，共 {len(sorted_peers) + 1} 家，含目标） | 公司排名: {rank}",
        "# 口径: 同一分析日未复权收盘 + 新浪实际公布财报；"
        "PE(TTM)/PB；行业分类/同行列表为当前 F10，不是历史成分",
        "",
        f"目标: {code} {str(target.get('name') or '')}".strip(),
        f"- PE(TTM): {_fmt_num(target.get('pe'))} | "
        f"PB: {_fmt_num(target.get('pb'))} | "
        f"最新报告期: {target.get('latest_period') or 'N/A'}",
        "",
        f"同行 (从 {len(sorted_peers)} 家同行业公司中选出 {len(peer_rows)} 家，"
        f"{len(pe_values)} 家有 PE / {len(pb_values)} 家有 PB):",
        "| 代码 | 名称 | PE(TTM) | PB | 最新报告期 |",
        "|---|---|---:|---:|---|",
    ]
    for snap in snapshots:
        lines.append(
            f"| {snap['code']} | {snap.get('name') or ''} | "
            f"{_fmt_num(snap.get('pe'))} | {_fmt_num(snap.get('pb'))} | "
            f"{snap.get('latest_period') or 'N/A'} |"
        )

    lines.extend(
        [
            "",
            f"行业 median: PE {_fmt_num(median_pe)} (n={len(pe_values)}) | "
            f"PB {_fmt_num(median_pb)} (n={len(pb_values)})",
            f"目标 vs median: PE {_premium(target.get('pe'), median_pe)} | "
            f"PB {_premium(target.get('pb'), median_pb)}",
            f"目标分位（含目标，越高越贵）: "
            f"PE {_percentile(target.get('pe'), pe_values)} | "
            f"PB {_percentile(target.get('pb'), pb_values)}",
            "",
            "说明：PE(TTM) 不可用显示 N/A；同行少于 3 家时中位数/分位仅供参考。"
            "行业分类和同行列表来自当前 F10，不是历史成分，因此这是近似行业分位。",
        ]
    )
    return "\n".join(lines)


@tool("get_industry_valuation")
def get_industry_valuation(
    code: str,
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；必须传当前分析日期，用同日未复权价和已披露财报",
    ],
    max_peers: Annotated[int, "同行数量，默认 5，最多 8"] = 5,
) -> str:
    """同行业同日 PE(TTM)/PB 中位数与目标分位。

    用 ``get_industry_profile`` 的 F10 同行代码，对每家复用
    ``get_historical_valuation`` 的未复权价 + 新浪实际公布财报逻辑。
    行业分类/同行列表是当前 F10 口径，不是历史成分；结果标注为近似行业分位。
    """
    if _parse_ymd(curr_date) is None:
        return f"[行业估值] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd。"
    code = str(code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return f"[行业估值] 需要 6 位 A 股代码，收到 {code!r}。"
    try:
        peers_count = max(1, min(8, int(max_peers)))
    except (TypeError, ValueError):
        peers_count = 5
    historical = str(curr_date)[:10] < date.today().isoformat()
    ttl = 86_400 if historical else 3_600
    return cached_text(
        "industry_valuation",
        {"code": code, "date": str(curr_date)[:10], "max_peers": peers_count},
        ttl,
        lambda: _industry_valuation_text(code, curr_date, peers_count),
    )


def _f10_period_end(value: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if match:
        try:
            return date(
                int(match.group(1)), int(match.group(2)), int(match.group(3))
            ).isoformat()
        except ValueError:
            return None
    # Annual views label columns with a bare year, e.g. 2025.  Restrict to a
    # plausible range so chart axis numbers such as 1500/1058 are not treated
    # as report periods.
    year_match = re.fullmatch(r"(\d{4})", text)
    if year_match:
        year = int(year_match.group(1))
        if 1990 <= year <= date.today().year + 5:
            return date(year, 12, 31).isoformat()
        return None
    return _period_end(text)


def _f10_value_present(value) -> bool:
    text = str(value or "").strip()
    return bool(text) and text not in {"--", "-", "暂无", "N/A", "—", "/"}


def _f10_value_parts(value) -> tuple[float | None, str]:
    """Parse Chinese units such as 1.57万亿 / 248.47亿 / -27.26%."""
    text = str(value or "").strip().replace(",", "")
    match = re.match(r"^([-+]?\d+(?:\.\d+)?)\s*(万亿|亿|万|元|%)?$", text)
    if not match:
        return None, ""
    number = float(match.group(1))
    unit = match.group(2) or ""
    multiplier = {"万亿": 1e12, "亿": 1e8, "万": 1e4, "元": 1.0, "%": 1.0}
    return number * multiplier.get(unit, 1.0), unit


def _f10_amount_base_label(label: str) -> str:
    """Return the base name for a currency amount row such as 营业收入(元)."""
    text = str(label or "").strip()
    match = re.match(
        r"^(.+?)[（(](?:元|万元|亿元|百万元|千元)[）)]$", text
    )
    if not match:
        return ""
    base = match.group(1).strip()
    if any(token in base for token in ("同比增长率", "同比", "环比", "增长率", "占比")):
        return ""
    return base


def _f10_dated_rows(metric: dict) -> list[tuple[str, str, float | None, str, str]]:
    """Return ``(end_date, period, value, raw, unit)`` sorted chronologically."""
    rows: list[tuple[str, str, float | None, str, str]] = []
    for period, raw in (metric.get("values") or {}).items():
        end = _f10_period_end(period)
        if end is None:
            continue
        value, unit = _f10_value_parts(raw)
        rows.append((end, str(period), value, str(raw), unit))
    rows.sort(key=lambda item: (item[0], item[1]))
    return rows


def _f10_recent_rows(metric: dict, limit: int = 8) -> list[tuple[str, str, float | None, str, str]]:
    """Rows most relevant to the tool's newest-first 8-period display."""
    rows = _f10_dated_rows(metric)
    return rows[-max(1, limit):]


def _f10_period_matches(period_text: str, target_iso: str) -> bool:
    if not target_iso:
        return True
    text = str(period_text or "").strip()
    return text == target_iso or _f10_period_end(text) == target_iso


def _f10_same_year_consecutive(prev_end: str, end: str) -> bool:
    """True for cumulative quarter progression within one fiscal year.

    Q4 (annual) -> next Q1 resets the cumulative series; comparing those two
    rows would flag normal seasonality, so cross-year pairs are excluded.
    """
    try:
        prev = date.fromisoformat(prev_end)
        current = date.fromisoformat(end)
    except ValueError:
        return False
    return (
        prev.year == current.year
        and prev.month in (3, 6, 9, 12)
        and current.month == prev.month + 3
    )


def _f10_prev_year_end(end: str) -> str:
    try:
        current = date.fromisoformat(end)
        return date(current.year - 1, current.month, current.day).isoformat()
    except ValueError:
        return ""


def _f10_find_growth_metric(metrics: list[dict], metric: dict, base: str):
    label = str(metric.get("label") or "")
    for candidate in metrics or []:
        candidate_label = str(candidate.get("label") or "")
        if candidate is metric or candidate_label == label:
            continue
        if base not in candidate_label:
            continue
        if "同比增长率" not in candidate_label and "同比" not in candidate_label:
            continue
        if (
            metric.get("page") and candidate.get("page")
            and candidate.get("page") != metric.get("page")
        ):
            continue
        if (
            metric.get("tab") and candidate.get("tab")
            and candidate.get("tab") != metric.get("tab")
        ):
            continue
        return candidate
    return None


def _f10_add_flag(
    flags: dict[tuple[str, str], str],
    key: tuple[str, str],
    reason: str,
) -> None:
    existing = flags.get(key)
    if not existing:
        flags[key] = reason
    elif reason not in existing:
        flags[key] = (existing + "；" + reason)[:500]


_F10_IDENTITY_ALIASES = {
    "营业税金及附加": "税金及附加",
    "归属于母公司所有者的净利润": "归母净利润",
    "归属于母公司股东的净利润": "归母净利润",
    "归属于母公司所有者的综合收益总额": "归母综合收益",
    "归属于母公司股东的综合收益总额": "归母综合收益",
    "归属于少数股东的综合收益总额": "少数股东综合收益",
    "少数股东综合收益总额": "少数股东综合收益",
    "汇率变动对现金及现金等价物的影响": "汇率影响",
    "现金及现金等价物净增加额": "现金净增加额",
    "期末现金及现金等价物余额": "期末现金余额",
    "期初现金及现金等价物余额": "期初现金余额",
    "经营活动产生的现金流量净额": "经营净额",
    "投资活动产生的现金流量净额": "投资净额",
    "筹资活动产生的现金流量净额": "筹资净额",
    "经营活动现金流入小计": "经营流入",
    "经营活动现金流出小计": "经营流出",
    "投资活动现金流入小计": "投资流入",
    "投资活动现金流出小计": "投资流出",
    "筹资活动现金流入小计": "筹资流入",
    "筹资活动现金流出小计": "筹资流出",
    "所有者权益(或股东权益)合计": "所有者权益合计",
    "股东权益合计": "所有者权益合计",
    "资产合计": "资产总计",
    "总资产": "资产总计",
    "总负债": "负债合计",
    "归属于母公司所有者权益(或股东权益)合计": "归母权益",
    "归属于母公司所有者权益合计": "归母权益",
    "归属于母公司股东权益合计": "归母权益",
}

# (canonical key, multiplier, required).  Optional components are treated as
# zero when F10 omits the row/period (e.g. no non-operating income), while
# required anchors prevent checking identities with missing core statements.
_F10_ACCOUNTING_IDENTITIES = (
    {
        "message": "F10 财务恒等式矛盾，请核对原文（利润总额应≈营业利润+营业外收入-营业外支出）",
        "target": "利润总额",
        "terms": (
            ("营业利润", 1.0, True),
            ("营业外收入", 1.0, False),
            ("营业外支出", -1.0, False),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（净利润应≈利润总额-所得税费用）",
        "target": "净利润",
        "terms": (
            ("利润总额", 1.0, True),
            ("所得税费用", -1.0, False),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（归母净利润应≈净利润-少数股东损益）",
        "target": "归母净利润",
        "terms": (
            ("净利润", 1.0, True),
            ("少数股东损益", -1.0, False),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（综合收益总额应≈归母综合收益+少数股东综合收益）",
        "target": "综合收益总额",
        "terms": (
            ("归母综合收益", 1.0, True),
            ("少数股东综合收益", 1.0, False),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（营业总收入应≈营业收入）",
        "target": "营业总收入",
        "terms": (("营业收入", 1.0, True),),
    },
    {
        "message": (
            "F10 财务恒等式矛盾，请核对原文"
            "（营业总成本应≈营业成本+税金及附加+销售/管理/研发/财务费用+减值损失）"
        ),
        "target": "营业总成本",
        "terms": (
            ("营业成本", 1.0, True),
            ("税金及附加", 1.0, False),
            ("销售费用", 1.0, False),
            ("管理费用", 1.0, False),
            ("研发费用", 1.0, False),
            ("财务费用", 1.0, False),
            ("资产减值损失", 1.0, False),
            ("信用减值损失", 1.0, False),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（经营净额应≈经营活动现金流入-流出）",
        "target": "经营净额",
        "terms": (("经营流入", 1.0, True), ("经营流出", -1.0, True)),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（投资净额应≈投资活动现金流入-流出）",
        "target": "投资净额",
        "terms": (("投资流入", 1.0, True), ("投资流出", -1.0, True)),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（筹资净额应≈筹资活动现金流入-流出）",
        "target": "筹资净额",
        "terms": (("筹资流入", 1.0, True), ("筹资流出", -1.0, True)),
    },
    {
        "message": (
            "F10 财务恒等式矛盾，请核对原文"
            "（现金净增加额应≈经营净额+投资净额+筹资净额+汇率影响）"
        ),
        "target": "现金净增加额",
        "terms": (
            ("经营净额", 1.0, True),
            ("投资净额", 1.0, True),
            ("筹资净额", 1.0, True),
            ("汇率影响", 1.0, False),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（期末现金余额应≈期初现金余额+现金净增加额）",
        "target": "期末现金余额",
        "terms": (
            ("期初现金余额", 1.0, True),
            ("现金净增加额", 1.0, True),
        ),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（资产总计应≈负债合计+所有者权益合计）",
        "target": "资产总计",
        "terms": (("负债合计", 1.0, True), ("所有者权益合计", 1.0, True)),
    },
    {
        "message": "F10 财务恒等式矛盾，请核对原文（所有者权益合计应≈归母权益+少数股东权益）",
        "target": "所有者权益合计",
        "terms": (("归母权益", 1.0, True), ("少数股东权益", 1.0, False)),
    },
)


def _f10_identity_key(label: str) -> str:
    """Normalize F10 statement labels (remove numbering/sign prefixes)."""
    base = _f10_amount_base_label(label) or str(label or "")
    text = re.sub(r"^[\*＊\s]+", "", base)
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"^[一二三四五六七八九十]+、\s*", "", text)
    text = re.sub(r"^[（(][一二三四五六七八九十\d]+[）)]\s*", "", text)
    text = re.sub(r"^(?:其中|加|减)\s*[:：]\s*", "", text)
    text = re.sub(r"\s+|[:：]", "", text)
    return _F10_IDENTITY_ALIASES.get(text, text)


def _f10_company_profile(metrics: list[dict]) -> str:
    """Classify broad accounting profile from available metric labels."""
    joined = " ".join(str(metric.get("label") or "") for metric in metrics or [])
    if any(
        token in joined
        for token in (
            "内含价值", "新业务价值", "已赚保费", "保险业务收入",
            "偿付能力充足率", "退保率",
        )
    ):
        return "insurer"
    if any(
        token in joined
        for token in (
            "不良贷款率", "拨备覆盖率", "核心一级资本充足率",
            "一级资本充足率", "发放贷款及垫款", "吸收存款", "利息净收入",
        )
    ):
        return "bank"
    if any(
        token in joined
        for token in (
            "代理买卖证券业务", "证券承销业务", "受托客户资产管理",
            "融资融券业务", "两融业务",
        )
    ):
        return "securities"
    return "general"


def _f10_identity_flags(
    metrics: list[dict],
    flags: dict[tuple[str, str], str],
    *,
    limit: int = 8,
    profile: str = "general",
) -> None:
    """Check accounting identities for periods where every component is present.

    An absent metric (or a period whose value is ``--``) is skipped rather
    than treated as zero; only an explicit numeric zero counts as zero.
    """
    labels_by_key: dict[str, set[str]] = {}
    values_by_key: dict[str, dict[str, tuple[float, str]]] = {}
    for metric in metrics or []:
        label = str(metric.get("label") or "")
        key = _f10_identity_key(label)
        rows = [
            row for row in _f10_recent_rows(metric, limit)
            if row[2] is not None
        ]
        if not rows:
            continue
        labels_by_key.setdefault(key, set()).add(label)
        bucket = values_by_key.setdefault(key, {})
        for _end, period, value, raw, _unit in rows:
            bucket.setdefault(period, (float(value), raw))

    for rule in _F10_ACCOUNTING_IDENTITIES:
        target_key = str(rule["target"])
        if profile in ("bank", "insurer", "securities") and target_key in (
            "营业总成本",
        ):
            # Financial statements use industry-specific operating cost lines;
            # do not apply the industrial-company cost identity.
            continue
        target_values = values_by_key.get(target_key)
        if not target_values:
            continue
        target_labels = labels_by_key.get(target_key) or set()
        component_maps: list[tuple[str, float, dict[str, tuple[float, str]]]] = []
        missing_component = False
        for component_key, multiplier, _required in rule["terms"]:
            component_values = values_by_key.get(component_key)
            if not component_values:
                missing_component = True
                break
            component_maps.append((component_key, float(multiplier), component_values))
        if missing_component:
            continue
        for period, (target_value, target_raw) in target_values.items():
            expected = 0.0
            components: list[str] = []
            skip_period = False
            for component_key, multiplier, component_values in component_maps:
                row = component_values.get(period)
                if row is None:
                    skip_period = True
                    break
                value, raw = row
                expected += multiplier * value
                components.append(f"{component_key} {raw}")
            if skip_period:
                continue
            diff = target_value - expected
            tolerance = max(0.2e8, abs(expected) * 0.005)
            if abs(diff) <= tolerance:
                continue
            reason = (
                f"{rule['message']}（{period}: 披露 {target_raw}，"
                f"分项计算 {expected / 1e8:.2f}亿，差异 {diff / 1e8:+.2f}亿；"
                "不得直接作为事实引用）"
            )
            for label in target_labels:
                _f10_add_flag(flags, (label, period), reason)


def _f10_anomaly_marker(reason: str) -> str:
    """Classify hard contradictions as 数据异常 and softer flags as 数据可疑."""
    hard_tokens = (
        "F10 口径矛盾",
        "F10 跨表口径矛盾",
        "F10 跨表同名指标冲突",
        "F10 单位口径矛盾",
        "F10 财务恒等式矛盾",
    )
    return "数据异常" if any(token in reason for token in hard_tokens) else "数据可疑"


def _f10_total_revenue_map(
    metrics: list[dict],
    *,
    limit: int = 8,
) -> dict[str, dict]:
    """Per-period company total revenue from F10 finance/operate rows."""
    totals: dict[str, dict] = {}
    for metric in metrics or []:
        label = str(metric.get("label") or "")
        base = _f10_amount_base_label(label)
        if base not in ("营业总收入", "总营业收入", "营业收入"):
            continue
        priority = 2 if base in ("营业总收入", "总营业收入") else 1
        for end, period, value, raw, _unit in _f10_recent_rows(metric, limit):
            if value is None or value <= 0:
                continue
            existing = totals.get(period)
            if existing is None or priority > existing["priority"]:
                totals[period] = {
                    "value": float(value),
                    "raw": raw,
                    "label": label,
                    "priority": priority,
                    "page": str(metric.get("page") or ""),
                }
    return totals


_F10_FINANCIAL_RATIO_KEYS = (
    "不良贷款率",
    "拨备覆盖率",
    "资本充足率",
    "一级资本充足率",
    "核心一级资本充足率",
    "综合偿付能力充足率",
    "核心偿付能力充足率",
    "流动性覆盖率",
    "净稳定资金率",
)


def _f10_anomaly_flags(
    metrics: list[dict],
    *,
    max_periods: int = 8,
    profile: str | None = None,
) -> dict[tuple[str, str], str]:
    """Detect F10 data contradictions across periods, rows and pages.

    Guards:
    1. Same-year adjacent cumulative periods (Q1 -> H1 -> 9M -> annual):
       >=5x / <=0.2x with a modest companion growth rate, or >=10x / <=0.1x
       extreme revenue jump without a growth-rate row.
    2. YoY arithmetic: disclosed 同比增长率 vs same-period prior-year values.
    3. Segment/business-line revenue > company total revenue for same period.
    4. Same metric label with conflicting values across F10 pages.
    5. Accounting statement identities (income/cash flow/balance sheet).
    6. Currency vs percentage unit conflicts and impossible ratio bounds,
       with financial-company profiles skipping inapplicable margin rules.
    """
    flags: dict[tuple[str, str], str] = {}
    metrics = list(metrics or [])
    detected_profile = profile or _f10_company_profile(metrics)
    max_periods = max(1, int(max_periods or 8))

    for metric in metrics:
        label = str(metric.get("label") or "")
        base = _f10_amount_base_label(label)
        if not base:
            continue
        positive = [
            row
            for row in _f10_recent_rows(metric, max_periods)
            if row[2] is not None and row[2] > 0
        ]
        if not positive:
            continue
        by_end = {row[0]: row for row in positive}
        growth_metric = _f10_find_growth_metric(metrics, metric, base)
        modest_rates: list[float] = []
        if growth_metric is not None:
            for raw_rate in (growth_metric.get("values") or {}).values():
                rate, _unit = _f10_value_parts(raw_rate)
                if rate is not None and abs(rate) < 100:
                    modest_rates.append(float(rate))

        # 1) Adjacent cumulative-quarter jumps.
        for idx in range(1, len(positive)):
            prev_end, prev_period, prev_value, prev_raw, _ = positive[idx - 1]
            end, period, value, raw, _ = positive[idx]
            if not _f10_same_year_consecutive(prev_end, end):
                continue
            ratio = float(value) / float(prev_value)
            if not (ratio >= 5.0 or ratio <= 0.2):
                continue
            if growth_metric is not None and modest_rates:
                reason = (
                    f"F10 口径矛盾，请核对原文（{prev_period} 为 {prev_raw}，"
                    f"{period} 为 {raw}，相邻期相差 {ratio:.1f} 倍；"
                    f"同口径同比增速披露 {modest_rates[0]:.2f}%，不得直接作为事实引用）"
                )
                _f10_add_flag(flags, (label, period), reason)
            elif (
                (ratio >= 10.0 or ratio <= 0.1)
                and float(prev_value) >= 1e8
                and float(value) >= 1e8
                and (
                    "营业收入" in base
                    or "营业总收入" in base
                    or "营收" in base
                )
            ):
                # No-companion fallback is limited to cumulative revenue
                # lines; cash-flow/investing/expense lines are naturally lumpy
                # between quarters and would create false positives.
                reason = (
                    f"F10 相邻期异常跳变，请核对原文（{prev_period} 为 {prev_raw}，"
                    f"{period} 为 {raw}，相差 {ratio:.1f} 倍；无同口径同比对照，"
                    "不得直接作为事实引用）"
                )
                _f10_add_flag(flags, (label, period), reason)

        # 2) Recompute disclosed YoY growth against prior-year same period.
        if growth_metric is not None:
            growth_by_end = {
                row[0]: row
                for row in _f10_recent_rows(growth_metric, max_periods)
                if row[2] is not None
            }
            for end, period, value, raw, _ in positive:
                prev_end = _f10_prev_year_end(end)
                prev = by_end.get(prev_end)
                growth_row = growth_by_end.get(end)
                if prev is None or growth_row is None:
                    continue
                if prev[2] is None or prev[2] <= 0:
                    continue
                expected = (float(value) / float(prev[2]) - 1.0) * 100.0
                disclosed = float(growth_row[2])
                tolerance = max(10.0, abs(expected) * 0.25)
                if abs(disclosed - expected) > tolerance:
                    reason = (
                        f"F10 同比口径矛盾，请核对原文（{period} 数值 {raw}，"
                        f"上年同期 {prev[3]}，复算同比约 {expected:+.2f}%，"
                        f"但披露 {growth_row[3]}；不得直接作为事实引用）"
                    )
                    _f10_add_flag(flags, (label, period), reason)

    # 3) Segment/business revenue cannot exceed company total revenue.
    total_revenue = _f10_total_revenue_map(metrics, limit=max_periods)
    if total_revenue:
        segment_tokens = ("业务", "分部", "产品", "主营", "板块")
        for metric in metrics:
            label = str(metric.get("label") or "")
            base = _f10_amount_base_label(label)
            if not base or base in ("营业总收入", "总营业收入", "营业收入"):
                continue
            if not any(token in base for token in segment_tokens):
                continue
            if "营业收入" not in base and "收入" not in base:
                continue
            for end, period, value, raw, _unit in _f10_recent_rows(metric, max_periods):
                if value is None or value <= 0:
                    continue
                total = total_revenue.get(period)
                if total is None or value <= total["value"] * 1.05:
                    continue
                reason = (
                    f"F10 跨表口径矛盾，请核对原文（{base} {raw} 超过公司"
                    f"{total['label']} {total['raw']}；分项收入不可能高于总营收，"
                    "不得直接作为事实引用）"
                )
                _f10_add_flag(flags, (label, period), reason)

    # 4) Same label with matching period but conflicting values across pages.
    duplicate_groups: dict[tuple[str, str], list[dict]] = {}
    for metric in metrics:
        label = str(metric.get("label") or "")
        if not _f10_amount_base_label(label):
            continue
        norm_label = re.sub(r"[\s:：]+", "", label)
        for end, period, value, raw, unit in _f10_recent_rows(metric, max_periods):
            if value is None or value <= 0:
                continue
            duplicate_groups.setdefault((norm_label, period), []).append(
                {
                    "label": label,
                    "page": str(metric.get("page") or ""),
                    "tab": str(metric.get("tab") or ""),
                    "raw": raw,
                    "value": float(value),
                }
            )
    for (_norm, period), entries in duplicate_groups.items():
        pages = {entry["page"] for entry in entries if entry["page"]}
        if len(pages) < 2:
            continue
        values = [entry["value"] for entry in entries]
        lo = min(values)
        hi = max(values)
        if lo <= 0 or hi / lo < 1.5:
            continue
        low_entry = next(entry for entry in entries if entry["value"] == lo)
        high_entry = next(entry for entry in entries if entry["value"] == hi)
        reason = (
            f"F10 跨表同名指标冲突，请核对原文（{period} 在同一标签下"
            f"{low_entry['page'] or low_entry['tab']} 为 {low_entry['raw']}，"
            f"{high_entry['page'] or high_entry['tab']} 为 {high_entry['raw']}，"
            f"相差 {hi / lo:.1f} 倍；不得直接作为事实引用）"
        )
        for entry in entries:
            _f10_add_flag(flags, (entry["label"], period), reason)

    # 5) Accounting statement identities (revenue/cost/profit/cash/equity).
    _f10_identity_flags(
        metrics,
        flags,
        limit=max_periods,
        profile=detected_profile,
    )

    # 6) Currency/percentage unit conflicts and impossible ratio bounds.
    for metric in metrics:
        label = str(metric.get("label") or "")
        amount_label = bool(
            re.search(r"[（(](?:元|万元|亿元|百万元|千元)[）)]$", label)
        )
        percent_label = bool(re.search(r"[（(]%[）)]$", label))
        non_empty_texts = [
            str(raw).strip().replace(",", "")
            for raw in (metric.get("values") or {}).values()
            if _f10_value_present(raw)
        ]
        percent_values = bool(non_empty_texts) and all(
            text.endswith("%") for text in non_empty_texts
        )
        for _end, period, value, raw, unit in _f10_recent_rows(metric, max_periods):
            if value is None:
                continue
            if amount_label and unit == "%":
                _f10_add_flag(
                    flags,
                    (label, period),
                    "F10 单位口径矛盾，请核对原文（标签为金额但数值为百分比）",
                )
                continue
            if percent_label and unit in ("元", "万", "亿", "万亿"):
                _f10_add_flag(
                    flags,
                    (label, period),
                    "F10 单位口径矛盾，请核对原文（标签为百分比但数值为金额）",
                )
                continue

        if detected_profile in ("bank", "insurer", "securities"):
            if any(token in label for token in _F10_FINANCIAL_RATIO_KEYS):
                if not (percent_label or percent_values):
                    continue
                for _end, period, value, raw, _unit in _f10_recent_rows(metric, max_periods):
                    if value is None:
                        continue
                    if float(value) < -0.5 or float(value) > 5000:
                        _f10_add_flag(
                            flags,
                            (label, period),
                            f"F10 金融指标比例异常，请核对原文（{raw}）",
                        )
                continue
            if any(token in label for token in ("毛利率", "净利率", "费用率")):
                continue
        if not (percent_label or percent_values) or any(
            token in label for token in ("同比", "环比", "增长率")
        ):
            continue
        for _end, period, value, raw, _unit in _f10_recent_rows(metric, max_periods):
            if value is None:
                continue
            value = float(value)
            reason = ""
            if any(token in label for token in ("占比", "比重", "市占率", "市场占有率")):
                if value > 100.5 or value < -0.5:
                    reason = (
                        f"F10 比例口径异常，请核对原文（{raw} 超出占比合理范围 "
                        "0%~100%）"
                    )
            elif "毛利率" in label:
                if value > 100.5 or value < -100.5:
                    reason = (
                        f"F10 比例口径异常，请核对原文（{raw} 超出毛利率合理范围 "
                        "-100%~100%）"
                    )
            elif "净利率" in label or "费用率" in label:
                if abs(value) > 300.0:
                    reason = (
                        f"F10 比例口径异常，请核对原文（{raw} 明显超出合理范围）"
                    )
            if reason:
                _f10_add_flag(flags, (label, period), reason)

    return flags


def _f10_display_unit(metric: dict, source_unit: str) -> str:
    """Return the unit to show after a scaled value, without guessing 元.

    For example "半导体分立器件销量(只)" scaled from 亿 must display 只,
    not 元.  If the metric has no explicit unit, keep the raw string only.
    """
    if source_unit == "%":
        return "%"
    label = f"{metric.get('label', '')} {metric.get('caption', '')}"
    match = re.search(r"[（(]([^()（）]{1,8})[）)]", label)
    if match:
        candidate = match.group(1).strip()
        if candidate and not re.search(
            r"\d{4}|报告期|累计|期末|同比|环比|最新公告", candidate
        ):
            return candidate
    if source_unit == "元":
        return "元"
    if any(
        key in label
        for key in (
            "金额", "收入", "利润", "市值", "现金", "资产", "负债",
            "费用", "成本", "薪酬", "毛利", "净利", "营收",
        )
    ):
        return "元"
    return ""


def _f10_pair_rows(rows: list[list[str]]) -> list[dict]:
    """Parse rows/cells shaped like ``label：value``.

    Company profile tables put several fields per row and sometimes one field
    per single-cell row.  The generic matrix parser ignores those, so collect
    them separately without turning long prose paragraphs into metrics.
    """
    skip_labels = {
        "注", "备注", "说明", "数据来源", "更新时间", "科目", "年度",
        "指标", "项目", "报告期", "日期",
    }
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        for cell in row:
            text = str(cell or "").strip()
            if not text:
                continue
            separator = "：" if "：" in text else (":" if ":" in text else "")
            if not separator:
                continue
            label, _, value = text.partition(separator)
            label = label.strip()
            value = value.strip()
            if re.search(r"[\u4e00-\u9fff]", label):
                label = re.sub(r"\s+", "", label)
            if (
                not label
                or len(label) > 24
                or not value
                or label in skip_labels
                or label in seen
            ):
                continue
            seen.add(label)
            out.append({"label": label, "values": {"": value[:500]}})
    return out


def _f10_merge_row_lists(primary: list[dict], extra: list[dict]) -> list[dict]:
    def has_value(row: dict) -> bool:
        return any(
            str(value or "").strip() for value in row.get("values", {}).values()
        )

    out: list[dict] = []
    index: dict[str, int] = {}
    for row in primary + extra:
        label = str(row.get("label") or "")
        if not label:
            continue
        if label in index:
            existing = out[index[label]]
            if not has_value(existing) and has_value(row):
                values = row.get("values") or {}
                # Keep the period key from the matrix row (event dates etc.)
                # while taking the value from the label：value cell.
                if existing.get("values") and "" in values:
                    value = values[""]
                    out[index[label]] = {
                        **row,
                        "values": {
                            period: value for period in existing["values"]
                        },
                    }
            continue
        index[label] = len(out)
        out.append(row)
    return out


def _f10_record_rows(rows: list[list[str]]) -> list[dict]:
    """Parse record tables such as 参控股公司 / 十大股东 / 高管名单.

    这些表的首行是列名（序号/名称/关系/比例...），每一行是一条记录，不是
    “指标名 + 多期数值”矩阵。把首列序号对应的名称作为 label，其余列作为
    字段，避免退化成“1 -> 中国长江电力股份有限公司”这种无意义指标。
    """
    if len(rows) < 2:
        return []
    header = [str(cell or "").strip() for cell in rows[0]]
    if len(header) < 3:
        return []
    if any(_f10_period_end(cell) for cell in header):
        return []
    if any("：" in cell or ":" in cell for cell in header):
        return []
    if header[0] in {"序号", "编号", "排名"}:
        key_index = 1
    elif "姓名" in header[0]:
        key_index = 0
    else:
        return []
    out: list[dict] = []
    for row in rows[1:]:
        if len(row) < 2:
            continue
        key = str(row[key_index] if key_index < len(row) else "").strip()
        if not key or _f10_period_end(key):
            continue
        fields: dict[str, str] = {}
        for index, name in enumerate(header):
            if index == key_index or not name:
                continue
            if index < len(row):
                value = str(row[index]).strip()
                if value and value not in {"--", "-", "未披露"}:
                    fields[name] = value
        if fields:
            out.append({"label": key, "values": fields})
    return out


def _f10_rows_from_table(rows: list[list[str]]) -> list[dict]:
    """Generic matrix parser: label column + period columns (or transpose)."""
    if not rows or len(rows) < 2:
        return []

    pair_rows = _f10_pair_rows(rows)
    record_rows = _f10_record_rows(rows)
    if record_rows:
        return _f10_merge_row_lists(record_rows, pair_rows)

    # Header orientation candidates.
    best_row = None
    best_periods: list[tuple[int, str]] = []
    for index in range(min(4, len(rows))):
        periods = [
            (cell_index, _f10_period_end(cell))
            for cell_index, cell in enumerate(rows[index])
            if _f10_period_end(cell)
        ]
        if len(periods) > len(best_periods):
            best_row = index
            best_periods = periods

    # Transposed orientation: the first column is the period.  Prefer it when
    # it has more period rows than the best header row has period columns.
    period_rows = [
        (index, _f10_period_end(row[0]))
        for index, row in enumerate(rows)
        if len(row) >= 2 and _f10_period_end(row[0])
    ]
    if len(period_rows) >= 2 and len(period_rows) > len(best_periods):
        header = rows[0]
        out: list[dict] = []
        for cell_index in range(1, len(header)):
            label = str(header[cell_index]).strip()
            if not label or _f10_period_end(label):
                continue
            values = {
                str(rows[row_index][0]).strip(): str(rows[row_index][cell_index]).strip()
                for row_index, _ in period_rows
                if cell_index < len(rows[row_index])
            }
            if values and any(_f10_value_present(v) for v in values.values()):
                out.append({"label": label, "values": values})
        return _f10_merge_row_lists(out, pair_rows)

    out = []
    if best_row is not None and best_periods:
        header = rows[best_row]
        period_indexes = [index for index, _ in best_periods]
        period_labels = [header[index] for index in period_indexes]
        label_index = 0
        if 0 in period_indexes:
            label_index = next(
                (
                    index
                    for index in range(len(header))
                    if index not in period_indexes
                ),
                0,
            )
        for row in rows[best_row + 1:]:
            if label_index >= len(row):
                continue
            label = str(row[label_index]).strip()
            if not label or _f10_period_end(label):
                continue
            values = {}
            for position, cell_index in enumerate(period_indexes):
                if cell_index < len(row):
                    values[period_labels[position]] = str(row[cell_index]).strip()
            if values and any(_f10_value_present(v) for v in values.values()):
                out.append({"label": label, "values": values})
        return _f10_merge_row_lists(out, pair_rows)

    # Fallback: label/value pairs without a period axis.
    for row in rows:
        if len(row) < 2:
            continue
        if any(("：" in str(cell) or ":" in str(cell)) for cell in row):
            # Handled by _f10_pair_rows; avoid using a whole
            # "label：value" cell as the metric label.
            continue
        label = str(row[0]).strip()
        value = str(row[1]).strip()
        if label and not _f10_period_end(label) and _f10_value_present(value):
            out.append({"label": label, "values": {"": value}})
    return _f10_merge_row_lists(out, pair_rows)


def _resolve_f10_pages(page: str) -> list[str]:
    raw = str(page or "finance").strip().lower()
    raw = _F10_PAGE_ALIASES.get(raw, raw)
    if raw in {"all", "*", "全部", "所有"}:
        return list(_F10_SNAPSHOT_PAGES)
    return [raw]


def _f10_snapshot(code: str, page: str = "finance") -> dict:
    page_key = str(page or "finance").strip().lower()
    key = (str(code or "").strip().upper(), page_key)
    day = date.today().isoformat()
    with _F10_SNAPSHOT_LOCK:
        cached = _F10_SNAPSHOT_CACHE.get(key)
        if cached and cached[0] == day:
            return cached[1]
    result = _get_client().f10_snapshot(key[0], page_key)
    if isinstance(result, dict) and result.get("success"):
        with _F10_SNAPSHOT_LOCK:
            _F10_SNAPSHOT_CACHE[key] = (day, result)
    return result if isinstance(result, dict) else {"success": False, "error": "empty snapshot"}


def _f10_snapshots(code: str, pages: list[str]) -> dict[str, dict]:
    """Fetch one or more F10 pages; ``all`` fans out with a small thread pool."""
    if len(pages) == 1:
        return {pages[0]: _f10_snapshot(code, pages[0])}
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=min(3, len(pages))) as pool:
        futures = {
            pool.submit(_f10_snapshot, code, page): page for page in pages
        }
        for future in as_completed(futures):
            page = futures[future]
            try:
                results[page] = future.result()
            except Exception as exc:  # noqa: BLE001 - per-page failures stay readable
                results[page] = {
                    "success": False,
                    "page": page,
                    "error": f"{type(exc).__name__}: {exc}",
                }
    return results


def _f10_merge_group(tables: list[list[list[str]]]) -> list[dict]:
    """Merge frozen-column tables: label table + period header + value table.

    同花顺 F10 的宽表把“指标名 / 报告期 / 数值”拆成同一容器下的三张表。
    这里按结构而不是表下标合并；任何一张表缺失就退回逐表解析。
    """
    if len(tables) < 2:
        return []
    # Frozen-column widgets have at most 5 tables (label header/labels,
    # duplicated period headers, values).  Larger groups are page-level
    # wrappers mixing unrelated tables (e.g. holdings + penalties); merging
    # them pairs the wrong labels and values.
    if len(tables) > 5:
        return []

    header_row: list[str] | None = None
    period_indexes: list[tuple[int, str]] = []
    for rows in tables:
        for row in rows[:3]:
            periods = [
                (index, _f10_period_end(cell))
                for index, cell in enumerate(row)
                if _f10_period_end(cell)
            ]
            if len(periods) > len(period_indexes):
                header_row = row
                period_indexes = periods
    if header_row is None or not period_indexes:
        return []
    period_labels = [header_row[index] for index, _ in period_indexes]

    # Label table: narrow (1-3 cols), >=2 rows, first cell textual and not a
    # date.  Value tables are wide, so this excludes them.
    label_rows: list[list[str]] = []
    for rows in tables:
        if len(rows) < 2 or not rows:
            continue
        if max((len(row) for row in rows), default=0) > 3:
            continue
        candidate = []
        ok = True
        for row in rows:
            first = str(row[0]).strip() if row else ""
            if not first or _f10_period_end(first):
                ok = False
                break
            candidate.append(first)
        if ok and len(candidate) > len(label_rows):
            label_rows = candidate
    if len(label_rows) < 2:
        return []

    # Value table: same row count as labels and enough columns for periods.
    value_rows: list[list[str]] = []
    for rows in tables:
        if len(rows) != len(label_rows):
            continue
        if max((len(row) for row in rows), default=0) < len(period_indexes):
            continue
        if any(
            _f10_period_end(cell)
            for row in rows[:1]
            for cell in row
        ):
            continue
        value_rows = rows
        break
    if not value_rows:
        return []

    out: list[dict] = []
    for label, row in zip(label_rows, value_rows):
        values = {}
        for position, (cell_index, _) in enumerate(period_indexes):
            if cell_index < len(row):
                values[period_labels[position]] = str(row[cell_index]).strip()
        if values and any(_f10_value_present(v) for v in values.values()):
            out.append({"label": label, "values": values})
    return out


def _f10_short_caption(value) -> str:
    raw = " ".join(str(value or "").split())
    if not raw or raw in {"科目", "年度", "指标", "项目", "数值", "报告期", "日期"}:
        return ""
    if any(token in raw for token in ("科目\\年度", "科目/年度", "指标\\日期", "指标/日期")):
        return ""
    unit = ""
    if "单位：" in raw:
        unit = raw.split("单位：", 1)[1].split(" ", 1)[0].strip()
    text = raw
    for separator in ("汇总--", "汇总—", "--"):
        if separator in text:
            text = text.split(separator)[-1]
            break
    text = text[-48:]
    return f"单位：{unit} {text}".strip() if unit else text


def _f10_is_peer_compare_table(rows: list[list[str]], target_code: str = "") -> bool:
    """Detect industry/comparison tables whose rows are other listed stocks.

    These tables often sit on a target-company F10 page under a caption such
    as “营业收入” or “累计值”.  Treating their rows (e.g. ``001270 铖昌科技``)
    as target metrics silently mixes other companies into the report.
    Detection is based on the header schema + six-digit stock-code column,
    not on the tab title, so renamed headings remain safe.
    """
    if not rows:
        return False
    for row in rows[:2]:
        headers = [str(cell or "").strip() for cell in row]
        if not headers:
            continue
        code_col = next(
            (i for i, h in enumerate(headers) if "代码" in h), None
        )
        if code_col is None:
            continue
        joined = " ".join(headers)
        looks_like_peer = any(
            token in joined
            for token in (
                "股票代码", "证券代码", "股票简称", "股票名称", "证券简称",
                "每股收益", "主营产品", "排名",
            )
        )
        if not looks_like_peer:
            continue
        codes = [
            str(r[code_col]).strip()
            for r in rows[1:]
            if code_col < len(r) and str(r[code_col]).strip()
        ]
        six_digit = [c for c in codes if re.fullmatch(r"\d{6}", c)]
        if not six_digit:
            continue
        if target_code and set(six_digit) == {str(target_code)}:
            return False
        # One or more other listed companies in the primary key column.
        return True
    return False


_F10_STATEMENT_TAB_LABELS = (
    ("balanceSheet", "资产负债表"),
    ("incomeState", "利润表"),
    ("cashFlow", "现金流量表"),
)


def _f10_snapshot_metrics(snapshot: dict) -> list[dict]:
    metrics: list[dict] = []
    by_key: dict[tuple[str, str], int] = {}
    page = str(snapshot.get("page") or "")
    target_code = str(snapshot.get("code") or "")
    groups: dict[tuple[str, str], list[dict]] = {}
    for tab in snapshot.get("tabs") or []:
        tab_label = " ".join(str(tab.get("label") or "").split())
        group = str(tab.get("group") or "")
        groups.setdefault((tab_label, group), []).append(tab)

    def add_metric(tab_label: str, caption: str, row: dict) -> None:
        label = " ".join(str(row["label"]).split())
        if re.search(r"[\u4e00-\u9fff]", label):
            label = re.sub(r"\s+", "", label)
        values = dict(row["values"])
        # Long "label：value" strings sometimes arrive as the whole cell from
        # list-oriented tables.  Split them so the label stays queryable and
        # the value is not duplicated.
        if len(label) > 12 and ("：" in label or ":" in label):
            separator = "：" if "：" in label else ":"
            prefix, _, rest = label.partition(separator)
            if prefix.strip() and rest.strip():
                label = prefix.strip()
                values = {
                    period: (
                        str(raw)[len(row["label"]):].lstrip("：: ")
                        if str(raw).startswith(str(row["label"]))
                        else raw
                    )
                    for period, raw in values.items()
                }
        caption = _f10_short_caption(caption)
        dated = sum(1 for period in values if _f10_period_end(period))
        key = (label, caption)
        existing = by_key.get(key)
        if existing is not None:
            current = metrics[existing]
            if not any(
                str(value or "").strip()
                for value in current["values"].values()
            ) and any(str(value or "").strip() for value in values.values()):
                metrics[existing] = {
                    "page": page,
                    "tab": tab_label,
                    "caption": caption,
                    "label": label,
                    "values": values,
                }
                return
            # Same indicator captured in both the report-period and the annual
            # view: keep the report-period (date-keyed) variant.
            current_dated = sum(
                1 for period in current["values"] if _f10_period_end(period)
            )
            if dated <= current_dated:
                return
            metrics[existing] = {
                "page": page,
                "tab": tab_label,
                "caption": caption,
                "label": label,
                "values": values,
            }
            return
        by_key[key] = len(metrics)
        metrics.append(
            {
                "page": page,
                "tab": tab_label,
                "caption": caption,
                "label": label,
                "values": values,
            }
        )

    for (tab_label, group), entries in groups.items():
        entries = [
            entry for entry in entries
            if not _f10_is_peer_compare_table(
                entry.get("rows") or [], target_code
            )
        ]
        if not entries:
            continue
        tables = [entry.get("rows") or [] for entry in entries]
        group_caption = next(
            (
                _f10_short_caption(entry.get("caption"))
                for entry in entries
                if str(entry.get("caption") or "").strip()
            ),
            "",
        )
        merged = _f10_merge_group(tables) if group and len(tables) >= 2 else []
        if merged:
            for row in merged:
                add_metric(tab_label, group_caption, row)
            continue
        for entry, table in zip(entries, tables):
            caption = str(entry.get("caption") or "") or group_caption
            for row in _f10_rows_from_table(table):
                add_metric(tab_label, caption, row)

    # Finance page snapshots also attach three-statement JSON.  The dynamic
    # tab scan may label statement tables with the wrong tab (or hit a
    # different statement); treat the structured statement JSON as the
    # authoritative source for its report category: drop canonical duplicates
    # captured under a mislabelled/other tab, then add the structured rows
    # under the proper statement tab so they are neither duplicated nor lost.
    statements = snapshot.get("statements") or {}
    if isinstance(statements, dict):
        statement_rows: list[tuple[str, str, dict]] = []
        statement_keys: dict[str, str] = {}
        for cls, tab_label in _F10_STATEMENT_TAB_LABELS:
            statement = statements.get(cls)
            if not isinstance(statement, dict):
                continue
            periods = [
                str(period)[:10] for period in (statement.get("periods") or [])
            ]
            items = statement.get("items") or {}
            if not isinstance(items, dict):
                continue
            for name, values in items.items():
                if not isinstance(values, list):
                    continue
                key = _f10_identity_key(str(name))
                if not key:
                    continue
                row_values: dict[str, str] = {}
                for idx, raw_value in enumerate(values):
                    if idx >= len(periods):
                        break
                    period = periods[idx]
                    if not _f10_period_end(period):
                        continue
                    if isinstance(raw_value, bool):
                        continue
                    if isinstance(raw_value, (int, float)):
                        row_values[period] = f"{float(raw_value):.4f}亿"
                    elif isinstance(raw_value, str) and _f10_value_present(
                        raw_value
                    ):
                        row_values[period] = raw_value
                if not row_values:
                    continue
                statement_keys.setdefault(key, tab_label)
                statement_rows.append(
                    (key, tab_label, {"label": str(name), "values": row_values})
                )
        if statement_rows:
            metrics[:] = [
                metric
                for metric in metrics
                if _f10_identity_key(str(metric.get("label") or ""))
                not in statement_keys
            ]
            by_key.clear()
            for idx, metric in enumerate(metrics):
                by_key[(metric["label"], metric.get("caption", ""))] = idx
            added_statement_keys: set[str] = set()
            for key, tab_label, row in statement_rows:
                if key in added_statement_keys:
                    continue
                added_statement_keys.add(key)
                add_metric(tab_label, "", row)
    return metrics


def _f10_keyword_matches(keyword: str, text: str) -> bool:
    lowered = str(text or "").lower()
    needle = str(keyword or "").strip().lower()
    if not needle:
        return False
    if needle in lowered:
        return True
    return any(alias in lowered for alias in _F10_QUERY_ALIASES.get(needle, ()))


def _f10_report_excerpt(report: dict, keywords: list[str]) -> str:
    text = str(report.get("abstract") or report.get("full_text") or "")
    if not text:
        return ""
    lowered = text.lower()
    positions = [
        lowered.find(keyword.lower())
        for keyword in keywords
        if keyword and lowered.find(keyword.lower()) >= 0
    ]
    target_pos = text.find("目标价")
    if target_pos >= 0:
        positions.append(target_pos)
    pos = min(positions) if positions else 0
    start = max(0, pos - 60)
    end = min(len(text), pos + 240)
    return (
        ("..." if start > 0 else "")
        + text[start:end]
        + ("..." if end < len(text) else "")
    )


def _filter_f10_metrics_as_of(
    metrics: list[dict],
    cutoff: date,
    historical: bool,
) -> tuple[list[dict], int]:
    """Apply the F10 point-in-time report-period cutoff to parsed metrics."""
    filtered: list[dict] = []
    dropped_current = 0
    for metric in metrics:
        values = {}
        for period, raw in metric["values"].items():
            if period:
                if historical:
                    end = _f10_period_end(period)
                    if end is None:
                        # Record-table field names (参控关系等) are current
                        # snapshot values, not dated periods.
                        dropped_current += 1
                        continue
                    deadline = _statement_deadline(end)
                    if deadline is None or deadline >= cutoff:
                        continue
            elif historical:
                dropped_current += 1
                continue
            if _f10_value_present(raw):
                values[period] = raw
        if values:
            filtered.append({**metric, "values": values})
    return filtered, dropped_current


_F10_FINANCE_VALIDATION_KEYS = frozenset(
    {
        "资产总计",
        "负债合计",
        "所有者权益合计",
        "归母权益",
        "少数股东权益",
        "货币资金",
        "应收账款",
        "存货",
        "固定资产",
    }
)


def _f10_needs_finance_validation(metrics: list[dict]) -> bool:
    """True when a non-finance page has rows worth cross-checking vs finance."""
    segment_tokens = ("业务", "分部", "产品", "主营", "板块")
    for metric in metrics:
        label = str(metric.get("label") or "")
        base = _f10_amount_base_label(label)
        if base:
            if "营业收入" in base or "收入" in base:
                if any(token in base for token in segment_tokens):
                    return True
        if _f10_identity_key(label) in _F10_FINANCE_VALIDATION_KEYS:
            return True
    return False


@tool("get_f10_metrics")
def get_f10_metrics(
    code: str,
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；历史分析只保留该日之前已披露的报告期",
    ],
    query: Annotated[
        str,
        "指标关键词，多个用 | 分隔，例如 内含价值|NBV|EV；留空则列出所有 tab 和指标名",
    ] = "",
    page: Annotated[
        str,
        "F10 页面: finance/operate/worth/holder/company/event/position/news/concept/all；"
        "默认 finance；all 并发搜索所有页面（首次较慢）",
    ] = "finance",
    period: Annotated[
        str,
        "可选：只查看指定报告期 yyyy-mm-dd（如 2025-12-31）；"
        "指定时会扩大异常检测参考窗口以覆盖该期间及其同比/相邻期",
    ] = "",
) -> str:
    """动态查询同花顺 F10 指定页面的所有 tab / 指标。

    page 只选择页面入口（财务/经营/盈利预测/股东/公司资料/公司大事/主力持仓/
    资讯/概念）；页面内部 tab 仍动态发现，不依赖 tab 名称或表下标。page='all'
    会并发抓取所有页面，适合跨页搜索未知指标。query 留空可列出全部 tab 和指标名。
    period 可指定单一报告期（如 2025-12-31），用于查看较早期间并扩大异常校验参考窗口。
    """
    code = str(code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return f"[F10指标] 需要 6 位 A 股代码，收到 {code!r}。"
    if not (curr_date or "").strip():
        return "[F10指标] 缺少 curr_date：请传当前分析日期（yyyy-mm-dd）。"
    cutoff = _parse_ymd(curr_date)
    if cutoff is None:
        return f"[F10指标] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd。"
    period_filter = str(period or "").strip()
    if period_filter:
        normalized_period = _f10_period_end(period_filter)
        if normalized_period is None:
            return (
                f"[F10指标] period 格式错误: {period!r}，应为 yyyy-mm-dd。"
            )
        period_filter = normalized_period
    pages = _resolve_f10_pages(page)
    unknown = [item for item in pages if item not in _F10_SNAPSHOT_PAGES]
    if unknown:
        return (
            f"[F10指标] 未知页面 {page!r}；可选 "
            f"{', '.join(_F10_SNAPSHOT_PAGES)}，或 all。"
        )

    try:
        fetched_snapshots = _f10_snapshots(code, pages)
    except Exception as exc:  # noqa: BLE001 - tool must fail readable
        return f"[F10指标] {code}: 快照获取异常: {type(exc).__name__}: {exc}"
    snapshots = {
        item: fetched_snapshots[item]
        for item in pages
        if item in fetched_snapshots
    }
    failed = {
        item: str(snapshot.get("error") or "")
        for item, snapshot in snapshots.items()
        if not snapshot.get("success")
    }
    if snapshots and len(failed) == len(snapshots):
        return f"[F10指标] {code}: " + "; ".join(
            f"{item}: {error}" for item, error in failed.items()
        )

    historical = str(curr_date)[:10] < date.today().isoformat()

    metrics: list[dict] = []
    for page_key, snapshot in snapshots.items():
        if not snapshot.get("success"):
            continue
        for metric in _f10_snapshot_metrics(snapshot):
            metric["page"] = page_key
            metrics.append(metric)

    # Report abstracts carry fields that are not table columns (e.g. target
    # price).  Filter by the actual report date, not the statutory deadline.
    reports: list[dict] = []
    for page_key, snapshot in snapshots.items():
        if not snapshot.get("success"):
            continue
        for report in snapshot.get("reports") or []:
            report_date = str(report.get("date") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", report_date):
                continue
            if report_date > str(curr_date)[:10]:
                continue
            reports.append({**report, "page": page_key, "date": report_date})

    report_haystacks = [
        " ".join(
            str(report.get(field) or "")
            for field in ("abstract", "full_text")
        )[:2000]
        for report in reports
    ]
    texts: list[dict] = []
    for page_key, snapshot in snapshots.items():
        if not snapshot.get("success"):
            continue
        for block in snapshot.get("texts") or []:
            text = " ".join(str(block.get("text") or "").split())
            if len(text) < 40:
                continue
            block_date = str(block.get("date") or "")[:10]
            if historical:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", block_date):
                    continue
                if block_date > str(curr_date)[:10]:
                    continue
            if any(
                text[:160] in haystack or haystack[:160] in text
                for haystack in report_haystacks
                if haystack
            ):
                continue
            texts.append(
                {
                    "page": page_key,
                    "label": str(block.get("label") or ""),
                    "caption": str(block.get("caption") or ""),
                    "date": block_date,
                    "text": text,
                }
            )

    announcements: list[dict] = []
    for page_key, snapshot in snapshots.items():
        if not snapshot.get("success"):
            continue
        for item in snapshot.get("announcements") or []:
            item_date = str(item.get("date") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", item_date):
                continue
            if item_date > str(curr_date)[:10]:
                continue
            title = " ".join(str(item.get("title") or "").split())
            if not title:
                continue
            announcements.append(
                {
                    **item,
                    "page": page_key,
                    "date": item_date,
                    "title": title,
                }
            )
    announcements.sort(key=lambda item: item["date"], reverse=True)
    latest_announcement = announcements[0] if announcements else None

    if not metrics and not reports and not texts and not announcements:
        return (
            f"[F10指标] {code}: 未从 F10 页面（{', '.join(pages)}）解析出任何"
            "指标表格、研报文本、公告或正文段落；不要编造指标值。"
        )

    # Point-in-time: period-keyed values use the statutory disclosure deadline
    # (F10 has no per-row announcement date).  Undated current-snapshot metrics
    # are only valid for a current-date analysis; for historical runs they are
    # omitted rather than passed off as analysis-date facts.
    filtered, dropped_current = _filter_f10_metrics_as_of(
        metrics, cutoff, historical
    )
    validation_metrics: list[dict] = []
    if (
        str(query or "").strip()
        and "finance" not in pages
        and _f10_needs_finance_validation(filtered)
    ):
        # Lazy cross-page hydration: segment revenue / statement items need
        # finance context.  Failure is non-fatal; later queries retry finance
        # instead of inheriting a stock-level negative cache.
        try:
            finance_snapshot = _f10_snapshots(code, ["finance"]).get("finance") or {}
            if finance_snapshot.get("success"):
                finance_metrics = _f10_snapshot_metrics(finance_snapshot)
                for metric in finance_metrics:
                    metric["page"] = "finance"
                finance_filtered, _ = _filter_f10_metrics_as_of(
                    finance_metrics, cutoff, historical
                )
                validation_metrics = finance_filtered
        except Exception:
            validation_metrics = []
    max_anomaly_periods = 64 if period_filter else 8
    anomalies = _f10_anomaly_flags(
        filtered + validation_metrics,
        max_periods=max_anomaly_periods,
    )

    fetched_at = sorted(
        {
            str(snapshot.get("fetched_at") or "")
            for snapshot in snapshots.values()
            if snapshot.get("success")
        }
    )
    tab_count = sum(
        len(snapshot.get("tabs") or [])
        for snapshot in snapshots.values()
        if snapshot.get("success")
    )
    lines = [
        f"# F10 指标查询 | {code} | 分析日 {str(curr_date)[:10]}",
        f"# 页面: {', '.join(pages)}",
        f"# 数据源: 同花顺 F10 全量快照 | "
        f"{fetched_at[0] if fetched_at else ''}"
        + (f" ~ {fetched_at[-1]}" if len(fetched_at) > 1 else ""),
        f"# 快照 tab 数: {tab_count} | 解析指标数: {len(metrics)}"
        + (f" | 研报文本: {len(reports)} 条" if reports else "")
        + (f" | 正文段落: {len(texts)} 段" if texts else "")
        + (
            f" | 最新公告日期: {latest_announcement['date']}"
            f"（共 {len(announcements)} 条）"
            if latest_announcement
            else ""
        ),
    ]
    if failed:
        lines.append(
            "# 部分页面抓取失败: "
            + "; ".join(f"{item}: {error}" for item, error in failed.items())
        )
    if historical:
        lines.append(
            "# 历史分析：报告期按法定披露截止日保守截断（中报 8/31、年报 4/30），"
            "不包含分析日之后才披露的数据；无报告期/日期的当前快照指标已略去；"
            "研报/公告按实际报告/公告日期截断。"
        )
        if dropped_current:
            lines.append(f"# 已略去 {dropped_current} 个无日期当前快照值")
        if "company" in pages:
            lines.append(
                "# company 页的公司简介/主营业务/控股股东/董事长/注册资本等"
                "是当前快照、无发布日期，历史分析已略去；"
                "历史业务描述请用已披露年报的‘公司业务概要/经营讨论’或公告。"
            )
    if not filtered and not reports and not texts and not announcements:
        lines.append("")
        if historical:
            lines.append(
                f"> 历史分析 {str(curr_date)[:10]}：这些页面没有分析日之前已披露的"
                "报告期指标；无日期的当前快照已按 point-in-time 契约略去。"
            )
        else:
            lines.append("> 未解析出任何指标表格；不要编造指标值。")
        return "\n".join(lines)

    keywords = [
        item
        for item in re.split(r"[|,，\s]+", str(query or ""))
        if item.strip()
    ]
    target_query = any(
        keyword.lower() in {"目标价", "target", "targetprice", "目标"}
        for keyword in keywords
    )
    report_query = any(
        keyword.lower() in {"研报", "报告", "评级", "评级明细"}
        for keyword in keywords
    )
    report_matches: list[dict] = []
    for report in reports:
        haystack = " ".join(
            str(report.get(field) or "")
            for field in (
                "title",
                "rating",
                "abstract",
                "full_text",
                "target_price_raw",
            )
        )
        if target_query and report.get("target_price") is None:
            continue
        if report_query or any(
            _f10_keyword_matches(keyword, haystack) for keyword in keywords
        ):
            report_matches.append(report)

    text_matches = [
        block
        for block in texts
        if any(
            _f10_keyword_matches(
                keyword, f"{block.get('caption', '')} {block.get('text', '')}"
            )
            for keyword in keywords
        )
    ]
    announcement_query = any(
        keyword.lower() in {"公告", "最新公告", "公告日期", "最新", "announcement"}
        for keyword in keywords
    )
    announcement_matches = [
        item
        for item in announcements
        if announcement_query
        or any(
            _f10_keyword_matches(keyword, item.get("title", ""))
            for keyword in keywords
        )
    ]
    if announcement_matches:
        # The announcement list is captured structurally; drop the duplicated
        # free-text block with the same titles/dates.
        text_matches = [
            block
            for block in text_matches
            if "公告" not in str(block.get("caption") or "")
        ]

    by_page: dict[str, dict[str, list[str]]] = {}
    for metric in filtered:
        tabs = by_page.setdefault(metric.get("page") or "", {})
        bucket = tabs.setdefault(metric["tab"] or "默认", [])
        if metric["label"] not in bucket:
            bucket.append(metric["label"])

    if not keywords:
        lines.append("")
        if period_filter:
            lines.append(f"# 报告期过滤: {period_filter}")
            period_by_page: dict[
                str, dict[str, list[tuple[str, str]]]
            ] = {}
            for metric in filtered:
                page_key = str(metric.get("page") or "")
                tab_key = str(metric.get("tab") or "默认")
                label = str(metric.get("label") or "")
                candidates = [
                    (str(period_key), raw)
                    for period_key, raw in (metric.get("values") or {}).items()
                    if _f10_period_matches(str(period_key), period_filter)
                    and _f10_value_present(raw)
                ]
                if not candidates:
                    continue
                chosen = next(
                    (
                        item
                        for item in candidates
                        if item[0].strip() == period_filter
                    ),
                    candidates[0],
                )
                period_key, raw = chosen
                suffix = ""
                anomaly = anomalies.get((label, period_key))
                if anomaly:
                    marker = _f10_anomaly_marker(anomaly)
                    suffix = f" [{marker}: {anomaly}]"
                bucket = period_by_page.setdefault(page_key, {}).setdefault(
                    tab_key, []
                )
                if not any(existing[0] == label for existing in bucket):
                    bucket.append((label, f"{raw}{suffix}"))
            if period_by_page:
                lines.append("## 可用页面 / tab / 指标")
                multi = len(period_by_page) > 1
                label_cap = 12 if multi else 60
                tab_cap = 6 if multi else 12
                for page_key, tabs in period_by_page.items():
                    if multi:
                        lines.append(f"### 页面: {page_key}")
                    for tab, entries in list(tabs.items())[:tab_cap]:
                        if multi:
                            lines.append(f"- {tab or '默认'}:")
                            indent = "  "
                        else:
                            lines.append(f"### {tab or '默认'}")
                            indent = ""
                        for label, rendered in entries[:label_cap]:
                            lines.append(f"{indent}- {label}: {rendered}")
                        if len(entries) > label_cap:
                            lines.append(
                                f"{indent}... 其余 {len(entries) - label_cap} 项"
                                "请用 query 关键词查"
                            )
            else:
                lines.append(f"> 报告期 {period_filter} 无可用指标。")
        elif by_page:
            lines.append("## 可用页面 / tab / 指标")
            multi = len(by_page) > 1
            label_cap = 12 if multi else 60
            tab_cap = 6 if multi else 12
            for page_key, tabs in by_page.items():
                if multi:
                    lines.append(f"### 页面: {page_key}")
                for tab, labels in list(tabs.items())[:tab_cap]:
                    prefix = (
                        f"- {tab or '默认'}" if multi else f"### {tab or '默认'}"
                    )
                    lines.append(prefix + ": " + " | ".join(labels[:label_cap]))
                    if len(labels) > label_cap:
                        lines.append(
                            f"  ... 其余 {len(labels) - label_cap} 项请用 query 关键词查"
                        )
        if reports:
            lines.append("")
            lines.append(
                f"## 研报文本目录（{len(reports)} 条；query=\"目标价\" 可提取目标价）"
            )
            for report in reports[:8]:
                title = str(report.get("title") or "")
                institution = title.split("：", 1)[0] if "：" in title else ""
                target = report.get("target_price")
                target_text = f"{target:g} 元" if target is not None else "未披露"
                lines.append(
                    f"- {report['date']} | {institution} | "
                    f"{report.get('rating') or '-'} | 目标价 {target_text}"
                )
        if texts:
            lines.append("")
            lines.append(
                f"## 正文段落目录（{len(texts)} 段；query 关键词可检索全文）"
            )
            for block in texts[:10]:
                caption = str(
                    block.get("caption") or block.get("label") or "正文"
                )
                date_text = str(block.get("date") or "")
                prefix = f"- {date_text} | " if date_text else "- "
                lines.append(
                    f"{prefix}{caption} | {str(block.get('text') or '')[:60]}"
                )
        if announcements:
            lines.append("")
            lines.append("## 最新公告（query=\"公告\" 可查列表）")
            for item in announcements[:5]:
                lines.append(f"- {item['date']} | {item['title']}")
        return "\n".join(lines)

    label_matches = [
        metric
        for metric in filtered
        if any(
            _f10_keyword_matches(
                keyword,
                f"{metric.get('label', '')} {metric.get('caption', '')} "
                + " ".join(metric.get("values", {}).keys()),
            )
            for keyword in keywords
        )
    ]
    label_pages = {metric.get("page") for metric in label_matches}
    # For pages with no label hit, fall back to the tab/section name, so a
    # query such as "股东人数" on holder returns the section's key rows.  Keep
    # this fallback small to avoid one broad tab flooding a multi-page query.
    tab_matches: list[dict] = []
    for page_key, _tabs in by_page.items():
        if page_key in label_pages:
            continue
        page_hits = [
            metric
            for metric in filtered
            if metric.get("page") == page_key
            and any(
                _f10_keyword_matches(keyword, metric.get("tab", ""))
                for keyword in keywords
            )
        ]
        tab_matches.extend(page_hits[:8])
    matches = label_matches + tab_matches
    if not matches and not report_matches and not text_matches and not announcement_matches:
        # Fallback: raw XHR bodies may contain metrics not rendered as tables.
        snippets = []
        for page_key, snapshot in snapshots.items():
            if not snapshot.get("success"):
                continue
            for response in snapshot.get("responses") or []:
                body = str(response.get("body") or "")
                for keyword in keywords:
                    if _f10_keyword_matches(keyword, body):
                        lowered = body.lower()
                        needles = (keyword.lower(),) + tuple(
                            alias for alias in _F10_QUERY_ALIASES.get(
                                keyword.lower(), ()
                            )
                        )
                        index = min(
                            (
                                lowered.find(needle)
                                for needle in needles
                                if lowered.find(needle) >= 0
                            ),
                            default=-1,
                        )
                        if index >= 0:
                            snippets.append(
                                f"- [{page_key}] {response.get('url', '')}: "
                                f"...{body[max(0, index - 80):index + 220]}..."
                            )
                            break
                if len(snippets) >= 5:
                    break
            if len(snippets) >= 5:
                break
        lines.append("")
        lines.append(f"> 未在表格中找到匹配 `{query}` 的指标。")
        if target_query:
            lines.append(
                f"> 已检索 {len(reports)} 条分析日之前披露的研报文本，"
                "未发现原文目标价；不会用现价/评级反推目标价。"
            )
        if snippets:
            lines.append("可能相关的 XHR 片段：")
            lines.extend(snippets)
        else:
            lines.append("可用页面/tab/指标（query 留空可列出全部）：")
            for page_key, tabs in list(by_page.items())[:9]:
                lines.append(f"- 页面 {page_key}:")
                for tab, labels in list(tabs.items())[:6]:
                    lines.append(
                        f"  {tab or '默认'}: " + " | ".join(labels[:12])
                    )
        return "\n".join(lines)

    lines.append(f"# 查询: {query}")
    if period_filter:
        lines.append(f"# 报告期过滤: {period_filter}")
    matched_labels = {str(metric.get("label") or "") for metric in matches[:20]}
    display_anomalies = {
        key: reason
        for key, reason in anomalies.items()
        if key[0] in matched_labels
        and (not period_filter or _f10_period_matches(key[1], period_filter))
    }
    if display_anomalies:
        error_count = sum(
            1
            for reason in display_anomalies.values()
            if _f10_anomaly_marker(reason) == "数据异常"
        )
        warn_count = len(display_anomalies) - error_count
        lines.append(
            f"# ⚠️ 异常值提示: {len(display_anomalies)} 个指标期值存在 F10 异常"
            f"（数据异常 {error_count} 项，数据可疑 {warn_count} 项；"
            "已按级别标注，不得直接作为事实引用，请核对公告原文）"
        )
    multi = len(by_page) > 1
    for metric in matches[:20]:
        lines.append("")
        caption = str(metric.get("caption") or "")
        tab_label = metric.get("tab") or "默认"
        metric_label = str(metric.get("label") or "")
        label = metric_label
        if caption and caption not in tab_label and caption not in label:
            label = f"{label} ({caption})"
        if multi:
            lines.append(
                f"### {metric.get('page') or ''} | {tab_label} | {label}"
            )
        else:
            lines.append(f"### {tab_label} | {label}")
        items = sorted(
            metric["values"].items(), key=lambda item: item[0], reverse=True
        )
        if period_filter:
            items = [
                item
                for item in items
                if _f10_period_matches(item[0], period_filter)
            ]
            if not items:
                lines.append(f"- {period_filter}: 无数据")
                continue
        for period, raw in items[:8]:
            value, unit = _f10_value_parts(raw)
            period_label = period or "当前"
            anomaly = display_anomalies.get((metric_label, period))
            if anomaly:
                marker = _f10_anomaly_marker(anomaly)
                suffix = f" [{marker}: {anomaly}]"
            else:
                suffix = ""
            if value is not None and unit == "%":
                lines.append(f"- {period_label}: {raw} (= {value:g}%){suffix}")
            elif value is not None and unit:
                display_unit = _f10_display_unit(metric, unit)
                if display_unit:
                    lines.append(
                        f"- {period_label}: {raw} (= {value:,.2f} {display_unit}){suffix}"
                    )
                else:
                    lines.append(f"- {period_label}: {raw}{suffix}")
            else:
                lines.append(f"- {period_label}: {raw}{suffix}")
    if len(matches) > 20:
        lines.append(f"\n（仅显示前 20 条，共 {len(matches)} 条匹配）")

    if report_matches:
        lines.append("")
        lines.append("## 研报文本（按实际报告日期截断；目标价仅摘录报告原文，不是一致预期）")
        for report in report_matches[:5]:
            title = str(report.get("title") or "")
            institution = title.split("：", 1)[0] if "：" in title else ""
            target = report.get("target_price")
            heading = (
                f"### {report['date']} | {institution or '机构未注明'} | "
                f"{report.get('rating') or '评级未注明'}"
            )
            if target is not None:
                heading += f" | 目标价 {target:g} 元"
            lines.append(heading)
            if title:
                lines.append(f"- 标题: {title}")
            excerpt = _f10_report_excerpt(report, keywords)
            if excerpt:
                lines.append(f"- 摘要: {excerpt}")
        if len(report_matches) > 5:
            lines.append(
                f"\n（仅显示前 5 条研报，共 {len(report_matches)} 条匹配）"
            )

    if text_matches:
        lines.append("")
        lines.append(
            "## 正文段落（经营评述/题材要点/公司资料等；"
            "历史分析只保留有明确日期且不晚于分析日的段落）"
        )
        for block in text_matches[:5]:
            text = str(block.get("text") or "")
            lowered = text.lower()
            positions = [
                lowered.find(keyword.lower())
                for keyword in keywords
                if lowered.find(keyword.lower()) >= 0
            ]
            pos = min(positions) if positions else 0
            excerpt = text[max(0, pos - 80):pos + 320]
            if pos > 80:
                excerpt = "..." + excerpt
            if pos + 320 < len(text):
                excerpt += "..."
            caption = str(block.get("caption") or block.get("label") or "正文")
            date_text = str(block.get("date") or "")
            heading = f"### {caption}"
            if date_text:
                heading += f" | {date_text}"
            if multi:
                heading = f"### {block.get('page') or ''} | {caption}" + (
                    f" | {date_text}" if date_text else ""
                )
            lines.append(heading)
            lines.append(f"- {excerpt}")
        if len(text_matches) > 5:
            lines.append(
                f"\n（仅显示前 5 段正文，共 {len(text_matches)} 段匹配）"
            )

    if announcement_matches:
        lines.append("")
        lines.append("## 公告列表（按实际公告日期截断）")
        for item in announcement_matches[:5]:
            lines.append(f"### {item['date']} | {item['title']}")
            if item.get("href"):
                lines.append(f"- 链接: {item['href']}")
        if len(announcement_matches) > 5:
            lines.append(
                f"\n（仅显示前 5 条公告，共 {len(announcement_matches)} 条匹配）"
            )
    return "\n".join(lines)


def _f10_change_quarter_label(period: str) -> str:
    """Map a change-table report date/period to the matrix's Q label."""
    text = str(period or "").strip()
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        month = int(match.group(2))
        if month in (3, 6, 9, 12):
            return f"{match.group(1)}Q{month // 3}"
        return text
    if re.fullmatch(r"\d{4}Q[1-4]", text):
        return text
    return text


def _prior_change_period(period: str) -> str:
    text = str(period or "").strip()
    match = re.fullmatch(r"(\d{4})(-\d{2}-\d{2})", text)
    if match:
        return f"{int(match.group(1)) - 1}{match.group(2)}"
    match = re.fullmatch(r"(\d{4})(Q[1-4])", text)
    if match:
        return f"{int(match.group(1)) - 1}{match.group(2)}"
    return ""


def _render_financial_changes(changes: list[dict]) -> list[str]:
    """Render 指标变动说明 grouped by the table's actual report period.

    F10 renders one change table per report date (id="data_YYYY-MM-DD"); the
    rows have 本期/上期 values for that table's report period only.  Never
    merge tables or label them all with the matrix's latest period.  Rows
    without a usable period are shown under [期间未知].
    """
    if not changes:
        return []
    groups: dict[str, list[dict]] = {}
    for change in changes:
        period = str(change.get("period") or "").strip()
        if period and not (
            re.fullmatch(r"\d{4}-\d{2}-\d{2}", period)
            or re.fullmatch(r"\d{4}Q[1-4]", period)
        ):
            period = ""
        groups.setdefault(period, []).append(change)

    known_periods = sorted((p for p in groups if p), reverse=True)
    ordered_periods = known_periods + ([""] if "" in groups else [])
    lines = [
        f"\n## 指标变动说明 (按报告期分组，共 {len(changes)} 项)",
        "  # 口径: 每张表对应其报告期（F10 原始表头）；“本期/上期”均为该报告期"
        "累计值 vs 上年同期累计值，不跨期混用；未给出报告期的行标 [期间未知]，"
        "不得归属到最新期。不要把“上期”当作上一年年报。",
    ]
    for period in ordered_periods:
        rows = groups[period]
        if period:
            current_label = f"{_f10_change_quarter_label(period)}(累计)"
            prior_period = _prior_change_period(period)
            prior_label = (
                f"{_f10_change_quarter_label(prior_period)}(累计)"
                if prior_period
                else "上期(累计)"
            )
            lines.append("")
            lines.append(
                f"### 报告期 {period} | 本期={current_label}，上期={prior_label}"
                f"（{len(rows)} 项）"
            )
            col_current = f"本期 {current_label}"
            col_prior = f"上期 {prior_label}"
        else:
            lines.append("")
            lines.append(
                f"### [期间未知]（{len(rows)} 项；F10 未给出报告期表头，"
                "不得归属到最新期）"
            )
            col_current = "本期"
            col_prior = "上期"
        lines.append(
            f"  {'变动科目':<24} {col_current:<16} {col_prior:<16} "
            f"{'变动幅度':<10} {'变动原因'}"
        )
        lines.append("  " + "-" * 120)
        for c in rows:
            lines.append(
                f"  {str(c.get('subject', ''))[:22]:<24} "
                f"{str(c.get('current', ''))[:12]:<16} "
                f"{str(c.get('previous', ''))[:12]:<16} "
                f"{str(c.get('change_pct', ''))[:8]:<10} "
                f"{str(c.get('reason', ''))[:80]}"
            )
    return lines


@tool("get_financial_quarterly", response_format="content_and_artifact")
def get_financial_quarterly(
    code: str,
    curr_date: Annotated[
        str,
        "分析日期 yyyy-mm-dd；必须传当前分析日期。历史分析只保留该日之前已披露的报告期",
    ],
    statement_periods: Annotated[
        int,
        "三大报表默认展示最近多少期（默认 8；0=全部）；完整历史保存在证据记录",
    ] = 8,
    statement_offset: Annotated[
        int,
        "三大报表分页偏移（跳过最近 N 期，默认 0）",
    ] = 0,
) -> tuple[str, ToolResult | None]:
    """获取财务综合数据（8期财务指标矩阵+指标变动说明+审计意见+资产负债构成）。数据源: 同花顺F10 finance.html

    curr_date 必须传当前分析日期；历史复盘时按法定披露截止日保守截断，
    不返回分析日之后才披露的财务数据。保险 EV/NBV、银行专项等固定矩阵之外的
    指标请用 get_f10_metrics(code, curr_date, query=...) 动态查询。

    三大报表默认只展示最近 8 期以控制上下文，可用 statement_periods /
    statement_offset 分页；同花顺返回的完整报表保留在 ToolResult.payload
    并由 Graph ToolNode 写入证据记录，不丢失。
    """
    if not (curr_date or "").strip():
        return "[季频数据] 缺少 curr_date：请传当前分析日期（yyyy-mm-dd）后重试。", None
    cutoff_date = _parse_ymd(curr_date)
    if cutoff_date is None:
        return f"[季频数据] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd", None
    try:
        try:
            period_limit_raw = int(statement_periods)
        except (TypeError, ValueError):
            period_limit_raw = 8
        try:
            period_offset = max(0, int(statement_offset))
        except (TypeError, ValueError):
            period_offset = 0
        period_limit = None if period_limit_raw <= 0 else period_limit_raw

        client = _get_client()
        result = client.financial_quarterly(code)
        if not result.get("success"):
            return f"[季频数据] {code}: {result.get('error', '')}", None
        data = _filter_quarterly_as_of(result.get("data", []), curr_date)
        if not data:
            return (
                f"[季频数据] {code}: 分析日 {curr_date} 及之前没有已披露的财务数据"
                "（按法定披露截止日保守过滤）",
                None,
            )
        historical = str(curr_date)[:10] < date.today().isoformat()
        latest = data[0]
        base_lines = [
            f"# 财务综合数据 {code} (同花顺F10)",
            f"# 分析日: {str(curr_date)[:10]} | 仅保留法定披露截止日早于该日的报告期（保守截断）",
            "",
            f"## 分析日可见的最新一期概览 ({latest.get('period', 'N/A')})",
            f"  最新净利润同比: {latest.get('YOYNI_label', 'N/A')}",
            f"  最新营收同比: {latest.get('YOYRevenue_label', 'N/A')}",
            f"  最新扣非净利同比: {latest.get('YOYCoreProfit_label', 'N/A')}",
            f"  最新ROE: {latest.get('ROE_label', 'N/A')}",
            f"  最新毛利率: {latest.get('GrossMargin_label', 'N/A')}",
            f"  最新净利率: {latest.get('NetMargin_label', 'N/A')}",
            f"  最新负债率: {latest.get('DebtRatio_label', 'N/A')}",
            f"  最新每股收益: {_fmt_num(latest.get('EPS'), '.2f')}",
            f"  最新经营现金流/净利润: {_fmt_num(latest.get('CFOToNP'), '.2f')}",
            "",
            f"## 财务指标矩阵 - 成长/盈利/每股 ({len(data)} 期)",
            f"  {'期间':<10} {'营收':<10} {'营收同比':<10} {'净利':<10} {'净利同比':<10} {'扣非净利':<10} {'扣非同比':<10} {'EPS':<8} {'BPS':<8} {'资本公积':<8} {'未分配':<8} {'CFPS':<8} {'CFO/NP':<8}",
            "  " + "-" * 140,
        ]
        for entry in data:
            period = entry.get("period", "")
            rev = _fmt_num(entry.get("Revenue"), '.2f')
            revyoy = entry.get("YOYRevenue_label", "N/A")
            ni = _fmt_num(entry.get("NetProfit"), '.2f')
            yoyni = entry.get("YOYNI_label", "N/A")
            kj = _fmt_num(entry.get("CoreProfit"), '.2f')
            kjyoy = entry.get("YOYCoreProfit_label", "N/A")
            eps = _fmt_num(entry.get("EPS"), '.2f')
            bps = _fmt_num(entry.get("BPS"), '.2f')
            cap = _fmt_num(entry.get("CapitalReserve"), '.2f')
            ret = _fmt_num(entry.get("RetainedEarning"), '.2f')
            cfps = _fmt_num(entry.get("CFPS"), '.2f')
            cfonp = _fmt_num(entry.get("CFOToNP"), '.2f')
            base_lines.append(f"  {period:<10} {rev:<10} {revyoy:<10} {ni:<10} {yoyni:<10} {kj:<10} {kjyoy:<10} {eps:<8} {bps:<8} {cap:<8} {ret:<8} {cfps:<8} {cfonp:<8}")

        base_lines.append(f"\n## 财务指标矩阵 - 盈利/运营/偿债 ({len(data)} 期)")
        base_lines.append(f"  {'期间':<10} {'毛利率':<8} {'净利率':<8} {'ROE':<8} {'ROE摊薄':<8} {'营业周期':<8} {'存货周转':<8} {'存货天数':<8} {'应收天数':<8} {'流动比':<8} {'速动比':<8} {'保守速动':<8} {'产权比':<8} {'负债率':<8}")
        base_lines.append("  " + "-" * 140)
        for entry in data:
            period = entry.get("period", "")
            gm = entry.get("GrossMargin_label", "N/A")
            nm = entry.get("NetMargin_label", "N/A")
            roe = entry.get("ROE_label", "N/A")
            roed = entry.get("ROEDiluted_label", "N/A")
            oc = _fmt_num(entry.get("OperatingCycle"), '.2f')
            inv = _fmt_num(entry.get("InventoryTurnover"), '.2f')
            invd = _fmt_num(entry.get("InventoryDays"), '.2f')
            recd = _fmt_num(entry.get("ReceivableDays"), '.2f')
            cr = _fmt_num(entry.get("CurrentRatio"), '.2f')
            qr = _fmt_num(entry.get("QuickRatio"), '.2f')
            cqr = _fmt_num(entry.get("ConservativeQuickRatio"), '.2f')
            er = _fmt_num(entry.get("EquityRatio"), '.2f')
            dr = entry.get("DebtRatio_label", "N/A")
            base_lines.append(f"  {period:<10} {gm:<8} {nm:<8} {roe:<8} {roed:<8} {oc:<8} {inv:<8} {invd:<8} {recd:<8} {cr:<8} {qr:<8} {cqr:<8} {er:<8} {dr:<8}")

        # 指标变动说明（来自当前快照，历史分析不得使用）
        if historical:
            base_lines.append("\n## 指标变动说明")
            base_lines.append("  [历史分析已略去：该说明来自当前快照，不是分析日可见信息]")
        else:
            changes = result.get("changes", [])
            if changes:
                cutoff_text = str(curr_date)[:10]
                visible_changes = [
                    c
                    for c in changes
                    if not (
                        re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(c.get("period") or "").strip())
                        and str(c.get("period") or "").strip() > cutoff_text
                    )
                ]
                if visible_changes:
                    base_lines.extend(_render_financial_changes(visible_changes))

        # 审计意见；历史分析只保留截止日早于分析日的年报
        audit = result.get("audit", [])
        if historical:
            audit = [
                a for a in audit
                if (
                    (deadline := _statement_deadline(f"{a.get('year', '')}-12-31"))
                    is not None and deadline < cutoff_date
                )
            ]
        if audit:
            base_lines.append(f"\n## 年报审计意见 ({len(audit)} 年)")
            base_lines.append(f"  {'年份':<8} {'审计意见'}")
            base_lines.append("  " + "-" * 30)
            for a in audit:
                opinion = a.get("opinion", "--")
                if opinion and opinion != "--":
                    base_lines.append(f"  {a.get('year',''):<8} {opinion}")

        # 资产负债构成（当前快照；历史分析略去）
        if historical:
            base_lines.append("\n## 资产负债构成")
            base_lines.append("  [历史分析已略去：该构成是当前快照，请用三张财报表的 point-in-time 数据]")
        else:
            assets = result.get("assets", [])
            liabilities = result.get("liabilities", [])
            if assets or liabilities:
                base_lines.append("\n## 资产负债构成（最新一期）")
                if assets:
                    base_lines.append("  资产:")
                    for a in assets:
                        base_lines.append(f"    {a.get('name',''):<16} {a.get('value','')}")
                if liabilities:
                    base_lines.append("  负债:")
                    for l in liabilities:
                        base_lines.append(f"    {l.get('name',''):<16} {l.get('value','')}")

        def _statement_sections(limit: int | None, offset: int) -> list[str]:
            section_lines: list[str] = []
            for key, label in [
                ("balance_sheet", "资产负债表"),
                ("income_statement", "利润表"),
                ("cash_flow", "现金流量表"),
            ]:
                st = _filter_statement_periods_as_of(result.get(key) or {}, curr_date)
                periods = st.get("periods") or []
                items = st.get("items") or {}
                yoy = st.get("yoy") or {}
                if not periods or not items:
                    continue
                total = len(periods)
                sel_offset = max(0, int(offset or 0))
                if limit is None:
                    indices = list(range(sel_offset, total))
                else:
                    indices = list(
                        range(sel_offset, min(total, sel_offset + max(1, int(limit))))
                    )
                if not indices:
                    section_lines.append(
                        f"\n## {label} (共 {total} 期, 单位: 亿元, 报告期由新到旧)"
                    )
                    section_lines.append(
                        f"  [所选分页超出范围: offset={sel_offset}; 共 {total} 期]"
                    )
                    continue
                selected = [periods[i] for i in indices]
                if len(indices) == total:
                    section_lines.append(
                        f"\n## {label} (全量 {len(items)} 科目 × {total} 期, 单位: 亿元, 报告期由新到旧)"
                    )
                else:
                    section_lines.append(
                        f"\n## {label} (全量 {len(items)} 科目 × {total} 期，"
                        f"显示第 {sel_offset + 1}-{sel_offset + len(indices)} 期，"
                        "单位: 亿元，报告期由新到旧)"
                    )
                    section_lines.append(
                        "  # 仅展示所选期数以控制上下文；其余期数可用 statement_offset "
                        "分页查看，完整报表保留在本次证据记录。"
                    )
                section_lines.append("  报告期: " + ", ".join(selected))
                for name, vals in items.items():
                    if isinstance(vals, list):
                        vals_sel = (
                            [vals[i] for i in indices]
                            if len(vals) == total
                            else vals
                        )
                        if vals_sel:
                            row = f"  {name}: " + ", ".join(
                                "--" if v is False or v is None else str(v)
                                for v in vals_sel
                            )
                        else:
                            row = f"  {name}: {vals_sel}"
                    else:
                        row = f"  {name}: {vals}"
                    yoy_vals = yoy.get(name)
                    if isinstance(yoy_vals, list) and len(yoy_vals) == total:
                        yoy_vals = [yoy_vals[i] for i in indices]
                    if yoy_vals:
                        row += "  | 同比: " + ", ".join(
                            "--" if v is False or v is None else str(v)
                            for v in yoy_vals
                        )
                    section_lines.append(row)
            return section_lines

        full_statement_lines = _statement_sections(None, 0)
        model_statement_lines = _statement_sections(period_limit, period_offset)
        full_text = "\n".join(base_lines + full_statement_lines)
        text = "\n".join(base_lines + model_statement_lines)
        provenance = Provenance(
            source="同花顺F10",
            as_of=str(curr_date)[:10],
            revision="final" if historical else "preliminary",
            fallback="按法定披露截止日保守截断",
            subject=code,
        )
        payload = {
            "code": code,
            "as_of": str(curr_date)[:10],
            "historical": historical,
            "periods": data,
            "latest": latest,
            "audit": audit,
            "assets": result.get("assets", []),
            "liabilities": result.get("liabilities", []),
        }
        if full_text != text:
            payload["full_content"] = full_text
            payload["full_content_chars"] = len(full_text)
            payload["model_content_chars"] = len(text)
        return text, ToolResult(text=text, provenance=provenance, payload=payload)
    except Exception as e:
        return f"[季频数据] 获取异常: {e}", None


@tool("get_stock_levels")
def get_stock_levels(
    code: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必须传当前分析日期"],
) -> str:
    """获取个股支撑位/压力位。数据源: 同花顺问财 (kline2 组件)

    curr_date 必传。历史分析时该数据源只有“当前”快照，工具会明确告警并略去，
    避免把今天的支撑/压力位当成分析日事实。
    """
    if _parse_ymd(curr_date) is None:
        return f"[支撑压力] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    notice = _historical_notice(curr_date, "支撑位/压力位")
    if notice:
        return (
            notice
            + "\n（当前支撑/压力位快照已略去；历史复盘请用 get_stock_kline_full"
            "(code, curr_date) 返回的分析日及之前 K 线自行判断价位。）"
        )
    try:
        client = _get_client()
        result = client.stock_levels(code)
        if not result.get("success"):
            return f"[支撑压力] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        support = data.get("support")
        resistance = data.get("resistance")
        name = data.get("stock_name", "") or code
        lines = [
            f"# 支撑位/压力位: {name} ({code})",
            f"# 数据源: 同花顺问财",
            "",
        ]
        if support is not None and support != "":
            lines.append(f"支撑位 (止损参考): {support}")
        if resistance is not None and resistance != "":
            lines.append(f"压力位 (止盈参考): {resistance}")
        if not support and not resistance:
            lines.append("暂无支撑压力位数据")
        return "\n".join(lines)
    except Exception as e:
        return f"[支撑压力] 获取异常: {e}"


# ═══════════════════════════════════════════════════════════════
# Vendor-routed implementations (3) — registered as "playwright" vendor
# These provide richer data than the a_stock direct-HTTP versions.
# ═══════════════════════════════════════════════════════════════

@tool("get_industry_hotmap")
@text_cache_decorator(
    "industry_hotmap",
    lambda curr_date, level="bk2", top_n=20, ticker="": (
        curr_date,
        level,
        top_n,
        ticker,
    ),
    lambda curr_date, level="bk2", top_n=20, ticker="": _current_text_ttl(
        curr_date, current=600
    ),
)
def get_industry_hotmap(
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；必须传当前分析日期"],
    level: str = "bk2",
    top_n: int = 20,
    ticker: str = "",
) -> str:
    """获取大盘星图行业热力（全市场个股按行业聚合排名，判断板块轮动/主力资金集中度）。数据源: 东财大盘星图。

    Args:
        curr_date: 分析日期 yyyy-mm-dd，必传；历史分析时该数据源只有当前快照，
            工具会明确告警并略去，避免把今天的行业热力当成分析日事实
        level: 行业层级 bk1(一级31个)/bk2(二级128个)/bk3(三级337个)，默认 bk2
        top_n: 返回涨跌幅加权前 top_n 与后 top_n 个行业（默认 20）
        ticker: 目标股票 6 位代码，可选；提供时返回该股所属行业定位（行业名/排名/涨跌幅/主力净占比/换手率）

    返回每个行业: 涨跌家数/流通市值加权涨跌幅(近似)/主力净占比均值/换手率均值/领涨领跌股。
    注意: 行业涨跌幅为个股流通市值加权近似值，与东财官方板块指数口径存在偏差。
    """
    if _parse_ymd(curr_date) is None:
        return f"[行业热力] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    notice = _historical_notice(curr_date, "行业热力图")
    if notice:
        from tradingagents.dataflows.pit_store import load_snapshot

        snapshot = load_snapshot("industry_hotmap", curr_date)
        payload = (snapshot or {}).get("payload") or {}
        snapshot_text = str(payload.get("text") or "").strip()
        if (
            snapshot
            and snapshot_text
            and str(payload.get("level") or level) == str(level)
            and str(payload.get("ticker") or ticker) == str(ticker)
        ):
            return (
                f"# 行业热力历史 PIT 快照 | 分析日 {str(curr_date)[:10]} | "
                f"采集日 {snapshot.get('trade_date', '')}\n"
                f"{snapshot_text}\n\n"
                "# 说明: 使用本地历史快照（采集日期不晚于分析日），非当前实时数据。"
            )
        return (
            notice
            + "\n（当前行业热力快照已略去；本地尚无匹配的历史快照。历史复盘请用 "
            "get_industry_comparison(ticker, curr_date) 或当日新闻判断板块轮动。）"
        )
    try:
        client = _get_client()
        result = client.industry_hotmap(level, top_n, ticker)
        if not result.get("success"):
            return f"[行业热力] 获取失败: {result.get('error', '')}"
        lines = [
            f"# 大盘星图行业热力 (东财) | {result.get('level', level)} | 共 {result.get('total_industries', 0)} 个行业",
            _data_time_line(result, "行情时间"),
            "",
            "# 说明: 行业涨跌幅为个股流通市值加权近似值（非官方板块指数口径）",
            "",
        ]
        target = result.get("target")
        if target:
            chg = _fmt_num(target.get("chg"), '+.2f', "N/A") + "%" if target.get("chg") is not None else "N/A"
            zljzb = _fmt_num(target.get("zljzb"), '+.2f', "N/A") + "%" if target.get("zljzb") is not None else "N/A"
            turn = _fmt_num(target.get("turnover"), '.2f', "N/A") + "%" if target.get("turnover") is not None else "N/A"
            lines.append(
                f"## ★ 目标股 {target.get('code', ticker)} 所属行业: {target.get('industry','')}"
                f" (BK{target.get('industry_code','')}) | 排名 {target.get('rank','?')}/{target.get('total','?')}"
            )
            lines.append(
                f"    加权涨跌幅 {chg} | 主力净占比 {zljzb} | 换手率 {turn} | 涨/跌家数 {target.get('up','?')}/{target.get('down','?')}"
            )
            lines.append("")
        top = result.get("top", [])
        bottom = result.get("bottom", [])
        if top:
            lines.append(f"## 涨幅居前 {len(top)} 个行业")
            lines.append(f"  {'行业':<12} {'涨跌幅':<8} {'涨/跌家数':<10} {'主力净占比':<10} {'换手率':<8} {'领涨股'}")
            lines.append("  " + "-" * 78)
            for it in top:
                chg = _fmt_num(it.get("chg"), '+.2f', "N/A") + "%" if it.get("chg") is not None else "N/A"
                zljzb = _fmt_num(it.get("zljzb"), '+.2f', "N/A") + "%" if it.get("zljzb") is not None else "N/A"
                turn = _fmt_num(it.get("turnover"), '.2f', "N/A") + "%" if it.get("turnover") is not None else "N/A"
                lines.append(
                    f"  {it.get('name',''):<12} {chg:<8} "
                    f"{it.get('up',0)}/{it.get('down',0):<7} {zljzb:<10} {turn:<8} "
                    f"{it.get('leader','')}"
                )
        if bottom:
            lines.append(f"\n## 涨幅垫底 {len(bottom)} 个行业")
            lines.append(f"  {'行业':<12} {'涨跌幅':<8} {'涨/跌家数':<10} {'主力净占比':<10} {'换手率':<8} {'领跌股'}")
            lines.append("  " + "-" * 78)
            for it in bottom:
                chg = _fmt_num(it.get("chg"), '+.2f', "N/A") + "%" if it.get("chg") is not None else "N/A"
                zljzb = _fmt_num(it.get("zljzb"), '+.2f', "N/A") + "%" if it.get("zljzb") is not None else "N/A"
                turn = _fmt_num(it.get("turnover"), '.2f', "N/A") + "%" if it.get("turnover") is not None else "N/A"
                lines.append(
                    f"  {it.get('name',''):<12} {chg:<8} "
                    f"{it.get('up',0)}/{it.get('down',0):<7} {zljzb:<10} {turn:<8} "
                    f"{it.get('lagger','')}"
                )
        if len(lines) <= 4:
            return "[行业热力] 无数据"
        text = "\n".join(lines)
        try:
            from tradingagents.dataflows.pit_store import save_snapshot

            save_snapshot(
                "industry_hotmap",
                date.today().isoformat(),
                {"text": text, "level": level, "ticker": ticker},
                source="东财大盘星图",
            )
        except Exception:
            pass
        return text
    except Exception as e:
        return f"[行业热力] 获取异常: {e}"


# ═══════════════════════════════════════════════════════════════
# 搜索引擎 (Bing 国内直连) + 文章正文抓取
# ═══════════════════════════════════════════════════════════════

@tool("get_web_search")
@text_cache_decorator(
    "web_search",
    lambda curr_date, query, count=20, freshness="week": (
        _search_engine_key(),
        curr_date,
        query,
        count,
        freshness,
    ),
    lambda curr_date, query, count=20, freshness="week": _current_text_ttl(
        curr_date, current=600
    ),
)
def get_web_search(
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析必须传，按发布时间过滤"],
    query: Annotated[str, "搜索词，如 '宁德时代 欧盟反补贴' / '证监会 减持新规' / '白酒板块 资金'"],
    count: Annotated[int, "返回结果条数 1-20，默认 20"] = 20,
    freshness: Annotated[str, "时间过滤: ''(不限) / 'day'(24小时) / 'week'(一周) / 'month'(一月)，默认 week"] = "week",
) -> str:
    """网页搜索（国内直连，无需代理）: 返回标题/URL/摘要/来源域名/发布时间。

    搜索引擎由配置 search_engine 决定: quark(夸克 AI, 含 AI 结构化总结) 或 bing(Bing cn)。
    历史分析（curr_date 早于今天）只保留发布日期在分析日及回溯窗口内的结果，
    略去未来结果和无日期结果；AI 总结基于当前网页，历史分析不返回。
    用于检索 get_news 覆盖不到的定向问题（特定事件、传闻、政策原文、行业动态）。
    命中权威来源（财联社/证券时报/东财等）且需要看细节时，可再调用 get_article_content 抓正文。
    """
    analysis_date = _parse_ymd(curr_date)
    if analysis_date is None:
        return f"[搜索] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    historical = analysis_date < date.today()
    try:
        from tradingagents.dataflows.config import get_config

        engine = (get_config().get("search_engine") or "quark").strip().lower()
        client = _get_client()
        fallback_reason = ""
        primary_label = ""

        def _run_quark():
            return client.search_quark(query, min(count, 20))

        def _run_bing():
            # "week" is relative to today; for a historical analysis it would
            # only return current pages, so search without a freshness filter
            # and let the publication-date filter below do the cut.
            return client.search_bing(
                query, count, "" if historical else freshness
            )

        engine_order = (
            ["bing", "quark"] if engine == "bing" else ["quark", "bing"]
        )
        labels = {"quark": "夸克 AI", "bing": "Bing (cn)"}
        primary_engine = engine_order[0]
        primary_label = labels[primary_engine]
        engine_label = primary_label
        fallback_reason = ""
        attempts: list[str] = []
        result: dict = {"success": False, "error": ""}
        for index, candidate in enumerate(engine_order):
            if _search_engine_cooling(candidate):
                reason = f"{labels[candidate]} 处于熔断冷却期"
                attempts.append(f"{labels[candidate]}: {reason}")
                if index == 0:
                    fallback_reason = reason
                continue
            try:
                current = _run_quark() if candidate == "quark" else _run_bing()
            except Exception as exc:
                current = {
                    "success": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            if current.get("success"):
                _mark_search_engine_success(candidate)
                result = current
                engine_label = labels[candidate]
                break
            err = str(current.get("error") or f"{labels[candidate]} 搜索失败")
            _mark_search_engine_failure(candidate)
            attempts.append(f"{labels[candidate]}: {err}")
            if index == 0:
                fallback_reason = err
        else:
            result = {
                "success": False,
                "error": "; ".join(attempts) or "搜索失败",
            }
        if not result.get("success"):
            return f"[搜索] {query}: {result.get('error', '')}"
        results = result.get("results", [])
        dropped = 0
        if historical:
            look_back = {"day": 1, "week": 7, "month": 30}.get(
                str(freshness).strip().lower(), 30
            )
            results, dropped = filter_news_as_of(
                results,
                curr_date=curr_date,
                look_back_days=look_back,
                keys=("publish_time", "time", "date"),
            )
            if not results:
                return (
                    f"[搜索] {query}: 历史分析 {curr_date} 没有可确认发布于该日及之前"
                    f"（近 {look_back} 天）的结果；已略去 {dropped} 条当前/无日期结果"
                    "（避免未来函数）"
                )
        if not results and not result.get("ai_summary"):
            return f"[搜索] {query}: 无结果"
        total_label = len(results)
        lines = [
            f"# 网页搜索: {query} | 共 {total_label} 条（工具返回条数）",
            f"# 数据源: {engine_label}",
        ]
        if fallback_reason and engine_label != primary_label:
            lines.append(
                f"# 引擎回退: {primary_label} 失败后自动切换 "
                f"{engine_label}（原因: {fallback_reason[:120]}）"
            )
        if historical:
            lines.append(
                f"# 分析日: {curr_date} | 仅保留该日及之前发布的结果"
                f"（已略去 {dropped} 条当前/无日期结果）"
            )
        lines.append("")
        ai_summary = "" if historical else result.get("ai_summary", "")
        if ai_summary:
            lines.append("## AI 总结")
            lines.append(ai_summary.strip())
            lines.append("")
        if results:
            lines.append("## 搜索结果")
            for i, r in enumerate(results, 1):
                lines.append(f"### [{i}] {r.get('title', '')}")
                if r.get("publish_time"):
                    lines.append(f"  时间: {r['publish_time']}")
                if r.get("source_domain"):
                    lines.append(f"  来源: {r['source_domain']}")
                if r.get("snippet"):
                    lines.append(f"  摘要: {r['snippet']}")
                if r.get("url"):
                    lines.append(f"  链接: {r['url']}")
                lines.append("")
        return "\n".join(lines)
    except Exception as e:
        return f"[搜索] 获取异常: {e}"


@tool("get_stock_news")
@text_cache_decorator(
    "stock_news_em",
    lambda curr_date, limit=120: (curr_date, limit),
    lambda curr_date, limit=120: _current_text_ttl(curr_date),
)
def get_stock_news(
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析必须传，按发布时间过滤"],
    limit: Annotated[int, "返回条数 1-120，默认 120（全量）"] = 120,
) -> str:
    """东财股票频道新闻汇总（https://stock.eastmoney.com/ 页面爬取）。

    按区块返回重点栏目新闻：股市聚焦(焦点/题材/个股/市场/主力)、大盘分析、板块聚焦、
    行业研究、热门股追踪、主力动态、股市直播、港股聚焦、亚太市场等。
    每条含: 完整标题/文章链接/发布时间(如有)/所属区块。
    历史分析按发布时间截断；无法确认日期的条目会被略去。
    """
    if _parse_ymd(curr_date) is None:
        return f"[股市新闻] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = client.stock_news_em(limit)
        if not result.get("success"):
            return f"[股市新闻] 获取失败: {result.get('error', '')}"
        items = result.get("data", [])
        if not items:
            return "[股市新闻] 无数据"
        start_date = (_parse_ymd(curr_date) - timedelta(days=7)).isoformat()
        historical = _parse_ymd(curr_date) < date.today()
        kept, dropped = filter_news_as_of(
            items,
            curr_date=curr_date,
            look_back_days=7,
            keys=("time",),
        )
        if historical and not kept:
            return (
                f"[股市新闻] {curr_date}: 当前页面没有可确认发布日期的条目，"
                "历史分析已略去（避免未来函数）"
            )
        items = kept
        notice = as_of_notice(dropped, start_date, curr_date) if historical else ""
        lines = [
            f"# 东财股市聚焦新闻 (stock.eastmoney.com) | 共 {len(items)} 条"
            f"（工具显示条数；接口原始 {result.get('total', len(items))} 条）",
            _data_time_line(result),
            notice,
            "",
        ]
        for it in items:
            sec = it.get("section", "")
            title = it.get("title", "")
            t = it.get("time", "")
            url = it.get("url", "")
            prefix = f"[{sec}] " if sec else ""
            time_str = f" ({t})" if t else ""
            lines.append(f"### {prefix}{title}{time_str}")
            if url:
                lines.append(f"  链接: {url}")
            lines.append("")
        return "\n".join(lines)
    except Exception as e:
        return f"[股市新闻] 获取异常: {e}"


@tool("get_f10_news")
@text_cache_decorator(
    "f10_news",
    lambda code, curr_date, limit=15: (code, curr_date, limit),
    lambda code, curr_date, limit=15: 3_600,
)
def get_f10_news(
    code: str,
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析必须传，按发布日期过滤"],
    limit: Annotated[int, "新闻返回条数，默认 15"] = 15,
) -> str:
    """获取个股新闻公告与机构研报（同花顺F10 news.html）。

    返回:
    1. 个股新闻列表（标题/日期/来源/作者/链接，来源含同花顺iNews等）
    2. 机构研报列表（评级/研报标题/机构/报告日期）
    历史分析按发布日期截断；无法确认日期的条目会被略去。
    """
    if _parse_ymd(curr_date) is None:
        return f"[F10新闻] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    try:
        client = _get_client()
        result = client.stock_news_f10(code, limit)
        if not result.get("success"):
            return f"[F10新闻] {code}: {result.get('error', '')}"
        data = result.get("data", {})
        historical = _parse_ymd(curr_date) < date.today()
        # F10 lists are already short and newest-first; a narrow lower bound
        # would turn a dormant stock into "no news".  Keep a year so the
        # as-of cutoff, not the lookback, is what matters here.
        news, news_dropped = filter_news_as_of(
            data.get("news") or [],
            curr_date=curr_date,
            look_back_days=365,
            keys=("date",),
        )
        research, research_dropped = filter_news_as_of(
            data.get("research_reports") or [],
            curr_date=curr_date,
            look_back_days=365,
            keys=("date",),
        )
        if historical and not news and not research:
            return (
                f"[F10新闻] {code}: 分析日 {curr_date} 附近没有可确认发布日期的"
                "新闻/研报，历史分析已略去（避免未来函数）"
            )
        notice = ""
        if historical:
            start_date = (_parse_ymd(curr_date) - timedelta(days=365)).isoformat()
            notice = as_of_notice(
                news_dropped + research_dropped, start_date, curr_date
            )
        lines = [
            f"# F10 新闻公告: {code}",
            f"# 数据源: 同花顺F10 (news.html)",
            f"# 共 {len(news)} 条个股新闻 | {len(research)} 条机构研报"
            "（工具返回条数；报告中的条数必须引用此数字）",
            _data_time_line(result),
            notice,
            "",
        ]
        if news:
            lines.append(
                f"## 个股新闻 (显示 {len(news)} 条；接口原始 {data.get('total', '?')} 条)"
            )
            for it in news:
                title = it.get("title", "")
                pub_date = it.get("date", "")
                source = it.get("source", "")
                url = it.get("url", "")
                date_str = f" ({pub_date})" if pub_date else ""
                src_str = f" [{source}]" if source else ""
                lines.append(f"### {title}{date_str}{src_str}")
                if url:
                    lines.append(f"  链接: {url}")
            lines.append("")
        if research:
            lines.append(f"## 机构研报 ({len(research)} 条)")
            lines.append(f"  {'评级':<6} {'研报标题':<44} {'机构':<16} {'日期'}")
            lines.append("  " + "-" * 90)
            for r in research:
                lines.append(
                    f"  {str(r.get('rating', ''))[:6]:<6} "
                    f"{str(r.get('report', ''))[:44]:<44} "
                    f"{str(r.get('institution', ''))[:16]:<16} "
                    f"{r.get('date', '')}"
                )
        if not news and not research:
            return f"[F10新闻] {code}: 无数据"
        return "\n".join(lines)
    except Exception as e:
        return f"[F10新闻] 获取异常: {e}"


def _is_official_article_url(url: str) -> bool:
    """True for Chinese government official domains (``*.gov.cn``)."""
    match = re.match(r"^https?://([^/:]+)", str(url or "").strip(), re.IGNORECASE)
    if not match:
        return False
    host = match.group(1).lower().rstrip(".")
    return host == "gov.cn" or host.endswith(".gov.cn")


@tool("get_article_content")
@text_cache_decorator(
    "article_content",
    lambda curr_date, url, max_chars=3000: (curr_date, url, max_chars),
    lambda curr_date, url, max_chars=3000: 86_400,
)
def get_article_content(
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析必须传，用于拒绝未来文章"],
    url: Annotated[str, "文章完整 URL（必须是 http/https）"],
    max_chars: Annotated[int, "正文最大字符数，默认 3000"] = 3000,
) -> str:
    """打开网页抓取正文（CDP 真实浏览器）: 返回标题/发布时间/正文文本。

    站点专用选择器（东财/财联社/新浪/证券时报/同花顺/微信）+ 通用启发式兜底。
    历史分析要求文章发布日期可确认且不晚于分析日，否则只返回拒绝原因，不返回正文。
    用于搜索结果命中权威来源后阅读全文细节；抓取失败时回退 SERP 摘要。
    """
    analysis_date = _parse_ymd(curr_date)
    if analysis_date is None:
        return f"[正文抓取] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
    historical = analysis_date < date.today()
    try:
        client = _get_client()
        result = client.fetch_article(url, max_chars)
        if not result.get("success"):
            return f"[正文抓取] {url}: {result.get('error', '')}"
        publish_time = result.get("publish_time")
        published = parse_publish_date(publish_time, ref_date=analysis_date)
        inferred = False
        if published is None:
            published = infer_publish_date_from_url(url)
            inferred = published is not None
        if historical:
            if published is None:
                return (
                    f"[正文抓取] {url}: 历史分析要求发布日期可确认且不晚于 "
                    f"{curr_date}，但该页无法确认发布日期"
                    f"（publish_time={publish_time!r}），已拒绝返回正文"
                    "（避免未来函数）"
                )
            if published > analysis_date:
                return (
                    f"[正文抓取] {url}: 发布于 {published.isoformat()}，晚于分析日 "
                    f"{curr_date}，已拒绝返回正文（避免未来函数）"
                )
        lines = [
            f"# {result.get('title', '')}",
            f"# 来源: {result.get('source_domain', '')}",
        ]
        if _is_official_article_url(url):
            # Evidence ledger parses these markers so an official ministry /
            # gov.cn article is classified as primary, not media_report.
            lines.append("# 来源层级: primary")
            lines.append("# 状态: ok")
        if publish_time:
            lines.append(f"# 发布时间: {publish_time}")
        elif inferred:
            lines.append(f"# 发布时间: {published.isoformat()}（由 URL 推断）")
        lines.append("")
        lines.append(result.get("text", ""))
        if result.get("truncated"):
            lines.append(f"\n...(已截断，全文超 {max_chars} 字符)")
        return "\n".join(lines)
    except Exception as e:
        return f"[正文抓取] 获取异常: {e}"
