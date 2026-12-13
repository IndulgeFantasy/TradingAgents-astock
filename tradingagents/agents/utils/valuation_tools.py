"""Valuation-framework selection and deterministic consistency checks.

The analyst chooses the business archetype and primary multiple; code only
checks that the choice is internally consistent (PEG is not used for banks,
cyclicals or loss-makers, growth is conservative, etc.).  There is no
industry→multiple table: the F10 industry path and peer codes come from
``get_industry_profile``.
"""

from __future__ import annotations

from typing import Annotated

from langchain_core.tools import tool

ARCHETYPES = {
    "bank",
    "insurer",
    "cyclical",
    "utility",
    "stable_growth",
    "high_growth",
    "turnaround",
    "asset_heavy",
    "loss_making",
    "other",
}
PRIMARY_MULTIPLES = {
    "PB",
    "PE",
    "PEG",
    "EV_EBITDA",
    "P_EV",
    "PS",
    "DIVIDEND_YIELD",
    "DCF",
    "OTHER",
}
SECONDARY_MULTIPLES = PRIMARY_MULTIPLES
G_BASES = {"3Y_CAGR", "CONSENSUS", "SUSTAINABLE", "NONE"}
QUALITY_LEVELS = {"high", "medium", "low"}
CYCLE_POSITIONS = {"trough", "mid", "peak", "unknown"}


def _normalize(framework: dict) -> dict:
    normalized = dict(framework)
    normalized["business_archetype"] = str(
        framework.get("business_archetype") or ""
    ).strip().lower()
    normalized["primary_multiple"] = str(
        framework.get("primary_multiple") or ""
    ).strip().upper()
    normalized["secondary_multiples"] = [
        str(item).strip().upper()
        for item in (framework.get("secondary_multiples") or [])
        if str(item).strip()
    ]
    normalized["cycle_position"] = str(
        framework.get("cycle_position") or "unknown"
    ).strip().lower()
    normalized["earnings_quality"] = str(
        framework.get("earnings_quality") or "medium"
    ).strip().lower()
    normalized["quality_flags"] = [
        str(item).strip().lower()
        for item in (framework.get("quality_flags") or [])
        if str(item).strip()
    ]
    normalized["g_basis"] = str(
        framework.get("g_basis") or "none"
    ).strip().upper()
    normalized["peg_applicable"] = bool(framework.get("peg_applicable"))
    normalized["ev_available"] = framework.get("ev_available")
    normalized["ev_period"] = str(framework.get("ev_period") or "").strip()
    return normalized


