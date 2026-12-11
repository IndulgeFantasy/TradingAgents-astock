"""Golden test for the built-in analyst prompts.

The ``tests/golden/prompts/<role>.txt`` files were generated from the Python
prompts before they were moved to Markdown.  Rendering the Markdown templates
with the same values must reproduce those files byte for byte.
"""

from pathlib import Path

import pytest

from tradingagents.agents.utils import prompt_library

ROLES = ["market", "social", "news", "fundamentals", "policy", "hot_money", "lockup"]
GOLDEN_VALUES = {
    "current_date": "2026-12-08",
    "ticker": "600519",
    "lookback": 30,
    "kline_days": 30,
}
GOLDEN_DIR = Path(__file__).parent / "golden" / "prompts"


@pytest.mark.parametrize("role", ROLES)
def test_builtin_prompt_matches_golden(role):
    prompt_library._CACHE.clear()
    rendered = prompt_library.load_builtin_prompt(role, values=GOLDEN_VALUES)
    expected = (GOLDEN_DIR / f"{role}.txt").read_text(encoding="utf-8").strip()
    assert rendered == expected


def test_every_role_has_a_builtin_prompt():
    builtin = Path(prompt_library._PROMPT_BUILTIN_DIR)
    missing = [role for role in ROLES if not (builtin / f"{role}.md").exists()]
    assert missing == []
