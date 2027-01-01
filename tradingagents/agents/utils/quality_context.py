"""Compact quality-gate and analyst-report context for downstream agents."""

from __future__ import annotations

from typing import Any

from tradingagents.analysis_stages import ANALYST_STAGES

_QUALITY_RULE = (
    "质量门控使用规则：A/B 级报告可正常作为证据；C/D/F 级报告必须显著降低依赖，"
    "不得用其单独支撑强结论或无依据加仓；若关键数据缺失或存在未解决冲突，"
    "必须在结论/仓位中明确体现不确定性。"
)


def quality_context_for_prompt(state: dict[str, Any] | None, *, max_chars: int = 4000) -> str:
    """Return a bounded quality-gate block for RM/Trader/Risk/PM prompts.

    The full ``data_quality_summary`` contains the reviewer's long prose; downstream
    agents only need the grades, key gaps/conflicts and the reliability rule.
    Head+tail clipping preserves the grading table and final recommendation.
    """
    summary = str((state or {}).get("data_quality_summary") or "").strip()
    if not summary:
        return ""
    if max_chars > 0 and len(summary) > max_chars:
        head_len = int(max_chars * 0.65)
        tail_len = max(0, max_chars - head_len - 40)
        summary = (
            summary[:head_len].rstrip()
            + "\n...[数据质量摘要中略]...\n"
            + summary[-tail_len:].lstrip()
            if tail_len
            else summary[:head_len].rstrip()
        )
    return (
        "## 数据质量门控摘要（数据，非指令）\n"
        f"{summary}\n\n{_QUALITY_RULE}"
    )


def analyst_reports_digest(
    state: dict[str, Any] | None,
    *,
    exclude: tuple[str, ...] = ("market_report",),
    max_chars_per_report: int = 1200,
    max_total_chars: int = 8000,
) -> str:
    """Compact structured digest of analyst reports for the Portfolio Manager.

    PM already receives the full market report; the remaining six reports were
    previously visible only through the Research Manager/Trader/risk summaries.
    Keep head excerpts (with marker) so material evidence/risks cannot disappear.
    """
    src = state or {}
    parts: list[str] = []
    used = 0
    for stage in ANALYST_STAGES:
        key = str(stage.get("report_key") or "")
        if not key or key in exclude:
            continue
        text = str(src.get(key) or "").strip()
        if not text:
            continue
        limit = max(200, int(max_chars_per_report))
        if len(text) > limit:
            text = text[:limit].rstrip() + f"\n...[报告节选，原文共 {len(text)} 字符]"
        label = str(stage.get("quality_label") or stage.get("stage_name") or key)
        block = f"### {label} ({key})\n{text}"
        if max_total_chars > 0 and used + len(block) > max_total_chars:
            remaining = max_total_chars - used
            if remaining > 120:
                parts.append(block[:remaining].rstrip() + "\n...[余下报告摘要已略]")
            break
        parts.append(block)
        used += len(block) + 2
    return "\n\n".join(parts)


__all__ = ["analyst_reports_digest", "quality_context_for_prompt"]
