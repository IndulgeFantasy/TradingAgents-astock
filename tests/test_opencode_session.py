"""OpenCode Go requires a stable x-opencode-session header on text requests."""

from __future__ import annotations

from tradingagents.llm_clients.openai_client import OpenAIClient


def _headers(llm) -> dict:
    return dict(getattr(llm, "default_headers", {}) or {})


def _client(**kwargs) -> OpenAIClient:
    return OpenAIClient(
        "deepseek-v4-flash",
        "https://opencode.ai/zen/go/v1",
        provider="opencodego",
        **kwargs,
    )


def test_per_run_session_header_is_sent(monkeypatch):
    monkeypatch.setenv("OPENCODEGO_API_KEY", "test-key")

    llm = _client(opencode_session="run-123").get_llm()

    assert _headers(llm)["x-opencode-session"] == "run-123"
    assert _headers(llm)["User-Agent"] == "tradingagents-astock"


def test_environment_session_wins_when_no_run_id(monkeypatch):
    monkeypatch.setenv("OPENCODEGO_API_KEY", "test-key")
    monkeypatch.setenv("OPENCODEGO_SESSION", "env-session")

    llm = _client().get_llm()

    assert _headers(llm)["x-opencode-session"] == "env-session"


def test_process_fallback_is_stable_without_env(monkeypatch):
    monkeypatch.setenv("OPENCODEGO_API_KEY", "test-key")
    monkeypatch.delenv("OPENCODEGO_SESSION", raising=False)
    monkeypatch.delenv("OPENCODE_SESSION", raising=False)

    first = _headers(_client().get_llm())["x-opencode-session"]
    second = _headers(_client().get_llm())["x-opencode-session"]

    assert first
    assert first == second


def test_other_providers_do_not_get_the_header(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")

    llm = OpenAIClient("deepseek-v4-flash", None, provider="deepseek").get_llm()

    assert "x-opencode-session" not in _headers(llm)
