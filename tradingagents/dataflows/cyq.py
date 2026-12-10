"""Chip distribution (CYQ) algorithm.

Extracted from the A-stock vendor so the pure algorithm can be tested and
reused without importing the HTTP vendor module.  The public names are
re-exported by ``tradingagents.dataflows.a_stock`` for compatibility.
"""

from __future__ import annotations

import re as _re

import numpy as np


# 18. Chip Distribution (筹码分布 - Python CYQ algorithm)
# ---------------------------------------------------------------------------
# 模型: 自归一化迭代（chip = chip*(1-weight) + new_chip*weight，总量恒为1），
# 与通达信 WINNER/COST 同构。2026-08 经 fengwo(通达信DLL) + 东财官方 15 只
# 股票(2026-08-05)交叉验证: 平均误差 获利1.35pt / 90%集中度0.42pt / 70%0.61pt。
#
# 官方口径结论（实测）:
#   - 数据: 前复权(fqt=1)，窗口 ~350 根（约1.4年）
#   - 三角分布峰值: (最高+最低)/2（通达信 hlavg）
#   - 历史换手衰减系数: 1.0（通达信标准；此前"自动分档/0.5"与官方系统性背离）
#   - 量能加权 / 十大流通股东换手还原: 官方未采用，保留为可选参数(默认关闭)
#
# 窗口: 350 根前复权日K（实际根数以数据源返回为准）。

# 价格分桶: 桶宽目标 = 窗口最高价 * _CYQ_BUCKET_PCT (0.05%)，桶数限制在
# [_CYQ_BUCKETS_MIN, _CYQ_BUCKETS_MAX]。等宽固定150桶在高价股(如600519茅台
# 桶宽~13元)上分位/成本误差可达±半桶，动态分桶使桶宽随价格缩放到~0.05%，
# 茅台约0.7元/桶、601288约0.003元/桶，与官方0.5元级精度对齐。
_CYQ_BUCKET_PCT = 0.0005
_CYQ_BUCKETS_MIN = 150
_CYQ_BUCKETS_MAX = 2000
_CYQ_KLINE_COUNT = 350
_CYQ_DECAY_COEFF = 1.0  # 通达信标准衰减系数（decay_coeff=None 时按此兜底）
# 可选: 按近60日均换手率自动分档推断（仅 decay_coeff=None 显式启用时生效）
_CYQ_AUTO_TURNS = ((0.08, 0.5), (0.05, 0.8), (0.01, 1.0), (0.0, 1.5))
# 可选: 量能加权(vol_weighted=True 时生效) — 当日筹码替换比例乘以相对量能，
# 大成交日贡献更大。官方未采用，默认关闭。
_CYQ_VOL_WINDOW = 60
_CYQ_VOL_RATIO_MIN = 0.5
_CYQ_VOL_RATIO_MAX = 3.0
# 可选: 十大流通股东"死筹"换手还原（top10_ratios 传入时生效）—
# 实际换手率 = 名义换手率/(1-稳定占比)，仅统计持股≥4季度不变的股东。
# 官方未采用，默认关闭（helpers 保留供可选调用）。
_CYQ_TOP10_GATE = 0.30          # 稳定占比超过30%才调整
_CYQ_TOP10_MIN_PERIODS = 4      # 需在≥4期(≈4季度)中持续在榜
_CYQ_TOP10_MAX_CHANGE = 50.0    # 各期持股变动≤50%视为稳定(%)，送转/解禁等口径噪声的宽容阈值
_CYQ_TOP10_MAX_RATIO = 0.95     # 分母保护上限


def _parse_pct_text(s) -> float:
    """解析百分比文本: '22.77%' -> 22.77; '不变'/''/None -> 0.0; '-1.43%' -> -1.43"""
    if s is None:
        return 0.0
    m = _re.search(r"[-+]?\d+(?:\.\d+)?", str(s))
    return float(m.group()) if m else 0.0


def _stable_top10_ratio_series(holder_data: dict) -> list[tuple[str, float]] | None:
    """从股东研究数据计算各期"持股超4季度不变"的十大流通股东占比合计。

    口径（天狼50/指南针）: 仅统计在≥4期股东快照中持续在榜且持股变动不超过
    _CYQ_TOP10_MAX_CHANGE 的股东（国资/战投/公募重仓=死筹），量化基金/游资等
    短线股东进出快、不计入。返回 [(period_date, ratio), ...] 按日期升序；
    无数据或无可判定稳定股东时返回 None。
    """
    if not isinstance(holder_data, dict):
        return None
    periods = holder_data.get("top10Holders")
    if not periods:
        return None
    parsed = []
    for per in periods:
        date = per.get("period")
        holders = per.get("holders") or []
        names = {}
        for h in holders:
            nm = str(h.get("name") or "").strip()
            if not nm:
                continue
            names[nm] = (_parse_pct_text(h.get("ratio")), _parse_pct_text(h.get("changePct")))
        if names:
            parsed.append((str(date), names))
    if not parsed:
        return None
    parsed.sort(key=lambda x: x[0])

    all_names = {nm for _, ns in parsed for nm in ns}
    stable_names = set()
    for nm in all_names:
        appear = [ns[nm] for _, ns in parsed if nm in ns]
        if len(appear) < _CYQ_TOP10_MIN_PERIODS:
            continue
        changes = [abs(ch) for _, ch in appear]
        if changes and max(changes) <= _CYQ_TOP10_MAX_CHANGE:
            stable_names.add(nm)
    if not stable_names:
        return None

    series = []
    for date, ns in parsed:
        total = sum(ratio for nm, (ratio, _) in ns.items() if nm in stable_names)
        series.append((date, min(total / 100.0, _CYQ_TOP10_MAX_RATIO)))
    return series


