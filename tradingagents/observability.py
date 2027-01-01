"""Per-run usage metrics, cost estimates and cumulative token budgets.

The stats callback counts LLM/tool calls for the CLI dashboard.  This module is
the run-scoped store behind the budget checks: every LLM result is accumulated
under the run id, analysts/debates ask whether the token or cost budget is
already exhausted, and the final state gets a snapshot for the JSON event,
saved analysis log and Web report.

The registry is process-local.  A resumed run in a new process starts a new
counter; that is deliberate for now because the old process's usage is not
recoverable and a stale counter would immediately exhaust the new run.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult

from tradingagents.llm_clients.contracts import log_usage_anomaly_once, sanitize_usage

logger = logging.getLogger(__name__)

_RUNS: dict[str, "RunMetrics"] = {}
_RUNS_LOCK = threading.RLock()


def _positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _pricing_for(
    model: str,
    pricing: dict[str, Any],
) -> tuple[float, float] | None:
    if not pricing:
        return None
    candidates = [model]
    candidates.extend(
        key for key in pricing if model and model.startswith(str(key))
    )
    for key in candidates:
        item = pricing.get(key)
        if not isinstance(item, dict):
            continue
        input_price = item.get("input_per_million")
        output_price = item.get("output_per_million")
        try:
            return float(input_price or 0), float(output_price or 0)
        except (TypeError, ValueError):
            continue
    return None


@dataclass
class RunMetrics:
    run_id: str
    provider: str = ""
    default_model: str = ""
    token_budget: int | None = None
    cost_budget_usd: float | None = None
    model_pricing: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)

    llm_calls: int = 0
    llm_errors: int = 0
    usage_anomalies: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0.0
    max_latency_ms: float = 0.0
    cost_usd: float = 0.0
    priced_calls: int = 0
    unpriced_models: set[str] = field(default_factory=set)
    by_model: dict[str, dict[str, Any]] = field(default_factory=dict)
    limit_hits: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    @property
    def tokens_total(self) -> int:
        return self.tokens_in + self.tokens_out

    def record_llm(
        self,
        *,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: float | None = None,
    ) -> None:
        model = str(model or self.default_model or "unknown")
        with self._lock:
            self.llm_calls += 1
            self.tokens_in += max(0, int(input_tokens or 0))
            self.tokens_out += max(0, int(output_tokens or 0))
            entry = self.by_model.setdefault(
                model,
                {
                    "calls": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "latency_ms": 0.0,
                    "estimated_cost_usd": None,
                },
            )
            entry["calls"] += 1
            entry["tokens_in"] += max(0, int(input_tokens or 0))
            entry["tokens_out"] += max(0, int(output_tokens or 0))
            if latency_ms is not None:
                self.latency_ms += max(0.0, float(latency_ms))
                self.max_latency_ms = max(self.max_latency_ms, float(latency_ms))
                entry["latency_ms"] += max(0.0, float(latency_ms))

            price = _pricing_for(model, self.model_pricing)
            if price is None:
                self.unpriced_models.add(model)
            else:
                call_cost = (
                    max(0, int(input_tokens or 0)) / 1_000_000 * price[0]
                    + max(0, int(output_tokens or 0)) / 1_000_000 * price[1]
                )
                self.cost_usd += call_cost
                self.priced_calls += 1
                entry["estimated_cost_usd"] = round(
                    float(entry["estimated_cost_usd"] or 0.0) + call_cost, 6
                )

            if self.token_budget and self.tokens_total >= self.token_budget:
                self._hit("tokens")
            if self.cost_budget_usd and self.cost_usd >= self.cost_budget_usd:
                self._hit("cost")

    def record_error(self) -> None:
        with self._lock:
            self.llm_errors += 1

    def record_usage_anomaly(self) -> None:
        with self._lock:
            self.usage_anomalies += 1

    def _hit(self, reason: str) -> None:
        if reason not in self.limit_hits:
            self.limit_hits.append(reason)

    def hit(self, reason: str) -> bool:
        with self._lock:
            return reason in self.limit_hits

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            by_model = {
                model: {
                    **entry,
                    "latency_ms": round(float(entry["latency_ms"]), 1),
                    "estimated_cost_usd": (
                        round(float(entry["estimated_cost_usd"]), 6)
                        if entry["estimated_cost_usd"] is not None
                        else None
                    ),
                }
                for model, entry in self.by_model.items()
            }
            avg_latency = (
                self.latency_ms / self.llm_calls if self.llm_calls else 0.0
            )
            return {
                "run_id": self.run_id,
                "provider": self.provider,
                "default_model": self.default_model,
                "started_at": self.started_at,
                "wall_time_seconds": round(time.time() - self.started_at, 1),
                "llm_calls": self.llm_calls,
                "llm_errors": self.llm_errors,
                "usage_anomalies": self.usage_anomalies,
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "tokens_total": self.tokens_total,
                "token_budget": self.token_budget,
                "cost_budget_usd": self.cost_budget_usd,
                "estimated_cost_usd": (
                    round(self.cost_usd, 6) if self.priced_calls else None
                ),
                "cost_complete": bool(self.priced_calls)
                and not self.unpriced_models,
                "unpriced_models": sorted(self.unpriced_models),
                "avg_llm_latency_ms": round(avg_latency, 1),
                "max_llm_latency_ms": round(self.max_latency_ms, 1),
                "by_model": by_model,
                "limit_hits": list(self.limit_hits),
            }


def register_run_metrics(
    run_id: str,
    config: dict[str, Any] | None = None,
) -> RunMetrics:
    """Return the existing metrics for ``run_id`` or create them."""
    run_id = str(run_id or "").strip() or "unknown"
    config = config or {}
    with _RUNS_LOCK:
        metrics = _RUNS.get(run_id)
        if metrics is None:
            metrics = RunMetrics(
                run_id=run_id,
                provider=str(config.get("llm_provider") or ""),
                default_model=str(config.get("quick_think_llm") or ""),
                token_budget=_positive_int(config.get("analysis_token_budget")),
                cost_budget_usd=_positive_float(
                    config.get("analysis_cost_budget_usd")
                ),
                model_pricing=dict(config.get("model_pricing") or {}),
            )
            _RUNS[run_id] = metrics
        return metrics


def get_run_metrics(run_id: str) -> RunMetrics | None:
    with _RUNS_LOCK:
        return _RUNS.get(str(run_id or "").strip())


def run_limit_hit(run_id: str, reason: str) -> bool:
    metrics = get_run_metrics(run_id)
    return bool(metrics and metrics.hit(reason))


def drop_run_metrics(run_id: str) -> None:
    with _RUNS_LOCK:
        _RUNS.pop(str(run_id or "").strip(), None)


def finalize_run_metrics(
    run_id: str,
    final_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Snapshot a run, attach artifact counters, and drop the registry entry."""
    metrics = get_run_metrics(run_id)
    if metrics is None:
        return {}
    snapshot = metrics.snapshot()
    state = final_state or {}
    records = state.get("evidence_records") or []
    tasks = state.get("missing_data_tasks") or []
    budget = state.get("analysis_budget") or {}

    snapshot["evidence_count"] = len(records)
    snapshot["tool_failures"] = sum(
        1
        for record in records
        if isinstance(record, dict) and record.get("status") == "error"
    )
    snapshot["tool_failure_rate"] = round(
        snapshot["tool_failures"] / len(records), 4
    ) if records else 0.0
    snapshot["injection_flagged_count"] = sum(
        1
        for record in records
        if isinstance(record, dict)
        and (record.get("injection_flags") or {}).get("suspicious")
    )
    snapshot["missing_task_count"] = len(tasks)
    snapshot["missing_field_count"] = sum(
        1
        for task in tasks
        if isinstance(task, dict)
        for field_state in (task.get("field_states") or [])
        if isinstance(field_state, dict)
        and field_state.get("state", "missing") == "missing"
    )
    snapshot["budget_limits_hit"] = list(
        dict.fromkeys(
            list(snapshot.get("limit_hits") or [])
            + list(budget.get("limits_hit") or [])
        )
    )
    snapshot["budget_limit_count"] = len(snapshot["budget_limits_hit"])
    drop_run_metrics(run_id)
    return snapshot


