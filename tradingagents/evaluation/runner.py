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

from tradingagents.evaluation.metrics import summarize
from tradingagents.evaluation.outcomes import DEFAULT_HORIZONS, forward_outcomes
from tradingagents.evaluation.report import render_report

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
    tool_rounds: int = 3
    timeout_seconds: int = 300
    token_budget: int = 80_000
    max_tokens: int | None = 32_768
    cost_budget_usd: float | None = None
    max_runs: int | None = None
    max_total_cost_usd: float | None = None
    pricing: dict[str, dict[str, float]] = field(default_factory=dict)
    horizons: tuple[int, ...] = DEFAULT_HORIZONS
    bars: int = 1_200
    refresh_prices: bool = False
    resume: bool = True
    output_language: str = "Chinese"
    logs_dir: Path | None = None
    filter_tickers: bool = True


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
        "analysis_token_budget": config.token_budget,
        "max_tokens": config.max_tokens,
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
    }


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


def run_evaluation(
    config: EvaluationConfig,
    *,
    price_source: PriceSource | None = None,
    graph_factory: Callable[[EvaluationConfig, str], Any] = _default_graph_factory,
    progress: Callable[[Mapping], None] | None = None,
) -> dict[str, Any]:
    """Run the reduced pipeline on a date × ticker grid and write a report."""
    output_dir = Path(config.output_dir).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    results_path = output_dir / "results.jsonl"
    if not config.resume:
        _archive_results(results_path)

    existing = _load_jsonl(results_path) if config.resume else []
    done = {
        (record.get("date"), record.get("ticker"))
        for record in existing
        if not record.get("error")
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

    stop = False
    for day in dates:
        if stop:
            break
        for ticker in config.tickers:
            if (day, ticker) in done:
                continue
            if _budget_reached(config, runs, total_cost):
                stop = True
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
            if not record.get("error"):
                _score_record(record, config, bench, stock_bars)
            records.append(record)
            _append_jsonl(results_path, record)
            runs += 1
            total_cost += float(record.get("cost_usd") or 0)
            if progress is not None:
                progress(record)

    # Re-score every record from the cached bars so a resumed run with different
    # horizons or a refreshed price snapshot stays consistent.
    for record in records:
        if record.get("error"):
            continue
        try:
            _score_record(record, config, bench, stock_bars)
        except Exception as exc:
            record["error"] = f"score failed: {exc}"

    summary = summarize(records, config.horizons)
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
        _score_record(item, config, bench, stock_bars)
        records.append(item)

    summary = summarize(records, config.horizons)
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
