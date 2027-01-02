"""Point-in-time evaluation of the research pipeline, with cost guards.

Examples:
  # Score existing saved reports (no LLM calls, cheapest first step)
  python scripts/evaluate_signals.py --from-logs --plan

  # Plan a reduced pipeline run (does not call a model)
  python scripts/evaluate_signals.py --plan --max-runs 8 \
      --provider deepseek --quick-model deepseek-v4-flash \
      --deep-model deepseek-v4-flash --pricing 0.14,0.28

  # Execute the reduced pipeline (3 analysts, 1 debate round, 1 risk round)
  python scripts/evaluate_signals.py --run --max-runs 8 ...
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradingagents.config.paths import resolve_paths
from tradingagents.evaluation.runner import (
    DEFAULT_ANALYSTS,
    DEFAULT_TICKERS,
    EvaluationConfig,
    evaluate_saved,
    load_saved_decisions,
    make_price_source,
    run_evaluation,
    weekday_dates,
)
from tradingagents.tool_catalog import ANALYST_TOOL_NAMES

_TICKER_RE = re.compile(r"^\d{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _load_env() -> None:
    """Load the project ``.env`` only for execution, not for plan/tests."""
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _csv(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Point-in-time signal evaluation for TradingAgents-Astock."
    )
    parser.add_argument("--plan", action="store_true", help="print the grid and exit (default)")
    parser.add_argument("--run", action="store_true", help="execute the pipeline")
    parser.add_argument(
        "--from-logs",
        action="store_true",
        help="score saved full_states_log_*.json reports; no pipeline/LLM",
    )
    parser.add_argument("--logs-dir", default="", help="saved report root for --from-logs")
    parser.add_argument("--eval-id", default="")
    parser.add_argument("--out", default="", help="output directory")
    parser.add_argument("--dates", default="", help="comma list YYYY-MM-DD; overrides --start/--end")
    parser.add_argument("--start", default="", help="start date YYYY-MM-DD")
    parser.add_argument("--end", default="", help="end date YYYY-MM-DD")
    parser.add_argument("--every", type=int, default=15, help="sample every N benchmark sessions")
    parser.add_argument("--max-dates", type=int, default=8)
    parser.add_argument("--tickers", default="", help="comma list of 6-digit codes")
    parser.add_argument("--tickers-file", default="")
    parser.add_argument("--analysts", default=",".join(DEFAULT_ANALYSTS))
    parser.add_argument("--provider", default="openai")
    parser.add_argument("--quick-model", default="gpt-5.4-mini")
    parser.add_argument("--deep-model", default="gpt-5.4")
    parser.add_argument("--rounds", type=int, default=1, help="debate rounds per side")
    parser.add_argument("--risk-rounds", type=int, default=1)
    parser.add_argument("--tool-rounds", type=int, default=12)
    parser.add_argument("--timeout", type=int, default=1_800, help="hard wall seconds per run")
    parser.add_argument(
        "--reserve-seconds",
        type=int,
        default=240,
        help="seconds reserved for the final decision (default 240)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="parallel date/ticker runs in separate processes (default 1)",
    )
    parser.add_argument(
        "--token-budget",
        type=int,
        default=700_000,
        help="tokens per run (structured summary+regime prompts used 470-600k/run in smoke)",
    )
    parser.add_argument(
        "--llm-timeout",
        type=int,
        default=300,
        help="per-request LLM timeout in seconds (max observed PM call: 141s)",
    )
    parser.add_argument(
        "--llm-max-retries",
        type=int,
        default=1,
        help="application-level LLM retries; 1 caps a hung call at ~2x timeout",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=32_768,
        help="per-response output limit; 32k matches V4 default and avoids structured-output truncation",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("", "low", "medium", "high"),
        default="",
        help="OpenAI-compatible reasoning effort; 'low' cuts long thinking stalls",
    )
    parser.add_argument(
        "--allow-mootdx",
        action="store_true",
        help="do not disable mootdx probing (evaluation defaults to disabled for speed)",
    )
    parser.add_argument(
        "--no-tool-cache",
        action="store_true",
        help="do not reuse data tool results within this evaluation",
    )
    parser.add_argument("--cost-budget", type=float, default=None, help="USD per run")
    parser.add_argument(
        "--max-runs",
        type=int,
        default=8,
        help="new pipeline runs in this invocation; 0 means unlimited",
    )
    parser.add_argument(
        "--max-total-cost",
        type=float,
        default=None,
        help="stop after this estimated USD total (requires --pricing)",
    )
    parser.add_argument(
        "--pricing",
        default="",
        help="input,output USD per million tokens, e.g. 0.14,0.28",
    )
    parser.add_argument("--horizons", default="5,20,60")
    parser.add_argument(
        "--oos-start",
        default="",
        help="YYYY-MM-DD; dates on/after this are tagged split=oos (in-sample before)",
    )
    parser.add_argument("--bars", type=int, default=1_200, help="K-lines fetched per ticker")
    parser.add_argument(
        "--price-source",
        choices=("auto", "playwright", "tencent", "sina"),
        default="auto",
        help=(
            "auto tries playwright_service, then falls back to Tencent qfq HTTP; "
            "'sina' is a deprecated alias for 'tencent' (Sina daily bars are unadjusted)"
        ),
    )
    parser.add_argument("--refresh-prices", action="store_true")
    parser.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="reuse completed date/ticker pairs",
    )
    return parser.parse_args(argv)


def _tickers(args) -> tuple[str, ...]:
    values = _csv(args.tickers)
    if args.tickers_file:
        values.extend(
            line.strip()
            for line in Path(args.tickers_file).expanduser().read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    if not values:
        return DEFAULT_TICKERS
    bad = [value for value in values if not _TICKER_RE.match(value)]
    if bad:
        raise SystemExit(f"tickers must be 6-digit A-share codes; bad: {bad}")
    return tuple(dict.fromkeys(values))


def _dates(args) -> tuple[str, ...]:
    days = _csv(args.dates)
    bad = [day for day in days if not _DATE_RE.match(day)]
    if bad:
        raise SystemExit(f"dates must be YYYY-MM-DD; bad: {bad}")
    return tuple(days)


def _analysts(args) -> tuple[str, ...]:
    roles = tuple(_csv(args.analysts))
    unknown = [role for role in roles if role not in ANALYST_TOOL_NAMES]
    if not roles or unknown:
        raise SystemExit(
            f"analysts must be a subset of {sorted(ANALYST_TOOL_NAMES)}; got {roles}"
        )
    return roles


def _pricing(args, models: tuple[str, ...]) -> dict:
    if not args.pricing:
        return {}
    parts = _csv(args.pricing)
    if len(parts) != 2:
        raise SystemExit("--pricing expects 'input_per_million,output_per_million'")
    try:
        input_price, output_price = float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise SystemExit(f"invalid --pricing: {exc}") from exc
    return {
        model: {
            "input_per_million": input_price,
            "output_per_million": output_price,
        }
        for model in models
        if model
    }


def _config(args) -> EvaluationConfig:
    eval_id = args.eval_id or f"eval-{datetime.now():%Y%m%d-%H%M%S}"
    oos_start = str(getattr(args, "oos_start", "") or "").strip()
    if oos_start and not _DATE_RE.match(oos_start):
        raise SystemExit("--oos-start must be YYYY-MM-DD")
    output_dir = (
        Path(args.out).expanduser()
        if args.out
        else resolve_paths().home / "evals" / eval_id
    )
    models = tuple(dict.fromkeys([args.quick_model, args.deep_model]))
    explicit_dates = _dates(args)
    start = args.start
    end = args.end
    if not explicit_dates and not start and not end:
        end = date.today().isoformat()
        start = (date.today() - timedelta(days=180)).isoformat()
    return EvaluationConfig(
        eval_id=eval_id,
        output_dir=output_dir,
        dates=explicit_dates,
        tickers=_tickers(args),
        start=start,
        end=end,
        every=args.every,
        max_dates=args.max_dates,
        analysts=_analysts(args),
        provider=args.provider,
        quick_model=args.quick_model,
        deep_model=args.deep_model,
        debate_rounds=args.rounds,
        risk_rounds=args.risk_rounds,
        tool_rounds=args.tool_rounds,
        timeout_seconds=args.timeout,
        reserve_seconds=args.reserve_seconds,
        token_budget=args.token_budget,
        workers=args.workers,
        llm_timeout=args.llm_timeout,
        llm_max_retries=args.llm_max_retries,
        reasoning_effort=args.reasoning_effort or None,
        max_tokens=args.max_tokens or None,
        cost_budget_usd=args.cost_budget,
        max_runs=None if args.max_runs == 0 else args.max_runs,
        max_total_cost_usd=args.max_total_cost,
        pricing=_pricing(args, models),
        horizons=tuple(int(item) for item in _csv(args.horizons)),
        bars=args.bars,
        refresh_prices=args.refresh_prices,
        resume=args.resume,
        logs_dir=Path(args.logs_dir).expanduser() if args.logs_dir else None,
        filter_tickers=bool(args.tickers or args.tickers_file),
        oos_start=oos_start,
    )


def _plan(config: EvaluationConfig, *, from_logs: bool, args) -> None:
    print("Signal evaluation plan")
    print(f"  eval id:      {config.eval_id}")
    print(f"  output:       {config.output_dir}")
    print(f"  mode:         {'saved-logs' if from_logs else 'pipeline'}")

    if from_logs:
        logs_dir = config.logs_dir or resolve_paths().results
        decisions = load_saved_decisions(logs_dir)
        print(f"  logs dir:     {logs_dir}")
        print(f"  saved rows:   {len(decisions)}")
        print("  no LLM calls; only forward-outcome scoring")
        return

    dates = list(config.dates)
    if not dates:
        dates = weekday_dates(
            config.start,
            config.end,
            every=config.every,
            max_dates=config.max_dates,
        )
        print("  dates:        approximate weekdays (run mode uses benchmark sessions)")
    runs = len(dates) * len(config.tickers)
    capped = min(runs, config.max_runs) if config.max_runs else runs
    estimate_calls = capped * 18
    estimate_in = estimate_calls * 12_000
    estimate_out = estimate_calls * 4_000
    print(f"  dates:        {len(dates)} ({dates[0] if dates else 'n/a'} .. {dates[-1] if dates else 'n/a'})")
    print(f"  tickers:      {len(config.tickers)} ({', '.join(config.tickers)})")
    print(f"  runs:         {capped} of {runs} (max-runs={config.max_runs})")
    print(f"  pipeline:     {' + '.join(config.analysts)}")
    print(f"  models:       {config.provider}/{config.quick_model} (deep={config.deep_model})")
    print(f"  price source: {args.price_source}")
    print("  price convention: next common session open -> horizon close")
    if config.oos_start:
        print(f"  OOS start:    {config.oos_start}")
    print(f"  per run:      timeout={config.timeout_seconds}s, "
          f"reserve={config.reserve_seconds or 'auto'}, "
          f"tokens<={config.token_budget:,}, "
          f"tool-rounds<={config.tool_rounds}, "
          f"llm-timeout={config.llm_timeout}s (retries={config.llm_max_retries}), "
          f"reasoning={config.reasoning_effort or 'default'}, "
          f"max-tokens={config.max_tokens or 'provider default'}")
    print(f"  workers:      {config.workers}")
    print(f"  mootdx:       {'enabled' if args.allow_mootdx else 'disabled (eval default)'}")
    print(f"  tool cache:   {'off' if args.no_tool_cache else 'on'}")
    print(f"  rough calls:  ~{estimate_calls} LLM calls, ~{estimate_in:,} in / {estimate_out:,} out tokens")
    if config.pricing:
        prices = next(iter(config.pricing.values()))
        estimate_cost = (
            estimate_in / 1_000_000 * prices["input_per_million"]
            + estimate_out / 1_000_000 * prices["output_per_million"]
        )
        print(f"  rough cost:   ~${estimate_cost:.2f} (provider pricing, excluding retries)")
    else:
        print("  rough cost:   unknown (pass --pricing input,output to estimate/enforce)")
    if config.max_total_cost_usd is not None and not config.pricing:
        print("  WARNING:      --max-total-cost cannot be enforced without --pricing")
    print("  plan only; pass --run to execute")


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.run and args.from_logs:
        raise SystemExit("--run and --from-logs are mutually exclusive")
    from_logs = bool(args.from_logs)
    if not args.plan and (args.run or from_logs):
        _load_env()
    config = _config(args)
    if args.run:
        if not args.allow_mootdx:
            os.environ["TRADINGAGENTS_DISABLE_MOOTDX"] = "1"
        if not args.no_tool_cache:
            os.environ["TRADINGAGENTS_TOOL_CACHE_DIR"] = str(
                config.output_dir / "tool_cache"
            )
        if args.workers > 1:
            # Each worker has its own process-local EM throttle.  Keep the
            # aggregate Eastmoney request rate near the single-worker rate.
            os.environ.setdefault(
                "EM_MIN_INTERVAL", str(max(1.0, float(args.workers)))
            )
    if args.plan:
        _plan(config, from_logs=from_logs, args=args)
        return 0
    if not args.run and not from_logs:
        _plan(config, from_logs=False, args=args)
        return 0
    source = make_price_source(
        args.price_source,
        config.output_dir / "prices",
        refresh=config.refresh_prices,
    )
    if from_logs:
        _plan(config, from_logs=True, args=args)
        result = evaluate_saved(config, price_source=source)
        print(f"\nreport: {result['report_path']}")
        return 0

    _plan(config, from_logs=False, args=args)
    print("\nstarting...")
    result = run_evaluation(
        config,
        price_source=source,
        progress=lambda record: print(
            f"  {record.get('date')} {record.get('ticker')} "
            f"{record.get('rating', 'ERROR')} "
            f"{'PARTIAL' if record.get('partial') else 'complete'} "
            f"tokens={record.get('tokens_total', 0)} "
            f"cost={record.get('cost_usd')}"
        ),
    )
    print(f"\nreport: {result['report_path']}")
    print(f"results: {result['results_path']}")
    for horizon, data in result["summary"]["horizons"].items():
        print(
            f"  {horizon}d: n={data['direction']['n']} "
            f"dir={data['direction']['mean']} "
            f"alpha={data['alpha']['mean']} "
            f"verdict={data['verdict']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