def validate_framework(framework: dict) -> tuple[list[str], list[str]]:
    """Return ``(issues, warnings)`` for a normalized framework.

    Issues are hard contradictions; warnings are things the report must explain.
    """
    data = _normalize(framework)
    issues: list[str] = []
    warnings: list[str] = []
    archetype = data["business_archetype"]
    primary = data["primary_multiple"]
    secondary = data["secondary_multiples"]
    rationale = str(data.get("framework_rationale") or "").lower()

    if archetype not in ARCHETYPES:
        issues.append(f"business_archetype={archetype!r} 不合法，需为 {sorted(ARCHETYPES)}")
    if primary not in PRIMARY_MULTIPLES:
        issues.append(f"primary_multiple={primary!r} 不合法，需为 {sorted(PRIMARY_MULTIPLES)}")

    if data["peg_applicable"] and archetype not in {"stable_growth", "high_growth"}:
        issues.append("PEG 只适用于 stable_growth/high_growth，当前原型不适用")
    if primary == "PEG" and not data["peg_applicable"]:
        issues.append("primary_multiple=PEG 但 peg_applicable=false")
    if primary in {"PE", "PEG"} and archetype in {"bank", "insurer", "cyclical", "loss_making"}:
        issues.append(
            f"{archetype} 不能用 {primary} 作为主倍数；"
            "银行用 PB/ROE，保险用 P/EV/PB，周期用 PB/EV_EBITDA/正常化盈利，"
            "亏损公司用 PS/EV-Sales 或明确不适用"
        )
    if archetype == "cyclical" and primary in {"PE", "PEG"}:
        if not ({"PB", "EV_EBITDA"} & set(secondary)) and "normalized" not in rationale and "正常化" not in rationale:
            issues.append("周期股以 PE/PEG 为主倍数时，必须同时给 PB/EV_EBITDA 或正常化盈利")
    if primary == "P_EV":
        if archetype != "insurer":
            issues.append(
                "P_EV 只适用于 insurer（寿险/保险）；其他行业用 EV_EBITDA/PB/PE 等，"
                "不要把 P_EV 当通用倍数"
            )
        if data["ev_available"] is not True:
            issues.append(
                "P_EV 主倍数需要可用的 EV 数据：先调用 "
                "get_f10_metrics(code, curr_date, query=\"内含价值|EV\") 确认；"
                "EV 缺失或只有未来报告期时改用 PB/ROE，并在报告中记录 fallback_reason"
            )
        elif not data["ev_period"]:
            warnings.append(
                "P_EV 已声明 EV 可用，但没有写 EV 报告期；请注明，避免用分析日之后披露的 EV"
            )
    if archetype == "insurer" and primary == "EV_EBITDA":
        issues.append(
            "保险股不能用 EV_EBITDA 作为主倍数；用 P/EV（EV 可用时）或 PB/ROE"
        )
    if data["peg_applicable"] and data["g_basis"] not in G_BASES:
        issues.append(f"g_basis={data['g_basis']!r} 不合法，需为 {sorted(G_BASES)}")
    if data["peg_applicable"] and data["g_basis"] == "NONE":
        issues.append("PEG 适用时必须说明 g 的来源（3y_cagr/consensus/sustainable）")

    g_value = data.get("g_value")
    try:
        g_float = float(g_value) if g_value is not None else None
    except (TypeError, ValueError):
        g_float = None
    if data["peg_applicable"] and g_float is None:
        warnings.append("PEG 适用但 g_value 为空；请在报告中给出保守 g")
    if g_float is not None and g_float > 25:
        warnings.append(f"g={g_float:g}% 超过 25%；需说明不是周期高点/一次性增长")

    if data["earnings_quality"] == "low" and primary in {"PE", "PEG"} and not data["quality_flags"]:
        warnings.append("盈利质量 low 且 PE/PEG 为主倍数，但没有 quality_flags 说明")
    if data["cycle_position"] in {"trough", "peak"} and primary in {"PE", "PEG"}:
        warnings.append("周期位置 trough/peak 时 PE 容易失真；需说明是否用正常化盈利")
    if not str(data.get("peer_logic") or "").strip():
        warnings.append("peer_logic 为空；如果使用行业分位，至少给 3–5 家同行和选择理由")
    return issues, warnings


def _memo(data: dict, issues: list[str], warnings: list[str]) -> str:
    normalized = _normalize(data)
    lines = [
        "## 估值框架备忘录",
        f"- 业务原型: {normalized['business_archetype']}",
        f"- 主倍数: {normalized['primary_multiple']}",
        f"- 辅助倍数: {', '.join(normalized['secondary_multiples']) or '无'}",
        f"- 周期位置: {normalized['cycle_position']}",
        f"- 盈利质量: {normalized['earnings_quality']}",
        f"- 质量标记: {', '.join(normalized['quality_flags']) or '无'}",
        f"- PEG 适用: {'是' if normalized['peg_applicable'] else '否'}",
        f"- EV 可用: {normalized['ev_available'] if normalized['ev_available'] is not None else '未声明'}"
        + (f" | EV 报告期: {normalized['ev_period']}" if normalized["ev_period"] else ""),
        f"- g 口径: {normalized['g_basis']}"
        + (
            f" | g={normalized.get('g_value')}"
            if normalized.get("g_value") is not None
            else ""
        ),
        f"- 同行逻辑: {str(data.get('peer_logic') or '').strip() or '未填写'}",
        f"- 框架理由: {str(data.get('framework_rationale') or '').strip()}",
        f"- 证伪条件: {str(data.get('falsifiers') or '').strip() or '未填写'}",
        "",
        "### 一致性校验",
    ]
    if issues:
        lines.append("⚠️ **需要修正**（先改框架/倍数，再写报告）:")
        lines.extend(f"- {item}" for item in issues)
    else:
        lines.append("✅ 框架自洽")
    if warnings:
        lines.append("提示（报告中必须解释，不能省略）:")
        lines.extend(f"- {item}" for item in warnings)
    return "\n".join(lines)


