"""Valuation framework selection and deterministic consistency checks."""

from __future__ import annotations

from tradingagents.agents.utils import playwright_tools
from tradingagents.agents.utils.valuation_tools import (
    set_valuation_framework,
    validate_framework,
)


def _base(**overrides):
    framework = {
        "business_archetype": "stable_growth",
        "primary_multiple": "PEG",
        "secondary_multiples": ["PE"],
        "cycle_position": "mid",
        "earnings_quality": "high",
        "quality_flags": [],
        "peg_applicable": True,
        "g_basis": "3Y_CAGR",
        "g_value": 15.0,
        "peer_logic": "白酒行业前 5 家",
        "framework_rationale": "稳定正增长消费股，PEG 可用",
        "falsifiers": "连续两季负增长",
    }
    framework.update(overrides)
    return framework


def test_valid_stable_growth_peg_is_consistent():
    issues, warnings = validate_framework(_base())
    assert issues == []
    assert not any("PEG" in warning for warning in warnings)


def test_cyclical_peg_is_rejected():
    issues, _ = validate_framework(
        _base(business_archetype="cyclical", g_basis="3Y_CAGR")
    )
    assert any("PEG" in issue for issue in issues)
    assert any("cyclical" in issue or "周期" in issue for issue in issues)


def test_bank_pe_is_rejected():
    issues, _ = validate_framework(
        _base(business_archetype="bank", primary_multiple="PE", peg_applicable=False)
    )
    assert any("bank" in issue or "PB" in issue for issue in issues)


def test_loss_making_pe_is_rejected():
    issues, _ = validate_framework(
        _base(
            business_archetype="loss_making",
            primary_multiple="PE",
            peg_applicable=False,
        )
    )
    assert any("loss_making" in issue or "亏损" in issue for issue in issues)


def test_peg_requires_growth_basis_and_conservative_g():
    issues, warnings = validate_framework(
        _base(g_basis="NONE", g_value=None)
    )
    assert any("g" in issue.lower() for issue in issues)
    issues2, warnings2 = validate_framework(_base(g_value=30.0))
    assert issues2 == []
    assert any("25" in warning for warning in warnings2)


def test_insurer_pe_and_evebitda_are_rejected():
    for primary in ("PE", "EV_EBITDA"):
        issues, _ = validate_framework(
            _base(
                business_archetype="insurer",
                primary_multiple=primary,
                peg_applicable=False,
            )
        )
        assert any("P/EV" in issue or "PB" in issue for issue in issues)


def test_pev_without_confirmed_ev_data_is_rejected():
    issues, _ = validate_framework(
        _base(
            business_archetype="insurer",
            primary_multiple="P_EV",
            secondary_multiples=["PB"],
            peg_applicable=False,
        )
    )
    assert any("EV" in issue and "get_f10_metrics" in issue for issue in issues)

    issues2, warnings2 = validate_framework(
        _base(
            business_archetype="insurer",
            primary_multiple="P_EV",
            secondary_multiples=["PB"],
            peg_applicable=False,
            ev_available=True,
            ev_period="2026-06-30",
        )
    )
    assert issues2 == []
    assert not any("报告期" in warning for warning in warnings2)


def test_pev_on_non_insurer_is_rejected():
    issues, _ = validate_framework(
        _base(
            business_archetype="stable_growth",
            primary_multiple="P_EV",
            peg_applicable=False,
            ev_available=True,
            ev_period="2026-06-30",
        )
    )
    assert any("insurer" in issue for issue in issues)


def test_tool_returns_a_memo_and_flags_invalid_framework():
    good = set_valuation_framework.invoke(
        {
            "business_archetype": "stable_growth",
            "primary_multiple": "PEG",
            "framework_rationale": "稳定正增长消费股",
            "peg_applicable": True,
            "g_basis": "3y_cagr",
            "g_value": 15,
            "peer_logic": "白酒前 5 家",
        }
    )
    assert "估值框架备忘录" in good
    assert "✅" in good

    bad = set_valuation_framework.invoke(
        {
            "business_archetype": "cyclical",
            "primary_multiple": "PEG",
            "framework_rationale": "周期股用 PEG",
            "peg_applicable": True,
            "g_basis": "3y_cagr",
            "g_value": 20,
        }
    )
    assert "需要修正" in bad


def test_industry_profile_returns_path_and_peers_without_metrics(monkeypatch):
    payload = {
        "success": True,
        "data": {
            "industry": "食品饮料 -- 白酒Ⅱ -- 白酒Ⅲ",
            "companyRank": "第1名",
            "peers": [
                {"name": "600519", "股票简称": "贵州茅台", "排名": "1", "每股收益(元)": "51.53"},
                {"name": "600809", "股票简称": "山西汾酒", "排名": "2", "每股收益(元)": "6.83"},
            ],
        },
    }
    monkeypatch.setattr(playwright_tools, "cached_f10", lambda *a, **k: payload)

    text = playwright_tools.get_industry_profile.invoke(
        {"code": "600519", "curr_date": "2026-08-24"}
    )
    assert "食品饮料 -- 白酒Ⅱ -- 白酒Ⅲ" in text
    assert "600809" in text
    assert "山西汾酒" in text
    assert "每股收益" not in text
    assert "当前 F10 口径" in text
