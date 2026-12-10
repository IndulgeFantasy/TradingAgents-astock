"""Config-path propagation: custom dirs must be honored by every entry point."""

from __future__ import annotations

import pytest

from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import missing_data


@pytest.fixture
def custom_config(tmp_path):
    old = data_config.get_config()
    data_config.set_config(
        {
            "results_dir": str(tmp_path / "results"),
            "data_cache_dir": str(tmp_path / "cache"),
        }
    )
    yield tmp_path
    data_config.set_config(old)


def test_analysis_log_path_uses_current_results_dir(custom_config, tmp_path):
    path = missing_data.analysis_log_path("600519", "2026-12-10")
    assert path == (
        tmp_path
        / "results"
        / "600519"
        / "TradingAgentsStrategy_logs"
        / "full_states_log_2026-12-10.json"
    )


def test_web_history_uses_current_results_dir(custom_config, tmp_path):
    from web import history

    assert history._results_dir() == tmp_path / "results"


def test_web_history_checkpoint_uses_current_cache_dir(
    custom_config, tmp_path, monkeypatch
):
    from tradingagents.graph import checkpointer
    from web import history

    called = {}

    def fake_checkpoint_step(path, ticker, trade_date):
        called.update(path=path, ticker=ticker, trade_date=trade_date)
        return None

    monkeypatch.setattr(checkpointer, "checkpoint_step", fake_checkpoint_step)
    history._checkpoint_step("600519", "2026-12-10")

    assert called["path"] == tmp_path / "cache"
    assert called["ticker"] == "600519"


def test_sidebar_clear_uses_current_cache_dir(
    custom_config, tmp_path, monkeypatch
):
    from web.components import sidebar

    called = {}

    def fake_clear_checkpoint(path, ticker, trade_date):
        called.update(path=path, ticker=ticker, trade_date=trade_date)

    monkeypatch.setattr(sidebar, "clear_checkpoint", fake_clear_checkpoint)
    monkeypatch.setattr(sidebar, "clear_incomplete_task", lambda *args: None)
    sidebar._clear_analysis_artifacts("600519", "2026-12-10")

    assert called["path"] == tmp_path / "cache"


def test_session_config_keeps_new_budget_fields():
    from tradingagents.sessions import _sanitize_config

    config = {
        "llm_provider": "openai",
        "quick_think_llm": "quick",
        "deep_think_llm": "deep",
        "max_analyst_tool_rounds": 8,
        "analysis_timeout": 600,
        "analysis_token_budget": 100000,
        "analysis_cost_budget_usd": 2.5,
        "model_pricing": {"m": {"input_per_million": 1.0}},
        "role_llms": {"bull": {"provider": "openai", "model": "m"}},
        "data_vendors": {"core_stock_apis": "a_stock"},
    }
    archived = _sanitize_config(config)

    assert archived["max_analyst_tool_rounds"] == 8
    assert archived["analysis_timeout"] == 600
    assert archived["analysis_token_budget"] == 100000
    assert archived["analysis_cost_budget_usd"] == 2.5
    assert archived["model_pricing"]["m"]["input_per_million"] == 1.0
    assert archived["role_llms"]["bull"]["model"] == "m"
