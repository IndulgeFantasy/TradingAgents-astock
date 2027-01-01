"""Run-level research budget: tool rounds, wall-clock time, partial reports.

The per-request :class:`~tradingagents.llm_clients.budget.ContextBudget` keeps a
single call inside the model window.  This module handles the other failure
mode: a run that keeps researching until the graph's recursion limit (or the
user's patience) runs out, then fails without a report.

A wall-clock budget is split into a research window and a reserve: new work
stops when only the reserve is left, and the final no-tools report is written
inside it.  ``time_expired`` is the hard wall; ``research_time_expired`` is the
planning deadline that leaves the reserve.

The budget lives in ``AgentState["analysis_budget"]`` so it is per-run and does
not leak between concurrent Web sessions.  Analysts check it before binding
tools; when it is exhausted they make one no-tools call and write a report
marked as partial.  Debate routing checks the time budget and jumps to the
judge instead of starting another round.
"""

from __future__ import annotations

import time
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from tradingagents.contracts.limits import (
    ANALYSIS_RESERVE_SECONDS,
    ANALYSIS_RESERVE_SHARE,
    DEFAULT_MAX_TOOL_ROUNDS,
)

# A round is one assistant message carrying tool calls.  A round may contain
# several parallel tool calls; counting rounds (not calls) keeps a normal
# seven-tool analyst from burning the budget in two turns.  The default value
# lives in tradingagents/contracts/limits.py.
PARTIAL_REPORT_MARKER = "> ⚠️ 分析预算已用尽"

_REASON_LABELS = {
    "time": "时间预算",
    "steps": "工具轮数上限",
    "tokens": "累计 token 预算",
    "cost": "累计成本预算",
}


