"""Individual-stock fund flow parser."""

from __future__ import annotations

import re
from typing import Any

from .common import *  # noqa: F401,F403


_FUND_FLOW_REALTIME_FIELDS = (
    "主力净流入(实时)",
    "大单净流入(实时)",
    "超大单净流入(实时)",
)

_FUND_FLOW_DAILY_FIELDS = (
    "主力净流入(日级)",
    "大单净流入(日级)",
    "中单净流入(日级)",
    "小单净流入(日级)",
    "超大单净流入(日级)",
)

def _parse_fund_flow(text: str, status: str) -> dict[str, Any]:
    if "Fund Flow for" not in text and "Historical Daily Fund Flow" not in text:
        return {}
    states: list[dict[str, Any]] = []
    failed = _is_failure(text, status)

    if failed and "No realtime fund flow" not in text:
        reason_match = re.search(r"Error fetching fund flow[^\n]*", text)
        reason = reason_match.group(0) if reason_match else "资金流接口返回失败"
        for field in _FUND_FLOW_REALTIME_FIELDS + _FUND_FLOW_DAILY_FIELDS:
            states.append(_state(field, "missing", reason, True))
        return _result(
            source="东财 push2",
            as_of=_as_of_line(text),
            states=states,
            failed=True,
        )

    if "已略去实时分钟资金流" in text:
        for field in _FUND_FLOW_REALTIME_FIELDS:
            states.append(
                _state(
                    field,
                    "empty",
                    "历史分析按设计略去实时分钟资金流，不是取数失败",
                    False,
                )
            )
    elif "No realtime fund flow" in text:
        for field in _FUND_FLOW_REALTIME_FIELDS:
            states.append(
                _state(
                    field,
                    "empty",
                    "非交易时段或休市，无实时分钟资金流；交易时段可重试",
                    True,
                )
            )
    elif "## Realtime Minute Flow" not in text:
        for field in _FUND_FLOW_REALTIME_FIELDS:
            states.append(_state(field, "missing", "接口未返回实时资金流", True))

    history_rows = re.findall(
        r"^\s+(\d{4}-\d{2}-\d{2})\s+\|", text, re.MULTILINE
    )
    if history_rows:
        pass
    elif "未能取到" in text:
        reason_match = re.search(r"（([^）]*未能取到[^）]*)）", text)
        reason = (
            reason_match.group(1)
            if reason_match
            else "历史资金流超出接口可回溯范围"
        )
        for field in _FUND_FLOW_DAILY_FIELDS:
            states.append(_state(field, "missing", reason, False))
    else:
        for field in _FUND_FLOW_DAILY_FIELDS:
            states.append(_state(field, "missing", "接口未返回历史日级资金流", True))

    revision = "final" if history_rows else (
        "provisional" if "## Realtime Minute Flow" in text else None
    )
    return _result(
        source="东财 push2",
        as_of=history_rows[-1] if history_rows else (_as_of_line(text) or _first_date(text)),
        revision=revision,
        states=states,
        failed=failed,
    )
