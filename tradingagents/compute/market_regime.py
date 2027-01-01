"""Deterministic A-share market regime computation (pure, no I/O).

The regime is an explicit, auditable classification derived only from daily
index bars and, when available, point-in-time market breadth / liquidity
extras.  It is not a forecast and it must never fill missing inputs with
today's values: unavailable fields stay ``None`` and are listed in
``missing_fields`` so the caller can show them as data gaps.

No pandas / numpy / network / filesystem access here.  Data fetching lives in
``tradingagents.dataflows.market_regime``.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

MARKET_REGIME_VERSION = 1

MARKET_INDEX_NAMES: tuple[str, ...] = (
    "上证指数",
    "沪深300",
    "深证成指",
    "创业板指",
    "科创50",
    "中证500",
    "国证2000",
)
# CSI300 is the preferred market benchmark; Shanghai Composite is the fallback.
BENCHMARK_ORDER: tuple[str, ...] = ("沪深300", "上证指数")

VOL_LOW_MAX_PCT = 15.0
VOL_HIGH_MIN_PCT = 30.0
LIQUIDITY_AMPLE_YI = 12000.0
LIQUIDITY_DRY_YI = 8000.0
BREADTH_BROAD_UP_PCT = 60.0
BREADTH_BROAD_DOWN_PCT = 40.0
STYLE_SPREAD_THRESHOLD_PCT = 2.0

_TREND_ZH = {"up": "上升", "range": "震荡", "down": "下行"}
_RISK_ZH = {"risk_on": "偏多 (risk-on)", "neutral": "中性", "risk_off": "偏空 (risk-off)"}
_VOL_ZH = {"low": "低", "medium": "中", "high": "高"}
_LIQUIDITY_ZH = {
    "ample": "放量/充裕",
    "normal": "中性",
    "dry": "缩量",
}
_BREADTH_ZH = {"broad_up": "普涨", "mixed": "分化", "broad_down": "普跌"}
_CONFIDENCE_ZH = {"high": "高", "medium": "中", "low": "低"}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "").replace("%", "")
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _to_int(value: Any) -> int | None:
    number = _to_float(value)
    if number is None:
        return None
    return int(round(number))


def _clean_bars(
    bars: Iterable[Mapping[str, Any]] | None,
    cutoff: str | None = None,
) -> list[dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {}
    for raw in bars or ():
        if not isinstance(raw, Mapping):
            continue
        day = str(raw.get("date") or "")[:10]
        if len(day) != 10:
            continue
        if cutoff and day > cutoff:
            continue
        close = _to_float(raw.get("close"))
        if close is None or close <= 0:
            continue
        open_ = _to_float(raw.get("open"))
        high = _to_float(raw.get("high"))
        low = _to_float(raw.get("low"))
        volume = _to_float(raw.get("volume")) or 0.0
        amount = _to_float(raw.get("amount"))
        by_date[day] = {
            "date": day,
            "open": open_ if open_ is not None and open_ > 0 else close,
            "high": high if high is not None and high > 0 else close,
            "low": low if low is not None and low > 0 else close,
            "close": close,
            "volume": volume,
            "amount": amount,
        }
    return [by_date[key] for key in sorted(by_date)]


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _pct_change(current: float, base: float | None) -> float | None:
    if base is None or base <= 0:
        return None
    return (current / base - 1.0) * 100.0


def _index_stats(bars: list[dict[str, Any]]) -> dict[str, Any]:
    closes = [bar["close"] for bar in bars]
    last = closes[-1]
    prev = closes[-2] if len(closes) >= 2 else None
    stat: dict[str, Any] = {
        "available": len(bars) >= 2,
        "bars": len(bars),
        "last_date": bars[-1]["date"] if bars else None,
        "close": round(last, 4) if bars else None,
        "change_pct": None,
        "ret20_pct": None,
        "ret60_pct": None,
        "ma20": None,
        "ma60": None,
        "above_ma20": None,
        "above_ma60": None,
    }
    if len(bars) < 2:
        return stat
    change = _pct_change(last, prev)
    stat["change_pct"] = round(change, 2) if change is not None else None
    if len(closes) > 20:
        ret20 = _pct_change(last, closes[-21])
        stat["ret20_pct"] = round(ret20, 2) if ret20 is not None else None
    if len(closes) > 60:
        ret60 = _pct_change(last, closes[-61])
        stat["ret60_pct"] = round(ret60, 2) if ret60 is not None else None
    if len(closes) >= 20:
        ma20 = _mean(closes[-20:])
        stat["ma20"] = round(ma20, 4)
        stat["above_ma20"] = last > ma20
    if len(closes) >= 60:
        ma60 = _mean(closes[-60:])
        stat["ma60"] = round(ma60, 4)
        stat["above_ma60"] = last > ma60
    return stat


def _pick_benchmark(
    cleaned: Mapping[str, list[dict[str, Any]]]
) -> tuple[str | None, list[dict[str, Any]]]:
    for name in BENCHMARK_ORDER:
        if len(cleaned.get(name) or ()) >= 20:
            return name, cleaned[name]
    for name in MARKET_INDEX_NAMES:
        if len(cleaned.get(name) or ()) >= 2:
            return name, cleaned[name]
    return None, []


def _trend_and_volatility(
    bars: list[dict[str, Any]],
) -> tuple[str | None, float | None, str | None, list[str]]:
    missing: list[str] = []
    closes = [bar["close"] for bar in bars]
    if len(closes) < 20:
        missing.append("trend（基准指数历史不足20个交易日）")
        trend = None
    else:
        last = closes[-1]
        ma20 = _mean(closes[-20:])
        ma60 = _mean(closes[-60:]) if len(closes) >= 60 else None
        slope = None
        if len(closes) >= 25:
            slope = ma20 - _mean(closes[-25:-5])
        if (
            last > ma20
            and (ma60 is None or ma20 > ma60)
            and (slope is None or slope >= 0)
        ):
            trend = "up"
        elif (
            last < ma20
            and (ma60 is None or ma20 < ma60)
            and (slope is None or slope <= 0)
        ):
            trend = "down"
        else:
            trend = "range"

    vol_annual_pct: float | None = None
    volatility: str | None = None
    if len(closes) >= 11:
        window = closes[-21:] if len(closes) >= 21 else closes
        returns = [
            window[i] / window[i - 1] - 1.0
            for i in range(1, len(window))
            if window[i - 1] > 0
        ]
        if len(returns) >= 10:
            mean = _mean(returns)
            variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
            vol_annual_pct = math.sqrt(max(variance, 0.0)) * math.sqrt(252.0) * 100.0
            if vol_annual_pct < VOL_LOW_MAX_PCT:
                volatility = "low"
            elif vol_annual_pct < VOL_HIGH_MIN_PCT:
                volatility = "medium"
            else:
                volatility = "high"
    if volatility is None:
        missing.append("volatility（20日波动率）")
    return trend, vol_annual_pct, volatility, missing


def _breadth_and_liquidity(extras: Mapping[str, Any]) -> dict[str, Any]:
    missing: list[str] = []
    up = _to_int(extras.get("up_count"))
    down = _to_int(extras.get("down_count"))
    limit_up = _to_int(extras.get("limit_up_count"))
    limit_down = _to_int(extras.get("limit_down_count"))
    breadth: dict[str, Any] | None = None
    if up is not None and down is not None and up >= 0 and down >= 0 and up + down > 0:
        ratio = up / (up + down) * 100.0
        if ratio >= BREADTH_BROAD_UP_PCT:
            label = "broad_up"
        elif ratio <= BREADTH_BROAD_DOWN_PCT:
            label = "broad_down"
        else:
            label = "mixed"
        breadth = {
            "up_count": up,
            "down_count": down,
            "up_ratio_pct": round(ratio, 1),
            "label": label,
            "limit_up_count": limit_up,
            "limit_down_count": limit_down,
        }
    else:
        missing.append("breadth（涨跌家数）")

    amount = _to_float(extras.get("total_amount_yi"))
    liquidity: dict[str, Any] | None = None
    if amount is not None and amount > 0:
        if amount >= LIQUIDITY_AMPLE_YI:
            label = "ample"
        elif amount < LIQUIDITY_DRY_YI:
            label = "dry"
        else:
            label = "normal"
        liquidity = {"total_amount_yi": round(amount, 1), "label": label}
    else:
        missing.append("liquidity（两市成交额）")

    if limit_up is None:
        missing.append("limit_up_count（涨停家数）")
    if limit_down is None:
        missing.append("limit_down_count（跌停家数）")
    return {
        "breadth": breadth,
        "liquidity": liquidity,
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
        "missing": missing,
    }


def _style(
    stats_by_name: Mapping[str, dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    missing: list[str] = []

    def ret20(name: str) -> float | None:
        value = (stats_by_name.get(name) or {}).get("ret20_pct")
        return value if isinstance(value, (int, float)) else None

    large = ret20("沪深300")
    if large is None:
        large = ret20("上证指数")
    small = ret20("国证2000")
    growth = ret20("创业板指")

    def classify(spread: float | None, up_label: str, down_label: str) -> tuple[str | None, float | None]:
        if spread is None:
            return None, None
        rounded = round(spread, 2)
        if rounded > STYLE_SPREAD_THRESHOLD_PCT:
            return up_label, rounded
        if rounded < -STYLE_SPREAD_THRESHOLD_PCT:
            return down_label, rounded
        return "均衡", rounded

    size_spread = None if small is None or large is None else small - large
    growth_spread = None if growth is None or large is None else growth - large
    size_label, size_spread = classify(size_spread, "小盘占优", "大盘占优")
    growth_label, growth_spread = classify(growth_spread, "成长占优", "价值占优")
    style = {
        "size": size_label,
        "size_spread_20d_pct": size_spread,
        "growth": growth_label,
        "growth_spread_20d_pct": growth_spread,
    }
    if size_label is None and growth_label is None:
        missing.append("style（大小盘/成长价值相对强弱）")
    else:
        if size_label is None:
            missing.append("style.size（大小盘相对强弱）")
        if growth_label is None:
            missing.append("style.growth（成长价值相对强弱）")
    return style, missing


def compute_market_regime(
    index_series: Mapping[str, Iterable[Mapping[str, Any]]] | None,
    *,
    as_of: str | None = None,
    extras: Mapping[str, Any] | None = None,
    source: str = "",
) -> dict[str, Any]:
    """Classify the A-share market regime from daily index bars + extras.

    Args:
        index_series: mapping of index name -> daily bars.  Only bars dated
            on/before ``as_of`` are used.  Recognised keys are in
            ``MARKET_INDEX_NAMES``; unknown keys are ignored.
        as_of: analysis date (``YYYY-MM-DD``); also the hard upper bound for
            every bar date.
        extras: optional point-in-time extras: ``up_count``, ``down_count``,
            ``limit_up_count``, ``limit_down_count``, ``total_amount_yi``,
            ``margin_balance_yi``, ``north_net_yi``, ``top_sectors``.
        source: provenance label stored in the output / rendering.
    """
    cutoff = str(as_of or "")[:10] or None
    extras = dict(extras or {})
    raw_series = index_series if isinstance(index_series, Mapping) else {}

    cleaned: dict[str, list[dict[str, Any]]] = {}
    for name in MARKET_INDEX_NAMES:
        bars = _clean_bars(raw_series.get(name), cutoff)
        if bars:
            cleaned[name] = bars

    stats_by_name = {
        name: _index_stats(bars) for name, bars in cleaned.items()
    }
    benchmark_name, benchmark_bars = _pick_benchmark(cleaned)
    benchmark_stats = (
        stats_by_name.get(benchmark_name) if benchmark_name else None
    )

    trend, vol_value, volatility, missing_trend = _trend_and_volatility(
        benchmark_bars
    )
    missing: list[str] = list(missing_trend)

    breadth_info = _breadth_and_liquidity(extras)
    breadth = breadth_info["breadth"]
    liquidity = breadth_info["liquidity"]
    missing.extend(breadth_info["missing"])

    style_info, style_missing = _style(stats_by_name)
    missing.extend(style_missing)

    margin_balance_yi = _to_float(extras.get("margin_balance_yi"))
    north_net_yi = _to_float(extras.get("north_net_yi"))
    if margin_balance_yi is None:
        missing.append("margin_balance_yi（融资余额）")
    if north_net_yi is None:
        missing.append("north_net_yi（北向净买入）")

    if trend is None:
        risk_appetite = None
        missing.append("risk_appetite（趋势数据不足）")
    else:
        score = {"up": 1, "range": 0, "down": -1}[trend]
        breadth_label = (breadth or {}).get("label")
        if breadth_label == "broad_up":
            score += 1
        elif breadth_label == "broad_down":
            score -= 1
        limit_up = breadth_info["limit_up_count"]
        limit_down = breadth_info["limit_down_count"]
        if limit_up is not None and limit_down is not None:
            if limit_up >= 30 and limit_up >= 2 * max(limit_down, 1):
                score += 1
            elif limit_down >= 20 and limit_down >= 2 * max(limit_up, 1):
                score -= 1
        if score > 0:
            risk_appetite = "risk_on"
        elif score < 0:
            risk_appetite = "risk_off"
        else:
            risk_appetite = "neutral"

    # Confidence depends on observable coverage, not on the direction call.
    score_cov = 0
    if trend is not None:
        score_cov += 1
    if benchmark_bars and len(benchmark_bars) >= 60:
        score_cov += 1
    if breadth is not None:
        score_cov += 1
    if liquidity is not None:
        score_cov += 1
    if style_info.get("size") or style_info.get("growth"):
        score_cov += 1
    if trend is None or score_cov <= 1:
        confidence = "low"
    elif score_cov >= 5:
        confidence = "high"
    elif score_cov >= 3:
        confidence = "medium"
    else:
        confidence = "low"

    covered = [name for name in MARKET_INDEX_NAMES if name in cleaned]
    missing_indices = [name for name in MARKET_INDEX_NAMES if name not in cleaned]
    data_as_of = None
    if benchmark_stats and benchmark_stats.get("last_date"):
        data_as_of = benchmark_stats["last_date"]
    elif cleaned:
        data_as_of = max(
            (bars[-1]["date"] for bars in cleaned.values() if bars),
            default=None,
        )

    benchmark = {
        "name": benchmark_name,
        "as_of": data_as_of,
        "close": (benchmark_stats or {}).get("close"),
        "change_pct": (benchmark_stats or {}).get("change_pct"),
        "ret20_pct": (benchmark_stats or {}).get("ret20_pct"),
        "ret60_pct": (benchmark_stats or {}).get("ret60_pct"),
        "ma20": (benchmark_stats or {}).get("ma20"),
        "ma60": (benchmark_stats or {}).get("ma60"),
    }
    top_sectors = extras.get("top_sectors")
    if not isinstance(top_sectors, list):
        top_sectors = None

    return {
        "version": MARKET_REGIME_VERSION,
        "available": bool(cleaned),
        "source": source or "unknown",
        "requested_date": cutoff,
        "as_of": data_as_of,
        "benchmark": benchmark,
        "trend": trend,
        "risk_appetite": risk_appetite,
        "volatility": volatility,
        "volatility_20d_annual_pct": (
            round(vol_value, 2) if vol_value is not None else None
        ),
        "liquidity": liquidity,
        "breadth": breadth,
        "style": style_info,
        "limit_up_count": breadth_info["limit_up_count"],
        "limit_down_count": breadth_info["limit_down_count"],
        "margin_balance_yi": (
            round(margin_balance_yi, 2) if margin_balance_yi is not None else None
        ),
        "north_net_yi": (
            round(north_net_yi, 2) if north_net_yi is not None else None
        ),
        "top_sectors": top_sectors,
        "confidence": confidence,
        "coverage": {
            "covered_indices": len(covered),
            "total_indices": len(MARKET_INDEX_NAMES),
            "indices": covered,
            "missing_indices": missing_indices,
        },
        "indices": stats_by_name,
        "missing_fields": missing,
    }


def _pct_text(value: Any, *, signed: bool = True) -> str:
    if not isinstance(value, (int, float)):
        return "N/A"
    return f"{value:+.2f}%" if signed else f"{value:.2f}%"


def render_market_regime(regime: Mapping[str, Any]) -> str:
    """Render a computed regime dict as a stable compact markdown block."""
    data = regime or {}
    lines = ["## 市场状态（确定性计算，非 LLM 预测）"]
    if not data.get("requested_date") and not data.get("as_of"):
        lines.append("- 状态: 不可用（日期或指数数据缺失）")
    lines.append(
        f"- 数据截至: {data.get('as_of') or '未知'}"
        f" | 分析日: {data.get('requested_date') or '未知'}"
        f" | 置信度: {_CONFIDENCE_ZH.get(str(data.get('confidence')), '未知')}"
    )
    benchmark = data.get("benchmark") or {}
    if benchmark.get("name"):
        close = benchmark.get("close")
        close_text = f"{close:.2f}" if isinstance(close, (int, float)) else "N/A"
        parts = [f"{benchmark['name']} 收盘 {close_text}"]
        parts.append(f"当日 {_pct_text(benchmark.get('change_pct'))}")
        if benchmark.get("ret20_pct") is not None:
            parts.append(f"20日 {_pct_text(benchmark.get('ret20_pct'))}")
        if benchmark.get("ret60_pct") is not None:
            parts.append(f"60日 {_pct_text(benchmark.get('ret60_pct'))}")
        lines.append("- 基准: " + " / ".join(parts))
    trend = data.get("trend")
    lines.append(
        f"- 趋势: {_TREND_ZH.get(str(trend), '缺失') if trend else '缺失'}"
    )
    risk = data.get("risk_appetite")
    lines.append(
        f"- 风险偏好: {_RISK_ZH.get(str(risk), '缺失') if risk else '缺失'}"
    )
    vol_label = data.get("volatility")
    vol_txt = _VOL_ZH.get(str(vol_label), "缺失") if vol_label else "缺失"
    vol_pct = data.get("volatility_20d_annual_pct")
    lines.append(
        f"- 波动率: {vol_txt}"
        + (f"（20日年化 {vol_pct:.2f}%）" if isinstance(vol_pct, (int, float)) else "")
    )
    liquidity = data.get("liquidity") or {}
    if liquidity:
        liq_txt = _LIQUIDITY_ZH.get(str(liquidity.get("label")), "缺失")
        amount = liquidity.get("total_amount_yi")
        if isinstance(amount, (int, float)):
            liq_txt += f"（两市成交额 {amount:.0f} 亿）"
    else:
        liq_txt = "缺失"
    lines.append(f"- 流动性: {liq_txt}")
    breadth = data.get("breadth") or {}
    if breadth:
        b_txt = _BREADTH_ZH.get(str(breadth.get("label")), "缺失")
        b_txt += (
            f"（上涨 {breadth.get('up_count')} / 下跌 {breadth.get('down_count')}，"
            f"上涨占比 {breadth.get('up_ratio_pct')}%）"
        )
        if breadth.get("limit_up_count") is not None:
            b_txt += f" 涨停 {breadth.get('limit_up_count')}"
        if breadth.get("limit_down_count") is not None:
            b_txt += f" 跌停 {breadth.get('limit_down_count')}"
    else:
        b_txt = "缺失"
    lines.append(f"- 广度: {b_txt}")
    style = data.get("style") or {}
    style_parts = [p for p in (style.get("size"), style.get("growth")) if p]
    lines.append(f"- 风格: {' / '.join(style_parts) if style_parts else '缺失'}")
    coverage = data.get("coverage") or {}
    lines.append(
        f"- 指数覆盖: {coverage.get('covered_indices', 0)}/"
        f"{coverage.get('total_indices', len(MARKET_INDEX_NAMES))}"
        + (
            f"（缺失: {'、'.join(coverage.get('missing_indices') or [])}）"
            if coverage.get("missing_indices")
            else ""
        )
    )
    missing_fields = data.get("missing_fields") or []
    if missing_fields:
        lines.append("- 缺失字段: [数据缺失: " + "；".join(str(item) for item in missing_fields) + "]")
    lines.append(
        f"- 口径: market_regime v{data.get('version', MARKET_REGIME_VERSION)}"
        f" | source={data.get('source') or 'unknown'}"
    )
    return "\n".join(lines)


__all__ = [
    "MARKET_INDEX_NAMES",
    "MARKET_REGIME_VERSION",
    "compute_market_regime",
    "render_market_regime",
]
