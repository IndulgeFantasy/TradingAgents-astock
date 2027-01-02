"""Point-in-time data gathering for the deterministic market regime layer.

Responsibilities:
- fetch daily index bars as of ``cutoff`` (Tencent qfq, then Sina fallback);
- read same-day extras (breadth / turnover / margin) from a
  ``market_overview`` PIT snapshot when one was captured on that exact date;
- persist computed regimes keyed by their trade date for later reviews.

No LLM calls here.  All classification logic lives in
``tradingagents.compute.market_regime``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime
import re
from typing import Any, Mapping

from tradingagents.compute.market_regime import (
    MARKET_INDEX_NAMES,
    MARKET_REGIME_VERSION,
    compute_market_regime,
    render_market_regime,
)

# (name, code, market prefix) — same seven indices as get_market_context.
MARKET_INDEX_SPECS: tuple[tuple[str, str, str], ...] = (
    ("上证指数", "000001", "sh"),
    ("沪深300", "000300", "sh"),
    ("深证成指", "399001", "sz"),
    ("创业板指", "399006", "sz"),
    ("科创50", "000688", "sh"),
    ("中证500", "000905", "sh"),
    ("国证2000", "399303", "sz"),
)

def _today() -> date:
    return date.today()


def _valid_day(value: Any) -> str | None:
    text = str(value or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _to_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("%", "")
        if not text:
            return None
        value = text
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def load_index_kline_records(
    code: str,
    prefix: str,
    cutoff: str,
    *,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch daily index bars up to ``cutoff`` (Tencent qfq → Sina fallback)."""
    from tradingagents.dataflows import a_stock

    frame = None
    for loader in (
        lambda: a_stock._tencent_qfq_kline(
            code,
            end_date=cutoff,
            prefix=prefix,
            datalen=120,
            timeout=timeout,
        ),
        # Sina always returns the latest N bars and only filters client-side;
        # request enough history (~3 years) so an older cutoff is covered.
        lambda: a_stock._sina_kline_fallback(
            code,
            end_date=cutoff,
            prefix=prefix,
            datalen=800,
            timeout=timeout,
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
    records: list[dict[str, Any]] = []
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
        if close <= 0:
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


def load_index_series(
    cutoff: str,
    *,
    timeout: float = 6.0,
    max_wait: float = 9.0,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Fetch all seven index series concurrently with a bounded total wait."""
    series: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    specs = list(MARKET_INDEX_SPECS)

    def _one(name: str, code: str, prefix: str) -> list[dict[str, Any]]:
        return load_index_kline_records(code, prefix, cutoff, timeout=timeout)

    executor = ThreadPoolExecutor(max_workers=len(specs))
    try:
        future_map = {
            executor.submit(_one, name, code, prefix): (name, code)
            for name, code, prefix in specs
        }
        done, pending = wait(future_map, timeout=max_wait)
        for future in pending:
            future.cancel()
            name, code = future_map[future]
            errors[name] = "timeout"
        for future in done:
            name, _code = future_map[future]
            try:
                records = future.result()
            except Exception as exc:  # pragma: no cover - defensive
                errors[name] = f"{type(exc).__name__}: {exc}"
                continue
            if records:
                series[name] = records
            else:
                errors[name] = "no_data"
    finally:
        # Never wait for a stuck request after the total budget elapsed.
        executor.shutdown(wait=False, cancel_futures=True)
    return series, errors


def market_overview_extras(
    data: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalise raw market-overview fields into regime extras (JSON-safe)."""
    extras: dict[str, Any] = {}
    source = extra if isinstance(extra, Mapping) else {}
    amount = _to_number(source.get("两市成交额(亿)"))
    if amount is not None:
        extras["total_amount_yi"] = amount
    up = _to_number(source.get("上涨家数"))
    if up is not None:
        extras["up_count"] = int(round(up))
    down = _to_number(source.get("下跌家数"))
    if down is not None:
        extras["down_count"] = int(round(down))
    margin = _to_number(source.get("融资余额(亿)"))
    if margin is not None:
        extras["margin_balance_yi"] = margin
    north = _to_number(source.get("北向资金净买入合计(亿)"))
    if north is not None:
        extras["north_net_yi"] = north
    sectors = source.get("领涨板块")
    if isinstance(sectors, list):
        extras["top_sectors"] = [str(item) for item in sectors[:5]]
    return extras


def _snapshot_fresh(snapshot: Mapping[str, Any]) -> bool:
    captured = str(snapshot.get("captured_at") or "").strip()
    if not captured:
        return False
    try:
        captured_dt = datetime.fromisoformat(captured)
    except ValueError:
        return False
    if captured_dt.tzinfo is not None:
        captured_dt = captured_dt.astimezone().replace(tzinfo=None)
    age = (datetime.now() - captured_dt).total_seconds()
    return 0 <= age <= 300


def _available_extras_for_date(cutoff: str) -> dict[str, Any]:
    """Read extras from a market_overview snapshot captured on the exact date."""
    try:
        from tradingagents.dataflows.pit_store import load_snapshot

        snapshot = load_snapshot("market_overview", cutoff)
    except Exception:
        return {}
    if not snapshot or str(snapshot.get("trade_date") or "")[:10] != cutoff:
        return {}
    payload = snapshot.get("payload") or {}
    extras = payload.get("extras")
    return dict(extras) if isinstance(extras, Mapping) else {}


def _empty_regime(curr_date: str, reason: str) -> dict[str, Any]:
    return {
        "version": MARKET_REGIME_VERSION,
        "available": False,
        "source": "unavailable",
        "requested_date": curr_date,
        "as_of": None,
        "benchmark": {
            "name": None,
            "as_of": None,
            "close": None,
            "change_pct": None,
            "ret20_pct": None,
            "ret60_pct": None,
            "ma20": None,
            "ma60": None,
        },
        "trend": None,
        "risk_appetite": None,
        "volatility": None,
        "volatility_20d_annual_pct": None,
        "liquidity": None,
        "breadth": None,
        "style": {
            "size": None,
            "size_spread_20d_pct": None,
            "growth": None,
            "growth_spread_20d_pct": None,
        },
        "limit_up_count": None,
        "limit_down_count": None,
        "margin_balance_yi": None,
        "north_net_yi": None,
        "top_sectors": None,
        "confidence": "low",
        "coverage": {
            "covered_indices": 0,
            "total_indices": len(MARKET_INDEX_NAMES),
            "indices": [],
            "missing_indices": list(MARKET_INDEX_NAMES),
        },
        "indices": {},
        "missing_fields": [reason],
    }


def build_market_regime(
    curr_date: str,
    *,
    now: date | None = None,
) -> dict[str, Any]:
    """Compute or load the deterministic regime for ``curr_date``.

    Returns ``{"text": <rendered block>, "data": <regime dict>}``.  Never
    raises for data-source failures: missing inputs stay explicit.
    """
    cutoff = _valid_day(curr_date)
    if cutoff is None:
        data = _empty_regime(str(curr_date or "")[:10], "日期格式无效（应为 yyyy-mm-dd）")
        return {"text": render_market_regime(data), "data": data}

    today = now or _today()
    today_iso = today.isoformat()

    # 1) Same-date persisted regime snapshot (point-in-time replay / short cache).
    try:
        from tradingagents.dataflows.pit_store import load_snapshot, save_snapshot

        snapshot = load_snapshot("market_regime", cutoff)
    except Exception:
        snapshot = None
        save_snapshot = None  # type: ignore[assignment]
    if snapshot and str(snapshot.get("trade_date") or "")[:10] == cutoff:
        payload = snapshot.get("payload") or {}
        data = payload.get("data")
        if isinstance(data, dict):
            text = str(payload.get("text") or "").strip() or render_market_regime(data)
            reuse = cutoff != today_iso or now is not None or _snapshot_fresh(snapshot)
            if reuse:
                return {"text": text, "data": data}

    # 2) Build from index bars as of cutoff + exact-date market snapshot extras.
    series, errors = load_index_series(cutoff)
    extras = _available_extras_for_date(cutoff)
    source = "index_kline"
    if not series:
        source = "unavailable"
    regime = compute_market_regime(
        series,
        as_of=cutoff,
        extras=extras,
        source=source,
    )
    if errors and series:
        regime["source"] = "index_kline_partial"
    if errors:
        regime["load_errors"] = errors
    text = render_market_regime(regime)
    result = {"text": text, "data": regime}

    # 3) Persist only current-day computations so historical dates never gain a
    #    snapshot that implies it was captured at that time.
    if cutoff == today_iso and save_snapshot is not None:
        covered = (regime.get("coverage") or {}).get("covered_indices", 0)
        try:
            save_snapshot(
                "market_regime",
                cutoff,
                {"text": text, "data": regime},
                source=str(regime.get("source") or "index_kline"),
                status="ok" if covered == len(MARKET_INDEX_NAMES) else "partial",
            )
        except Exception:
            pass
    return result


__all__ = [
    "MARKET_INDEX_SPECS",
    "build_market_regime",
    "load_index_kline_records",
    "load_index_series",
    "market_overview_extras",
]
