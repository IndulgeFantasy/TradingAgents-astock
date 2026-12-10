"""Field-level config validation."""

from __future__ import annotations

from tradingagents.config_validation import (
    format_issues,
    has_errors,
    validate_config,
)
from tradingagents.default_config import DEFAULT_CONFIG


def _fields(issues):
    return {issue.field for issue in issues}


def test_default_config_is_valid():
    issues = validate_config(DEFAULT_CONFIG)
    assert issues == []
    assert has_errors(issues) is False


def test_invalid_fields_are_reported_together():
    config = {
        **DEFAULT_CONFIG,
        "llm_provider": "not-a-provider",
        "quick_think_llm": "",
        "max_tokens": 0,
        "llm_timeout": -1,
        "max_debate_rounds": 0,
        "max_analyst_tool_rounds": 0,
        "analysis_timeout": -5,
        "analysis_token_budget": 0,
        "analysis_cost_budget_usd": -1,
        "model_pricing": {"bad": {"input_per_million": -1}},
        "backend_url": "ftp://relay.example/v1",
        "data_vendors": {"core_stock_apis": ""},
        "role_llms": {
            "bull": {"model": ""},
            "nope": {"model": "m"},
        },
    }
    issues = validate_config(config)
    fields = _fields(issues)
    assert {
        "llm_provider",
        "quick_think_llm",
        "max_tokens",
        "llm_timeout",
        "max_debate_rounds",
        "max_analyst_tool_rounds",
        "analysis_timeout",
        "analysis_token_budget",
        "analysis_cost_budget_usd",
        "model_pricing.bad.input_per_million",
        "backend_url",
        "data_vendors.core_stock_apis",
        "role_llms.bull.model",
        "role_llms.nope",
    } <= fields
    assert has_errors(issues)
    assert "llm_provider" in format_issues(issues)


def test_unknown_keys_are_ignored():
    config = {**DEFAULT_CONFIG, "future_field": object()}
    assert validate_config(config) == []


def test_null_optional_limits_are_allowed():
    config = {
        **DEFAULT_CONFIG,
        "max_tokens": None,
        "llm_timeout": None,
        "market_lookback_days": None,
        "analysis_timeout": None,
        "analysis_token_budget": None,
        "analysis_cost_budget_usd": None,
    }
    assert validate_config(config) == []
