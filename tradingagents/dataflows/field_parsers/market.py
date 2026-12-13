"""K-line and OHLCV CSV parsers."""

from __future__ import annotations

import csv
import io
import re
from typing import Any

from .common import *  # noqa: F401,F403


_KLINE_ROW_RE = re.compile(
    r"^\s+(\d{4}-\d{2}-\d{2})\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*$"
)

def _parse_kline(text: str, status: str) -> dict[str, Any]:
    if "完整K线" not in text and "K线增强" not in text:
        return {}
    failed = _is_failure(text, status)
    states: list[dict[str, Any]] = []
    rows: list[tuple[str, ...]] = []
    for line in text.splitlines():
        match = _KLINE_ROW_RE.match(line)
        if match:
            rows.append(match.groups())

    if not rows:
        reason = "K线接口未返回记录"
        if "缺少 curr_date" in text:
            reason = "调用未传 curr_date，需按分析日重试"
        elif "格式错误" in text:
            reason = "curr_date 格式错误，需按 yyyy-mm-dd 重试"
        elif "及之前没有K线数据" in text:
            reason = "分析日及之前没有K线数据（该窗口可能无交易）"
        for field in ("收盘价", "涨跌幅", "换手率", "成交量"):
            retryable = bool(failed) or "缺少 curr_date" in text
            states.append(_state(field, "missing", reason, retryable))
        return _result(
            source="东财 push2his",
            as_of=_as_of_line(text) or _first_date(text),
            states=states,
            failed=failed,
        )

    columns = ("收盘价", "涨跌幅", "换手率", "成交量")
    tencent_fallback = (
        "tencent" in text.lower()
        or "腾讯" in text
        or "源未提供" in text
    )
    for index, field in enumerate(columns, start=1):
        missing_dates = [row[0] for row in rows if _is_missing(row[index])]
        if not missing_dates:
            continue
        if len(missing_dates) == len(rows):
            if field == "换手率" and tencent_fallback:
                states.append(
                    _state(
                        field,
                        "empty",
                        "腾讯 qfq 兜底不提供换手率（源限制，非取数失败）",
                        False,
                    )
                )
            else:
                states.append(
                    _state(field, "missing", f"{len(missing_dates)} 个交易日均为空", True)
                )
        else:
            states.append(
                _state(
                    field,
                    "missing",
                    f"{len(missing_dates)} 个交易日为空"
                    f"（如 {missing_dates[0]}），可能是停牌/无成交",
                    False,
                )
            )

    if "已略去当前涨跌停价/最新价快照" in text:
        states.append(
            _state(
                "涨停价/跌停价/最新价",
                "empty",
                "历史分析按设计略去当前快照，不是取数失败",
                False,
            )
        )
    else:
        for field in ("涨停价", "跌停价"):
            if f"{field}:" not in text:
                if tencent_fallback:
                    states.append(
                        _state(
                            field,
                            "empty",
                            "腾讯 qfq 兜底不提供涨跌停价（源限制，非取数失败）",
                            False,
                        )
                    )
                else:
                    states.append(_state(field, "missing", "接口未返回该价位", True))

    return _result(
        source="东财 push2his",
        as_of=rows[-1][0],
        states=states,
        failed=failed,
    )

def _parse_stock_data(text: str, status: str) -> dict[str, Any]:
    if (
        "# Stock data for" not in text
        and "K线数据获取失败" not in text
        and "No data found for A-stock" not in text
    ):
        return {}
    failed = _is_failure(text, status)
    if failed:
        states = [
            _state(field, "missing", "K线接口返回失败或空数据", True)
            for field in ("Open", "High", "Low", "Close", "Volume")
        ]
        return _result(
            source=_source_line(text),
            as_of=_as_of_line(text),
            states=states,
            failed=True,
        )

    lines = text.splitlines()
    start = next(
        (index for index, line in enumerate(lines) if line.startswith("Date,")),
        None,
    )
    if start is None:
        return {}
    try:
        reader = list(csv.reader(io.StringIO("\n".join(lines[start:]))))
    except csv.Error:
        return {}
    header = reader[0]
    rows = [row for row in reader[1:] if row and len(row) == len(header)]
    states = []
    for field in ("Open", "High", "Low", "Close", "Volume"):
        index = header.index(field) if field in header else None
        if index is None:
            states.append(_state(field, "missing", "K线未返回该列", True))
            continue
        missing_rows = [
            row[0] for row in rows if _is_missing(row[index])
        ]
        if missing_rows and len(missing_rows) == len(rows):
            states.append(
                _state(field, "missing", f"{len(missing_rows)} 个交易日均为空", True)
            )
        elif missing_rows:
            states.append(
                _state(
                    field,
                    "missing",
                    f"{len(missing_rows)} 个交易日为空（如 {missing_rows[0]}）",
                    False,
                )
            )
    dates = [row[0] for row in rows if row and row[0]]
    source = _source_line(text)
    fallback = ""
    lowered = source.lower()
    if "fallback" in lowered:
        fallback = "mootdx 未返回，已使用新浪 HTTP 兜底"
    elif "supplement" in lowered:
        fallback = "mootdx 数据滞后，已用新浪 HTTP 补充"
    return _result(
        source=source,
        as_of=dates[-1] if dates else _as_of_line(text),
        revision="final",
        fallback=fallback,
        states=states,
    )
