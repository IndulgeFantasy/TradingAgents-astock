"""Run a cost-capped, point-in-time evaluation of the pipeline (or saved logs)."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from tradingagents.agents.utils.analyst_summary import parse_analyst_summary
from tradingagents.agents.utils.decision_fields import parse_calibration_fields
from tradingagents.agents.utils.decision_guard import parse_quality_grades
from tradingagents.analysis_stages import ANALYST_STAGES
from tradingagents.evaluation.metrics import summarize
from tradingagents.evaluation.outcomes import DEFAULT_HORIZONS, forward_outcomes
from tradingagents.evaluation.report import render_report

PRICE_CONVENTION = "next_common_open_to_close"
DECISION_SCHEMA_VERSION = 2
PROMPT_VERSION = "analyst-summary+regime+calibrated-v1"

DEFAULT_TICKERS = (
    "600519",
    "300750",
    "601318",
    "600036",
    "000858",
    "002594",
    "688981",
    "600900",
)
DEFAULT_ANALYSTS = ("market", "fundamentals", "news")
_LOG_DATE_RE = re.compile(r"full_states_log_(\d{4}-\d{2}-\d{2})\.json$")
logger = logging.getLogger(__name__)


@dataclass
class EvaluationConfig:
    """Everything one evaluation run needs, including its cost guards."""

    eval_id: str
    output_dir: Path
    dates: tuple[str, ...] = ()
    tickers: tuple[str, ...] = DEFAULT_TICKERS
    start: str = ""
    end: str = ""
    every: int = 15
    max_dates: int = 8
    analysts: tuple[str, ...] = DEFAULT_ANALYSTS
    provider: str = "openai"
    quick_model: str = "gpt-5.4-mini"
    deep_model: str = "gpt-5.4"
    debate_rounds: int = 1
    risk_rounds: int = 1
    tool_rounds: int = 12
    timeout_seconds: int = 1_800
    token_budget: int = 450_000
    max_tokens: int | None = 16_384
    reasoning_effort: str | None = None
    cost_budget_usd: float | None = None
    max_runs: int | None = None
    max_total_cost_usd: float | None = None
    workers: int = 1
    reserve_seconds: int | None = 240
    llm_timeout: int = 300
    llm_max_retries: int = 1
    pricing: dict[str, dict[str, float]] = field(default_factory=dict)
    horizons: tuple[int, ...] = DEFAULT_HORIZONS
    bars: int = 1_200
    refresh_prices: bool = False
    resume: bool = True
    output_language: str = "Chinese"
    logs_dir: Path | None = None
    filter_tickers: bool = True
    oos_start: str = ""


class PriceSource:
    """K-line rows for a ticker, oldest first."""

    def get_bars(self, ticker: str, count: int) -> list[dict]:
        raise NotImplementedError


class PlaywrightPriceSource(PriceSource):
    """Fetch K-lines through the existing playwright_service channel.

    Bars are cached per ticker; ``refresh`` forces a re-fetch.  The service
    returns the latest N bars, so for an old evaluation window ``count`` must
    cover the window plus its forward horizons.
    """

    def __init__(
        self,
        cache_dir: Path,
        *,
        refresh: bool = False,
        cold_retry_seconds: float = 16.0,
    ):
        self.cache_dir = Path(cache_dir)
        self.refresh = refresh
        self.cold_retry_seconds = cold_retry_seconds
        self._cold_retry_used = False

    def get_bars(self, ticker: str, count: int) -> list[dict]:
        try:
            return self._get_bars(ticker, count)
        except Exception:
            # A freshly started playwright_service can miss the first page
            # load and cache the failure for ~15s.  Retry once before letting
            # the auto source fall back to Sina for the whole run.
            if self._cold_retry_used:
                raise
            self._cold_retry_used = True
            time.sleep(max(0.0, self.cold_retry_seconds))
            return self._get_bars(ticker, count)

    def _get_bars(self, ticker: str, count: int) -> list[dict]:
        path = self.cache_dir / f"{ticker}-qfq.json"
        if path.exists() and not self.refresh:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                bars = payload.get("bars") or []
                if bars:
                    return bars
            except (OSError, json.JSONDecodeError):
                pass

        from tradingagents.agents.utils import playwright_tools

        # fqt=1: the page's K-line window is forward-adjusted, but the
        # service re-fetches with fqt=0 (unadjusted) once ``days`` exceeds the
        # page window.  Without this, long/historical windows mix adjustment
        # conventions and fabricate returns across ex-dividend dates.
        result = playwright_tools._get_client().stock_kline_full(
            ticker, max(50, int(count)), fqt=1
        )
        if not result.get("success"):
            raise RuntimeError(
                f"K-line fetch failed for {ticker}: {result.get('error', 'unknown')}"
            )
        bars = result.get("data") or []
        if not bars:
            raise RuntimeError(f"K-line fetch returned no rows for {ticker}")

        _write_price_cache(path, ticker, bars)
        return bars


class SinaPriceSource(PriceSource):
    """HTTP K-line fallback with forward-adjusted (qfq) bars.

    This used to call Sina's ``getKLineData``, which serves *unadjusted*
    prices.  That fabricates returns on every ex-dividend/ex-rights date, so
    the HTTP fallback now uses Tencent's qfq endpoint.  The class name is kept
    for compatibility with existing callers and ``--price-source sina``.
    """

    def __init__(self, cache_dir: Path, *, refresh: bool = False):
        self.cache_dir = Path(cache_dir)
        self.refresh = refresh

    def get_bars(self, ticker: str, count: int) -> list[dict]:
        path = self.cache_dir / f"{ticker}-qfq.json"
        if path.exists() and not self.refresh:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                bars = payload.get("bars") or []
                if bars:
                    return bars
            except (OSError, json.JSONDecodeError):
                pass

        from tradingagents.dataflows.a_stock import _tencent_qfq_kline

        frame = _tencent_qfq_kline(
            ticker,
            datalen=max(800, min(2_000, int(count))),
        )
        if frame is None or frame.empty:
            raise RuntimeError(f"HTTP qfq K-line returned no rows for {ticker}")

        bars = []
        for _, row in frame.iterrows():
            day = str(row.get("Date"))[:10]
            close = row.get("Close")
            if not day or close is None:
                continue
            bars.append(
                {
                    "date": day,
                    "open": float(row.get("Open") or 0),
                    "high": float(row.get("High") or 0),
                    "low": float(row.get("Low") or 0),
                    "close": float(close),
                    "volume": float(row.get("Volume") or 0),
                }
            )
        if not bars:
            raise RuntimeError(f"HTTP qfq K-line parsed no rows for {ticker}")
        bars.sort(key=lambda bar: bar["date"])
        bars = bars[-max(50, int(count)) :]
        _write_price_cache(path, ticker, bars)
        return bars


class FallbackPriceSource(PriceSource):
    """Try the primary source once; after a failure use the secondary."""

    def __init__(self, primary: PriceSource, secondary: PriceSource):
        self.primary = primary
        self.secondary = secondary
        self._use_secondary = False

    def get_bars(self, ticker: str, count: int) -> list[dict]:
        if not self._use_secondary:
            try:
                return self.primary.get_bars(ticker, count)
            except Exception as exc:
                logger.warning(
                    "price source %s failed (%s); falling back to %s",
                    type(self.primary).__name__,
                    str(exc)[:200],
                    type(self.secondary).__name__,
                )
                self._use_secondary = True
        return self.secondary.get_bars(ticker, count)


def make_price_source(
    kind: str, cache_dir: Path, *, refresh: bool = False
) -> PriceSource:
    """``auto`` tries playwright first, then HTTP qfq; explicit names pin one.

    ``sina`` is kept as an alias for ``tencent``: the HTTP source no longer
    uses Sina because its daily endpoint is unadjusted.
    """
    kind = (kind or "auto").strip().lower()
    playwright = PlaywrightPriceSource(cache_dir, refresh=refresh)
    http_qfq = SinaPriceSource(cache_dir, refresh=refresh)
    if kind == "playwright":
        return playwright
    if kind in ("sina", "tencent", "http"):
        return http_qfq
    return FallbackPriceSource(playwright, http_qfq)


def _write_price_cache(path: Path, ticker: str, bars: Sequence[Mapping]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "ticker": ticker,
                "adjust": "qfq",
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "bars": list(bars),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    tmp.replace(path)


def weekday_dates(
    start: str, end: str, *, every: int = 15, max_dates: int = 8
) -> list[str]:
    """Approximate trading dates for a plan; real runs use the benchmark."""
    try:
        cursor = date.fromisoformat(start)
        last = date.fromisoformat(end)
    except ValueError:
        return []
    days = []
    while cursor <= last:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    step = max(1, int(every))
    sampled = days[::step]
    return sampled[-max(1, int(max_dates)) :] if sampled else []


def dates_from_bars(
    bars: Sequence[Mapping],
    *,
    start: str = "",
    end: str = "",
    every: int = 15,
    max_dates: int = 8,
) -> list[str]:
    days = sorted(
        {
            str(bar.get("date"))[:10]
            for bar in bars
            if isinstance(bar, Mapping) and bar.get("date")
        }
    )
    if start:
        days = [day for day in days if day >= start]
    if end:
        days = [day for day in days if day <= end]
    step = max(1, int(every))
    sampled = days[::step]
    return sampled[-max(1, int(max_dates)) :] if sampled else []


def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _append_jsonl(path: Path, record: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _archive_results(path: Path) -> None:
    if path.exists():
        path.rename(path.with_name(f"results.{datetime.now():%Y%m%d-%H%M%S}.jsonl"))


def _estimate_cost(metrics: Mapping, pricing: Mapping) -> float | None:
    by_model = metrics.get("by_model") or {}
    if not by_model:
        value = metrics.get("estimated_cost_usd")
        return float(value) if value is not None else None

    total = 0.0
    priced = False
    for model, entry in by_model.items():
        value = entry.get("estimated_cost_usd")
        if value is not None:
            total += float(value)
            priced = True
            continue
        price = pricing.get(model) if isinstance(pricing, Mapping) else None
        if not price:
            continue
        total += (
            float(entry.get("tokens_in") or 0) / 1_000_000
            * float(price.get("input_per_million") or 0)
            + float(entry.get("tokens_out") or 0) / 1_000_000
            * float(price.get("output_per_million") or 0)
        )
        priced = True
    return round(total, 6) if priced else None


def _extract_metrics(metrics: Mapping, pricing: Mapping) -> dict[str, Any]:
    unpriced = list(metrics.get("unpriced_models") or [])
    return {
        "tokens_total": int(metrics.get("tokens_total") or 0),
        "tokens_in": int(metrics.get("tokens_in") or 0),
        "tokens_out": int(metrics.get("tokens_out") or 0),
        "llm_calls": int(metrics.get("llm_calls") or 0),
        "cost_usd": _estimate_cost(metrics, pricing),
        "unpriced_models": unpriced,
        "wall_time_seconds": metrics.get("wall_time_seconds"),
        "budget_limits_hit": list(metrics.get("budget_limits_hit") or []),
    }


def _quality_flags(state: Mapping, config: EvaluationConfig) -> dict[str, Any]:
    """Classify a run as complete or partial.

    A partial run must not enter the headline edge statistics: a debate cut
    after one side spoke measures a different decision process, not a noisier
    version of the same one.  Missing debate keys are treated as "unknown"
    (complete) so old logs and fake test graphs stay usable.
    """
    budget = state.get("analysis_budget") or {}
    metrics = state.get("run_metrics") or {}
    debate = state.get("investment_debate_state") or {}
    risk = state.get("risk_debate_state") or {}

    hits = list(
        dict.fromkeys(
            list(budget.get("limits_hit") or [])
            + list(metrics.get("budget_limits_hit") or [])
        )
    )
    partial_reports = list(dict.fromkeys(budget.get("partial_reports") or []))

    if "investment_debate_state" in state:
        rounds = int(config.debate_rounds)
        debate_complete = rounds <= 0 or int(debate.get("count") or 0) >= 2 * rounds
    else:
        debate_complete = True
    if "risk_debate_state" in state:
        rounds = int(config.risk_rounds)
        risk_complete = rounds <= 0 or int(risk.get("count") or 0) >= 3 * rounds
    else:
        risk_complete = True

    final_complete = bool(str(state.get("final_trade_decision") or "").strip())
    partial = bool(
        partial_reports
        or hits
        or not debate_complete
        or not risk_complete
        or not final_complete
    )
    return {
        "budget_limits_hit": hits,
        "partial_reports": partial_reports,
        "debate_complete": debate_complete,
        "risk_complete": risk_complete,
        "final_complete": final_complete,
        "partial": partial,
    }


def _graph_config(config: EvaluationConfig, run_id: str) -> dict[str, Any]:
    from tradingagents.default_config import DEFAULT_CONFIG

    return {
        **DEFAULT_CONFIG,
        "llm_provider": config.provider,
        "quick_think_llm": config.quick_model,
        "deep_think_llm": config.deep_model or config.quick_model,
        "max_debate_rounds": config.debate_rounds,
        "max_risk_discuss_rounds": config.risk_rounds,
        "max_analyst_tool_rounds": config.tool_rounds,
        "analysis_timeout": config.timeout_seconds,
        "analysis_reserve_seconds": config.reserve_seconds,
        "analysis_token_budget": config.token_budget,
        "max_tokens": config.max_tokens,
        "openai_reasoning_effort": config.reasoning_effort,
        "llm_timeout": config.llm_timeout,
        "llm_max_retries": config.llm_max_retries,
        "analysis_cost_budget_usd": config.cost_budget_usd,
        "output_language": config.output_language,
        "market_lookback_days": 60,
        "max_recur_limit": 100,
        "checkpoint_enabled": False,
        "memory_log_path": "",
        "structured_memory_path": "",
        "results_dir": str(Path(config.output_dir) / "results"),
        "data_cache_dir": str(Path(config.output_dir) / "cache"),
        "model_pricing": config.pricing,
        "evidence_run_id": run_id,
    }


def _default_graph_factory(config: EvaluationConfig, run_id: str):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    return TradingAgentsGraph(
        selected_analysts=list(config.analysts),
        config=_graph_config(config, run_id),
    )


def _view_fields(decision: str) -> dict[str, Any]:
    """Parse the dual-view section, falling back to the legacy single rating."""
    from tradingagents.agents.utils.rating import (
        parse_absolute_rating,
        parse_conflict_flag,
        parse_position_rating,
        parse_rating,
        parse_relative_rating,
    )

    absolute = parse_absolute_rating(decision)
    relative_20 = parse_relative_rating(decision, "20")
    relative_60 = parse_relative_rating(decision, "60")
    position_20 = parse_position_rating(decision, "20")
    position_60 = parse_position_rating(decision, "60")
    present = [absolute, relative_20, relative_60]
    if all(present):
        views = "dual"
    elif any(present):
        views = "partial"
    else:
        views = "legacy"
    if absolute is None:
        absolute = parse_rating(decision)

    position_present = [position_20, position_60]
    if all(position_present):
        position_horizons = "dual"
    elif any(position_present):
        position_horizons = "partial"
    else:
        position_horizons = "legacy"
    return {
        "absolute_rating": absolute,
        "relative_rating_20d": relative_20,
        "relative_rating_60d": relative_60,
        "position_rating_20d": position_20,
        "position_rating_60d": position_60,
        "views": views,
        "position_horizons": position_horizons,
        "conflict": parse_conflict_flag(decision),
        **parse_calibration_fields(decision),
    }


_REGIME_TREND_ZH = {"上升": "up", "震荡": "range", "下行": "down"}
_REGIME_RISK_ZH = {"偏多": "risk_on", "中性": "neutral", "偏空": "risk_off"}
_REGIME_VOL_ZH = {"低": "low", "中": "medium", "高": "high"}


def _regime_fields(state: Mapping) -> dict[str, Any]:
    """Compact market-regime snapshot from state (structured or rendered)."""
    data = state.get("market_regime_data")
    if isinstance(data, Mapping) and data:
        return {
            "trend": data.get("trend"),
            "risk_appetite": data.get("risk_appetite"),
            "volatility": data.get("volatility"),
            "confidence": data.get("confidence"),
        }
    text = str(state.get("market_regime") or "")
    if not text:
        return {}
    result: dict[str, Any] = {}
    match = re.search(r"-\s*趋势[:：]\s*([^\s（(]+)", text)
    if match:
        raw = match.group(1).strip()
        result["trend"] = _REGIME_TREND_ZH.get(raw, raw or None)
    match = re.search(r"-\s*风险偏好[:：]\s*([^\s（(]+)", text)
    if match:
        raw = match.group(1).strip()
        result["risk_appetite"] = _REGIME_RISK_ZH.get(raw, raw or None)
    match = re.search(r"-\s*波动率[:：]\s*([低中高])", text)
    if match:
        result["volatility"] = _REGIME_VOL_ZH.get(match.group(1))
    match = re.search(r"置信度[:：]\s*([低中高])", text)
    if match:
        result["confidence"] = {"低": "low", "中": "medium", "高": "high"}.get(
            match.group(1)
        )
    return result


def _analyst_summaries_from_state(state: Mapping) -> dict[str, dict]:
    summaries: dict[str, dict[str, Any]] = {}
    for stage in ANALYST_STAGES:
        report_key = str(stage.get("report_key") or "")
        analyst_id = str(stage.get("id") or "")
        summary = parse_analyst_summary(state.get(report_key)) if report_key else None
        if not summary:
            continue
        compact = {
            key: value
            for key, value in summary.items()
            if value not in (None, [], "", 0) or key == "confidence"
        }
        if compact:
            summaries[analyst_id] = compact
    return summaries


def _is_new_decision_shape(decision: str) -> bool:
    return any(
        marker in str(decision or "")
        for marker in (
            "**Confidence Score**",
            "**Prob Up**",
            "**Invalidation Conditions**",
            "**Position Rating (20d)**",
        )
    )


def _decision_metadata(state: Mapping, config: EvaluationConfig, day: str) -> dict[str, Any]:
    decision = str(state.get("final_trade_decision") or "")
    new_shape = _is_new_decision_shape(decision)
    return {
        "schema_version": DECISION_SCHEMA_VERSION if new_shape else 1,
        "prompt_version": PROMPT_VERSION if new_shape else "legacy",
        "price_convention": PRICE_CONVENTION,
        "model": f"{config.provider}/{config.quick_model}",
        "deep_model": f"{config.provider}/{config.deep_model}",
        "regime": _regime_fields(state),
        "quality_grades": parse_quality_grades(state.get("data_quality_summary")),
        "analyst_summaries": _analyst_summaries_from_state(state),
        "split": _split_for(day, config),
    }


def _split_for(day: str, config: EvaluationConfig) -> str:
    cutoff = str(config.oos_start or "").strip()[:10]
    if not cutoff:
        return "all"
    return "oos" if str(day)[:10] >= cutoff else "in_sample"


def _run_one(
    config: EvaluationConfig,
    ticker: str,
    day: str,
    graph_factory: Callable[[EvaluationConfig, str], Any],
) -> dict[str, Any]:
    from tradingagents.agents.utils.rating import parse_rating

    run_id = f"{config.eval_id}-{ticker}-{day}"
    graph = graph_factory(config, run_id)
    final_state, _signal = graph.propagate(ticker, day)
    state = final_state or {}
    decision = str(state.get("final_trade_decision") or "")
    if not decision.strip():
        raise RuntimeError("pipeline returned an empty final decision")

    metrics = _extract_metrics(state.get("run_metrics") or {}, config.pricing)
    return {
        "eval_id": config.eval_id,
        "date": day,
        "ticker": ticker,
        "rating": parse_rating(decision),
        "decision": decision,
        **metrics,
        **_view_fields(decision),
        **_quality_flags(state, config),
        **_decision_metadata(state, config, day),
    }


def _trailing_volatility(
    bars: Sequence[Mapping], trade_date: str
) -> float | None:
    closes = []
    for bar in bars:
        if not isinstance(bar, Mapping):
            continue
        day = str(bar.get("date") or "")[:10]
        if not day or day > trade_date:
            continue
        try:
            close = float(bar.get("close"))
        except (TypeError, ValueError):
            continue
        if close > 0:
            closes.append(close)
    window = closes[-21:]
    if len(window) < 11:
        return None
    returns = [
        window[i] / window[i - 1] - 1.0
        for i in range(1, len(window))
        if window[i - 1] > 0
    ]
    if len(returns) < 10:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((item - mean) ** 2 for item in returns) / (len(returns) - 1)
    return round((variance ** 0.5) * (252 ** 0.5), 4)


def _volatility_bucket(value: float | None) -> str:
    if value is None:
        return "unknown"
    if value < 0.20:
        return "low"
    if value < 0.35:
        return "medium"
    return "high"


def _entry_context(
    bars: Sequence[Mapping], trade_date: str, entry_date: str | None
) -> tuple[float | None, bool | None]:
    if not entry_date:
        return None, None
    ordered = [
        bar
        for bar in bars
        if isinstance(bar, Mapping) and str(bar.get("date") or "")[:10]
    ]
    ordered.sort(key=lambda bar: str(bar.get("date"))[:10])
    prev_close = None
    entry_bar = None
    for bar in ordered:
        day = str(bar.get("date"))[:10]
        if day < entry_date:
            try:
                value = float(bar.get("close"))
                if value > 0:
                    prev_close = value
            except (TypeError, ValueError):
                pass
        elif day == entry_date:
            entry_bar = bar
            break
    if entry_bar is None:
        return None, None
    open_ = entry_bar.get("open", entry_bar.get("Open"))
    gap = None
    try:
        if open_ is not None and prev_close:
            gap = round((float(open_) / prev_close - 1.0) * 100.0, 3)
    except (TypeError, ValueError):
        gap = None
    locked = None
    try:
        high = entry_bar.get("high", entry_bar.get("High"))
        low = entry_bar.get("low", entry_bar.get("Low"))
        close = entry_bar.get("close", entry_bar.get("Close"))
        if high is not None and low is not None and close is not None:
            high, low, close = float(high), float(low), float(close)
            locked = max(high, low, close) == min(high, low, close)
    except (TypeError, ValueError):
        locked = None
    return gap, locked


def _score_record(
    record: dict,
    config: EvaluationConfig,
    bench: Sequence[Mapping],
    stock_bars: Mapping[str, Sequence[Mapping]],
) -> None:
    bars = stock_bars.get(str(record["ticker"]))
    if bars is None:
        record["error"] = f"no price rows for {record['ticker']}"
        return
    result = forward_outcomes(
        bars, bench, str(record["date"]), horizons=config.horizons
    )
    record["entry_date"] = result.entry_date
    record["momentum_20d"] = result.momentum_20d
    record["outcomes"] = {
        horizon: outcome.as_dict()
        for horizon, outcome in result.outcomes.items()
    }
    vol = _trailing_volatility(bars, str(record["date"]))
    record["stock_vol_20d"] = vol
    record["volatility_bucket"] = _volatility_bucket(vol)
    gap, locked = _entry_context(bars, str(record["date"]), result.entry_date)
    record["entry_gap_pct"] = gap
    record["entry_locked"] = locked


def _attach_split_summary(
    summary: dict[str, Any],
    complete_records: Sequence[Mapping],
    config: EvaluationConfig,
) -> None:
    cutoff = str(config.oos_start or "").strip()[:10]
    if not cutoff:
        return
    splits = {}
    for label in ("in_sample", "oos"):
        subset = [
            record
            for record in complete_records
            if str(record.get("split") or _split_for(str(record.get("date") or ""), config))
            == label
        ]
        if subset:
            splits[label] = summarize(subset, config.horizons)
    if splits:
        summary["splits"] = splits


def _budget_reached(
    config: EvaluationConfig, runs: int, total_cost: float
) -> bool:
    if config.max_runs is not None and runs >= config.max_runs:
        return True
    if (
        config.max_total_cost_usd is not None
        and total_cost >= config.max_total_cost_usd
    ):
        return True
    return False


def _is_partial(record: Mapping) -> bool:
    return record.get("partial") is True


def _dedupe_records(records: Sequence[Mapping]) -> list[dict]:
    """Keep the best record per (date, ticker).

    A resumed run retries partial records; without dedupe the old partial and
    the new complete row would both enter the summary and double-count the
    same decision.
    """
    by_key: dict[tuple[str, str], dict] = {}
    for record in records:
        key = (str(record.get("date")), str(record.get("ticker")))
        previous = by_key.get(key)
        if previous is None:
            by_key[key] = dict(record)
            continue
        # Never replace a complete row with a partial one; otherwise keep the
        # latest attempt (it may fix a transient error).
        if _is_partial(record) and not _is_partial(previous):
            continue
        by_key[key] = dict(record)
    return list(by_key.values())


def _pending_pairs(
    dates: Sequence[str],
    tickers: Sequence[str],
    done: set[tuple[str, str]],
) -> list[tuple[str, str]]:
    return [
        (day, ticker)
        for day in dates
        for ticker in tickers
        if (day, ticker) not in done
    ]


def run_evaluation(
    config: EvaluationConfig,
    *,
    price_source: PriceSource | None = None,
    graph_factory: Callable[[EvaluationConfig, str], Any] = _default_graph_factory,
    progress: Callable[[Mapping], None] | None = None,
) -> dict[str, Any]:
    """Run the reduced pipeline on a date × ticker grid and write a report.

    ``workers > 1`` runs independent date/ticker pairs in separate processes.
    Processes, not threads: ``TradingAgentsGraph`` writes the dataflows config
    through a process-global ``set_config``, so concurrent graphs in one
    process would race on ``data_cache_dir`` / ``evidence_run_id``.  A custom
    ``graph_factory`` (tests) stays sequential for the same reason.
    """
    output_dir = Path(config.output_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    results_path = output_dir / "results.jsonl"
    if not config.resume:
        _archive_results(results_path)

    existing = _dedupe_records(_load_jsonl(results_path) if config.resume else [])
    # Partial records are retried on resume: keeping them in ``done`` would
    # freeze a truncated decision into the sample forever.
    done = {
        (str(record.get("date")), str(record.get("ticker")))
        for record in existing
        if not record.get("error") and not _is_partial(record)
    }

    source = price_source or PlaywrightPriceSource(
        output_dir / "prices", refresh=config.refresh_prices
    )
    bench = source.get_bars("000300", config.bars)
    dates = list(config.dates) or dates_from_bars(
        bench,
        start=config.start,
        end=config.end,
        every=config.every,
        max_dates=config.max_dates,
    )
    if not dates:
        raise ValueError("no evaluation dates: check --dates/--start/--end")

    stock_bars = {
        ticker: source.get_bars(ticker, config.bars)
        for ticker in config.tickers
    }

    records = list(existing)
    runs = 0
    total_cost = sum(float(record.get("cost_usd") or 0) for record in existing)
    started = time.time()
    pending = _pending_pairs(dates, config.tickers, done)

    def _accept(day: str, ticker: str, record: dict) -> None:
        nonlocal runs, total_cost
        if not record.get("error"):
            _score_record(record, config, bench, stock_bars)
        records.append(record)
        _append_jsonl(results_path, record)
        runs += 1
        total_cost += float(record.get("cost_usd") or 0)
        if progress is not None:
            progress(record)

    workers = max(1, int(config.workers or 1))
    if workers > 1 and graph_factory is not _default_graph_factory:
        logger.warning(
            "workers=%s ignored: a custom graph_factory is not process-safe; "
            "running sequentially",
            workers,
        )
        workers = 1

    if workers <= 1 or len(pending) <= 1:
        for day, ticker in pending:
            if _budget_reached(config, runs, total_cost):
                break
            try:
                record = _run_one(config, ticker, day, graph_factory)
            except Exception as exc:  # keep the grid going; the report shows errors
                record = {
                    "eval_id": config.eval_id,
                    "date": day,
                    "ticker": ticker,
                    "error": str(exc),
                }
            _accept(day, ticker, record)
    else:
        from concurrent.futures import (
            FIRST_COMPLETED,
            ProcessPoolExecutor,
            wait,
        )

        pending_iter = iter(pending)
        stop = False
        in_flight: dict[Any, tuple[str, str]] = {}
        with ProcessPoolExecutor(max_workers=workers) as pool:
            while True:
                while not stop and len(in_flight) < workers:
                    pair = next(pending_iter, None)
                    if pair is None:
                        break
                    if _budget_reached(config, runs + len(in_flight), total_cost):
                        stop = True
                        break
                    day, ticker = pair
                    future = pool.submit(
                        _run_one, config, ticker, day, _default_graph_factory
                    )
                    in_flight[future] = pair
                if not in_flight:
                    break
                finished, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in finished:
                    day, ticker = in_flight.pop(future)
                    try:
                        record = future.result()
                    except Exception as exc:
                        record = {
                            "eval_id": config.eval_id,
                            "date": day,
                            "ticker": ticker,
                            "error": str(exc),
                        }
                    _accept(day, ticker, record)

    # Re-score every record from the cached bars so a resumed run with different
    # horizons or a refreshed price snapshot stays consistent.
    records = _dedupe_records(records)
    records.sort(key=lambda item: (str(item.get("date")), str(item.get("ticker"))))
    for record in records:
        if record.get("error"):
            continue
        try:
            _score_record(record, config, bench, stock_bars)
        except Exception as exc:
            record["error"] = f"score failed: {exc}"

    complete_records = [
        record
        for record in records
        if not record.get("error") and not _is_partial(record)
    ]
    summary = summarize(complete_records, config.horizons)
    summary["complete_only"] = True
    summary["n_all_records"] = sum(1 for record in records if not record.get("error"))
    summary["n_partial_records"] = summary["n_all_records"] - len(complete_records)
    summary["n_error_records"] = sum(1 for record in records if record.get("error"))
    summary["price_convention"] = PRICE_CONVENTION
    _attach_split_summary(summary, complete_records, config)
    elapsed = time.time() - started
    report = render_report(
        eval_id=config.eval_id,
        dates=dates,
        tickers=config.tickers,
        mode="pipeline",
        summary=summary,
        records=records,
        pipeline=" + ".join(config.analysts),
        model=f"{config.provider}/{config.quick_model}",
        horizons=config.horizons,
        elapsed_seconds=elapsed,
    )
    report_path = output_dir / "report.md"
    report_path.write_text(report, encoding="utf-8")
    summary_path = output_dir / "summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "eval_id": config.eval_id,
                "mode": "pipeline",
                "dates": dates,
                "tickers": list(config.tickers),
                "workers": config.workers,
                "budget": {
                    "timeout_seconds": config.timeout_seconds,
                    "reserve_seconds": config.reserve_seconds,
                    "token_budget": config.token_budget,
                    "tool_rounds": config.tool_rounds,
                },
                "summary": summary,
                "report_path": str(report_path),
                "results_path": str(results_path),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return {
        "summary": summary,
        "records": records,
        "report_path": report_path,
        "results_path": results_path,
        "elapsed_seconds": elapsed,
    }


def load_saved_decisions(logs_dir: Path) -> list[dict]:
    """Read saved ``full_states_log_*.json`` reports (zero LLM calls)."""
    root = Path(logs_dir).expanduser()
    if not root.exists():
        return []

    by_key: dict[tuple[str, str], dict] = {}
    for path in sorted(root.rglob("full_states_log_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        day = str(data.get("trade_date") or "")
        match = _LOG_DATE_RE.search(path.name)
        if not day and match:
            day = match.group(1)
        ticker = str(data.get("company_of_interest") or path.parent.parent.name)
        decision = str(data.get("final_trade_decision") or "")
        if not day or not ticker or not decision.strip():
            continue
        metrics = data.get("run_metrics") or {}
        budget = data.get("analysis_budget") or {}
        partial_reports = list(dict.fromkeys(budget.get("partial_reports") or []))
        budget_hits = list(
            dict.fromkeys(
                list(metrics.get("budget_limits_hit") or [])
                + list(budget.get("limits_hit") or [])
            )
        )
        new_shape = _is_new_decision_shape(decision)
        record = {
            "date": day[:10],
            "ticker": ticker,
            "rating": None,
            "decision": decision,
            "tokens_total": int(metrics.get("tokens_total") or 0),
            "tokens_in": int(metrics.get("tokens_in") or 0),
            "tokens_out": int(metrics.get("tokens_out") or 0),
            "llm_calls": int(metrics.get("llm_calls") or 0),
            "cost_usd": metrics.get("estimated_cost_usd"),
            "unpriced_models": list(metrics.get("unpriced_models") or []),
            "wall_time_seconds": metrics.get("wall_time_seconds"),
            "budget_limits_hit": budget_hits,
            "partial_reports": partial_reports,
            "partial": (
                bool(budget_hits or partial_reports)
                if (budget or "budget_limits_hit" in metrics)
                else None
            ),
            "schema_version": DECISION_SCHEMA_VERSION if new_shape else 1,
            "prompt_version": PROMPT_VERSION if new_shape else "legacy",
            "price_convention": PRICE_CONVENTION,
            "regime": _regime_fields(
                {
                    "market_regime": data.get("market_regime"),
                    "market_regime_data": data.get("market_regime_data"),
                }
            ),
            "quality_grades": parse_quality_grades(
                data.get("data_quality_summary")
            ),
            "analyst_summaries": _analyst_summaries_from_state(data),
            **_view_fields(decision),
            "source_path": str(path),
        }
        by_key[(record["date"], record["ticker"])] = record
    return list(by_key.values())


def evaluate_saved(
    config: EvaluationConfig,
    *,
    price_source: PriceSource | None = None,
) -> dict[str, Any]:
    """Score already-saved reports; no pipeline and no LLM calls."""
    from tradingagents.agents.utils.rating import parse_rating

    output_dir = Path(config.output_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    if config.logs_dir:
        logs_dir = config.logs_dir
    else:
        from tradingagents.config.paths import resolve_paths

        logs_dir = resolve_paths().results
    decisions = load_saved_decisions(logs_dir)
    if config.filter_tickers and config.tickers:
        wanted = set(config.tickers)
        decisions = [item for item in decisions if item["ticker"] in wanted]
    if config.start:
        decisions = [item for item in decisions if item["date"] >= config.start]
    if config.end:
        decisions = [item for item in decisions if item["date"] <= config.end]
    if not decisions:
        raise ValueError("no saved decisions found to evaluate")

    source = price_source or PlaywrightPriceSource(
        output_dir / "prices", refresh=config.refresh_prices
    )
    bench = source.get_bars("000300", config.bars)
    tickers = sorted({item["ticker"] for item in decisions})
    stock_bars = {ticker: source.get_bars(ticker, config.bars) for ticker in tickers}

    records = []
    for item in decisions:
        item["rating"] = parse_rating(item["decision"])
        item["eval_id"] = config.eval_id
        item["split"] = _split_for(item["date"], config)
        _score_record(item, config, bench, stock_bars)
        records.append(item)

    complete_records = [
        record for record in records if not _is_partial(record)
    ]
    summary = summarize(complete_records, config.horizons)
    summary["complete_only"] = True
    summary["n_all_records"] = len(records)
    summary["n_partial_records"] = sum(1 for record in records if _is_partial(record))
    summary["price_convention"] = PRICE_CONVENTION
    _attach_split_summary(summary, complete_records, config)
    dates = sorted({item["date"] for item in decisions})
    report = render_report(
        eval_id=config.eval_id,
        dates=dates,
        tickers=tickers,
        mode="saved-logs",
        summary=summary,
        records=records,
        pipeline="saved reports (no LLM)",
        model="n/a",
        horizons=config.horizons,
        elapsed_seconds=0.0,
    )
    report_path = output_dir / "report.md"
    report_path.write_text(report, encoding="utf-8")
    summary_path = output_dir / "summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "eval_id": config.eval_id,
                "mode": "saved-logs",
                "dates": dates,
                "tickers": tickers,
                "summary": summary,
                "report_path": str(report_path),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return {
        "summary": summary,
        "records": records,
        "report_path": report_path,
        "elapsed_seconds": 0.0,
    }


__all__ = [
    "DEFAULT_ANALYSTS",
    "DEFAULT_TICKERS",
    "EvaluationConfig",
    "FallbackPriceSource",
    "PlaywrightPriceSource",
    "PriceSource",
    "SinaPriceSource",
    "dates_from_bars",
    "evaluate_saved",
    "load_saved_decisions",
    "make_price_source",
    "run_evaluation",
    "weekday_dates",
]
