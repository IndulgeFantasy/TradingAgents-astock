"""Markdown report for a point-in-time evaluation."""

from __future__ import annotations

from typing import Mapping, Sequence

from tradingagents.evaluation.metrics import (
    MIN_MEANINGFUL_SAMPLE,
    RATINGS,
    format_pct,
    format_rate,
)

_VERDICT_TEXT = {
    "insufficient_sample": "样本不足，任何比率都可能是噪音。",
    "negative_edge": (
        "跟随信号的方向性 alpha 置信区间低于 0；本次样本中信号是反向的。"
    ),
    "no_edge_vs_always_long": "方向正确率不高于 always-long 基线。",
    "no_edge_detected": "未检测到 alpha 置信区间高于 0 的证据。",
    "candidate_edge": (
        "本次样本中 alpha 的 95% CI 高于 0 且方向正确率高于 0.5；"
        "仍需样本外验证，不等于可交易策略。"
    ),
}

_VERDICT_TEXT_RAW = {
    "insufficient_sample": "样本不足，任何比率都可能是噪音。",
    "negative_edge": (
        "跟随信号的原始收益置信区间低于 0；本次样本中信号是反向的。"
    ),
    "no_edge_vs_always_long": "方向正确率不高于 always-long 基线。",
    "no_edge_detected": "未检测到原始收益置信区间高于 0 的证据。",
    "candidate_edge": (
        "本次样本中原始收益的 95% CI 高于 0 且方向正确率高于 0.5；"
        "仍需样本外验证，不等于可交易策略。"
    ),
}


def _row(label: str, sample: Mapping, *, rate: bool = False) -> str:
    mean = sample.get("mean")
    low = sample.get("ci_low")
    high = sample.get("ci_high")
    if rate:
        value = format_rate(mean)
    else:
        value = format_pct(mean)
    interval = (
        "n/a"
        if low is None or high is None
        else f"[{low:+.3f}, {high:+.3f}]"
        if not rate
        else f"[{low:.1%}, {high:.1%}]"
    )
    return (
        f"| {label} | {value} | {interval} | "
        f"{sample.get('n', 0)} | {sample.get('n_clusters', 0)} |"
    )


