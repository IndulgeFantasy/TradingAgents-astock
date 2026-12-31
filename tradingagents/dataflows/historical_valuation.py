"""Single source of truth for historical (point-in-time) valuation.

For a past ``curr_date`` the live snapshots (Tencent quote, Eastmoney push2,
Tonghuashun consensus, F10 quarterly pages) are meaningless: they describe
today, not the analysis day.  Both ``a_stock.get_fundamentals`` and the
``get_historical_valuation`` tool (plus industry peer valuation) must compute
the same numbers from the same inputs:

* raw (unadjusted) close on or before ``curr_date`` -- playwright fqt=0 first,
  Tencent bfq as fallback;
* total shares as of ``curr_date`` -- Tongdaxin xdxr first, with an explicit
  caveat when falling back to the latest published balance-sheet paid-in
  capital;
* published Sina financial statements (actual publication / update dates, not
  the statutory deadline), using Sina field codes so bank / insurer / broker
  templates all resolve to the same accounts.

Missing inputs never become guesses: they render as ``[数据缺失: ...]`` so the
missing-data pipeline can record and retry them.  Non-applicable ratios (loss,
zero profit, negative common equity) say so explicitly instead.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime
from typing import Any, Callable

import pandas as pd

logger = logging.getLogger(__name__)

# Sina field codes differ across statement templates.  Do NOT add asset/liability
# lookalikes such as OTHEQUININVEST (other equity instrument investments, an
# asset) or BDSPAYAPREST (a liability).
_PARENT_EQUITY_FIELDS = ("PARESHARRIGH", "PARECOMPSHARRIGHT", "PARECOMPTOTEQUI")
_PARENT_PROFIT_FIELDS = ("PARENETP", "NETPARECOMPPROF", "NETPARESHARPROF")

# A close older than this many calendar days is probably a suspension or a
# missing bar; still usable, but flagged.
_STALE_CLOSE_DAYS = 7

# The daily-bar window wording shown when a source returned bars, but none on
# or before the analysis date.
_RAW_WINDOW_NOTE = "日线只取最近约 800 个交易日，分析日早于这段或那时还没上市"

# Chinese-title fallbacks used by the legacy local valuation helper.  Kept for
# Chinese-covered peers / list-shaped Sina payloads and for the multi-period
# table; the field-code path above is preferred for the main numbers.
_NI_COLUMNS = ("归属于母公司所有者的净利润", "净利润")
_EPS_COLUMNS = ("基本每股收益", "稀释每股收益")
_EQUITY_COLUMNS = (
    "归属于母公司所有者权益合计",
    "归属于母公司股东权益合计",
    "归属于母公司所有者权益",
    "归属于母公司股东权益",
    "所有者权益（或股东权益）合计",
    "所有者权益(或股东权益)合计",
    "所有者权益合计",
    "股东权益合计",
)
_SHARE_CAPITAL_COLUMNS = ("实收资本(或股本)", "实收资本（或股本）", "实收资本", "股本")


def _finite_float(value: Any) -> float | None:
    if isinstance(value, str):
        value = value.replace(",", "").strip()
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _valuation_float(value: Any) -> float | None:
    return _finite_float(value)


def _first_value(row, fields) -> float | None:
    for field in fields:
        value = _finite_float(row.get(field))
        if value is not None:
            return value
    return None


def _fmt_num(value: Any, fmt: str = ".2f", default: str = "N/A") -> str:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return f"{value:{fmt}}"
    try:
        return f"{float(value):{fmt}}"
    except (TypeError, ValueError):
        return default


def _yi(value: float) -> str:
    return f"{value / 1e8:.2f}"


def _parse_date(value: Any) -> pd.Timestamp | None:
    try:
        parsed = pd.to_datetime(str(value)[:10], errors="coerce")
    except Exception:
        return None
    if pd.isna(parsed):
        return None
    return parsed.normalize()


def _period_end(period: str) -> str | None:
    match = re.match(r"(\d{4})Q([1-4])", str(period or ""))
    if not match:
        return None
    year, quarter = int(match.group(1)), int(match.group(2))
    month, day = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[quarter]
    return date(year, month, day).isoformat()


# ---------------------------------------------------------------------------
# Raw (unadjusted) price
# ---------------------------------------------------------------------------

_client = None


def _get_client():
    global _client
    if _client is None:
        from playwright_service.client import PlaywrightClient

        _client = PlaywrightClient()
    return _client


def _lookback_days(cutoff: pd.Timestamp) -> int:
    return max(
        600,
        min(1_500, int((date.today() - cutoff.date()).days * 0.8) + 60),
    )


def _normalize_bars(raw_bars) -> list[dict]:
    by_date: dict[str, dict] = {}
    for bar in raw_bars or []:
        if not isinstance(bar, dict):
            continue
        day = str(bar.get("date") or bar.get("Date") or "")[:10]
        close = _finite_float(bar.get("close", bar.get("Close")))
        if not day or close is None or close <= 0:
            continue
        by_date[day] = {"date": day, "close": close}
    return [by_date[day] for day in sorted(by_date)]


def _filter_bars(bars: list[dict], cutoff: pd.Timestamp) -> list[dict]:
    limit = cutoff.strftime("%Y-%m-%d")
    return [bar for bar in bars if bar["date"] <= limit]


def _fetch_raw_price(code: str, curr_date: str) -> dict[str, Any]:
    """Unadjusted daily bars up to ``curr_date``.

    Returns a dict with ``close``/``date``/``bars`` plus ``failed`` (the price
    interfaces themselves failed, as opposed to a valid empty window).
    """
    cutoff = _parse_date(curr_date)
    if cutoff is None:
        return {
            "close": None,
            "date": None,
            "bars": [],
            "failed": False,
            "reason": "invalid_date",
        }
    days = _lookback_days(cutoff)
    bars: list[dict] = []
    any_success = False
    any_error = False

    try:
        result = _get_client().stock_kline_full(code, days, fqt=0)
        if isinstance(result, dict) and result.get("success"):
            any_success = True
            bars = _filter_bars(_normalize_bars(result.get("data")), cutoff)
        else:
            any_error = True
    except Exception as exc:  # noqa: BLE001 - fall through to HTTP fallback
        any_error = True
        logger.warning(
            "raw K-line via playwright failed for %s @ %s: %s",
            code,
            curr_date,
            str(exc)[:200],
        )

    if not bars:
        try:
            from . import a_stock

            frame = a_stock._tencent_raw_kline(code, datalen=days)
            if frame is not None and not frame.empty:
                any_success = True
                raw = [
                    {
                        "date": str(row.get("Date"))[:10],
                        "close": row.get("Close"),
                    }
                    for _, row in frame.iterrows()
                ]
                bars = _filter_bars(_normalize_bars(raw), cutoff)
            elif frame is not None:
                any_success = True
        except Exception as exc:  # noqa: BLE001 - caller renders readable N/A
            any_error = True
            logger.warning(
                "raw K-line via Tencent failed for %s @ %s: %s",
                code,
                curr_date,
                str(exc)[:200],
            )

    if not bars:
        return {
            "close": None,
            "date": None,
            "bars": [],
            "failed": any_error and not any_success,
            "reason": "failed" if any_error and not any_success else "window",
        }
    return {
        "close": bars[-1]["close"],
        "date": bars[-1]["date"],
        "bars": bars,
        "failed": False,
        "reason": "",
    }


def _raw_close_as_of(code: str, curr_date: str) -> tuple[float, str, list[dict]] | None:
    """Legacy helper: unadjusted close and bars up to ``curr_date``."""
    snap = _fetch_raw_price(code, curr_date)
    if snap["close"] is None:
        return None
    return float(snap["close"]), str(snap["date"]), list(snap["bars"])


# ---------------------------------------------------------------------------
# Share capital from Tongdaxin xdxr (with explicit fallback)
# ---------------------------------------------------------------------------


def _ex_rights_dates(df: pd.DataFrame, cutoff) -> list[pd.Timestamp]:
    """Bonus-share / rights-issue ex-dates up to ``cutoff``, oldest first.

    These change the share count and price basis; a cash dividend alone does
    not.
    """
    if "category" not in df.columns:
        return []
    ratio = pd.Series(0.0, index=df.index)
    for col in ("songzhuangu", "peigu"):
        if col in df.columns:
            ratio = ratio + pd.to_numeric(df[col], errors="coerce").fillna(0).clip(lower=0)
    hits = df[
        (pd.to_numeric(df["category"], errors="coerce") == 1)
        & (ratio > 0)
        & (df["_date"] <= cutoff)
    ]
    return [pd.Timestamp(d) for d in sorted(hits["_date"].dropna().unique())]


def _historical_total_shares(code: str, curr_date: str):
    """Total shares after the latest share-change record on/before the date.

    Returns ``(shares, record_date, reason, ex_dates, kind)``.  ``kind`` tells
    the snapshot whether a fallback is allowed: a pending ex-rights date means
    the share count is genuinely uncertain (fail closed), while an unavailable
    xdxr source may use the published balance-sheet share capital with an
    explicit caveat.
    """
    from . import a_stock

    try:
        xdxr = a_stock._mootdx_call("xdxr", symbol=code)
    except Exception as exc:
        logger.warning("xdxr failed for %s: %s", code, str(exc)[:200])
        return None, None, f"通达信股本变动记录取数出错（{type(exc).__name__}）", [], "error"

    if xdxr is None or not isinstance(xdxr, pd.DataFrame) or xdxr.empty:
        return None, None, "通达信没有这只股票的股本变动记录", [], "no_record"
    needed = {"year", "month", "day", "houzongguben"}
    if not needed.issubset(xdxr.columns):
        return None, None, "通达信股本变动记录缺少日期或总股本列", [], "bad_data"
    df = xdxr.copy()
    df["_date"] = pd.to_datetime(df[["year", "month", "day"]], errors="coerce")
    df["_shares"] = pd.to_numeric(df["houzongguben"], errors="coerce") * 1e4
    cutoff = pd.to_datetime(curr_date)
    known = df[(df["_date"] <= cutoff) & (df["_shares"] > 0)].sort_values(
        "_date", kind="stable"
    )
    ex_dates = _ex_rights_dates(df, cutoff)
    if known.empty:
        return None, None, f"{curr_date} 之前没有股本记录", ex_dates, "no_record"
    latest = known.iloc[-1]
    share_date = latest["_date"]
    pending = [d for d in ex_dates if d > share_date]
    if pending:
        return (
            None,
            None,
            f"{pending[-1]:%Y-%m-%d} 送转股或配股除权后还没有新的股本记录，分析日的总股本不确定",
            ex_dates,
            "pending_ex_rights",
        )
    return float(latest["_shares"]), share_date, "", ex_dates, "ok"


# ---------------------------------------------------------------------------
# Sina financial statements
# ---------------------------------------------------------------------------


def _find_statement_column(frame, names: tuple[str, ...]):
    if frame is None:
        return None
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

    Used for the multi-period table, the share-capital fallback and list-shaped
    payloads that do not carry Sina field codes.  The main historical valuation
    path prefers field-coded statements (``by_field=True``).
    """
    try:
        from .a_stock import _get_financial_report_sina
    except Exception:  # pragma: no cover - import guard
        return []
    try:
        income = _get_financial_report_sina(code, "利润表", "quarterly", curr_date)
        balance = _get_financial_report_sina(code, "资产负债表", "quarterly", curr_date)
    except Exception as exc:  # noqa: BLE001 - caller may fall back / omit table
        logger.warning(
            "sina valuation rows failed for %s: %s", code, str(exc)[:200]
        )
        return []
    if income is None or income.empty or balance is None or balance.empty:
        return []
    ni_col = _find_statement_column(income, _NI_COLUMNS)
    eps_col = _find_statement_column(income, _EPS_COLUMNS)
    eq_col = _find_statement_column(balance, _EQUITY_COLUMNS)
    if not ni_col or not eps_col or not eq_col:
        return []
    share_cap_col = _find_statement_column(balance, _SHARE_CAPITAL_COLUMNS)
    equity_by_date: dict[str, float] = {}
    share_cap_by_date: dict[str, float] = {}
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
        rows.append(
            {
                "date": day,
                "ni": ni,
                "eps": eps,
                "equity": equity,
                "share_capital": share_cap_by_date.get(day),
            }
        )
    rows.sort(key=lambda item: item["date"], reverse=True)
    return rows


