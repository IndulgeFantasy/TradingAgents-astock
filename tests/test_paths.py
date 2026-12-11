"""One Paths object resolves every directory and file the app owns."""

from __future__ import annotations

from pathlib import Path

from tradingagents.config.paths import Paths, resolve_paths, tradingagents_home


def test_defaults_live_under_the_home(tmp_path):
    home = tmp_path / "home"
    paths = resolve_paths(env={"TRADINGAGENTS_HOME": str(home)})

    assert paths.home == home
    assert paths.results == home / "logs"
    assert paths.cache == home / "cache"
    assert paths.sessions == home / "sessions"
    assert paths.evidence == home / "evidence"
    assert paths.missing_data_tasks == home / "missing_data_tasks.json"
    assert paths.missing_data_cache == home / "missing_data_cache"
    assert paths.prompts == home / "prompts"
    assert paths.skills == home / "skills"
    assert paths.incomplete_tasks == home / "incomplete_tasks.json"
    assert paths.memory_log == home / "memory" / "trading_memory.md"
    assert paths.structured_memory == home / "memory" / "trading_memory.jsonl"
    assert paths.llm_config == home / "llm_config.json"


def test_per_entry_environment_variables_win(tmp_path):
    env = {
        "TRADINGAGENTS_HOME": str(tmp_path / "home"),
        "TRADINGAGENTS_RESULTS_DIR": str(tmp_path / "results"),
        "TRADINGAGENTS_CACHE_DIR": str(tmp_path / "cache"),
        "TRADINGAGENTS_SESSIONS_DIR": str(tmp_path / "sessions"),
        "TRADINGAGENTS_EVIDENCE_DIR": str(tmp_path / "evidence"),
        "TRADINGAGENTS_PROMPTS_DIR": str(tmp_path / "prompts"),
        "TRADINGAGENTS_SKILLS_DIR": str(tmp_path / "skills"),
        "TRADINGAGENTS_STRUCTURED_MEMORY_PATH": str(tmp_path / "memory.jsonl"),
        "TRADINGAGENTS_LLM_CONFIG_PATH": str(tmp_path / "llm.json"),
    }
    paths = resolve_paths(env=env)

    assert paths.results == tmp_path / "results"
    assert paths.cache == tmp_path / "cache"
    assert paths.sessions == tmp_path / "sessions"
    assert paths.evidence == tmp_path / "evidence"
    assert paths.prompts == tmp_path / "prompts"
    assert paths.skills == tmp_path / "skills"
    assert paths.structured_memory == tmp_path / "memory.jsonl"
    assert paths.llm_config == tmp_path / "llm.json"
    # Entries without an override still follow the home.
    assert paths.missing_data_tasks == tmp_path / "home" / "missing_data_tasks.json"


def test_explicit_config_wins_over_environment(tmp_path):
    paths = resolve_paths(
        {
            "results_dir": str(tmp_path / "configured-results"),
            "data_cache_dir": str(tmp_path / "configured-cache"),
            "memory_log_path": str(tmp_path / "configured-memory.md"),
        },
        env={
            "TRADINGAGENTS_HOME": str(tmp_path / "home"),
            "TRADINGAGENTS_RESULTS_DIR": str(tmp_path / "env-results"),
        },
    )

    assert paths.results == tmp_path / "configured-results"
    assert paths.cache == tmp_path / "configured-cache"
    assert paths.memory_log == tmp_path / "configured-memory.md"


def test_empty_environment_values_fall_back(tmp_path):
    paths = resolve_paths(
        env={
            "TRADINGAGENTS_HOME": str(tmp_path / "home"),
            "TRADINGAGENTS_SESSIONS_DIR": "   ",
        }
    )
    assert paths.sessions == tmp_path / "home" / "sessions"


def test_tradingagents_home_expands_user():
    expanded = Path("~/custom").expanduser()
    assert tradingagents_home({"TRADINGAGENTS_HOME": "~/custom"}) == expanded
    assert expanded.is_absolute()


def test_dataflows_config_exposes_the_same_paths(tmp_path):
    from tradingagents.dataflows import config as data_config

    old = data_config.get_config()
    data_config.set_config(
        {
            "results_dir": str(tmp_path / "results"),
            "data_cache_dir": str(tmp_path / "cache"),
        }
    )
    try:
        paths = data_config.get_paths()
        assert isinstance(paths, Paths)
        assert paths.results == tmp_path / "results"
        assert paths.cache == tmp_path / "cache"
        assert data_config.get_results_dir() == tmp_path / "results"
        assert data_config.get_data_cache_dir() == tmp_path / "cache"
    finally:
        data_config.set_config(old)


def test_sessions_dir_follows_the_environment_at_call_time(tmp_path, monkeypatch):
    from tradingagents import sessions

    monkeypatch.setenv("TRADINGAGENTS_SESSIONS_DIR", str(tmp_path / "s"))
    assert sessions.sessions_dir() == tmp_path / "s"
