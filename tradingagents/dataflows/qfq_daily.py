"""One shared forward-adjusted (qfq) daily series per code and fetch day.

The K-line tool, technical indicators and pattern analysis used to read
different series: playwright/Eastmoney for K-lines, mootdx/Sina for indicators.
That let the two disagree on the current session and on adjustment, so an
indicator could end at yesterday's close while the K-line already had today's.

This module owns the data access and its cache.  Playwright is the primary
source (same as ``get_stock_kline_full``); Tencent's qfq endpoint is the only
fallback.  Raw daily bars are deliberately not used: mixing unadjusted prices
into a qfq series fabricates indicator jumps across ex-dividend dates.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pandas as pd

from tradingagents.dataflows import cache_store
from tradingagents.dataflows.config import get_data_cache_dir

logger = logging.getLogger(__name__)

# Bump when the cached payload or bar semantics change.
QFQ_CONTRACT_VERSION = 1
CACHE_KIND = "qfq"
_DEFAULT_MIN_BARS = 300
_MAX_FETCH_BARS = 5_000
_TODAY_TTL_SECONDS = 300
_AFTER_CLOSE_TTL_SECONDS = 1_800
_OLDER_TTL_SECONDS = 6 * 3_600

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.RLock()


@dataclass
class QfqSeries:
    """Forward-adjusted daily bars, plus where they came from."""

    code: str
    bars: list[dict[str, Any]]
    source: str
    basis: str
    as_of: str
    fetched_at: str
    revision: str
    stock_name: str = ""
    limit_prices: dict[str, Any] = field(default_factory=dict)
    warning: str = ""

    def to_dataframe(self) -> pd.DataFrame:
        """OHLCV frame in the shape ``stockstats`` expects."""
        if not self.bars:
            return pd.DataFrame(
                columns=["Date", "Open", "High", "Low", "Close", "Volume"]
            )
        frame = pd.DataFrame(self.bars)
        frame["Date"] = pd.to_datetime(frame["date"])
        frame = frame.rename(
            columns={
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
                "volume": "Volume",
            }
        )
        return frame[
            ["Date", "Open", "High", "Low", "Close", "Volume"]
        ].sort_values("Date")


def _today() -> str:
    return date.today().isoformat()


def _fetch_days(curr_date: str, min_bars: int) -> int:
    try:
        gap = max(0, (date.today() - date.fromisoformat(str(curr_date)[:10])).days)
    except ValueError:
        gap = 0
    needed = int(min_bars) + int(gap * 0.75) + 30
    return min(_MAX_FETCH_BARS, max(_DEFAULT_MIN_BARS, needed))


def _cache_path(code: str, fetch_day: str) -> Path:
    return Path(get_data_cache_dir()) / "qfq" / code / f"{fetch_day}.json"


def _lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _ttl_seconds(fetch_day: str, now: datetime) -> int:
    if fetch_day == date.today().isoformat():
        return (
            _TODAY_TTL_SECONDS
            if now.time() < time(15, 30)
            else _AFTER_CLOSE_TTL_SECONDS
        )
    return _OLDER_TTL_SECONDS


def _fresh(payload: dict[str, Any], fetch_day: str, now: datetime) -> bool:
    if payload.get("contract_version") != QFQ_CONTRACT_VERSION:
        return False
    try:
        fetched = datetime.fromisoformat(str(payload.get("fetched_at")))
    except (TypeError, ValueError):
        return False
    return (now - fetched).total_seconds() < _ttl_seconds(fetch_day, now)


def _has_turnover(bars: list[dict[str, Any]]) -> bool:
    return any(bar.get("turnover") is not None for bar in bars)


def _normalise_bars(raw: Any) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    if not raw:
        return bars
    for item in raw:
        if not isinstance(item, dict):
            continue
        day = str(item.get("date") or item.get("Date") or "")[:10]
        try:
            close = float(item.get("close", item.get("Close")))
            open_ = float(item.get("open", item.get("Open")))
            high = float(item.get("high", item.get("High")))
            low = float(item.get("low", item.get("Low")))
        except (TypeError, ValueError):
            continue
        if not day or close <= 0:
            continue
        volume = item.get("volume", item.get("Volume"))
        try:
            volume = float(volume) if volume is not None else None
        except (TypeError, ValueError):
            volume = None
        turnover = item.get("turnover")
        try:
            turnover = float(turnover) if turnover is not None else None
        except (TypeError, ValueError):
            turnover = None
        bars.append(
            {
                "date": day,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
                "turnover": turnover,
                "amount": item.get("amount"),
                "pctChg": item.get("pctChg"),
                "amplitude": item.get("amplitude"),
            }
        )
    bars = sorted({bar["date"]: bar for bar in bars}.values(), key=lambda b: b["date"])
    # Tencent does not ship pctChg/amplitude; derive them from the closes so
    # consumers can keep one table shape.  Turnover stays absent, not zero.
    previous = None
    for bar in bars:
        if previous:
            if bar.get("pctChg") is None:
                bar["pctChg"] = (bar["close"] / previous["close"] - 1) * 100
            if bar.get("amplitude") is None:
                bar["amplitude"] = (
                    (bar["high"] - bar["low"]) / previous["close"] * 100
                )
        previous = bar
    return bars


def _from_playwright(code: str, fetch_days: int) -> QfqSeries | None:
    try:
        from tradingagents.dataflows.playwright_vendor import _get_client

        result = _get_client().stock_kline_full(code, fetch_days, fqt=1)
    except Exception as exc:
        logger.warning(
            "qfq: playwright K-line failed for %s: %s", code, str(exc)[:200]
        )
        return None
    if not result.get("success"):
        logger.warning(
            "qfq: playwright K-line returned an error for %s: %s",
            code,
            str(result.get("error"))[:200],
        )
        return None
    bars = _normalise_bars(result.get("data"))
    if not bars:
        return None
    last = bars[-1]["date"]
    return QfqSeries(
        code=code,
        bars=bars,
        source="playwright/eastmoney",
        basis="qfq",
        as_of=last,
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        revision="preliminary" if last >= _today() else "final",
        stock_name=str(result.get("stock_name") or ""),
        limit_prices=dict(result.get("limit_prices") or {}),
        warning=str(result.get("warning") or ""),
    )


def _from_tencent(code: str, fetch_days: int) -> QfqSeries | None:
    try:
        from tradingagents.dataflows.a_stock import _tencent_qfq_kline

        frame = _tencent_qfq_kline(code, datalen=fetch_days)
    except Exception as exc:
        logger.warning(
            "qfq: Tencent fallback failed for %s: %s", code, str(exc)[:200]
        )
        return None
    if frame is None or frame.empty:
        return None
    bars = _normalise_bars(
        [
            {
                "date": str(row.get("Date"))[:10],
                "open": row.get("Open"),
                "high": row.get("High"),
                "low": row.get("Low"),
                "close": row.get("Close"),
                "volume": row.get("Volume"),
            }
            for _, row in frame.iterrows()
        ]
    )
    if not bars:
        return None
    last = bars[-1]["date"]
    return QfqSeries(
        code=code,
        bars=bars,
        source="tencent/qfq",
        basis="qfq",
        as_of=last,
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        revision="preliminary" if last >= _today() else "final",
        warning="Tencent qfq fallback; turnover/limit prices are unavailable.",
    )


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _series_payload(series: QfqSeries) -> dict[str, Any]:
    return {
        "contract_version": QFQ_CONTRACT_VERSION,
        "code": series.code,
        "source": series.source,
        "basis": series.basis,
        "as_of": series.as_of,
        "fetched_at": series.fetched_at,
        "revision": series.revision,
        "stock_name": series.stock_name,
        "limit_prices": series.limit_prices,
        "warning": series.warning,
        "bars": series.bars,
    }


def _cache_limits() -> tuple[int, int, float]:
    import os

    try:
        max_files = int(os.getenv("TRADINGAGENTS_QFQ_CACHE_MAX_FILES", "2000"))
        max_bytes = int(
            os.getenv("TRADINGAGENTS_QFQ_CACHE_MAX_BYTES", "500000000")
        )
        max_age_days = float(
            os.getenv("TRADINGAGENTS_QFQ_CACHE_MAX_AGE_DAYS", "14")
        )
    except (TypeError, ValueError):
        max_files, max_bytes, max_age_days = 2000, 500_000_000, 14.0
    return max_files, max_bytes, max(0.0, max_age_days) * 86_400.0


def migrate_legacy_cache(cache_dir: str | Path | None = None) -> int:
    root = Path(cache_dir) if cache_dir is not None else Path(get_data_cache_dir())
    base = root / "qfq"
    if not base.exists():
        return 0
    max_files, max_bytes, max_age = _cache_limits()
    migrated = 0
    now = datetime.now()
    for path in base.glob("*/*.json"):
        if not path.is_file():
            continue
        payload = _read_cache(path)
        if not payload or payload.get("contract_version") != QFQ_CONTRACT_VERSION:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        code = str(payload.get("code") or path.parent.name)
        fetch_day = str(path.stem)[:10]
        if not code or not fetch_day:
            continue
        if not _fresh(payload, fetch_day, now):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        try:
            cache_store.cache_put(
                root,
                CACHE_KIND,
                CACHE_KIND,
                [code, fetch_day],
                payload,
                version=QFQ_CONTRACT_VERSION,
                ttl_seconds=_ttl_seconds(fetch_day, now),
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age,
            )
            path.unlink(missing_ok=True)
            migrated += 1
        except Exception:
            continue
    return migrated


def _series_from_payload(payload: dict[str, Any]) -> QfqSeries | None:
    bars = payload.get("bars")
    if not isinstance(bars, list) or not bars:
        return None
    return QfqSeries(
        code=str(payload.get("code") or ""),
        bars=[bar for bar in bars if isinstance(bar, dict)],
        source=str(payload.get("source") or "unknown"),
        basis=str(payload.get("basis") or "qfq"),
        as_of=str(payload.get("as_of") or ""),
        fetched_at=str(payload.get("fetched_at") or ""),
        revision=str(payload.get("revision") or "final"),
        stock_name=str(payload.get("stock_name") or ""),
        limit_prices=dict(payload.get("limit_prices") or {}),
        warning=str(payload.get("warning") or ""),
    )


def get_qfq_daily(
    code: str,
    curr_date: str,
    min_bars: int = _DEFAULT_MIN_BARS,
    *,
    require_turnover: bool = False,
    refresh: bool = False,
) -> QfqSeries | None:
    """Return qfq daily bars up to ``curr_date`` from one shared cache.

    ``min_bars`` is the number of bars the caller needs; the cache may hold
    more.  ``require_turnover`` makes a Tencent-only cache entry retry
    playwright, because Tencent does not ship turnover.  There is no raw
    fallback: if both sources fail, the caller sees ``None``.
    """
    code = str(code or "").strip()
    curr_date = str(curr_date or "")[:10]
    if not code or not curr_date:
        return None
    try:
        date.fromisoformat(curr_date)
    except ValueError:
        return None

    fetch_day = _today()
    fetch_days = _fetch_days(curr_date, int(min_bars))
    cache_dir = get_data_cache_dir()
    key = f"{code}|{fetch_day}"
    now = datetime.now()
    ttl = _ttl_seconds(fetch_day, now)
    max_files, max_bytes, max_age = _cache_limits()

    with _lock_for(key):
        payload = None
        if not refresh:
            hit = cache_store.cache_get(
                cache_dir,
                CACHE_KIND,
                CACHE_KIND,
                [code, fetch_day],
                version=QFQ_CONTRACT_VERSION,
                ttl_seconds=ttl,
            )
            if hit is not None and isinstance(hit.value, dict):
                payload = hit.value
            else:
                legacy_path = _cache_path(code, fetch_day)
                if legacy_path.exists():
                    legacy = _read_cache(legacy_path)
                    if legacy and _fresh(legacy, fetch_day, now):
                        payload = legacy
                        try:
                            fetched_ts = datetime.fromisoformat(
                                str(legacy.get("fetched_at"))
                            ).timestamp()
                            cache_store.cache_put(
                                cache_dir,
                                CACHE_KIND,
                                CACHE_KIND,
                                [code, fetch_day],
                                legacy,
                                version=QFQ_CONTRACT_VERSION,
                                ttl_seconds=ttl,
                                fetched_at=fetched_ts,
                                max_files=max_files,
                                max_bytes=max_bytes,
                                max_age_seconds=max_age,
                            )
                            legacy_path.unlink(missing_ok=True)
                        except Exception:
                            pass
        series = _series_from_payload(payload) if payload else None
        usable = bool(
            series
            and payload
            and payload.get("contract_version") == QFQ_CONTRACT_VERSION
            and len(series.bars) >= int(min_bars)
            and (not require_turnover or _has_turnover(series.bars))
        )
        if not usable:
            series = _from_playwright(code, fetch_days)
            if series is None:
                series = _from_tencent(code, fetch_days)
            if series is None:
                return None
            try:
                cache_store.cache_put(
                    cache_dir,
                    CACHE_KIND,
                    CACHE_KIND,
                    [code, fetch_day],
                    _series_payload(series),
                    version=QFQ_CONTRACT_VERSION,
                    ttl_seconds=ttl,
                    max_files=max_files,
                    max_bytes=max_bytes,
                    max_age_seconds=max_age,
                )
            except Exception:
                pass

        if series is None:
            return None
        selected = [bar for bar in series.bars if str(bar.get("date")) <= curr_date]
        if not selected:
            return None
        # Keep the source metadata, but report the last bar actually returned.
        series.bars = selected
        series.as_of = str(selected[-1].get("date") or series.as_of)
        if not series.stock_name:
            series.stock_name = ""
        return series


__all__ = ["QFQ_CONTRACT_VERSION", "QfqSeries", "get_qfq_daily"]
