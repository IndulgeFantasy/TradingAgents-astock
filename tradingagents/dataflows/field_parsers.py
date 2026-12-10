"""Tool-specific field parsers for the five core A-share data tools.

The generic parser in :mod:`tradingagents.dataflows.evidence` handles Markdown
tables and ``字段: --`` lines.  The five tools below have their own output
shapes (fixed-width K-line tables, CSV statements, sectioned text), so a
generic regex either misses empty values or reports the wrong reason.

Each parser returns the same small contract::

    {
        "source": str,
        "as_of": str,
        "revision": "final" | "provisional" | None,
        "fallback": str,
        "field_states": [
            {"field": str, "state": "missing" | "empty",
             "reason": str, "retryable": bool},
        ],
        "missing_items": [str],   # only state == "missing"
        "failed": bool,
    }

``state="empty"`` means the source answered and the absence is expected (no
dragon-tiger appearance, no lockup in the window, historical snapshot omitted
by design).  ``state="missing"`` means a field that should have a value is
absent.  Only the latter creates a retryable missing-data task.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

_MISSING_VALUES = {
    "",
    "--",
    "-",
    "—",
    "–",
    "n/a",
    "na",
    "none",
    "null",
    "nan",
    "暂无",
    "缺失",
    "未披露",
    "无数据",
}

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_KLINE_ROW_RE = re.compile(
    r"^\s+(\d{4}-\d{2}-\d{2})\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*$"
)

_STATEMENT_LABELS = {
    "get_balance_sheet": ("资产负债表", "Balance Sheet"),
    "get_cashflow": ("现金流量表", "Cash Flow"),
    "get_income_statement": ("利润表", "Income Statement"),
}

# Core line items that should exist in almost every A-share statement.  Keep
# this list short: banks/insurers legitimately lack inventory or cost lines,
# and a noisy "missing" task is worse than a slightly less complete checklist.
_STATEMENT_REQUIRED = {
    "get_balance_sheet": ("资产总计", "负债合计", "所有者权益", "货币资金"),
    "get_cashflow": (
        "经营活动产生的现金流量净额",
        "现金及现金等价物净增加额",
    ),
    "get_income_statement": ("营业收入", "净利润", "归属于母公司所有者的净利润"),
}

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


def _is_missing(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return text in _MISSING_VALUES


def _state(
    field: str,
    state: str,
    reason: str,
    retryable: bool,
) -> dict[str, Any]:
    return {
        "field": field,
        "state": state,
        "reason": reason,
        "retryable": bool(retryable),
    }


def _result(
    *,
    source: str = "",
    as_of: str = "",
    revision: str | None = None,
    fallback: str = "",
    states: list[dict[str, Any]] | None = None,
    failed: bool = False,
) -> dict[str, Any]:
    states = states or []
    return {
        "source": source,
        "as_of": as_of,
        "revision": revision,
        "fallback": fallback,
        "field_states": states,
        "missing_items": [
            state["field"] for state in states if state.get("state") == "missing"
        ],
        "failed": failed,
    }


def _first_date(text: str) -> str:
    match = _DATE_RE.search(text)
    return match.group(1) if match else ""


def _source_line(text: str) -> str:
    match = re.search(
        r"(?:数据源|来源|source)\s*[:：]\s*([^\n\r]{1,200})",
        text,
        re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""


def _as_of_line(text: str) -> str:
    patterns = (
        r"(?:数据日期|分析日|截至|报告期|as\s+of)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})",
        r"(?:Data retrieved on|Retrieved)\s*[:：]\s*(\d{4}-\d{2}-\d{2})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return ""


def _revision_line(text: str) -> str | None:
    lowered = text.lower()
    if any(word in text for word in ("业绩快报", "业绩预告", "预估", "预披露")):
        return "provisional"
    if "preliminary" in lowered or "provisional" in lowered:
        return "provisional"
    if "最终" in text or re.search(r"\bfinal\b", lowered):
        return "final"
    return None


def _is_failure(text: str, status: str) -> bool:
    if status == "error":
        return True
    return bool(
        re.search(
            r"(查询失败|获取异常|获取失败|接口返回失败|数据源不可用|"
            r"Error (?:retrieving|fetching)|No .+? data found)",
            text,
            re.IGNORECASE,
        )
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
    for index, field in enumerate(columns, start=1):
        missing_dates = [row[0] for row in rows if _is_missing(row[index])]
        if not missing_dates:
            continue
        if len(missing_dates) == len(rows):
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
                states.append(_state(field, "missing", "接口未返回该价位", True))

    return _result(
        source="东财 push2his",
        as_of=rows[-1][0],
        states=states,
        failed=failed,
    )


def _statement_required(tool_name: str) -> tuple[str, ...]:
    return _STATEMENT_REQUIRED.get(tool_name, ())


def _parse_sina_statement(tool_name: str, text: str) -> dict[str, Any]:
    header_line = next(
        (line for line in text.splitlines() if line.startswith("报告期,")),
        "",
    )
    if not header_line:
        return {}
    lines = text.splitlines()
    start = lines.index(header_line)
    try:
        reader = list(csv.reader(io.StringIO("\n".join(lines[start:]))))
    except csv.Error:
        return {}

    header = reader[0]
    rows = [row for row in reader[1:] if row and len(row) == len(header)]
    periods = [str(row[0]).strip()[:10] for row in rows if row and row[0].strip()]
    states: list[dict[str, Any]] = []
    for required in _statement_required(tool_name):
        indexes = [
            index
            for index, column in enumerate(header)
            if index > 0 and required in str(column)
        ]
        if not indexes:
            states.append(
                _state(required, "missing", "报表未返回该科目", True)
            )
            continue
        values = [
            row[index]
            for row in rows
            for index in indexes
            if index < len(row)
        ]
        if not values or all(_is_missing(value) for value in values):
            states.append(
                _state(required, "missing", "各报告期该科目均为空", True)
            )

    return _result(
        source="新浪财经",
        as_of=max(periods) if periods else _as_of_line(text),
        revision=_revision_line(text) or "final",
        states=states,
    )


def _parse_playwright_statement(tool_name: str, text: str) -> dict[str, Any]:
    period_match = re.search(r"报告期\s*[:：]\s*(.+)", text)
    periods = []
    if period_match:
        periods = _DATE_RE.findall(period_match.group(1))
    states: list[dict[str, Any]] = []
    for required in _statement_required(tool_name):
        line = next(
            (
                item
                for item in text.splitlines()
                if ":" in item and required in item.split(":", 1)[0]
            ),
            "",
        )
        if not line:
            states.append(_state(required, "missing", "报表未返回该科目", True))
            continue
        values = [value.strip() for value in line.split(":", 1)[1].split(",")]
        if all(_is_missing(value) for value in values):
            states.append(_state(required, "missing", "各报告期该科目均为空", True))

    fallback = ""
    source = "同花顺F10"
    if "playwright fallback" in text:
        fallback = "新浪财经未返回，已使用同花顺F10 兜底"
    return _result(
        source=source,
        as_of=max(periods) if periods else _as_of_line(text),
        revision=_revision_line(text) or "final",
        fallback=fallback,
        states=states,
    )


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


def _parse_statement(tool_name: str, text: str, status: str) -> dict[str, Any]:
    labels = _STATEMENT_LABELS.get(tool_name)
    if labels is None:
        return {}
    if "A-stock" not in text:
        return {}
    if not any(label in text for label in labels):
        return {}
    if _is_failure(text, status):
        states = [
            _state(field, "missing", "财报接口返回失败或空数据", True)
            for field in _statement_required(tool_name)
        ]
        return _result(
            source=_source_line(text),
            as_of=_as_of_line(text),
            states=states,
            failed=True,
        )
    parsed = _parse_sina_statement(tool_name, text)
    if parsed:
        return parsed
    return _parse_playwright_statement(tool_name, text)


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


def parse_tool_fields(
    tool_name: str,
    text: Any,
    *,
    status: str = "success",
) -> dict[str, Any]:
    """Return tool-specific metadata, or ``{}`` for tools without a parser."""
    content = "" if text is None else str(text)
    if not content.strip():
        return {}

    if tool_name == "get_stock_kline_full":
        return _parse_kline(content, status)
    if tool_name == "get_stock_data":
        return _parse_stock_data(content, status)
    if tool_name == "get_financial_quarterly":
        return _parse_quarterly(content, status)
    if tool_name == "get_chip_distribution":
        return _parse_chip(content, status)
    if tool_name == "get_limit_up_pool":
        return _parse_limit_up(content, status)
    if tool_name == "get_stock_levels":
        return _parse_levels(content, status)
    if tool_name in _STATEMENT_LABELS:
        return _parse_statement(tool_name, content, status)
    if tool_name == "get_fund_flow":
        return _parse_fund_flow(content, status)
    if tool_name == "get_dragon_tiger_board":
        return _parse_dragon_tiger(content, status)
    if tool_name == "get_lockup_expiry":
        return _parse_lockup(content, status)
    return {}