def render_report(
    *,
    eval_id: str,
    dates: Sequence[str],
    tickers: Sequence[str],
    mode: str,
    summary: Mapping,
    records: Sequence[Mapping],
    pipeline: str,
    model: str,
    horizons: Sequence[int],
    elapsed_seconds: float = 0.0,
) -> str:
    errors = [record for record in records if record.get("error")]
    partial_records = [record for record in records if record.get("partial") is True]
    complete_count = summary.get("n_records", len(records))
    lines = [
        f"# Signal Evaluation `{eval_id}`",
        "",
        f"- mode: **{mode}**",
        f"- pipeline: {pipeline}",
        f"- model: {model}",
        f"- dates: {len(dates)} ({dates[0] if dates else 'n/a'} .. {dates[-1] if dates else 'n/a'})",
        f"- tickers: {len(tickers)} ({', '.join(tickers)})",
        f"- horizons: {', '.join(str(h) for h in horizons)} benchmark sessions",
        f"- records: {len(records)} ({len(errors)} errors, {len(partial_records)} partial)",
        f"- headline statistics: {complete_count} complete runs only",
        f"- wall time: {elapsed_seconds:.1f}s",
        "",
        "> ⚠️ **这是一次 point-in-time 信号评估，不是可交易回测。**",
        "> 未计交易成本、滑点、仓位限制、T+1 执行细节和幸存者偏差；",
        "> 结论只说明“这些评级在本次样本里有没有信息量”，不是收益承诺。",
        "",
    ]

    if partial_records:
        lines.extend(
            [
                f"> ⚠️ **{len(partial_records)} 条 partial run 已从主统计剔除。**",
                "> 它们可能在辩论/风控/最终决策前被预算截断，衡量的是另一个决策过程。",
                "",
            ]
        )

    resolved = summary.get("n_with_outcomes", 0)
    if resolved < MIN_MEANINGFUL_SAMPLE:
        lines.extend(
            [
                f"> ⚠️ 只有 **{resolved}** 条记录有前向收益，少于 "
                f"{MIN_MEANINGFUL_SAMPLE} 条；下面的比率基本是噪音。",
                "",
            ]
        )

    views = summary.get("views") or {}
    relative = views.get("relative") or {}
    absolute = views.get("absolute") or {}
    position = views.get("position") or {}
    position_modes = views.get("position_modes") or {}
    conflict = views.get("conflict") or {}
    matrix = views.get("matrix_60d") or {}
    modes = views.get("modes") or {}
    if relative or absolute or position:
        lines.extend(["## View decomposition", ""])
        if relative:
            lines.extend(
                [
                    "### Relative view (vs CSI300)",
                    "",
                    "| horizon | direction | alpha | verdict | n | clusters |",
                    "|---|---:|---:|---|---:|---:|",
                ]
            )
            for horizon in ("20d", "60d"):
                data = relative.get(horizon) or {}
                direction = data.get("direction") or {}
                alpha = data.get("alpha") or {}
                lines.append(
                    f"| {horizon} | {format_rate(direction.get('mean'))} | "
                    f"{format_pct(alpha.get('mean'))} | "
                    f"`{data.get('verdict', 'n/a')}` | "
                    f"{direction.get('n', 0)} | "
                    f"{direction.get('n_clusters', 0)} |"
                )
            lines.append(
                "| 5d | N/A | N/A | relative view not rated at 5d | 0 | 0 |"
            )
            lines.append("")
        if absolute:
            lines.extend(
                [
                    "### Absolute view (raw)",
                    "",
                    "| horizon | direction | raw | verdict | n | clusters |",
                    "|---|---:|---:|---|---:|---:|",
                ]
            )
            for horizon in horizons:
                data = absolute.get(str(horizon)) or {}
                direction = data.get("direction") or {}
                raw = data.get("raw") or {}
                lines.append(
                    f"| {horizon}d | {format_rate(direction.get('mean'))} | "
                    f"{format_pct(raw.get('mean'))} | "
                    f"`{data.get('verdict', 'n/a')}` | "
                    f"{direction.get('n', 0)} | "
                    f"{direction.get('n_clusters', 0)} |"
                )
            lines.append(
                f"Absolute view reference horizon (analytical, not the position "
                f"holding period): {absolute.get('primary_horizon', 60)}d"
            )
            lines.append("")
        if position:
            lines.extend(
                [
                    "### Position horizon views",
                    "",
                    "| horizon | rating field | direction | raw | alpha | verdict | n | clusters |",
                    "|---|---|---:|---:|---:|---|---:|---:|",
                ]
            )
            for horizon, label, field in (
                ("20d", "20d tactical", "position_rating_20d"),
                ("60d", "60d medium", "position_rating_60d"),
            ):
                data = position.get(horizon) or {}
                direction = data.get("direction") or {}
                raw = data.get("raw") or {}
                alpha = data.get("alpha") or {}
                lines.append(
                    f"| {label} | {field} | "
                    f"{format_rate(direction.get('mean'))} | "
                    f"{format_pct(raw.get('mean'))} | "
                    f"{format_pct(alpha.get('mean'))} | "
                    f"`{data.get('verdict', 'n/a')}` | "
                    f"{direction.get('n', 0)} | "
                    f"{direction.get('n_clusters', 0)} |"
                )
            diagnostic = position.get("5d") or {}
            raw5 = diagnostic.get("raw") or {}
            alpha5 = diagnostic.get("alpha") or {}
            lines.extend(
                [
                    f"| 5d diagnostic | N/A | N/A | "
                    f"{format_pct(raw5.get('mean'))} | "
                    f"{format_pct(alpha5.get('mean'))} | "
                    f"diagnostic only (no position rating) | "
                    f"{raw5.get('n', 0)} | {raw5.get('n_clusters', 0)} |",
                    "",
                    "20d and 60d are separate position views; neither is selected "
                    "post-hoc as the primary. 5d is diagnostic only.",
                    "",
                ]
            )
            if position_modes:
                lines.extend(
                    [
                        f"Position horizon modes: dual={position_modes.get('dual', 0)}, "
                        f"partial={position_modes.get('partial', 0)}, "
                        f"legacy={position_modes.get('legacy', 0)}, "
                        f"unknown={position_modes.get('unknown', 0)}",
                        "",
                    ]
                )
        if conflict:
            sign_rate = conflict.get("sign_conflict_rate")
            lines.extend(
                [
                    "### View conflict",
                    "",
                    f"- sign conflict rate: {format_rate(sign_rate)} "
                    f"(n={conflict.get('n_both', 0)})",
                    f"- PM flagged conflict: {conflict.get('n_pm_flagged', 0)} "
                    f"(usable={conflict.get('n_pm_conflict', 0)})",
                ]
            )
            if matrix:
                lines.extend(
                    [
                        "",
                        f"### 60d correctness matrix (n={matrix.get('n', 0)})",
                        "",
                        "| absolute \\ relative | relative right | relative wrong |",
                        "|---|---:|---:|",
                        f"| absolute right | {matrix.get('abs_right_rel_right', 0)} | "
                        f"{matrix.get('abs_right_rel_wrong', 0)} |",
                        f"| absolute wrong | {matrix.get('abs_wrong_rel_right', 0)} | "
                        f"{matrix.get('abs_wrong_rel_wrong', 0)} |",
                    ]
                )
            lines.append("")
        if modes:
            lines.extend(
                [
                    f"View modes: dual={modes.get('dual', 0)}, "
                    f"partial={modes.get('partial', 0)}, "
                    f"legacy={modes.get('legacy', 0)}",
                    "",
                ]
            )

    lines.extend(["## Position rating (legacy single-rating records)", ""])
    for horizon in horizons:
        data = (summary.get("horizons") or {}).get(horizon) or {}
        lines.extend(
            [
                f"### {horizon} sessions",
                "",
                "| metric | value | 95% cluster-bootstrap CI | n | clusters |",
                "|---|---:|---:|---:|---:|",
                _row("Direction accuracy (vs CSI300)", data.get("direction") or {}, rate=True),
                _row("Signal alpha (signed)", data.get("alpha") or {}),
                _row("Direction accuracy (absolute)", data.get("direction_raw") or {}, rate=True),
                _row("Signal raw return (signed)", data.get("raw") or {}),
                _row("Stock alpha (directional)", data.get("stock_alpha") or {}),
                _row("Stock raw return (directional)", data.get("stock_raw") or {}),
                _row("Baseline: always long (alpha)", data.get("baseline_always_long") or {}, rate=True),
                _row("Baseline: always long (raw)", data.get("baseline_always_long_raw") or {}, rate=True),
                _row("Baseline: 20d momentum (alpha)", data.get("baseline_momentum") or {}, rate=True),
                "",
                f"**Relative verdict:** `{data.get('verdict', 'n/a')}` — "
                f"{_VERDICT_TEXT.get(data.get('verdict'), '')}",
                "",
                f"**Absolute verdict:** `{data.get('verdict_raw', 'n/a')}` — "
                f"{_VERDICT_TEXT_RAW.get(data.get('verdict_raw'), '')}",
                "",
            ]
        )

        rating_table = data.get("by_rating") or {}
        if rating_table:
            lines.extend(
                [
                    "| rating | n | direction | avg stock alpha | avg raw |",
                    "|---|---:|---:|---:|---:|",
                ]
            )
            for rating in RATINGS:
                row = rating_table.get(rating) or {}
                direction = row.get("direction") or {}
                alpha = row.get("alpha") or {}
                raw = row.get("raw") or {}
                lines.append(
                    f"| {rating} | {row.get('count', 0)} | "
                    f"{format_rate(direction.get('mean'))} | "
                    f"{format_pct(alpha.get('mean'))} | "
                    f"{format_pct(raw.get('mean'))} |"
                )
            lines.append("")

    # Per-ticker stability at the shortest horizon.
    primary = horizons[0] if horizons else 5
    by_ticker: dict[str, list[float]] = {}
    for record in records:
        if record.get("error"):
            continue
        outcome = (record.get("outcomes") or {}).get(primary)
        if not isinstance(outcome, Mapping):
            continue
        alpha = outcome.get("alpha")
        if alpha is None:
            continue
        by_ticker.setdefault(str(record.get("ticker", "")), []).append(float(alpha))

    if by_ticker:
        lines.extend(
            [
                f"## Per-ticker alpha ({primary} sessions)",
                "",
                "| ticker | n | avg alpha |",
                "|---|---:|---:|",
            ]
        )
        for ticker in sorted(by_ticker):
            values = by_ticker[ticker]
            lines.append(
                f"| {ticker} | {len(values)} | "
                f"{format_pct(sum(values) / len(values))} |"
            )
        lines.append("")

    tokens = sum(int(record.get("tokens_total") or 0) for record in records)
    cost_values = [
        record.get("cost_usd")
        for record in records
        if record.get("cost_usd") is not None
    ]
    unpriced = sorted(
        {
            model
            for record in records
            for model in (record.get("unpriced_models") or [])
        }
    )
    lines.extend(
        [
            "## Cost",
            "",
            f"- tokens: {tokens:,}",
            f"- estimated cost: "
            f"{'$' + format(sum(cost_values), '.4f') if cost_values else 'n/a'}",
            f"- unpriced models: {', '.join(unpriced) if unpriced else 'none'}",
            "",
        ]
    )

    if partial_records:
        lines.extend(
            [
                "## Partial runs (excluded from headline statistics)",
                "",
                "| date | ticker | rating | reasons |",
                "|---|---|---|---|",
            ]
        )
        for record in partial_records[:30]:
            reasons = []
            if record.get("budget_limits_hit"):
                reasons.append(
                    "budget=" + ",".join(record["budget_limits_hit"])
                )
            if record.get("partial_reports"):
                reasons.append(
                    "reports=" + ",".join(record["partial_reports"])
                )
            if record.get("debate_complete") is False:
                reasons.append("debate incomplete")
            if record.get("risk_complete") is False:
                reasons.append("risk incomplete")
            if record.get("final_complete") is False:
                reasons.append("final missing")
            lines.append(
                f"| {record.get('date')} | {record.get('ticker')} | "
                f"{record.get('rating', 'n/a')} | "
                f"{'; '.join(reasons) or 'unspecified'} |"
            )
        if len(partial_records) > 30:
            lines.append(f"| ... | | | {len(partial_records) - 30} more |")
        lines.append("")

    if errors:
        lines.extend(["## Errors", ""])
        for record in errors[:20]:
            lines.append(
                f"- {record.get('date')} {record.get('ticker')}: "
                f"{record.get('error')}"
            )
        if len(errors) > 20:
            lines.append(f"- ... {len(errors) - 20} more")
        lines.append("")

    lines.extend(
        [
            "## How to read this",
            "",
            "- `Direction accuracy` excludes Hold and counts a hit only when the return "
            "has the sign of the rating.",
            "- `Signal alpha` is signed by the rating and benchmark-relative: a Sell whose "
            "stock outperforms CSI 300 is negative. `Signal raw return` is absolute.",
            "- A Sell can be absolutely right and relatively wrong when the index falls "
            "more than the stock; read both verdicts.",
            "- `Stock alpha` / `Stock raw return` are unsigned and show how the stocks "
            "themselves did.",
            "- In the per-rating table, `avg stock alpha` / `avg raw` are unsigned too: "
            "for Underweight/Sell a positive value means the call was wrong, not right.",
            "- Confidence intervals resample **dates**, not individual decisions, because "
            "decisions made on the same day share the market regime.",
            "- Always-long is a naive baseline, not a strategy.",
            "- A candidate edge needs a sample outside this grid, a stable sign across "
            "dates/regimes, and a cost-aware portfolio test before it means anything.",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = ["render_report"]