class RunMetricsCallbackHandler(BaseCallbackHandler):
    """Record every LLM call's tokens, latency and model into ``RunMetrics``."""

    def __init__(self, metrics: RunMetrics) -> None:
        super().__init__()
        self.metrics = metrics
        self._starts: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _model_from(serialized: dict[str, Any], kwargs: dict[str, Any]) -> str:
        params = kwargs.get("invocation_params") or {}
        for key in ("model", "model_name"):
            value = params.get(key)
            if value:
                return str(value)
        serialized_kwargs = (serialized or {}).get("kwargs") or {}
        for key in ("model", "model_name"):
            value = serialized_kwargs.get(key)
            if value:
                return str(value)
        return ""

    def _start(self, serialized: dict[str, Any], **kwargs: Any) -> None:
        run_id = str(kwargs.get("run_id") or "")
        model = self._model_from(serialized, kwargs)
        with self._lock:
            self._starts[run_id] = (time.perf_counter(), model)

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        **kwargs: Any,
    ) -> None:
        self._start(serialized, **kwargs)

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        **kwargs: Any,
    ) -> None:
        self._start(serialized, **kwargs)

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        run_id = str(kwargs.get("run_id") or "")
        with self._lock:
            start = self._starts.pop(run_id, None)
        started_at, model = start if start else (None, "")
        latency_ms = (
            (time.perf_counter() - started_at) * 1000
            if started_at is not None
            else None
        )

        input_tokens = output_tokens = 0
        usage_anomaly = False
        try:
            generation = response.generations[0][0]
        except (IndexError, TypeError):
            generation = None
        message = getattr(generation, "message", None)
        if isinstance(message, AIMessage):
            response_meta = getattr(message, "response_metadata", None) or {}
            if not model:
                model = str(response_meta.get("model_name") or "")
            usage = getattr(message, "usage_metadata", None)
            if isinstance(usage, dict):
                raw_input = usage.get("input_tokens") or 0
                raw_output = usage.get("output_tokens") or 0
                input_tokens, output_tokens, plausible = sanitize_usage(
                    raw_input,
                    raw_output,
                    provider=self.metrics.provider,
                    model=model or self.metrics.default_model or "",
                )
                if not plausible:
                    usage_anomaly = True
                    log_usage_anomaly_once(
                        provider=self.metrics.provider,
                        model=model or self.metrics.default_model or "unknown",
                        raw_input=raw_input,
                        raw_output=raw_output,
                    )
        self.metrics.record_llm(
            model=model or self.metrics.default_model or "unknown",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )
        if usage_anomaly:
            self.metrics.record_usage_anomaly()

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        run_id = str(kwargs.get("run_id") or "")
        with self._lock:
            self._starts.pop(run_id, None)
        self.metrics.record_error()
