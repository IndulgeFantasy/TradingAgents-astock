"""The market prompt follows the configured lookback, not a hardcoded 30."""

from __future__ import annotations

from tradingagents.agents.utils import prompt_library


def test_market_prompt_uses_lookback_and_kline_days():
    prompt_library._CACHE.clear()
    text = prompt_library.load_builtin_prompt(
        "market",
        values={
            "current_date": "2026-12-11",
            "lookback": 10,
            "kline_days": 20,
            "ticker": "600050",
        },
    )

    assert "近10日累计涨跌幅" in text
    assert "近30日累计涨跌幅" not in text
    assert "days=20" in text
    assert "max(10, 20)" in text
    assert "近 10 日累计涨跌幅" in text
