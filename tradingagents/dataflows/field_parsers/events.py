"""Dragon-tiger board and lockup-expiry parsers."""

from __future__ import annotations

import re
from typing import Any

from .common import *  # noqa: F401,F403


def _parse_dragon_tiger(text: str, status: str) -> dict[str, Any]:
    if "龙虎榜数据" not in text:
        return {}
    states: list[dict[str, Any]] = []
    failed = False
    if "龙虎榜列表查询失败" in text or _is_failure(text, status):
        failed = True
        states.append(
            _state("龙虎榜上榜记录", "missing", "龙虎榜列表接口返回失败", True)
        )
    elif "未上龙虎榜" in text:
        lookback = re.search(r"近(\d+)日未上龙虎榜", text)
        window = lookback.group(1) if lookback else "该窗口"
        states.append(
            _state(
                "龙虎榜上榜记录",
                "empty",
                f"近{window}日未上龙虎榜（正常空结果；更早记录需扩大 look_back_days）",
                False,
            )
        )
    elif "## 上榜记录" not in text:
        states.append(_state("龙虎榜上榜记录", "missing", "接口未返回上榜记录", True))

    has_record = "## 上榜记录" in text
    if not has_record:
        for field in ("买入席位", "卖出席位"):
            states.append(
                _state(field, "empty", "无上榜记录，因此没有席位明细", False)
            )
    else:
        for field in ("买入席位", "卖出席位"):
            if f"### {field}" not in text:
                states.append(
                    _state(field, "missing", "已上榜但接口未返回该侧席位", True)
                )

    if "## 机构动向" not in text:
        states.append(
            _state("机构动向", "empty", "无机构专用席位或接口未返回", False)
        )

    as_of = ""
    record_section = text.split("## 上榜记录", 1)[-1]
    match = _DATE_RE.search(record_section)
    if match:
        as_of = match.group(1)
    return _result(
        source="东财 datacenter",
        as_of=as_of or _first_date(text),
        states=states,
        failed=failed,
    )

def _parse_lockup(text: str, status: str) -> dict[str, Any]:
    if "限售解禁日历" not in text:
        return {}
    states: list[dict[str, Any]] = []
    failed = _is_failure(text, status)

    if "个股解禁查询失败" in text:
        failed = True
        states.append(
            _state("历史解禁记录", "missing", "个股解禁接口返回失败", True)
        )
    elif "无历史解禁记录" in text:
        states.append(
            _state("历史解禁记录", "empty", "该股票没有历史解禁记录", False)
        )
    elif "## 个股解禁记录" not in text:
        states.append(_state("历史解禁记录", "missing", "接口未返回历史解禁记录", True))

    if "解禁日历查询失败" in text:
        failed = True
        states.append(_state("未来待解禁", "missing", "解禁日历接口返回失败", True))
    elif re.search(r"未来 \d+ 天无待解禁", text):
        window = re.search(r"未来 (\d+) 天无待解禁", text)
        states.append(
            _state(
                "未来待解禁",
                "empty",
                f"未来 {window.group(1)} 天无待解禁（正常空结果）",
                False,
            )
        )
    elif "## 未来" not in text:
        states.append(_state("未来待解禁", "missing", "接口未返回未来解禁计划", True))

    empty_ratio = False
    for line in text.splitlines():
        if "解禁时间" in line and "占比" in line:
            continue
        if "占比" in line:
            value = line.rsplit("占比", 1)[-1].strip()
            if _is_missing(value):
                empty_ratio = True
                break
        elif line.count("|") >= 3 and "解禁时间" not in line:
            value = line.rsplit("|", 1)[-1].strip()
            if _is_missing(value):
                empty_ratio = True
                break
    if empty_ratio:
        states.append(
            _state("解禁占比", "missing", "解禁记录缺少占比字段", True)
        )

    as_of = _as_of_line(text) or _first_date(text)
    return _result(
        source="东财 datacenter",
        as_of=as_of,
        states=states,
        failed=failed,
    )
