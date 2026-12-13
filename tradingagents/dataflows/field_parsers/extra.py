"""Quarterly, chip, limit-up and support/resistance parsers."""

from __future__ import annotations

import re
from typing import Any

from .common import *  # noqa: F401,F403


def _parse_quarterly(text: str, status: str) -> dict[str, Any]:
    if "财务综合数据" not in text and "季频数据" not in text:
        return {}
    failed = _is_failure(text, status)
    no_data = "没有已披露的财务数据" in text
    overview = dict(
        re.findall(r"^\s*最新([^:：]+)\s*[:：]\s*(.+?)\s*$", text, re.MULTILINE)
    )
    core = {
        "营收同比": "营收同比",
        "净利同比": "净利润同比",
        "扣非净利同比": "扣非净利同比",
        "ROE": "ROE",
        "毛利率": "毛利率",
        "净利率": "净利率",
        "负债率": "负债率",
    }
    states: list[dict[str, Any]] = []
    for label, key in core.items():
        if failed:
            states.append(_state(label, "missing", "季频接口返回失败", True))
            continue
        if no_data:
            states.append(
                _state(label, "missing", "分析日及之前无已披露报告期", False)
            )
            continue
        value = overview.get(key)
        if value is None:
            states.append(_state(label, "missing", "季频概览未返回该指标", True))
        elif _is_missing(value) or value.strip().upper() == "N/A":
            if label == "毛利率":
                states.append(
                    _state(
                        label,
                        "empty",
                        "毛利率为空（金融业通常不适用；非金融业需核对）",
                        False,
                    )
                )
            else:
                states.append(_state(label, "missing", "该期指标为空", True))

    if "历史分析已略去：该说明来自当前快照" in text:
        states.append(
            _state("指标变动说明", "empty", "历史分析按设计略去当前快照", False)
        )
    if "历史分析已略去：该构成是当前快照" in text:
        states.append(
            _state("资产负债构成", "empty", "历史分析按设计略去当前快照", False)
        )
    if "## 年报审计意见" not in text and not failed:
        states.append(_state("年报审计意见", "empty", "未返回审计意见数据", False))

    period_match = re.search(
        r"最新一期概览\s*\((\d{4}-\d{2}-\d{2})\)", text
    )
    return _result(
        source="同花顺F10",
        as_of=period_match.group(1) if period_match else _as_of_line(text),
        revision=_revision_line(text) or "final",
        states=states,
        failed=failed,
    )

def _parse_chip(text: str, status: str) -> dict[str, Any]:
    if "筹码分布" not in text:
        return {}
    failed = (
        _is_failure(text, status)
        or "筹码计算失败" in text
        or "K线数据不足" in text
    )
    fields = (
        "当前价",
        "获利比例",
        "平均成本",
        "90%成本区间",
        "90%集中度",
        "70%成本区间",
        "70%集中度",
        "筹码健康度",
    )
    values = dict(
        re.findall(
            r"^\s*(当前价|获利比例|平均成本|90%成本区间|90%集中度|"
            r"70%成本区间|70%集中度|筹码健康度)\s*[:：]\s*(.+?)\s*$",
            text,
            re.MULTILINE,
        )
    )
    states: list[dict[str, Any]] = []
    reason = (
        "筹码计算失败"
        if "筹码计算失败" in text
        else "历史K线不足，无法计算筹码"
        if "K线数据不足" in text
        else "筹码接口返回失败"
    )
    for field in fields:
        if failed:
            states.append(_state(field, "missing", reason, True))
            continue
        value = values.get(field)
        if value is None or _is_missing(value):
            states.append(_state(field, "missing", "筹码结果未返回该字段", True))
    return _result(
        source="东财行情(playwright) + 通达信CYQ算法",
        as_of=_as_of_line(text),
        revision="final",
        states=states,
        failed=failed,
    )

def _parse_limit_up(text: str, status: str) -> dict[str, Any]:
    if "涨停池" not in text and "连板梯队" not in text:
        return {}
    failed = _is_failure(text, status)
    states: list[dict[str, Any]] = []
    if "当日无涨停股或数据未更新" in text:
        states.append(
            _state(
                "涨停池",
                "empty",
                "当日无涨停股或数据未更新（可能是正常空结果）",
                False,
            )
        )
        return _result(
            source="东财push2ex",
            as_of=_first_date(text),
            states=states,
            failed=False,
        )
    if failed:
        states.append(_state("涨停池", "missing", "涨停池接口返回失败", True))
        return _result(
            source="东财push2ex",
            as_of=_first_date(text),
            states=states,
            failed=True,
        )

    count_match = re.search(r"共\s*(\d+)\s*只涨停", text)
    if count_match is None:
        states.append(_state("涨停家数", "missing", "未返回涨停家数", True))
    if "连板梯队:" not in text:
        states.append(_state("连板梯队", "missing", "未返回连板梯队", True))
    rows = [
        line
        for line in text.splitlines()
        if re.match(r"^\s*\d{6}\s+", line)
    ]
    if not rows:
        states.append(_state("涨停股明细", "missing", "未返回涨停股明细", True))
    elif any("N/A" in line for line in rows):
        states.append(
            _state("封板资金", "missing", "部分涨停股缺少封板资金", False)
        )
    return _result(
        source="东财push2ex",
        as_of=_first_date(text),
        revision="final",
        states=states,
        failed=failed,
    )

def _parse_levels(text: str, status: str) -> dict[str, Any]:
    if not any(
        marker in text
        for marker in ("# 支撑位/压力位", "[支撑压力]", "支撑位/压力位")
    ):
        return {}
    historical = "略去" in text and ("历史" in text or "快照" in text)
    if historical:
        states = [
            _state("支撑位", "empty", "历史分析按设计略去当前快照", False),
            _state("压力位", "empty", "历史分析按设计略去当前快照", False),
        ]
        return _result(
            source="同花顺问财",
            as_of=_as_of_line(text),
            states=states,
            failed=False,
        )

    failed = _is_failure(text, status)
    if failed:
        states = [
            _state("支撑位", "missing", "支撑压力接口返回失败", True),
            _state("压力位", "missing", "支撑压力接口返回失败", True),
        ]
        return _result(
            source="同花顺问财",
            as_of=_as_of_line(text),
            states=states,
            failed=True,
        )

    states = []
    support_match = re.search(
        r"支撑位[^:：]*[:：]\s*(.+?)\s*$", text, re.MULTILINE
    )
    resistance_match = re.search(
        r"压力位[^:：]*[:：]\s*(.+?)\s*$", text, re.MULTILINE
    )
    if "暂无支撑压力位数据" in text and not support_match and not resistance_match:
        return _result(
            source="同花顺问财",
            as_of=_as_of_line(text),
            states=[
                _state("支撑位", "empty", "问财未返回支撑压力位", True),
                _state("压力位", "empty", "问财未返回支撑压力位", True),
            ],
            failed=False,
        )
    if support_match is None or _is_missing(support_match.group(1)):
        states.append(_state("支撑位", "missing", "未返回支撑位", True))
    if resistance_match is None or _is_missing(resistance_match.group(1)):
        states.append(_state("压力位", "missing", "未返回压力位", True))
    return _result(
        source="同花顺问财",
        as_of=_as_of_line(text),
        states=states,
        failed=False,
    )