def _valuation_shares(row: dict) -> float | None:
    """Share count for per-share ratios.

    ``ni / rounded_eps`` is noisy; prefer balance-sheet paid-in capital (par
    value 1 yuan) when it is close to the EPS-implied count.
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


def _ttm_parent_profit(income: pd.DataFrame):
    """Rolling four-quarter attributable net profit plus a readable basis."""
    if income.empty:
        return None, "分析日之前没有已公布的利润表"
    values: dict[pd.Timestamp, float | None] = {}
    for _, row in income.iterrows():
        period = pd.Timestamp(row["报告日"])
        if pd.isna(period) or period in values:
            continue
        values[period] = _first_value(row, _PARENT_PROFIT_FIELDS)
    latest_period = pd.Timestamp(income.iloc[0]["报告日"])
    latest = values.get(latest_period)
    if latest is None:
        return None, f"{latest_period:%Y-%m-%d} 期利润表没有归母净利润"
    if latest_period.month == 12:
        return latest, f"{latest_period:%Y} 年报"
    prev_annual_period = pd.Timestamp(year=latest_period.year - 1, month=12, day=31)
    prev_same_period = latest_period - pd.DateOffset(years=1)
    prev_annual = values.get(prev_annual_period)
    prev_same = values.get(prev_same_period)
    if prev_annual is None or prev_same is None:
        return None, (
            f"缺 {prev_annual_period:%Y-%m-%d} 或 {prev_same_period:%Y-%m-%d} 期归母净利润，"
            f"凑不出 {latest_period:%Y-%m-%d} 的滚动四季"
        )
    return latest + prev_annual - prev_same, (
        f"{latest_period:%Y-%m-%d} 累计 + {prev_annual_period:%Y} 年报 − "
        f"{prev_same_period:%Y-%m-%d} 累计"
    )


def _load_sina_field_frames(code: str, curr_date: str):
    from . import a_stock

    balance = None
    income = None
    try:
        balance = a_stock._get_financial_report_sina(
            code, "资产负债表", "quarterly", curr_date, by_field=True, limit=None
        )
    except Exception as exc:  # noqa: BLE001 - render as missing
        logger.warning(
            "historical balance sheet failed for %s @ %s: %s",
            code,
            curr_date,
            str(exc)[:200],
        )
    try:
        income = a_stock._get_financial_report_sina(
            code, "利润表", "quarterly", curr_date, by_field=True, limit=None
        )
    except Exception as exc:  # noqa: BLE001 - render as missing
        logger.warning(
            "historical income statement failed for %s @ %s: %s",
            code,
            curr_date,
            str(exc)[:200],
        )
    return balance, income


def _has_field_columns(frame, fields) -> bool:
    return (
        isinstance(frame, pd.DataFrame)
        and not frame.empty
        and any(field in frame.columns for field in fields)
    )


# ---------------------------------------------------------------------------
# Snapshot + rendering
# ---------------------------------------------------------------------------


def _share_line(shares: float, share_date: pd.Timestamp, note: str = "") -> str:
    if note:
        return (
            f"总股本: {shares / 1e8:.2f} 亿股（{note}，"
            f"对应报告期 {share_date:%Y-%m-%d}）"
        )
    return (
        f"总股本: {shares / 1e8:.2f} 亿股（通达信股本变动 {share_date:%Y-%m-%d} 的记录，"
        "含 H 股等全部股份）"
    )


def _resolve_shares(code: str, curr_date: str, get_chinese_rows: Callable[[], list[dict]]):
    shares, share_date, reason, ex_dates, kind = _historical_total_shares(
        code, curr_date
    )
    note = ""
    if shares is None and kind != "pending_ex_rights":
        rows = get_chinese_rows()
        if rows:
            latest = rows[0]
            candidate = _valuation_shares(latest)
            if candidate and candidate > 0:
                shares = candidate
                share_date = pd.Timestamp(latest["date"])
                note = "通达信股本记录不可用，总股本按已披露财报股本估算，未核对除权日"
                reason = ""
    return {
        "shares": shares,
        "share_date": share_date,
        "reason": reason,
        "ex_dates": ex_dates,
        "note": note,
        "kind": kind,
    }


def _pb_from_chinese_rows(
    rows: list[dict],
    shares: float | None,
    mcap: float | None,
    mcap_gap: str,
) -> str:
    latest = rows[0]
    period = latest["date"]
    equity = latest["equity"]
    basis = f"{period} 期资产负债表：归母权益 {_yi(equity)} 亿元（新浪中文科目）"
    if shares and shares > 0:
        basis += f"；每股净资产 {equity / shares:.2f} 元"
    if equity <= 0:
        return f"PB（MRQ）: 不适用，普通股权益不为正（{basis}）"
    if mcap is None:
        return f"PB（MRQ）: [数据缺失: 分析日PB（{mcap_gap}）]（{basis}）"
    return f"PB（MRQ）: {mcap / equity:.2f}（{basis}）"


def _pe_from_chinese_rows(
    rows: list[dict], mcap: float | None, mcap_gap: str
) -> list[str]:
    lines: list[str] = []
    ttm, method = _ttm_net_profit(rows)
    if ttm is None:
        if method == "missing_prior_period":
            reason = "缺上年年报或上年同期归母净利润，凑不出滚动四季"
        else:
            reason = method
        lines.append(f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{reason}）]")
    elif ttm <= 0:
        lines.append(
            f"PE（TTM）: 不适用，滚动四季归母净利润为 {_yi(ttm)} 亿元"
            f"（{'亏损' if ttm < 0 else '为零'}；新浪中文科目）"
        )
    elif mcap is None:
        lines.append(
            f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{mcap_gap}）]"
            f"（滚动四季归母净利润 {_yi(ttm)} 亿元）"
        )
    else:
        lines.append(
            f"PE（TTM）: {mcap / ttm:.2f}（滚动四季归母净利润 {_yi(ttm)} 亿元：新浪中文科目）"
        )

    annual = next((r for r in rows if r["date"][5:7] == "12"), None)
    if annual is None:
        lines.append("PE（静）: [数据缺失: 分析日之前已公布年报的归母净利润]")
    else:
        annual_profit = annual["ni"]
        year = annual["date"][:4]
        if annual_profit <= 0:
            lines.append(
                f"PE（静）: 不适用，{year} 年报归母净利润为 {_yi(annual_profit)} 亿元"
                f"（{'亏损' if annual_profit < 0 else '为零'}）"
            )
        elif mcap is None:
            lines.append(
                f"PE（静）: [数据缺失: 分析日PE(静)（{mcap_gap}）]"
                f"（{year} 年报归母净利润 {_yi(annual_profit)} 亿元）"
            )
        else:
            lines.append(
                f"PE（静）: {mcap / annual_profit:.2f}"
                f"（{year} 年报归母净利润 {_yi(annual_profit)} 亿元）"
            )
    return lines


def _pb_from_field_balance(
    balance: pd.DataFrame,
    shares: float | None,
    mcap: float | None,
    mcap_gap: str,
) -> str:
    if balance is None or balance.empty or "报告日" not in balance.columns:
        return "PB（MRQ）: [数据缺失: 分析日之前已公布的资产负债表]"
    row = balance.iloc[0]
    try:
        period = pd.Timestamp(row["报告日"])
    except Exception:
        return "PB（MRQ）: [数据缺失: 分析日之前已公布的资产负债表]"
    parent_equity = _first_value(row, _PARENT_EQUITY_FIELDS)
    if parent_equity is None:
        return f"PB（MRQ）: [数据缺失: {period:%Y-%m-%d} 期资产负债表的归母权益]"
    preferred_raw = _finite_float(row.get("PREST"))
    perpetual_raw = _finite_float(row.get("PERBOND"))
    preferred = preferred_raw or 0.0
    perpetual = perpetual_raw or 0.0
    common = parent_equity - preferred - perpetual
    basis = f"{period:%Y-%m-%d} 期资产负债表：归母权益 {_yi(parent_equity)} 亿元"
    deductions = [
        f"{name} {_yi(value)} 亿元"
        for name, value in (("优先股", preferred), ("永续债", perpetual))
        if value
    ]
    if deductions:
        basis += f"，减{'、'.join(deductions)}，普通股权益 {_yi(common)} 亿元"
    other = _finite_float(row.get("OTHEQUIN"))
    unlabelled = (other or 0.0) - preferred - perpetual
    # Both preferred and perpetual must be explicitly present to conclude the
    # remaining other-equity balance is something else; if one is missing we
    # cannot know how much to deduct.
    unsure = unlabelled > 0 and (preferred_raw is None or perpetual_raw is None)
    if unsure:
        basis += (
            f"；其他权益工具 {_yi(unlabelled)} 亿元没有分出优先股、永续债，"
            "不知道该从归母权益里扣多少"
        )
    elif unlabelled > 0:
        basis += (
            f"；另有 {_yi(unlabelled)} 亿元其他权益工具不是优先股、永续债"
            "（多半是可转债的权益部分），未扣除"
        )
    if shares is not None:
        basis += f"；每股净资产 {common / shares:.2f} 元"
        if unsure:
            basis += "（没扣这部分）"
    if common <= 0:
        return f"PB（MRQ）: 不适用，普通股权益不为正（{basis}）"
    if unsure:
        if mcap is not None:
            basis += f"；不扣是 {mcap / common:.2f} 倍"
            if common - unlabelled > 0:
                basis += f"，全扣是 {mcap / (common - unlabelled):.2f} 倍"
        return (
            f"PB（MRQ）: [数据缺失: 分析日PB（其他权益工具没有分项，普通股权益不确定）]"
            f"（{basis}）"
        )
    if mcap is None:
        return f"PB（MRQ）: [数据缺失: 分析日PB（{mcap_gap}）]（{basis}）"
    return f"PB（MRQ）: {mcap / common:.2f}（{basis}）"


def _pe_from_field_income(
    income: pd.DataFrame, mcap: float | None, mcap_gap: str
) -> list[str]:
    if income is None or income.empty or "报告日" not in income.columns:
        return [
            "PE（TTM）: [数据缺失: 分析日之前已公布的利润表]",
            "PE（静）: [数据缺失: 分析日之前已公布的年报]",
        ]
    lines: list[str] = []
    ttm, ttm_basis = _ttm_parent_profit(income)
    if ttm is None:
        lines.append(f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{ttm_basis}）]")
    elif ttm <= 0:
        lines.append(
            f"PE（TTM）: 不适用，滚动四季归母净利润为 {_yi(ttm)} 亿元"
            f"（{'亏损' if ttm < 0 else '为零'}；{ttm_basis}）"
        )
    elif mcap is None:
        lines.append(
            f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{mcap_gap}）]"
            f"（滚动四季归母净利润 {_yi(ttm)} 亿元：{ttm_basis}）"
        )
    else:
        lines.append(
            f"PE（TTM）: {mcap / ttm:.2f}（滚动四季归母净利润 {_yi(ttm)} 亿元：{ttm_basis}）"
        )

    annual = income[pd.to_datetime(income["报告日"]).dt.month == 12]
    annual_profit = (
        _first_value(annual.iloc[0], _PARENT_PROFIT_FIELDS) if not annual.empty else None
    )
    if annual_profit is None:
        lines.append("PE（静）: [数据缺失: 分析日之前已公布年报的归母净利润]")
    else:
        year = pd.Timestamp(annual.iloc[0]["报告日"]).year
        if annual_profit <= 0:
            lines.append(
                f"PE（静）: 不适用，{year} 年报归母净利润为 {_yi(annual_profit)} 亿元"
                f"（{'亏损' if annual_profit < 0 else '为零'}）"
            )
        elif mcap is None:
            lines.append(
                f"PE（静）: [数据缺失: 分析日PE(静)（{mcap_gap}）]"
                f"（{year} 年报归母净利润 {_yi(annual_profit)} 亿元）"
            )
        else:
            lines.append(
                f"PE（静）: {mcap / annual_profit:.2f}"
                f"（{year} 年报归母净利润 {_yi(annual_profit)} 亿元）"
            )
    return lines


def _multi_period_table(
    rows: list[dict], raw_bars: list[dict]
) -> list[str]:
    if not rows or not raw_bars:
        return []
    raw_by_date = {bar["date"]: bar["close"] for bar in raw_bars if bar.get("date")}
    lines = [
        "",
        "## 近几期估值（期末未复权收盘）",
        "| 期间 | 期末收盘 | EPS(累计) | BPS | PE(TTM) | PB |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    rendered = False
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
            period_ttm / period_shares if period_ttm and period_ttm > 0 else None
        )
        period_bps = row["equity"] / period_shares
        period_pe = (
            period_close / period_eps if period_eps and period_eps > 0 else None
        )
        period_pb = (
            period_close / period_bps if period_bps and period_bps > 0 else None
        )
        lines.append(
            f"| {row['date']} | {period_close:.2f} | "
            f"{_fmt_num(row['eps'])} | {_fmt_num(period_bps)} | "
            f"{_fmt_num(period_pe)} | {_fmt_num(period_pb)} |"
        )
        rendered = True
    if not rendered:
        return []
    return lines


def _valuation_snapshot(code: str, curr_date: str, *, include_table: bool = False) -> dict[str, Any]:
    price = _fetch_raw_price(code, curr_date)
    close = price["close"]
    close_date = pd.Timestamp(price["date"]) if price.get("date") else None

    chinese_cache: dict[str, Any] = {"rows": None}

    def get_chinese_rows() -> list[dict]:
        if chinese_cache["rows"] is None:
            chinese_cache["rows"] = _sina_valuation_rows(code, curr_date)
        return chinese_cache["rows"]

    share_info = _resolve_shares(code, curr_date, get_chinese_rows)
    shares = share_info["shares"]
    ex_dates = share_info["ex_dates"]

    mcap = None
    mcap_gap = "缺收盘价或总股本"
    if close is not None and shares is not None and close_date is not None:
        later = [d for d in ex_dates if d > close_date]
        if later:
            mcap_gap = (
                f"{later[-1]:%Y-%m-%d} 送转股或配股除权，最近的收盘价是 "
                f"{close_date:%Y-%m-%d} 除权前的，和现在的股本对不上"
            )
        else:
            mcap = close * shares

    balance_df, income_df = _load_sina_field_frames(code, curr_date)
    balance_field = _has_field_columns(balance_df, _PARENT_EQUITY_FIELDS)
    income_field = _has_field_columns(income_df, _PARENT_PROFIT_FIELDS)
    chinese_rows = get_chinese_rows() if (not balance_field or not income_field or include_table) else []

    lines = [f"## 分析日估值（按 {curr_date} 当时已知的数据计算）"]

    if price["failed"]:
        lines.append(
            f"收盘价: [数据缺失: {curr_date} 及之前的收盘价"
            "（未复权日线接口都没取到，可能是接口临时不通）]"
        )
    elif close is None:
        lines.append(
            f"收盘价: [数据缺失: {curr_date} 及之前的收盘价"
            f"（{_RAW_WINDOW_NOTE}）]"
        )
    else:
        note = f"{price['date']} 收盘，不复权"
        gap = (pd.Timestamp(curr_date) - close_date).days
        if gap > _STALE_CLOSE_DAYS:
            note += f"；比分析日早 {gap} 天，可能停牌或行情有缺口"
        lines.append(f"收盘价: {close:g} 元（{note}）")

    if shares is None:
        lines.append(f"总股本: [数据缺失: 分析日总股本（{share_info['reason']}）]")
    else:
        lines.append(_share_line(shares, share_info["share_date"], share_info["note"]))

    if mcap is not None:
        lines.append(f"总市值: {_yi(mcap)} 亿元（收盘价 × 总股本）")
    else:
        lines.append(f"总市值: [数据缺失: 分析日总市值（{mcap_gap}）]")

    if balance_field:
        lines.append(_pb_from_field_balance(balance_df, shares, mcap, mcap_gap))
    elif chinese_rows:
        lines.append(_pb_from_chinese_rows(chinese_rows, shares, mcap, mcap_gap))
    else:
        lines.append("PB（MRQ）: [数据缺失: 分析日之前已公布的资产负债表]")

    if income_field:
        lines.extend(_pe_from_field_income(income_df, mcap, mcap_gap))
    elif chinese_rows:
        lines.extend(_pe_from_chinese_rows(chinese_rows, mcap, mcap_gap))
    else:
        lines.extend(
            [
                "PE（TTM）: [数据缺失: 分析日之前已公布的利润表]",
                "PE（静）: [数据缺失: 分析日之前已公布的年报]",
            ]
        )

    if include_table and chinese_rows and price.get("bars"):
        lines.extend(_multi_period_table(chinese_rows, price["bars"]))

    lines.append(
        "说明: 财报只用分析日之前已公布的各期，但较早各期的数字可能是后来更正过的口径；"
        "A+H 股公司的总市值按 A 股收盘价 × 全部股份估算。"
    )
    if share_info["note"]:
        lines.append(f"说明: {share_info['note']}。")

    latest_period = ""
    if balance_field:
        try:
            latest_period = pd.Timestamp(balance_df.iloc[0]["报告日"]).strftime("%Y-%m-%d")
        except Exception:
            latest_period = ""
    elif chinese_rows:
        latest_period = str(chinese_rows[0]["date"])
    elif isinstance(balance_df, pd.DataFrame) and not balance_df.empty:
        try:
            latest_period = pd.Timestamp(balance_df.iloc[0]["报告日"]).strftime("%Y-%m-%d")
        except Exception:
            latest_period = ""

    pe_ttm = None
    pb = None
    ttm_ni = None
    method = ""
    common_equity = None
    if income_field and mcap is not None:
        ttm_ni, method = _ttm_parent_profit(income_df)
        if ttm_ni is not None and ttm_ni > 0:
            pe_ttm = mcap / ttm_ni
    elif chinese_rows and mcap is not None:
        ttm_ni, method = _ttm_net_profit(chinese_rows)
        if ttm_ni is not None and ttm_ni > 0:
            pe_ttm = mcap / ttm_ni
    if balance_field:
        try:
            row = balance_df.iloc[0]
            parent_equity = _first_value(row, _PARENT_EQUITY_FIELDS)
            preferred = _finite_float(row.get("PREST")) or 0.0
            perpetual = _finite_float(row.get("PERBOND")) or 0.0
            if parent_equity is not None:
                common_equity = parent_equity - preferred - perpetual
            other = _finite_float(row.get("OTHEQUIN"))
            unlabelled = (other or 0.0) - preferred - perpetual
            preferred_raw = _finite_float(row.get("PREST"))
            perpetual_raw = _finite_float(row.get("PERBOND"))
            unsure = unlabelled > 0 and (preferred_raw is None or perpetual_raw is None)
            if common_equity is not None and common_equity > 0 and not unsure and mcap is not None:
                pb = mcap / common_equity
        except Exception:
            pass
    elif chinese_rows:
        latest = chinese_rows[0]
        common_equity = latest["equity"]
        if common_equity > 0 and mcap is not None:
            pb = mcap / common_equity

    return {
        "code": code,
        "curr_date": str(curr_date)[:10],
        "price": price,
        "close": close,
        "close_date": price.get("date"),
        "shares": shares,
        "share_date": share_info["share_date"],
        "share_note": share_info["note"],
        "ex_dates": ex_dates,
        "mcap": mcap,
        "mcap_gap": mcap_gap,
        "pb": pb,
        "pe_ttm": pe_ttm,
        "pe_static": None,
        "ttm_net_profit": ttm_ni,
        "common_equity": common_equity,
        "latest_period": latest_period,
        "method": method,
        "lines": lines,
        "bars": price.get("bars") or [],
        "balance_field": balance_field,
        "income_field": income_field,
        "chinese_rows": chinese_rows,
    }


def _historical_valuation_lines(
    code: str, curr_date: str, *, include_table: bool = True
) -> list[str]:
    return _valuation_snapshot(code, curr_date, include_table=include_table)["lines"]


def historical_fundamentals_text(code: str, curr_date: str) -> str:
    lines = [
        f"# Company Fundamentals for {code} (A-stock)",
        f"# 分析日期: {curr_date}（复盘历史）",
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "历史分析已略去实时行情、估值、财务快照和机构一致预期（腾讯、通达信、东财、同花顺）："
        f"上游仅提供当前快照，不能作为 {curr_date} 当天的事实。下面的估值按分析日当时已知的数据重新计算。",
        "",
    ]
    lines.extend(_historical_valuation_lines(code, curr_date, include_table=True))
    return "\n".join(lines)


def historical_valuation_text(code: str, curr_date: str) -> str:
    lines = [
        f"# 历史估值 {code} | 分析日 {str(curr_date)[:10]}",
        "# 口径: 未复权收盘价 + 分析日之前已公布财报（实际公告/入库时间截断）",
        "",
    ]
    lines.extend(_historical_valuation_lines(code, curr_date, include_table=True))
    return "\n".join(lines)


def industry_valuation_snapshot(code: str, curr_date: str) -> dict | None:
    """PE/PB snapshot for one code on ``curr_date`` using the shared rules."""
    snap = _valuation_snapshot(code, curr_date, include_table=False)
    if snap["close"] is None:
        return None
    if not snap["balance_field"] and not snap["income_field"] and not snap["chinese_rows"]:
        return None
    if snap["shares"] is None:
        return None
    return {
        "code": code,
        "raw_close": snap["close"],
        "raw_date": snap["close_date"],
        "latest_period": snap["latest_period"],
        "pe": snap["pe_ttm"],
        "pb": snap["pb"],
        "ttm_eps": (
            snap["ttm_net_profit"] / snap["shares"]
            if snap["ttm_net_profit"] is not None and snap["shares"]
            else None
        ),
        "bps": (
            snap["common_equity"] / snap["shares"]
            if snap["common_equity"] is not None and snap["shares"]
            else None
        ),
        "method": snap["method"],
    }
