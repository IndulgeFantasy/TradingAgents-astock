"""Credential redaction in logs and events."""

from __future__ import annotations

import logging

from tradingagents.utils.redaction import RedactingFormatter, redact, redact_obj


def test_env_secret_is_redacted(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret-123456")
    assert "sk-test-secret-123456" not in redact("failed with sk-test-secret-123456")


def test_value_shaped_secrets_are_redacted(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert "Bearer abcdefghijkl" not in redact("Authorization: Bearer abcdefghijkl")
    assert "sk-abcdefghijk" not in redact("key sk-abcdefghijk")
    assert "super-secret-value" not in redact("api_key=super-secret-value")
    assert "user:pass" not in redact("https://user:pass@example.com/v1")


def test_ordinary_text_is_not_over_redacted(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    text = "The token budget is 16000; a secret sauce is not an API key."
    assert redact(text) == text


def test_redact_obj_is_recursive(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-secret-123")
    value = {
        "error": "sk-deepseek-secret-123",
        "nested": [{"note": "Bearer abcdefghijkl"}],
        "count": 3,
    }
    cleaned = redact_obj(value)
    assert "sk-deepseek-secret-123" not in str(cleaned)
    assert "abcdefghijkl" not in str(cleaned)
    assert cleaned["count"] == 3


def test_redacting_formatter_scrubs_record(monkeypatch):
    monkeypatch.setenv("COMMANDCODE_API_KEY", "sk-commandcode-secret-123")
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "provider failed with %s",
        ("sk-commandcode-secret-123",),
        None,
    )
    formatted = RedactingFormatter("%(message)s").format(record)
    assert "sk-commandcode-secret-123" not in formatted
    assert "***" in formatted
