"""Dual-horizon position view parsing and export tests."""

from __future__ import annotations

from tradingagents.agents.utils.rating import parse_position_views
from web.history import extract_position_views
from web.position_views import position_views_summary


DUAL_PM_TEXT = """**Rating**: Overweight

**Position Action**: Hold / cap at 3%

**Position Rating (20d)**: Underweight

**Position Action (20d)**: Trim / 1/3

**Position Rating (60d)**: Overweight

**Position Action (60d)**: Hold / cap at 3%

**Conflict**: Yes

**Conflict Note**: 短期技术面偏弱，中期基本面仍支持。

**Relative Rating (20d)**: Underperform

**Relative Rating (60d)**: Outperform

**Absolute Rating**: Overweight (3-6 months)
"""


def test_parse_position_views_extracts_dual_horizon_and_conflict():
    views = parse_position_views(DUAL_PM_TEXT)
    assert views["has_dual"] is True
    assert views["position_rating_20d"] == "Underweight"
    assert views["position_action_20d"] == "Trim"
    assert views["position_size_20d"] == "1/3"
    assert views["position_rating_60d"] == "Overweight"
    assert views["position_action_60d"] == "Hold"
    assert views["position_size_60d"] == "cap at 3%"
    assert views["relative_rating_20d"] == "Underperform"
    assert views["relative_rating_60d"] == "Outperform"
    assert views["conflict"] is True
    assert "短期技术面偏弱" in views["conflict_note"]
    assert views["legacy_rating"] == "Overweight"


def test_parse_position_views_legacy_report_falls_back_to_60d():
    views = parse_position_views("**Rating**: Sell\n\n**Position Action**: Exit / all")
    assert views["has_dual"] is False
    assert views["position_rating_20d"] == ""
    assert views["position_rating_60d"] == "Sell"
    assert views["position_action_60d"] == "Exit"
    assert views["position_size_60d"] == "all"


def test_parse_position_views_does_not_use_20d_as_legacy_rating():
    text = (
        "**Position Rating (20d)**: Sell\n"
        "**Position Rating (60d)**: Overweight\n"
        "**Position Action**: Hold\n"
    )
    views = parse_position_views(text)
    assert views["position_rating_20d"] == "Sell"
    assert views["position_rating_60d"] == "Overweight"
    assert views["legacy_rating"] == ""
    assert views["position_action_60d"] == "Hold"


def test_extract_position_views_prefers_final_decision():
    state = {
        "investment_plan": "**Recommendation**: Buy",
        "final_trade_decision": DUAL_PM_TEXT,
    }
    views = extract_position_views(state)
    assert views["has_dual"] is True
    assert views["position_rating_20d"] == "Underweight"


def test_position_views_summary_for_dual_and_legacy():
    dual = position_views_summary(parse_position_views(DUAL_PM_TEXT))
    assert any("短期（20日）" in line and "Underweight" in line for line in dual)
    assert any("中期（60日）" in line and "Overweight" in line for line in dual)
    assert any("冲突：是" in line for line in dual)

    legacy = position_views_summary(
        parse_position_views("**Rating**: Sell\n**Position Action**: Exit")
    )
    assert any("旧报告兼容（60日）" in line and "Sell" in line for line in legacy)
