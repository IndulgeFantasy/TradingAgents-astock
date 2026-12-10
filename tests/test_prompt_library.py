"""Markdown skill overlays and analyst prompt suffix."""

from __future__ import annotations

import logging

import pytest

from tradingagents.agents.utils import prompt_library
from tradingagents.tool_catalog import ANALYST_TOOL_NAMES


def test_builtin_skill_is_loaded():
    skill = prompt_library.load_skill("market")
    assert "趋势" in skill
    assert "[eN]" in skill


def test_missing_skill_returns_empty():
    assert prompt_library.load_skill("does-not-exist") == ""


def test_parse_frontmatter_reads_inline_tool_list():
    meta = prompt_library.parse_frontmatter(
        "---\nname: market\nallowed-tools: [a, b, c]\n---\nbody"
    )
    assert meta == {"name": "market", "allowed-tools": ["a", "b", "c"]}


@pytest.mark.parametrize("role", list(ANALYST_TOOL_NAMES))
def test_builtin_skill_declares_the_role_toolset(role):
    path = prompt_library._BUILTIN_DIR / f"{role}.md"
    raw = path.read_text(encoding="utf-8")
    meta = prompt_library.parse_frontmatter(raw)

    assert meta["allowed-tools"] == list(ANALYST_TOOL_NAMES[role])
    assert prompt_library.validate_skill_tools(role, raw) == []


def test_user_skill_with_unknown_tool_logs_a_warning(
    monkeypatch, tmp_path, caplog
):
    user_dir = tmp_path / "skills"
    user_dir.mkdir()
    (user_dir / "market.md").write_text(
        "---\nname: market\n"
        "allowed-tools: [get_stock_kline_full, made_up_tool]\n---\n清单",
        encoding="utf-8",
    )
    monkeypatch.setattr(prompt_library, "_USER_DIR", user_dir)
    prompt_library._CACHE.clear()
    prompt_library._VALIDATED.clear()

    with caplog.at_level(logging.WARNING):
        assert prompt_library.load_skill("market") == "清单"

    assert "made_up_tool" in caplog.text


def test_user_skill_with_tool_outside_role_logs_a_warning(
    monkeypatch, tmp_path, caplog
):
    user_dir = tmp_path / "skills"
    user_dir.mkdir()
    (user_dir / "market.md").write_text(
        "---\nname: market\nallowed-tools: [get_news]\n---\n清单",
        encoding="utf-8",
    )
    monkeypatch.setattr(prompt_library, "_USER_DIR", user_dir)
    prompt_library._CACHE.clear()
    prompt_library._VALIDATED.clear()

    with caplog.at_level(logging.WARNING):
        assert prompt_library.load_skill("market") == "清单"

    assert "get_news" in caplog.text
    assert "not in role" in caplog.text


def test_user_skill_overrides_builtin(monkeypatch, tmp_path):
    user_dir = tmp_path / "skills"
    user_dir.mkdir()
    (user_dir / "market.md").write_text(
        "---\nname: market\ndescription: custom\n---\n"
        "自定义清单：关注 {{ticker}} 的成交量。",
        encoding="utf-8",
    )
    monkeypatch.setattr(prompt_library, "_USER_DIR", user_dir)
    prompt_library._CACHE.clear()

    skill = prompt_library.load_skill("market", values={"ticker": "600519"})
    assert skill == "自定义清单：关注 600519 的成交量。"
    assert "趋势" not in skill


def test_skill_directory_with_skill_md(monkeypatch, tmp_path):
    user_dir = tmp_path / "skills"
    skill_dir = user_dir / "news"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: news\n---\n先核实来源，再看影响。",
        encoding="utf-8",
    )
    monkeypatch.setattr(prompt_library, "_USER_DIR", user_dir)
    prompt_library._CACHE.clear()

    assert prompt_library.load_skill("news") == "先核实来源，再看影响。"


def test_prompt_override_replaces_default(monkeypatch, tmp_path):
    prompt_dir = tmp_path / "prompts" / "analysts"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "market.md").write_text(
        "---\nname: market\n---\n自定义完整提示词：{{ticker}} @ {{current_date}}",
        encoding="utf-8",
    )
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", prompt_dir)
    prompt_library._CACHE.clear()

    text = prompt_library.load_prompt(
        "market",
        default="DEFAULT",
        values={"ticker": "600519", "current_date": "2026-12-08"},
    )
    assert text == "自定义完整提示词：600519 @ 2026-12-08"
    assert prompt_library.load_prompt("market", default="DEFAULT") != "DEFAULT"