def _positive_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _positive_int(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _time_reserve(
    timeout: float | None, override: float | None = None
) -> float | None:
    """Seconds kept back from ``timeout`` for the final report.

    The default is a quarter of the wall, capped at two minutes.  A caller who
    knows the final decision's latency (evaluation, production profile) can set
    ``analysis_reserve_seconds`` explicitly; a 120s reserve is too small when a
    single Portfolio Manager call has been observed at 141s.
    """
    if timeout is None:
        return None
    if override is not None:
        return max(0.0, min(float(override), timeout))
    return min(ANALYSIS_RESERVE_SECONDS, timeout * ANALYSIS_RESERVE_SHARE)


def new_analysis_budget(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create the per-run budget stored in ``AgentState``."""
    config = config or {}
    timeout = _positive_number(config.get("analysis_timeout"))
    reserve_override = _positive_number(config.get("analysis_reserve_seconds"))
    return {
        "started_at": time.time(),
        "timeout_seconds": timeout,
        # Research stops when only this reserve is left; the final no-tools
        # report call runs inside it.
        "reserve_seconds": _time_reserve(timeout, reserve_override),
        "max_tool_rounds": _positive_int(
            config.get("max_analyst_tool_rounds"), DEFAULT_MAX_TOOL_ROUNDS
        ),
        "token_budget": _positive_int(
            config.get("analysis_token_budget"), 0
        ) or None,
        "cost_budget_usd": _positive_number(
            config.get("analysis_cost_budget_usd")
        ),
        "limits_hit": [],
        "partial_reports": [],
        "notes": [],
    }


def ensure_analysis_budget(state: dict[str, Any] | None) -> dict[str, Any]:
    """Return a complete budget, filling fields for old checkpoints/tests."""
    budget = dict((state or {}).get("analysis_budget") or {})
    budget.setdefault("started_at", time.time())
    budget.setdefault("timeout_seconds", None)
    budget.setdefault(
        "reserve_seconds",
        _time_reserve(_positive_number(budget.get("timeout_seconds"))),
    )
    budget.setdefault("max_tool_rounds", DEFAULT_MAX_TOOL_ROUNDS)
    budget.setdefault("token_budget", None)
    budget.setdefault("cost_budget_usd", None)
    budget.setdefault("limits_hit", [])
    budget.setdefault("partial_reports", [])
    budget.setdefault("notes", [])
    return budget


def reason_label(reason: str) -> str:
    return _REASON_LABELS.get(reason, reason)


def _elapsed_seconds(budget: dict[str, Any]) -> float | None:
    started_at = budget.get("started_at")
    if started_at is None:
        return None
    try:
        return time.time() - float(started_at)
    except (TypeError, ValueError):
        return None


def time_expired(budget: dict[str, Any]) -> bool:
    """True at the hard wall (``timeout_seconds``)."""
    timeout = _positive_number(budget.get("timeout_seconds"))
    elapsed = _elapsed_seconds(budget)
    if timeout is None or elapsed is None:
        return False
    return elapsed >= timeout


def research_time_expired(budget: dict[str, Any]) -> bool:
    """True when only the final-report reserve is left.

    ``time_expired`` is the wall; this is the planning deadline.  Analysts and
    debates stop starting new work here, so the report call runs inside the
    reserve instead of being cut off at the wall.
    """
    timeout = _positive_number(budget.get("timeout_seconds"))
    elapsed = _elapsed_seconds(budget)
    if timeout is None or elapsed is None:
        return False
    reserve = _positive_number(budget.get("reserve_seconds")) or 0.0
    deadline = max(0.0, timeout - min(reserve, timeout))
    return elapsed >= deadline


def time_budget_expired(state: dict[str, Any] | None) -> bool:
    """True at the hard wall, for callers that must stop immediately."""
    return time_expired(ensure_analysis_budget(state))


def _run_usage_limit_hit(state: dict[str, Any] | None, reason: str) -> bool:
    run_id = str((state or {}).get("evidence_run_id", "") or "")
    if not run_id:
        return False
    from tradingagents.observability import run_limit_hit

    return run_limit_hit(run_id, reason)


def run_budget_exhausted(state: dict[str, Any] | None) -> bool:
    """True when time, token or cost budget says no new research should start."""
    return (
        research_time_expired(ensure_analysis_budget(state))
        or _run_usage_limit_hit(state, "tokens")
        or _run_usage_limit_hit(state, "cost")
    )


def count_tool_rounds(messages: Any) -> int:
    """Count assistant messages that still carry tool calls."""
    rounds = 0
    for message in messages or []:
        if isinstance(message, dict):
            tool_calls = message.get("tool_calls") or []
        else:
            tool_calls = getattr(message, "tool_calls", None) or []
        if tool_calls:
            rounds += 1
    return rounds


def budget_exhausted_reason(
    state: dict[str, Any] | None,
    messages: Any,
) -> str | None:
    """Return ``"time"``, ``"steps"``, or ``None``."""
    budget = ensure_analysis_budget(state)
    if research_time_expired(budget):
        return "time"
    if _run_usage_limit_hit(state, "tokens"):
        return "tokens"
    if _run_usage_limit_hit(state, "cost"):
        return "cost"
    max_rounds = _positive_int(budget.get("max_tool_rounds"), DEFAULT_MAX_TOOL_ROUNDS)
    if count_tool_rounds(messages) >= max_rounds:
        return "steps"
    return None


def mark_budget_limit(
    budget: dict[str, Any], reason: str, role: str | None = None
) -> dict[str, Any]:
    """Record a limit once and return the updated budget.

    ``role`` marks which analyst produced a partial report.  The evaluation
    ledger uses it to distinguish a truncated report from a normal one; a run
    with any partial report must not be counted as a clean sample.
    """
    updated = dict(budget)
    if role:
        partial = list(updated.get("partial_reports") or [])
        if role not in partial:
            partial.append(role)
        updated["partial_reports"] = partial
    hits = list(updated.get("limits_hit") or [])
    if reason not in hits:
        hits.append(reason)
        updated["limits_hit"] = hits
        notes = list(updated.get("notes") or [])
        if reason == "time":
            notes.append("时间预算已进入收尾阶段，后续报告为部分报告。")
        else:
            notes.append(f"{reason_label(reason)}已用尽，后续报告为部分报告。")
        updated["notes"] = notes
    return updated


def partial_report_notice(reason: str, budget: dict[str, Any]) -> str:
    rounds = _positive_int(budget.get("max_tool_rounds"), DEFAULT_MAX_TOOL_ROUNDS)
    if reason == "steps":
        detail = f"工具调用轮数已达到上限（{rounds} 轮）"
    elif reason == "tokens":
        detail = "本次分析的累计 token 预算已用尽"
    elif reason == "cost":
        detail = "本次分析的累计成本预算已用尽"
    else:
        reserve = _positive_number(budget.get("reserve_seconds"))
        if reserve:
            detail = (
                "本次分析的时间预算已进入收尾阶段"
                f"（已为最终报告保留约 {int(reserve)} 秒）"
            )
        else:
            detail = "本次分析的时间预算已用尽"
    return (
        "\n\n[系统提示] "
        f"{detail}。请立即停止调用任何工具，仅基于以上已经获取到的数据，"
        "撰写一份部分分析报告。报告开头必须原样包含："
        f"{PARTIAL_REPORT_MARKER}（{reason_label(reason)}）。"
        "无法取得的数据必须写成 [数据缺失: 字段名]；"
        "基于推断而非工具数据的结论必须明确标注「推断」。"
        "禁止编造数字，禁止假装已经获取未获取的数据。"
    )


def ensure_partial_marker(report: str, reason: str) -> str:
    """Prepend the partial-report marker exactly once."""
    text = str(report or "").strip()
    marker = f"{PARTIAL_REPORT_MARKER}（{reason_label(reason)}）"
    if marker in text:
        return text
    body = text or "（模型未返回报告正文）"
    return (
        f"{marker}，以下结论仅基于已获取的数据，"
        f"未覆盖部分按 [数据缺失: xxx] 标注。\n\n{body}"
    )


def _has_tool_results(messages: Any) -> bool:
    for message in messages or []:
        if isinstance(message, ToolMessage):
            return True
        if isinstance(message, dict) and message.get("role") == "tool":
            return True
    return False


def force_partial_report(
    prompt: Any,
    llm: Any,
    state: dict[str, Any],
    role: str,
    reason: str,
) -> tuple[AIMessage, str, dict[str, Any]]:
    """Ask the model for a no-tools report and mark it as partial.

    Returns ``(message, report, budget)``.  The caller returns these directly
    from the analyst node so the graph never routes to the tool node.
    """
    budget = ensure_analysis_budget(state)
    messages = list(state.get("messages") or [])
    if reason in ("time", "tokens", "cost") and not _has_tool_results(messages):
        # No research happened before the deadline/budget: do not spend another
        # LLM call just to say so.
        report = ensure_partial_marker(
            "预算已用尽，本次未采集到可用数据。", reason
        )
        return (
            AIMessage(content=report),
            report,
            mark_budget_limit(budget, reason, role=role),
        )

    notice = partial_report_notice(reason, budget)
    final_messages = messages + [HumanMessage(content=notice)]

    result = (prompt | llm).invoke(final_messages)
    if getattr(result, "tool_calls", None):
        # The model is not bound to tools, but some providers still emit tool
        # calls.  Drop them so the graph cannot route back to the tool node.
        result = AIMessage(content=str(getattr(result, "content", "") or ""))
    report = result.content if getattr(result, "content", "") else ""
    if not str(report).strip():
        # Import lazily: agent_utils imports most data tools and would create a
        # cycle at module import time.
        from tradingagents.agents.utils.agent_utils import retry_report_generation

        report = retry_report_generation(llm, final_messages, result, f"{role}_analyst")
        if str(report).strip():
            result = AIMessage(content=report)

    report = ensure_partial_marker(str(report), reason)
    return result, report, mark_budget_limit(budget, reason, role=role)


def budget_warning(state: dict[str, Any] | None) -> str:
    """Short warning for the final decision, or an empty string."""
    budget = ensure_analysis_budget(state)
    hits = list(budget.get("limits_hit") or [])
    partial_reports = list(budget.get("partial_reports") or [])
    run_id = str((state or {}).get("evidence_run_id", "") or "")
    if run_id:
        from tradingagents.observability import get_run_metrics

        metrics = get_run_metrics(run_id)
        if metrics is not None:
            hits.extend(metrics.limit_hits)
    hits = list(dict.fromkeys(hits))
    if not hits and not partial_reports:
        return ""
    details = []
    if hits:
        details.append("因" + "、".join(reason_label(hit) for hit in hits) + "提前结束")
    if partial_reports:
        details.append(
            "以下报告为部分报告：" + "、".join(partial_reports)
        )
    return (
        f"\n\n> ⚠️ **分析预算告警**：本次研究{'；'.join(details)}。"
        "上游报告可能缺少部分数据，部分结论为推断；"
        "最终决策应据此降低置信度并明确说明。"
    )


def incomplete_debate_notice(
    state: dict[str, Any] | None, scope: str = "both"
) -> str:
    """Warn a judge when only one side of a debate spoke.

    A truncated debate must not look like a clean win for the side that
    happened to speak first.  The judge is told explicitly that silence is not
    agreement.  ``scope`` is ``"investment"`` for the Research Manager (which
    runs before the risk debate) and ``"risk"`` for the Portfolio Manager.
    """
    debate = (state or {}).get("investment_debate_state") or {}
    risk = (state or {}).get("risk_debate_state") or {}
    check_investment = scope in ("investment", "both")
    check_risk = scope in ("risk", "both")
    missing = []
    if check_investment:
        if not str(debate.get("bull_history") or "").strip():
            missing.append("Bull")
        if not str(debate.get("bear_history") or "").strip():
            missing.append("Bear")
    if check_risk:
        for speaker, key in (
            ("Aggressive", "aggressive_history"),
            ("Conservative", "conservative_history"),
            ("Neutral", "neutral_history"),
        ):
            if not str(risk.get(key) or "").strip():
                missing.append(speaker)
    if not missing:
        return ""
    return (
        "\n\n⚠️ **辩论不完整**：以下角色未发言："
        + "、".join(missing)
        + "。不要把缺席视为同意或默认支持任何一方；"
        "在结论中明确标注这一限制，并降低置信度。"
    )
