"""Exact-decimal financial calculations (pure).

PE / PB / ROE / market-cap verification, cross-source validation, Benford
screening, expression arithmetic and three-scenario valuation.  No LangChain,
data access or file I/O.
"""

from __future__ import annotations

import logging
import math
from decimal import Decimal, Context, ROUND_HALF_EVEN


logger = logging.getLogger(__name__)

_CTX = Context(prec=28, rounding=ROUND_HALF_EVEN)


def _exact(value) -> Decimal:
    """Convert any numeric to exact Decimal, avoiding float traps."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _fmt_number(d: Decimal, unit: str = "") -> str:
    """Format large numbers in human-readable form."""
    v = float(d)
    abs_v = abs(v)
    if unit in ("亿", "亿元", "亿港元", "亿美元"):
        if abs_v >= 10000:
            return f"{v/10000:.2f}万亿{unit[1:] if len(unit) > 1 else ''}"
        return f"{v:.2f}{unit}"
    if abs_v >= 1e12:
        return f"{v/1e12:.2f}T"
    if abs_v >= 1e9:
        return f"{v/1e9:.2f}B"
    if abs_v >= 1e6:
        return f"{v/1e6:.2f}M"
    return f"{v:,.2f}"


# ---------------------------------------------------------------------------
# 1. Market Cap Verification
# ---------------------------------------------------------------------------

def verify_market_cap(price, shares, reported_cap, currency="") -> dict:
    """Verify market cap = price x shares, compare with reported value.

    Returns dict with: calculated, reported, deviation_pct, passed, status.
    """
    p = _exact(price)
    s = _exact(shares)
    r = _exact(reported_cap)

    calculated = _CTX.multiply(p, s)
    deviation = abs(float(calculated - r) / float(r)) * 100 if r != 0 else 0

    if deviation > 5:
        status = "FAIL"
        hint = "偏差>5%，请检查：股本是否最新(回购/增发)？单位是否一致(港币/人民币/美元)？股价是否最新？"
    elif deviation > 1:
        status = "WARN"
        hint = "偏差1-5%，可能因股价波动/股本变化"
    else:
        status = "PASS"
        hint = ""

    return {
        "calculated": float(calculated),
        "reported": float(r),
        "deviation_pct": round(deviation, 2),
        "passed": deviation <= 5,
        "status": status,
        "hint": hint,
        "text": (
            f"市值验算: 计算={_fmt_number(calculated)} {currency} | "
            f"报告={_fmt_number(r)} {currency} | "
            f"偏差={deviation:.2f}% [{status}]"
        ),
    }


# ---------------------------------------------------------------------------
# 2. Valuation Metrics Verification
# ---------------------------------------------------------------------------

def verify_valuation(price, eps=None, bvps=None, fcf_per_share=None,
                     dividend=None, revenue_per_share=None) -> dict:
    """Calculate and verify key valuation ratios from raw inputs.

    All calculations use exact Decimal arithmetic.
    Returns dict with PE, PB, ROE, P_FCF, FCF_Yield, Dividend_Yield, PS (as applicable).
    """
    p = _exact(price)
    results = {}
    text_parts = [f"估值验算 (股价={p}):"]

    if eps is not None:
        e = _exact(eps)
        if e != 0:
            pe = _CTX.divide(p, e)
            results["PE"] = float(pe)
            ey = _CTX.divide(e, p) * 100
            results["Earnings_Yield"] = float(ey)
            text_parts.append(f"  PE = {p} / {e} = {pe:.2f}x (盈利收益率={ey:.2f}%)")

    if bvps is not None:
        b = _exact(bvps)
        if b != 0:
            pb = _CTX.divide(p, b)
            results["PB"] = float(pb)
            text_parts.append(f"  PB = {p} / {b} = {pb:.2f}x")
            if eps is not None and float(_exact(eps)) != 0:
                roe = _CTX.divide(_exact(eps), b) * 100
                results["ROE"] = float(roe)
                text_parts.append(f"  ROE = {_exact(eps)} / {b} = {roe:.2f}%")

    if fcf_per_share is not None:
        f = _exact(fcf_per_share)
        if f != 0:
            fcf_yield = _CTX.divide(f, p) * 100
            pfcf = _CTX.divide(p, f)
            results["P_FCF"] = float(pfcf)
            results["FCF_Yield"] = float(fcf_yield)
            text_parts.append(f"  P/FCF = {pfcf:.2f}x (FCF Yield={fcf_yield:.2f}%)")

    if dividend is not None:
        d = _exact(dividend)
        if p != 0:
            div_yield = _CTX.divide(d, p) * 100
            results["Dividend_Yield"] = float(div_yield)
            text_parts.append(f"  股息率 = {div_yield:.2f}%")

    if revenue_per_share is not None:
        r = _exact(revenue_per_share)
        if r != 0:
            ps = _CTX.divide(p, r)
            results["PS"] = float(ps)
            text_parts.append(f"  PS = {ps:.2f}x")

    results["text"] = "\n".join(text_parts)
    return results


# ---------------------------------------------------------------------------
# 3. Cross-Source Data Validation
# ---------------------------------------------------------------------------

def cross_validate(field_name, source_values: dict, unit="", tolerance_pct=2.0) -> dict:
    """Compare a data point across multiple sources, flag discrepancies.

    Returns dict with: consensus, all_consistent, details, text.
    """
    values = {k: _exact(v) for k, v in source_values.items()}
    nums = list(values.values())

    sorted_vals = sorted(float(v) for v in nums)
    n = len(sorted_vals)
    if n == 0:
        return {"consensus": None, "all_consistent": False, "text": "无数据"}
    median = sorted_vals[n // 2] if n % 2 == 1 else (sorted_vals[n//2-1] + sorted_vals[n//2]) / 2

    all_ok = True
    details = []
    text_parts = [f"交叉验证: {field_name} (参考中位数={_fmt_number(_exact(median))} {unit})"]

    for src, val in values.items():
        dev = abs(float(val) - median) / median * 100 if median != 0 else 0
        passed = dev <= tolerance_pct
        if not passed:
            all_ok = False
        status = "OK" if passed else "FAIL"
        details.append({"source": src, "value": float(val), "deviation_pct": round(dev, 2), "status": status})
        text_parts.append(f"  {'OK' if passed else 'FAIL'} {src}: {float(val)} {unit} (偏差 {dev:.2f}%)")

    if all_ok:
        text_parts.append(f"  所有来源偏差 <= {tolerance_pct}%, 数据一致")
    else:
        text_parts.append(f"  存在来源偏差 > {tolerance_pct}%, 建议优先采用年报/交易所数据")

    return {
        "consensus": median,
        "all_consistent": all_ok,
        "details": details,
        "text": "\n".join(text_parts),
    }


# ---------------------------------------------------------------------------
# 4. Benford's Law Check
# ---------------------------------------------------------------------------

_BENFORD = {d: math.log10(1 + 1/d) for d in range(1, 10)}


def benford_check(values: list) -> dict:
    """Quick Benford's Law check on a list of financial values.

    Returns dict with: mad, chi2, conformity, is_conforming, text.
    """
    digits = []
    for v in values:
        v = abs(float(v))
        if v > 0:
            sig = 10 ** (math.log10(v) - math.floor(math.log10(v)))
            d = int(sig)
            if 1 <= d <= 9:
                digits.append(d)

    n = len(digits)
    if n < 50:
        return {"mad": None, "is_conforming": None, "text": f"样本量不足: {n} < 50, Benford分析不可靠"}

    counts = {}
    for d in digits:
        counts[d] = counts.get(d, 0) + 1
    observed = {d: counts.get(d, 0) / n for d in range(1, 10)}

    mad = sum(abs(observed.get(d, 0) - _BENFORD[d]) for d in range(1, 10)) / 9
    chi2 = sum((counts.get(d, 0) - _BENFORD[d] * n) ** 2 / (_BENFORD[d] * n) for d in range(1, 10))

    if mad < 0.006:
        conformity = "高度符合"
    elif mad < 0.012:
        conformity = "可接受"
    elif mad < 0.015:
        conformity = "边缘"
    else:
        conformity = "不符合"

    is_ok = mad < 0.015
    text_parts = [
        f"Benford定律检测: 样本={n} | MAD={mad:.6f} | Chi-sq={chi2:.2f} | 符合度={conformity}",
    ]
    if is_ok:
        text_parts.append("数据首位数字分布符合Benford定律")
    else:
        text_parts.append("数据首位数字分布异常, 可能存在人为调整（不一定是造假，但值得调查）")

    return {
        "mad": mad,
        "chi2": chi2,
        "conformity": conformity,
        "is_conforming": is_ok,
        "text": "\n".join(text_parts),
    }


# ---------------------------------------------------------------------------
# 5. Exact Calculator
# ---------------------------------------------------------------------------

def exact_calc(expr: str) -> dict:
    """Evaluate a financial expression with exact decimal arithmetic.

    Supports: +, -, *, /, (), numbers (including scientific notation).
    Returns dict with: result, text.
    """
    allowed = set("0123456789.+-*/() eE")
    if not all(c in allowed for c in expr.replace(" ", "")):
        return {"result": None, "text": f"不安全的表达式: {expr}"}

    try:
        result = eval(expr, {"__builtins__": {}}, {})
        d_result = _exact(result)
        return {
            "result": float(d_result),
            "text": f"精确计算: {expr} = {_fmt_number(d_result)} (精确值: {d_result})",
        }
    except Exception as e:
        return {"result": None, "text": f"计算错误: {e}"}


# ---------------------------------------------------------------------------
# 6. Three-Scenario Valuation
# ---------------------------------------------------------------------------

def three_scenario_valuation(current_price, current_eps,
                             growth_optimistic, growth_neutral, growth_pessimistic,
                             pe_optimistic, pe_neutral, pe_pessimistic,
                             years=3, currency="") -> dict:
    """Calculate three-scenario target prices with exact arithmetic.

    Returns dict with: scenarios, text.
    """
    p = _exact(current_price)
    eps = _exact(current_eps)

    scenarios = [
        ("乐观 (Bull)", growth_optimistic, pe_optimistic),
        ("中性 (Base)", growth_neutral, pe_neutral),
        ("悲观 (Bear)", growth_pessimistic, pe_pessimistic),
    ]

    results = []
    text_parts = [
        f"三情景估值 (股价={p} {currency}, EPS={eps}, 预测期={years}年)",
        f"  {'情景':12} {'年增速':>8} {'目标PE':>8} {'目标EPS':>10} {'目标股价':>10} {'涨跌幅':>8}",
    ]

    for name, growth, pe in scenarios:
        g = _exact(growth)
        target_pe = _exact(pe)
        future_eps = eps
        for _ in range(years):
            future_eps = _CTX.multiply(future_eps, _CTX.add(Decimal("1"), g))
        target_price = _CTX.multiply(future_eps, target_pe)
        change = float(target_price - p) / float(p) * 100

        results.append({
            "scenario": name,
            "growth": float(g),
            "target_pe": float(target_pe),
            "future_eps": float(future_eps),
            "target_price": float(target_price),
            "change_pct": round(change, 1),
        })
        text_parts.append(
            f"  {name:12} {float(g)*100:>7.0f}% {float(target_pe):>7.0f}x "
            f"{float(future_eps):>10.2f} {float(target_price):>9.1f} {change:>+7.1f}%"
        )

    return {"scenarios": results, "text": "\n".join(text_parts)}


# ---------------------------------------------------------------------------
# @tool wrapper: verify_stock_valuation (for LLM agents)
# ---------------------------------------------------------------------------