def _top10_ratio_for_date(series: list[tuple[str, float]] | None, date: str) -> float:
    """按日期取稳定的十大流通股东占比（前向填充，早于首期用首期值）。"""
    if not series:
        return 0.0
    best = None
    for d, r in series:
        if d <= date:
            best = r
        else:
            break
    return best if best is not None else series[0][1]


def _infer_decay_coeff(rows: list[tuple]) -> float:
    """按近60日均换手率自动推断历史换手衰减系数（分档挤"成交量水分"）。

    rows: 预处理后的 (date, low, high, close, volume, turnover%) 列表。
    """
    turns = [r[5] for r in rows[-60:]]
    if not turns:
        return _CYQ_DECAY_COEFF
    avg_turn = sum(turns) / len(turns) / 100.0  # 百分比 -> 小数
    for threshold, coef in _CYQ_AUTO_TURNS:
        if avg_turn > threshold:
            return coef
    return _CYQ_DECAY_COEFF


def _compute_cyq(klines: list[dict], decay_coeff: float = 1.0,
                 top10_ratios: list[tuple[str, float]] | None = None,
                 vol_weighted: bool = False) -> dict:
    """Compute chip distribution (CYQ) from K-line data.

    通达信 WINNER/COST 同构的自归一化迭代模型（2026-08 经 fengwo 通达信DLL +
    东财官方 15 只股票验证，平均误差 获利1.35pt / 90%0.42pt / 70%0.61pt）:
    1. 价格轴: 动态分桶——桶宽目标 = 窗口最高价 * 0.05%，桶数 150~2000，
       分位/成本精度达价格 0.05% 级
    2. 每日: weight = min(换手率/100 * 衰减系数, 1.0)
             chip = chip * (1 - weight) + new_chip * weight
       当日新筹码 new_chip 为 low~high 间三角分布（峰值 (high+low)/2，
       通达信 hlavg 口径），归一化后以 weight 比例替换旧筹码，总量恒为 1
    3. 健壮处理: 过滤 NaN/0 成交量/非法价格的交易日（停牌日跳过），
       换手率为 NaN 时视为 0（当日不衰减），hi<=lo 退化日筹码落入单桶；
       分位价用桶内线性插值（COST(N) 亚桶精度）

    Args:
        klines: 日K列表（含 date/open/close/high/low/volume/turnover）。
            官方口径为前复权数据（见 get_astock_chip_distribution 的 fqt=1 请求）。
        decay_coeff: 历史换手衰减系数，默认 1.0（通达信标准）。None=按近60日
            均换手自动分档推断（>8%->0.5, 5~8%->0.8, <1%->1.5, 其余->1.0，
            与官方系统性背离，仅显式启用）。
        top10_ratios: [(period_date, 稳定十大流通股东占比), ...] 按日期升序，
            将名义换手率还原为实际换手率（占比>30%时生效）。官方未采用，
            默认 None 不调整。
        vol_weighted: 是否按相对量能(vol/近60日均量, 裁剪0.5~3)放大当日权重，
            使大成交日贡献更大。官方未采用，默认 False。

    Returns dict with: profit_ratio, avg_cost, cost_90_low, cost_90_high,
                       concentration_90, cost_70_low, cost_70_high, concentration_70
    """
    # ── 健壮预处理: 过滤 NaN/0/非法交易日 ──
    rows = []
    for k in klines:
        try:
            date = str(k.get("date") or "")
            lo = float(k.get("low"))
            hi = float(k.get("high"))
            cl = float(k.get("close"))
            vol = float(k.get("volume") or 0)
            turn = float(k.get("turnover") or 0)
        except (TypeError, ValueError):
            continue
        if not (vol > 0) or not (hi > 0) or not (lo > 0) or hi < lo:
            continue
        if not (turn >= 0):  # NaN 换手率视为 0
            turn = 0.0
        rows.append((date, lo, hi, cl, vol, turn))
    if len(rows) < 10:
        return {}

    if decay_coeff is None:
        decay_coeff = _infer_decay_coeff(rows)

    p_min = min(r[1] for r in rows)
    p_max = max(r[2] for r in rows)
    if p_max <= p_min:
        return {}

    # 动态分桶: 桶宽目标 = 最高价 * 0.05%，桶数限制 150~2000
    span = p_max - p_min
    target_bucket = max(p_max * _CYQ_BUCKET_PCT, 1e-9)
    n_buckets = int(min(max(span / target_bucket, _CYQ_BUCKETS_MIN), _CYQ_BUCKETS_MAX))
    bucket_size = span / n_buckets
    if bucket_size <= 0:
        return {}

    # 桶中心价格
    centers = np.linspace(p_min + bucket_size / 2.0, p_max - bucket_size / 2.0, n_buckets)

    # ── 逐日自归一迭代（通达信标准；量能/死筹调整为可选）──
    vols = [r[4] for r in rows]
    chip = np.zeros(n_buckets, dtype=np.float64)
    for i, (date, lo, hi, cl, vol, turn) in enumerate(rows):
        weight = min(turn / 100.0 * decay_coeff, 1.0)
        if vol_weighted:
            # 相对量能 = 当日量 / 前60日均量（不含当日），裁剪防极端放量
            start = max(0, i - _CYQ_VOL_WINDOW)
            avg_vol = sum(vols[start:i]) / (i - start) if i > start else vol
            vol_ratio = vol / avg_vol if avg_vol > 0 else 1.0
            vol_ratio = min(max(vol_ratio, _CYQ_VOL_RATIO_MIN), _CYQ_VOL_RATIO_MAX)
            weight = min(weight * vol_ratio, 1.0)
        if top10_ratios:
            # 死筹调整: 名义换手率 -> 实际换手率（稳定占比>30%才启用）
            top10_r = _top10_ratio_for_date(top10_ratios, date)
            if top10_r > _CYQ_TOP10_GATE:
                weight = min(weight / (1.0 - top10_r), 1.0)

        new_chip = np.zeros(n_buckets, dtype=np.float64)

        if hi > lo:
            # 通达信三角分布: 峰值 (high+low)/2，向两端线性衰减
            pk = (hi + lo) / 2.0
            idx = np.where((centers >= lo) & (centers <= hi))[0]
            if len(idx) == 0:
                # 当日价格区间完全落在桶间缝隙（罕见）: 落入最近桶
                b = int(np.clip((pk - p_min) / bucket_size, 0, n_buckets - 1))
                new_chip[b] = 1.0
            else:
                # 三角分布: 峰值 (high+low)/2（通达信 hlavg）, 向 low/high 线性衰减
                c_sel = centers[idx]
                left = c_sel <= pk
                li = idx[left]
                ri = idx[~left]
                if len(li):
                    if pk > lo:
                        new_chip[li] = (centers[li] - lo) / (pk - lo)
                    else:
                        new_chip[li] = 1.0
                if len(ri):
                    if hi > pk:
                        new_chip[ri] = (hi - centers[ri]) / (hi - pk)
                    else:
                        new_chip[ri] = 1.0
                s = new_chip.sum()
                if s > 0:
                    new_chip /= s
        else:
            b = int(np.clip((pk - p_min) / bucket_size, 0, n_buckets - 1))
            new_chip[b] = 1.0

        chip = chip * (1.0 - weight) + new_chip * weight

    total = chip.sum()
    if total <= 0:
        return {}
    chip /= total

    # ── 衍生指标 ──
    current_price = rows[-1][3]  # 最后一根有效K线的收盘价
    profit_ratio = float(chip[centers <= current_price].sum())
    avg_cost = float((centers * chip).sum())

    cum = np.cumsum(chip)

    def _percentile_price(pct: float) -> float:
        """COST(N) 分位价: 桶内线性插值（亚桶精度）。"""
        i = int(np.searchsorted(cum, pct))
        if i <= 0:
            return float(centers[0])
        if i >= n_buckets:
            return float(centers[-1])
        c_prev = cum[i - 1]
        c_cur = cum[i]
        if c_cur <= c_prev:
            return float(centers[i])
        f = (pct - c_prev) / (c_cur - c_prev)
        return float(centers[i - 1] + f * (centers[i] - centers[i - 1]))

    cost_90_low = _percentile_price(0.05)
    cost_90_high = _percentile_price(0.95)
    cost_70_low = _percentile_price(0.15)
    cost_70_high = _percentile_price(0.85)

    concentration_90 = (cost_90_high - cost_90_low) / (cost_90_high + cost_90_low) if (cost_90_high + cost_90_low) > 0 else 0
    concentration_70 = (cost_70_high - cost_70_low) / (cost_70_high + cost_70_low) if (cost_70_high + cost_70_low) > 0 else 0

    return {
        "profit_ratio": round(profit_ratio, 4),
        "avg_cost": round(avg_cost, 4),
        "cost_90_low": round(cost_90_low, 4),
        "cost_90_high": round(cost_90_high, 4),
        "concentration_90": round(concentration_90, 4),
        "cost_70_low": round(cost_70_low, 4),
        "cost_70_high": round(cost_70_high, 4),
        "concentration_70": round(concentration_70, 4),
        "current_price": round(current_price, 4),
    }
