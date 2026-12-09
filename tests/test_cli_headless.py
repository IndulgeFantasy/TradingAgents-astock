"""Headless CLI: option routing, analyst parsing and session commands."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from cli.headless import build_headless_config, parse_analysts
from cli.main import app
from tradingagents.sessions import SessionStore


def test_parse_analysts_defaults_to_canonical_order():
    assert parse_analysts(None)[:3] == ["market", "social", "news"]
    assert parse_analysts("news,market") == ["market", "news"]
    with pytest.raises(ValueError, match="unknown analyst"):
        parse_analysts("market,nope")


def test_build_headless_config_overrides_provider_and_models():
    config = build_headless_config(
        provider=" OpenCodeGo ",
        model="deepseek-v4-flash",
        quick_model="quick",
        deep_model="deep",
        depth=3,
        checkpoint=True,
    )
    assert config["llm_provider"] == "opencodego"
    assert config["quick_think_llm"] == "quick"
    assert config["deep_think_llm"] == "deep"
    assert config["max_debate_rounds"] == 3
    assert config["max_risk_discuss_rounds"] == 3
    assert config["checkpoint_enabled"] is True


def test_analyze_json_routes_to_headless(monkeypatch):
    import cli.headless as headless

    called = {}

    def fake_run(**kwargs):
        called.update(kwargs)
        return 0

    monkeypatch.setattr(headless, "run_headless", fake_run)
    result = CliRunner().invoke(app, ["analyze", "--ticker", "600519", "--json"])

    assert result.exit_code == 0, result.output
    assert called["ticker"] == "600519"
    assert called["json_mode"] is True


def test_analyze_json_requires_a_target():
    result = CliRunner().invoke(app, ["analyze", "--json"])
    assert result.exit_code == 2
    assert "requires --ticker" in (result.output or "")


def test_analyze_plan_routes_to_headless(monkeypatch):
    import cli.headless as headless

    called = {}

    def fake_run(**kwargs):
        called.update(kwargs)
        return 0

    monkeypatch.setattr(headless, "run_headless", fake_run)
    result = CliRunner().invoke(app, ["analyze", "--ticker", "600519", "--plan"])

    assert result.exit_code == 0, result.output
    assert called["ticker"] == "600519"
    assert called["plan_only"] is True


def test_analyze_plan_requires_a_target():
    result = CliRunner().invoke(app, ["analyze", "--plan"])
    assert result.exit_code == 2
    assert "requires --ticker" in (result.output or "")


def test_headless_plan_does_not_create_a_session(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    from cli.headless import run_headless

    code = run_headless(
        ticker="600519",
        trade_date="2026-12-09",
        plan_only=True,
    )

    assert code == 0
    assert list(tmp_path.iterdir()) == []


def test_headless_plan_json_emits_plan_event(monkeypatch, tmp_path, capsys):
    import json

    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    from cli.headless import run_headless

    code = run_headless(
        ticker="600519",
        trade_date="2026-12-09",
        plan_only=True,
        json_mode=True,
    )
    out = capsys.readouterr().out.strip()

    assert code == 0
    event = json.loads(out)
    assert event["type"] == "plan.updated"
    assert event["payload"]["plan"]["ticker"] == "600519"
    assert list(tmp_path.iterdir()) == []


def test_sessions_list_json(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path))
    store = SessionStore()
    info = store.create("600519", "2026-12-08", analysts=["market"])
    store.append_event(
        {
            "v": 1,
            "seq": 2,
            "ts": "2026-12-08T00:00:00Z",
            "session": info.id,
            "type": "analysis.completed",
            "payload": {"signal": "Buy"},
        }
    )

    result = CliRunner().invoke(app, ["sessions", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload[0]["id"] == info.id
    assert payload[0]["ticker"] == "600519"
    assert payload[0]["status"] == "completed"
