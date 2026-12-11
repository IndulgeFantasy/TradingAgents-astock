"""Publication-date filtering for news-like tools.

A news source that only offers "the latest" items must not be read as an
as-of snapshot.  These helpers parse the date formats the A-share sources
actually return and drop undated or future items for historical analyses.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

_FULL_DATE_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})"
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_MONTH_DAY_RE = re.compile(r"^(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$")
_CN_FULL_DATE_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日")
_CN_MONTH_DAY_RE = re.compile(r"^(\d{1,2})月(\d{1,2})日")
_TIME_ONLY_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_RELATIVE_RE = re.compile(r"(\d+)\s*(分钟|小时|天)前")


def parse_publish_date(
    value: Any,
    *,
    ref_date: date,
    today: date | None = None,
) -> date | None:
    """Parse a source date; ``None`` means the item cannot be placed in time."""
    today = today or date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        text = str(int(value))
    else:
        text = str(value or "").strip()
    if not text:
        return None

    match = _FULL_DATE_RE.match(text)
    if match:
        year, month, day = (int(match.group(i)) for i in (1, 2, 3))
        try:
            return date(year, month, day)
        except ValueError:
            return None

    match = _CN_FULL_DATE_RE.match(text)
    if match:
        year, month, day = (int(match.group(i)) for i in (1, 2, 3))
        try:
            return date(year, month, day)
        except ValueError:
            return None

    match = _MONTH_DAY_RE.match(text) or _CN_MONTH_DAY_RE.match(text)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        try:
            candidate = date(ref_date.year, month, day)
        except ValueError:
            return None
        # A December item read in January belongs to the previous year.
        if candidate > ref_date:
            try:
                candidate = date(ref_date.year - 1, month, day)
            except ValueError:
                return None
        return candidate

    if _TIME_ONLY_RE.match(text) or _RELATIVE_RE.search(text):
        # Relative/time-only text describes "now", not a historical date.
        return ref_date if ref_date == today else None

    if text.isdigit():
        # Compact calendar dates (20261211 / 20261211103000) are common in
        # Chinese feeds; do not mistake them for Unix timestamps.
        if len(text) in (8, 14) and text[:2] in ("19", "20"):
            try:
                return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
            except ValueError:
                return None
        try:
            timestamp = int(text)
            if timestamp > 10_000_000_000:  # milliseconds
                timestamp //= 1000
            return datetime.fromtimestamp(timestamp).date()
        except (ValueError, OSError, OverflowError):
            return None

    return None


def filter_news_as_of(
    items: Iterable[Mapping[str, Any]],
    *,
    curr_date: str,
    look_back_days: int,
    keys: Sequence[str] = ("time", "date", "publish_time"),
    today: date | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Keep items whose publication date is inside the as-of window.

    For the current day, undated items are kept (they are "now").  For a
    historical day, an item without a date is dropped rather than guessed.
    Returns ``(kept, dropped_count)``.
    """
    today = today or date.today()
    current = date.fromisoformat(str(curr_date)[:10])
    start = current - timedelta(days=max(0, int(look_back_days)))

    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in items:
        raw = next(
            (item.get(key) for key in keys if item.get(key)),
            "",
        )
        published = parse_publish_date(raw, ref_date=current, today=today)
        if published is None:
            # Undated items are "now" only on the current day; for a
            # historical day they cannot be placed in time and are dropped.
            if current >= today:
                kept.append(dict(item))
            else:
                dropped += 1
            continue
        if current < today:
            if not (start <= published <= current):
                dropped += 1
                continue
        elif published > current:
            # A source date after "today" is a data error; dropping it keeps
            # a current-day run from seeing tomorrow's item.
            dropped += 1
            continue
        kept.append(dict(item))
    return kept, dropped


_URL_DATE_PATTERNS = (
    # Eastmoney: finance.eastmoney.com/a/202612113953264364.html
    re.compile(r"eastmoney\.com/a/(\d{4})(\d{2})(\d{2})\d+"),
    # 同花顺: stock.10jqka.com.cn/20261211/c682786347.shtml
    re.compile(r"10jqka\.com\.cn/(\d{4})(\d{2})(\d{2})/"),
    # Sina: finance.sina.com.cn/.../2026-12-11/doc-....shtml
    re.compile(r"sina\.com\.cn/(?:[^/]+/)*(\d{4})-(\d{2})-(\d{2})/"),
    # 证券时报/其他: /2026-12-11/ 或 /20261211/
    re.compile(r"/(\d{4})-(\d{2})-(\d{2})/"),
    re.compile(r"/(20\d{2})(\d{2})(\d{2})/"),
)


def infer_publish_date_from_url(url: Any) -> date | None:
    """Infer a publication date from a known article URL shape.

    Some article parsers do not expose ``publish_time``; Eastmoney IDs start
    with YYYYMMDD and 同花顺/新浪 put the date in the path.  This is a fallback
    only, and only for URL shapes where the date is unambiguous.
    """
    text = str(url or "")
    for pattern in _URL_DATE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    return None


def filter_news_window(
    items: Iterable[Mapping[str, Any]],
    *,
    start_date: str,
    end_date: str,
    keys: Sequence[str] = ("time", "date", "publish_time"),
    today: date | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Keep items published inside an explicit ``[start_date, end_date]``.

    Unlike :func:`filter_news_as_of`, an explicitly dated current-day window
    still applies its lower bound.  Undated items are kept only when the
    window ends today; for a historical window they are dropped, not guessed.
    """
    today = today or date.today()
    start = date.fromisoformat(str(start_date)[:10])
    end = date.fromisoformat(str(end_date)[:10])
    allow_undated = end >= today
    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in items:
        raw = next(
            (item.get(key) for key in keys if item.get(key)),
            "",
        )
        published = parse_publish_date(raw, ref_date=end, today=today)
        if published is None:
            if allow_undated:
                kept.append(dict(item))
            else:
                dropped += 1
            continue
        if start <= published <= end:
            kept.append(dict(item))
        else:
            dropped += 1
    return kept, dropped


def as_of_notice(dropped: int, start_date: str, curr_date: str) -> str:
    if dropped <= 0:
        return ""
    return (
        f"\n# 历史分析：已按发布日期过滤，略去 {dropped} 条无日期或不在 "
        f"{start_date}..{curr_date} 的条目（避免未来函数）\n"
    )


__all__ = [
    "as_of_notice",
    "filter_news_as_of",
    "filter_news_window",
    "infer_publish_date_from_url",
    "parse_publish_date",
]
