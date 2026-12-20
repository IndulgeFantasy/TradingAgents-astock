"""Field-level configuration validation.

Returns every issue with the field name instead of failing on the first bad
value.  This is used for warnings in the graph and for the headless CLI's
``config.invalid`` event; it deliberately ignores unknown keys so partial
configs from older releases keep working.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping
from urllib.parse import urlparse

from tradingagents.contracts.limits import DEFAULT_MAX_TOOL_ROUNDS
from tradingagents.llm_clients.registry import get_provider_spec

Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class ConfigIssue:
    field: str
    message: str
    severity: Severity = "error"

    def to_dict(self) -> dict[str, str]:
        return {
            "field": self.field,
            "message": self.message,
            "severity": self.severity,
        }


def _non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _positive_int(value: Any, *, allow_none: bool = False) -> bool:
    if value is None:
        return allow_none
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_config(config: Mapping[str, Any]) -> list[ConfigIssue]:
    issues: list[ConfigIssue] = []

    provider = config.get("llm_provider")
    if not _non_empty_string(provider):
        issues.append(ConfigIssue("llm_provider", "must be a non-empty provider name"))
    else:
        try:
            get_provider_spec(str(provider))
        except ValueError as exc:
            issues.append(ConfigIssue("llm_provider", str(exc)))

    for field in ("quick_think_llm", "deep_think_llm"):
        if not _non_empty_string(config.get(field)):
            issues.append(ConfigIssue(field, "must be a non-empty model name"))

    max_tokens = config.get("max_tokens")
    if max_tokens is not None and not _positive_int(max_tokens):
        issues.append(ConfigIssue("max_tokens", "must be a positive integer or null"))

    timeout = config.get("llm_timeout")
    if timeout is not None and (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or timeout <= 0
    ):
        issues.append(ConfigIssue("llm_timeout", "must be a positive number or null"))

    if not _non_negative_int(config.get("llm_max_retries", 0)):
        issues.append(ConfigIssue("llm_max_retries", "must be a non-negative integer"))

    retry_delay = config.get("llm_retry_delay", 0)
    if not isinstance(retry_delay, (int, float)) or isinstance(retry_delay, bool) or retry_delay < 0:
        issues.append(ConfigIssue("llm_retry_delay", "must be a non-negative number"))

    for field in ("max_debate_rounds", "max_risk_discuss_rounds", "max_recur_limit"):
        if not _positive_int(config.get(field)):
            issues.append(ConfigIssue(field, "must be a positive integer"))

    if not _positive_int(
        config.get("max_analyst_tool_rounds", DEFAULT_MAX_TOOL_ROUNDS)
    ):
        issues.append(
            ConfigIssue("max_analyst_tool_rounds", "must be a positive integer")
        )

    analysis_timeout = config.get("analysis_timeout")
    if analysis_timeout is not None and (
        not isinstance(analysis_timeout, (int, float))
        or isinstance(analysis_timeout, bool)
        or analysis_timeout <= 0
    ):
        issues.append(
            ConfigIssue("analysis_timeout", "must be a positive number or null")
        )

    reserve = config.get("analysis_reserve_seconds")
    if reserve is not None and (
        not isinstance(reserve, (int, float))
        or isinstance(reserve, bool)
        or reserve <= 0
    ):
        issues.append(
            ConfigIssue(
                "analysis_reserve_seconds",
                "must be a positive number or null",
            )
        )

    for field in (
        "report_char_limit",
        "debate_char_limit",
        "decision_char_limit",
    ):
        value = config.get(field)
        if value is not None and (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
        ):
            issues.append(
                ConfigIssue(field, "must be a non-negative integer or null")
            )

    tool_cap = config.get("tool_message_max_chars")
    if tool_cap is not None and not _non_negative_int(tool_cap):
        issues.append(
            ConfigIssue(
                "tool_message_max_chars",
                "must be a non-negative integer or null",
            )
        )

    token_budget = config.get("analysis_token_budget")
    if token_budget is not None and not _positive_int(token_budget):
        issues.append(
            ConfigIssue(
                "analysis_token_budget", "must be a positive integer or null"
            )
        )

    cost_budget = config.get("analysis_cost_budget_usd")
    if cost_budget is not None and (
        not isinstance(cost_budget, (int, float))
        or isinstance(cost_budget, bool)
        or cost_budget <= 0
    ):
        issues.append(
            ConfigIssue(
                "analysis_cost_budget_usd",
                "must be a positive number or null",
            )
        )

    pricing = config.get("model_pricing")
    if pricing is not None:
        if not isinstance(pricing, dict):
            issues.append(ConfigIssue("model_pricing", "must be an object"))
        else:
            for model, item in pricing.items():
                field = f"model_pricing.{model}"
                if not isinstance(item, dict):
                    issues.append(ConfigIssue(field, "must be an object"))
                    continue
                for key in ("input_per_million", "output_per_million"):
                    value = item.get(key)
                    if value is not None and (
                        not isinstance(value, (int, float))
                        or isinstance(value, bool)
                        or value < 0
                    ):
                        issues.append(
                            ConfigIssue(
                                f"{field}.{key}",
                                "must be a non-negative number",
                            )
                        )

    lookback = config.get("market_lookback_days")
    if lookback is not None and not _positive_int(lookback):
        issues.append(ConfigIssue("market_lookback_days", "must be a positive integer or null"))

    if not isinstance(config.get("checkpoint_enabled", False), bool):
        issues.append(ConfigIssue("checkpoint_enabled", "must be a boolean"))

    if not isinstance(config.get("output_language", "Chinese"), str):
        issues.append(ConfigIssue("output_language", "must be a string"))

    backend_url = config.get("backend_url")
    if backend_url:
        parsed = urlparse(str(backend_url))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            issues.append(ConfigIssue("backend_url", "must be an http(s) URL"))

    role_llms = config.get("role_llms")
    if role_llms is not None:
        if not isinstance(role_llms, dict):
            issues.append(ConfigIssue("role_llms", "must be an object"))
        else:
            try:
                from tradingagents.graph.setup import ROLE_KEYS

                known_roles = set(ROLE_KEYS)
            except Exception:  # pragma: no cover - import-cycle guard
                known_roles = set()
            for role, spec in role_llms.items():
                field = f"role_llms.{role}"
                if known_roles and role not in known_roles:
                    issues.append(ConfigIssue(field, "unknown role name"))
                if not isinstance(spec, dict):
                    issues.append(ConfigIssue(field, "must be an object"))
                    continue
                if not _non_empty_string(spec.get("model")):
                    issues.append(ConfigIssue(f"{field}.model", "must be a non-empty model name"))
                if spec.get("provider"):
                    try:
                        get_provider_spec(str(spec["provider"]))
                    except ValueError as exc:
                        issues.append(ConfigIssue(f"{field}.provider", str(exc)))
                if spec.get("backend_url"):
                    parsed = urlparse(str(spec["backend_url"]))
                    if parsed.scheme not in ("http", "https") or not parsed.netloc:
                        issues.append(
                            ConfigIssue(f"{field}.backend_url", "must be an http(s) URL")
                        )

    for field in ("data_vendors", "tool_vendors"):
        value = config.get(field)
        if value is not None:
            if not isinstance(value, dict):
                issues.append(ConfigIssue(field, "must be an object"))
            else:
                for key, vendor in value.items():
                    if not isinstance(vendor, str) or not vendor.strip():
                        issues.append(
                            ConfigIssue(f"{field}.{key}", "must be a non-empty vendor name")
                        )

    return issues


def format_issues(issues: list[ConfigIssue]) -> str:
    return "\n".join(
        f"[{issue.severity}] {issue.field}: {issue.message}" for issue in issues
    )


def has_errors(issues: list[ConfigIssue]) -> bool:
    return any(issue.severity == "error" for issue in issues)
