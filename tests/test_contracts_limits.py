"""Engineering bounds live in one place and keep their old module aliases."""

from __future__ import annotations

from tradingagents.contracts import limits
from tradingagents.default_config import DEFAULT_CONFIG


def test_engineering_bounds_are_the_documented_values():
    assert limits.CHARS_PER_TOKEN == 2.0
    assert limits.DEFAULT_OUTPUT_TOKENS == 8_192
    assert limits.RESERVE_TOKENS == 2_048
    assert limits.MIN_TRUNCATED_CHARS == 240
    assert limits.DEFAULT_MAX_TOOL_ROUNDS == 12
    assert limits.EVIDENCE_MAX_CONTENT_CHARS == 200_000
    assert limits.EVIDENCE_MAX_FULL_CONTENT_CHARS == 500_000
    assert limits.MODEL_TOOL_MESSAGE_MAX_CHARS == 60_000
    assert limits.EM_MIN_INTERVAL_SECONDS == 1.0
    assert limits.MOOTDX_RETRY_AFTER_SECONDS == 300.0
    assert limits.DEFAULT_MAX_RECUR_LIMIT == 150
    assert limits.DEFAULT_LLM_TIMEOUT_SECONDS == 150
    assert limits.DEFAULT_LLM_MAX_RETRIES == 3
    assert limits.DEFAULT_LLM_RETRY_DELAY_SECONDS == 5


def test_default_config_reads_the_contract():
    assert DEFAULT_CONFIG["max_recur_limit"] == limits.DEFAULT_MAX_RECUR_LIMIT
    assert (
        DEFAULT_CONFIG["max_analyst_tool_rounds"]
        == limits.DEFAULT_MAX_TOOL_ROUNDS
    )
    assert (
        DEFAULT_CONFIG["tool_message_max_chars"]
        == limits.MODEL_TOOL_MESSAGE_MAX_CHARS
    )
    assert DEFAULT_CONFIG["llm_timeout"] == limits.DEFAULT_LLM_TIMEOUT_SECONDS
    assert DEFAULT_CONFIG["llm_max_retries"] == limits.DEFAULT_LLM_MAX_RETRIES
    assert (
        DEFAULT_CONFIG["llm_retry_delay"]
        == limits.DEFAULT_LLM_RETRY_DELAY_SECONDS
    )


def test_existing_modules_keep_their_names():
    from tradingagents.agents.utils import run_budget
    from tradingagents.dataflows import evidence
    from tradingagents.llm_clients import budget

    assert budget.CHARS_PER_TOKEN == limits.CHARS_PER_TOKEN
    assert budget.DEFAULT_OUTPUT_TOKENS == limits.DEFAULT_OUTPUT_TOKENS
    assert budget.RESERVE_TOKENS == limits.RESERVE_TOKENS
    assert budget.MIN_TRUNCATED_CHARS == limits.MIN_TRUNCATED_CHARS
    assert (
        run_budget.DEFAULT_MAX_TOOL_ROUNDS == limits.DEFAULT_MAX_TOOL_ROUNDS
    )
    assert evidence._MAX_CONTENT == limits.EVIDENCE_MAX_CONTENT_CHARS


def test_market_data_defaults_keep_their_names():
    from tradingagents.dataflows import a_stock

    assert (
        a_stock._MOOTDX_RETRY_AFTER_S == limits.MOOTDX_RETRY_AFTER_SECONDS
    )
