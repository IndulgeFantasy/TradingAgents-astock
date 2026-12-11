"""Pure formatting / date-filter helpers for playwright A-stock tools.

Kept separate from the @tool wrappers so the date math can be tested and
reused without importing the tool module or the HTTP client.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime


def _fmt_num(val, fmt: str = ".2f", default: str = "N/A") -> str:
    """Type-safe number formatting. Returns default for None/str/invalid values."""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return f"{val:{fmt}}"
    try:
        return f"{float(val):{fmt}}"
    except (ValueError, TypeError):
        return default


def _now() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _data_time_line(result: dict, label: str = "获取时间") -> str:
    """返回数据时间标注行。

    服务端 SWR stale 命中时, 响应含 stale/fetched_at(真实抓取时刻)——
    必须标注, 防止 LLM 把旧数据当最新数据; 否则渲染层"获取时间=现在"会误导。
    应用层 F10 缓存命中同样标注真实抓取时刻。
    """
    if result.get("cache_hit") and result.get("fetched_at"):
        return f"# 数据时间: {result['fetched_at']} (应用缓存)"
    if result.get("stale") and result.get("fetched_at"):
        return f"# ⚠️ 数据时间: {result['fetched_at']} (缓存旧数据, 后台刷新中)"
    return f"# {label}: {_now()}"


# ── Historical-date helpers ────────────────────────────────────────────────
# These tools used to return the latest snapshot for every run.  For a
# historical analysis that silently feeds future data to the model.  Keep the
# filtering rules in one place so kline/chip/quarterly/levels behave alike.

def _parse_ymd(value) -> date | None:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _fetch_days_covering(days: int, curr_date: str) -> int:
    """How many latest K-lines to fetch so an as-of window is covered.

    The service returns the latest N bars.  For an old curr_date we must fetch
    enough history to reach it, then filter and keep the last ``days`` rows.
    """
    days = max(1, int(days))
    cutoff = _parse_ymd(curr_date)
    if cutoff is None:
        return days
    gap = (date.today() - cutoff).days
    if gap <= 0:
        return days
    # ~0.75 trading days per calendar day is a safe over-estimate; cap at the
    # service's practical 5000-row window.
    return max(days, min(5000, days + int(gap * 0.75) + 30))


def _filter_klines_as_of(records: list[dict], curr_date: str, days: int) -> list[dict]:
    cutoff = str(curr_date)[:10]
    filtered = [r for r in records if str(r.get("date", ""))[:10] <= cutoff]
    return filtered[-max(1, int(days)):]


def _statement_deadline(report_date) -> date | None:
    """Statutory disclosure deadline for a report period (conservative).

    Q1/Q3: +1 month, H1: +2 months, annual: +4 months, using month-end.
    """
    d = _parse_ymd(report_date)
    if d is None:
        return None
    lag = {3: 1, 6: 2, 9: 1, 12: 4}.get(d.month, 4)
    month_index = d.month - 1 + lag
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, monthrange(year, month)[1])


def _filter_quarterly_as_of(data: list[dict], curr_date: str) -> list[dict]:
    cutoff = _parse_ymd(curr_date)
    if cutoff is None:
        return data
    filtered = []
    for entry in data:
        deadline = _statement_deadline(entry.get("report_date"))
        if deadline is not None and deadline < cutoff:
            filtered.append(entry)
    return filtered


def _filter_statement_periods_as_of(st: dict, curr_date: str) -> dict:
    """Filter a service ``balance_sheet``/``income_statement`` payload by date."""
    if not isinstance(st, dict):
        return st
    cutoff = _parse_ymd(curr_date)
    periods = list(st.get("periods") or [])
    if cutoff is None or not periods:
        return st if cutoff is None else {"periods": [], "items": {}, "yoy": {}}
    keep = []
    for i, period in enumerate(periods):
        deadline = _statement_deadline(period)
        if deadline is not None and deadline < cutoff:
            keep.append(i)
    if len(keep) == len(periods):
        return st
    filtered = dict(st)
    filtered["periods"] = [periods[i] for i in keep]
    for key in ("items", "yoy"):
        values = st.get(key) or {}
        if isinstance(values, dict):
            filtered[key] = {
                name: (
                    [vals[i] for i in keep]
                    if isinstance(vals, list) and len(vals) == len(periods)
                    else vals
                )
                for name, vals in values.items()
            }
    return filtered


def _historical_notice(curr_date: str, what: str) -> str:
    """Return the project's standard snapshot warning, or '' for today."""
    from tradingagents.dataflows.a_stock import _is_historical, _snapshot_notice

    if _is_historical(curr_date):
        return _snapshot_notice(curr_date, what)
    return ""