def test_prompt_missing_falls_back_to_default(monkeypatch, tmp_path):
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", tmp_path / "missing")
    monkeypatch.setattr(prompt_library, "_PROMPT_BUILTIN_DIR", tmp_path / "missing-builtin")
    prompt_library._CACHE.clear()
    assert prompt_library.load_prompt("market", default="DEFAULT") == "DEFAULT"


def test_empty_prompt_override_falls_back_to_default(monkeypatch, tmp_path):
    prompt_dir = tmp_path / "prompts" / "analysts"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "market.md").write_text("---\nname: market\n---\n", encoding="utf-8")
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", prompt_dir)
    monkeypatch.setattr(prompt_library, "_PROMPT_BUILTIN_DIR", tmp_path / "missing-builtin")
    prompt_library._CACHE.clear()
    assert prompt_library.load_prompt("market", default="DEFAULT") == "DEFAULT"


def test_missing_prompt_without_default_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", tmp_path / "missing-user")
    monkeypatch.setattr(prompt_library, "_PROMPT_BUILTIN_DIR", tmp_path / "missing-builtin")
    prompt_library._CACHE.clear()
    with pytest.raises(FileNotFoundError, match="no prompt for role"):
        prompt_library.load_prompt("market")


def test_market_analyst_uses_prompt_override(monkeypatch, tmp_path):
    from tradingagents.agents.analysts.market_analyst import create_market_analyst

    prompt_dir = tmp_path / "prompts" / "analysts"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "market.md").write_text(
        "---\nname: market\n---\nOVERRIDE {{ticker}} @ {{current_date}}",
        encoding="utf-8",
    )
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", prompt_dir)
    prompt_library._CACHE.clear()

    captured = {}

    class _Response:
        content = "报告"
        tool_calls = []

    class _LLM:
        def bind_tools(self, tools):
            from langchain_core.runnables import RunnableLambda

            return RunnableLambda(self._invoke)

        def _invoke(self, prompt):
            captured["prompt"] = prompt
            return _Response()

    node = create_market_analyst(_LLM())
    result = node(
        {
            "trade_date": "2026-12-08",
            "company_of_interest": "600519",
            "messages": [],
        }
    )

    text = str(captured["prompt"])
    assert "OVERRIDE 600519 @ 2026-12-08" in text
    assert "研究检查清单" in text
    assert result["market_report"] == "报告"


ANALYST_NODES = [
    ("market", "tradingagents.agents.analysts.market_analyst", "create_market_analyst"),
    ("social", "tradingagents.agents.analysts.social_media_analyst", "create_social_media_analyst"),
    ("news", "tradingagents.agents.analysts.news_analyst", "create_news_analyst"),
    ("fundamentals", "tradingagents.agents.analysts.fundamentals_analyst", "create_fundamentals_analyst"),
    ("policy", "tradingagents.agents.analysts.policy_analyst", "create_policy_analyst"),
    ("hot_money", "tradingagents.agents.analysts.hot_money_tracker", "create_hot_money_tracker"),
    ("lockup", "tradingagents.agents.analysts.lockup_watcher", "create_lockup_watcher"),
]


@pytest.mark.parametrize("role,module_name,factory_name", ANALYST_NODES)
def test_analyst_node_loads_builtin_markdown_prompt(
    role, module_name, factory_name, monkeypatch, tmp_path
):
    import importlib

    module = importlib.import_module(module_name)
    monkeypatch.setattr(module, "get_config", lambda: {"market_lookback_days": 30})
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", tmp_path / "no-user")
    prompt_library._CACHE.clear()

    captured = {}

    class _Response:
        content = "报告"
        tool_calls = []

    class _LLM:
        def bind_tools(self, tools):
            from langchain_core.runnables import RunnableLambda

            return RunnableLambda(self._invoke)

        def _invoke(self, prompt):
            captured["prompt"] = prompt
            return _Response()

    node = getattr(module, factory_name)(_LLM())
    node(
        {
            "trade_date": "2026-12-08",
            "company_of_interest": "600519",
            "messages": [],
        }
    )

    expected = prompt_library.load_prompt(
        role,
        values={"current_date": "2026-12-08", "ticker": "600519", "lookback": 30},
    )
    assert expected.splitlines()[0] in str(captured["prompt"])


def test_analyst_prompt_suffix_includes_skill_and_evidence():
    from tradingagents.agents.utils.agent_utils import get_analyst_prompt_suffix

    suffix = get_analyst_prompt_suffix("market")
    assert "[e7]" in suffix
    assert "研究检查清单" in suffix
    assert "趋势" in suffix
