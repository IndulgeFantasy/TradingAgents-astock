"""Markdown skill overlays and analyst prompt suffix."""

from __future__ import annotations

from tradingagents.agents.utils import prompt_library


def test_builtin_skill_is_loaded():
    skill = prompt_library.load_skill("market")
    assert "趋势" in skill
    assert "[eN]" in skill


def test_missing_skill_returns_empty():
    assert prompt_library.load_skill("does-not-exist") == ""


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
    prompt_library._CACHE.clear()
    assert prompt_library.load_prompt("market", default="DEFAULT") == "DEFAULT"


def test_empty_prompt_override_falls_back_to_default(monkeypatch, tmp_path):
    prompt_dir = tmp_path / "prompts" / "analysts"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "market.md").write_text("---\nname: market\n---\n", encoding="utf-8")
    monkeypatch.setattr(prompt_library, "_PROMPT_USER_DIR", prompt_dir)
    prompt_library._CACHE.clear()
    assert prompt_library.load_prompt("market", default="DEFAULT") == "DEFAULT"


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



def test_analyst_prompt_suffix_includes_skill_and_evidence():
    from tradingagents.agents.utils.agent_utils import get_analyst_prompt_suffix

    suffix = get_analyst_prompt_suffix("market")
    assert "[e7]" in suffix
    assert "研究检查清单" in suffix
    assert "趋势" in suffix
