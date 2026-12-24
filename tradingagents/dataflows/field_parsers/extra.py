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
    if "数据完整性警告" in text:
        states.append(
            _state(
                "涨停池完整性",
                "missing",
                "涨停池接口连续返回重复/缺行异常页，去重后结果可能不完整",
                False,
            )
        )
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


def _parse_f10_metrics(text: str, status: str) -> dict[str, Any]:
    """Parse F10 metric query output including structured anomaly markers."""
    if "F10 指标查询" not in text and "异常值提示" not in text:
        return {}
    anomalies: list[dict[str, Any]] = []
    current_metric = ""
    for line in text.splitlines():
        if line.startswith("### "):
            parts = line[4:].split(" | ")
            current_metric = parts[-1].strip() if parts else ""
            continue
        for marker, severity in (("数据异常", "error"), ("数据可疑", "warning")):
            token = f"[{marker}:"
            if token not in line:
                continue
            before, _, reason = line.partition(token)
            period_match = re.match(r"^\s*-\s*([^:：]+)\s*[:：]", before)
            anomalies.append(
                {
                    "metric": current_metric,
                    "period": period_match.group(1).strip() if period_match else "",
                    "severity": severity,
                    "level": marker,
                    "reason": reason.rstrip(" ]").strip(),
                }
            )
    header = re.search(
        r"异常值提示:.*?数据异常\s*(\d+)\s*项，数据可疑\s*(\d+)\s*项",
        text,
    )
    error_count = int(header.group(1)) if header else sum(
        1 for item in anomalies if item["severity"] == "error"
    )
    warning_count = int(header.group(2)) if header else sum(
        1 for item in anomalies if item["severity"] == "warning"
    )
    failed = status == "error" or "未解析出任何指标表格" in text
    result = _result(
        source=_source_line(text) or "同花顺F10",
        as_of=_as_of_line(text),
        revision="final",
        states=[],
        failed=failed,
    )
    result.update(
        {
            "anomalies": anomalies,
            "anomaly_count": error_count,
            "suspicious_count": warning_count,
        }
    )
    return result


def _parse_company_announcements(text: str, status: str) -> dict[str, Any]:
    """Parse CNINFO announcement output and full-text extraction statuses."""
    if "巨潮公告" not in text and "巨潮资讯网" not in text:
        return {}
    failed = _is_failure(text, status) or "数据源不可用" in text
    states: list[dict[str, Any]] = []
    if failed:
        states.append(_state("公告列表", "missing", "巨潮公告源不可用", True))
        result = _result(
            source="巨潮资讯网",
            as_of=_as_of_line(text),
            revision="final",
            states=states,
            failed=True,
        )
        result.update({"body_statuses": {}, "announcement_count": 0,
                       "body_extracted_count": 0, "body_missing_count": 0})
        return result

    count_match = re.search(r"#\s*共\s*(\d+)\s*条", text)
    announcement_count = int(count_match.group(1)) if count_match else 0
    statuses: dict[str, int] = {}
    for match in re.finditer(
        r"正文提取:\s*(?:[^，\n]+，\s*\d+\s*字，\s*)?状态\s*([a-zA-Z_]+)",
        text,
    ):
        code = match.group(1).strip()
        statuses[code] = statuses.get(code, 0) + 1
    for match in re.finditer(
        r"正文提取:\s*(download_failed|parse_failed|parser_unavailable|scanned|skipped_limit|not_requested)\b",
        text,
    ):
        code = match.group(1).strip()
        # Completed lines ("状态 ok") do not match the failure-only pattern.
        if code in statuses and f"状态 {code}" in text:
            continue
        statuses[code] = statuses.get(code, 0) + 1
    missing_codes = ("download_failed", "parse_failed", "parser_unavailable", "scanned")
    missing_parts = [f"{code}={statuses[code]}" for code in missing_codes if statuses.get(code)]
    if missing_parts:
        states.append(
            _state(
                "公告正文",
                "missing",
                "公告正文未抽取（" + "，".join(missing_parts) + "）",
                retryable="download_failed" in statuses or "parse_failed" in statuses,
            )
        )
    if statuses.get("skipped_limit"):
        states.append(
            _state(
                "公告正文(策略性未提取)",
                "empty",
                f"skipped_limit={statuses['skipped_limit']}（仅自动提取前 N 条公告正文）",
                False,
            )
        )
    extracted = statuses.get("ok", 0)
    missing_count = sum(
        count for code, count in statuses.items()
        if code in ("download_failed", "parse_failed", "parser_unavailable", "scanned")
    )
    mode_match = re.search(r"#\s*正文提取:\s*(auto|always|never)", text)
    result = _result(
        source="巨潮资讯网",
        as_of=_as_of_line(text),
        revision="final",
        states=states,
        failed=False,
    )
    result.update(
        {
            "body_statuses": statuses,
            "announcement_count": announcement_count,
            "body_extracted_count": extracted,
            "body_missing_count": missing_count,
            "full_text_mode": mode_match.group(1) if mode_match else "",
        }
    )
    return result
