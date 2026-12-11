"""The application's files, resolved once.

Precedence for every entry: an explicit config value, then its environment
variable, then the default under ``TRADINGAGENTS_HOME`` (``~/.tradingagents``).

Existing environment variables keep their meaning; the ones added here
(``TRADINGAGENTS_HOME``, ``TRADINGAGENTS_MISSING_DATA_*``,
``TRADINGAGENTS_INCOMPLETE_TASKS_FILE``) only make the defaults overridable
without changing any current path.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


def _source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _env_path(source: Mapping[str, str], key: str, default: Path) -> Path:
    raw = str(source.get(key, "") or "").strip()
    return Path(raw).expanduser() if raw else default


def tradingagents_home(env: Mapping[str, str] | None = None) -> Path:
    """The home directory every default entry lives under."""
    return _env_path(_source(env), "TRADINGAGENTS_HOME", Path.home() / ".tradingagents")


@dataclass(frozen=True)
class Paths:
    """Every file the application owns, in one object."""

    home: Path
    results: Path
    cache: Path
    sessions: Path
    evidence: Path
    missing_data_tasks: Path
    missing_data_cache: Path
    prompts: Path
    skills: Path
    incomplete_tasks: Path
    memory_log: Path
    structured_memory: Path
    llm_config: Path


def resolve_paths(
    config: Mapping[str, object] | None = None,
    env: Mapping[str, str] | None = None,
) -> Paths:
    """Resolve all paths from ``config`` and the environment.

    ``config`` carries the user-facing directory settings (``results_dir``,
    ``data_cache_dir``, ``memory_log_path``, ``structured_memory_path``); the
    rest live in the environment.
    """
    source = _source(env)
    cfg = config or {}
    home = tradingagents_home(source)

    def configured(key: str, env_key: str, fallback: Path) -> Path:
        raw = cfg.get(key)
        if raw:
            return Path(str(raw)).expanduser()
        return _env_path(source, env_key, fallback)

    return Paths(
        home=home,
        results=configured("results_dir", "TRADINGAGENTS_RESULTS_DIR", home / "logs"),
        cache=configured("data_cache_dir", "TRADINGAGENTS_CACHE_DIR", home / "cache"),
        sessions=_env_path(source, "TRADINGAGENTS_SESSIONS_DIR", home / "sessions"),
        evidence=_env_path(source, "TRADINGAGENTS_EVIDENCE_DIR", home / "evidence"),
        missing_data_tasks=_env_path(
            source, "TRADINGAGENTS_MISSING_DATA_TASKS_FILE", home / "missing_data_tasks.json"
        ),
        missing_data_cache=_env_path(
            source, "TRADINGAGENTS_MISSING_DATA_CACHE_DIR", home / "missing_data_cache"
        ),
        prompts=_env_path(source, "TRADINGAGENTS_PROMPTS_DIR", home / "prompts"),
        skills=_env_path(source, "TRADINGAGENTS_SKILLS_DIR", home / "skills"),
        incomplete_tasks=_env_path(
            source, "TRADINGAGENTS_INCOMPLETE_TASKS_FILE", home / "incomplete_tasks.json"
        ),
        memory_log=configured(
            "memory_log_path", "TRADINGAGENTS_MEMORY_LOG_PATH", home / "memory" / "trading_memory.md"
        ),
        structured_memory=configured(
            "structured_memory_path",
            "TRADINGAGENTS_STRUCTURED_MEMORY_PATH",
            home / "memory" / "trading_memory.jsonl",
        ),
        llm_config=_env_path(
            source, "TRADINGAGENTS_LLM_CONFIG_PATH", home / "llm_config.json"
        ),
    )