@tool("set_valuation_framework")
def set_valuation_framework(
    business_archetype: Annotated[
        str,
        "bank/insurer/cyclical/utility/stable_growth/high_growth/turnaround/asset_heavy/loss_making/other",
    ],
    primary_multiple: Annotated[
        str,
        "PB/PE/PEG/EV_EBITDA/P_EV/PS/dividend_yield/DCF/other",
    ],
    framework_rationale: Annotated[
        str, "为什么这个业务原型和主倍数适用；3–5 句，必须具体"
    ],
    peg_applicable: Annotated[
        bool, "PEG 是否适用；只有稳定正增长、非周期、非一次性才为 true"
    ] = False,
    g_basis: Annotated[
        str, "3y_cagr/consensus/sustainable/none；PEG 适用时不能是 none"
    ] = "none",
    g_value: Annotated[
        float | None, "保守 g，单位百分数；例如 15 表示 15%"
    ] = None,
    secondary_multiples: Annotated[
        list[str], "辅助倍数，例如 ['PB','EV_EBITDA']"
    ] = [],
    cycle_position: Annotated[
        str, "trough/mid/peak/unknown"
    ] = "unknown",
    earnings_quality: Annotated[
        str, "high/medium/low；结合 CFO/NP、一次性损益、应计项"
    ] = "medium",
    quality_flags: Annotated[
        list[str], "one_off/accrual/cfo_np_low/capex_heavy/cyclical_peak 等"
    ] = [],
    peer_logic: Annotated[
        str, "同行选择逻辑；使用行业分位时至少 3–5 家和理由"
    ] = "",
    falsifiers: Annotated[
        str, "什么情况说明这个估值框架选错了"
    ] = "",
    ev_available: Annotated[
        bool | None,
        "P_EV 专用：是否已通过 get_f10_metrics 确认分析日可见 EV；未确认不要填 true",
    ] = None,
    ev_period: Annotated[
        str,
        "P_EV 专用：EV 数据对应的报告期（如 2026-06-30），必须是分析日之前已披露",
    ] = "",
) -> str:
    """记录并校验估值框架；返回备忘录和一致性问题。

    这是基本面分析师估值前的第一步：先选业务原型和主倍数，再取数。代码只
    校验逻辑（PEG 是否适用、银行/保险/周期是否用错倍数、P_EV 是否有 EV 数据、
    g 是否保守），不维护行业→倍数的硬编码表。
    """
    framework = {
        "business_archetype": business_archetype,
        "primary_multiple": primary_multiple,
        "secondary_multiples": secondary_multiples,
        "cycle_position": cycle_position,
        "earnings_quality": earnings_quality,
        "quality_flags": quality_flags,
        "peg_applicable": peg_applicable,
        "g_basis": g_basis,
        "g_value": g_value,
        "peer_logic": peer_logic,
        "framework_rationale": framework_rationale,
        "falsifiers": falsifiers,
        "ev_available": ev_available,
        "ev_period": ev_period,
    }
    issues, warnings = validate_framework(framework)
    return _memo(framework, issues, warnings)


__all__ = [
    "ARCHETYPES",
    "G_BASES",
    "PRIMARY_MULTIPLES",
    "set_valuation_framework",
    "validate_framework",
]
