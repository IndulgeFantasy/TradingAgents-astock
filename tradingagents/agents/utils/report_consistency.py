"""Deterministic cross-report source/metric consistency checks.

The LLM quality reviewer is good at spotting prose problems but its output is
free-form and cannot reliably stop conflicting claims from flowing into the
debate.  This module extracts a small set of deterministic conflicts from the
analyst reports and evidence metadata and turns them into a structured
``quality_conflicts`` list plus a concise notice for downstream nodes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from tradingagents.dataflows.evidence import classify_evidence_source
from tradingagents.dataflows.evidence_citations import citation_ids

_OFFICIAL_CLAIM_RE = re.compile(
    r"(?:官方(?:政策|原文|文件|通稿|确认|披露|来源)|确认存在|已获官方)"
)
_OFFICIAL_NEGATION_RE = re.compile(
    r"(?:未核实|未取得|未获取|未确认|未经核实|未证实|无法确认|"
    r"未获得官方|未获取官方|未取得官方|未获官方|未经官方|"
    r"仅媒体|仅有媒体|仅厂商|仅有厂商|媒体摘要|"
    r"非官方|不作为官方|不能作为官方|不构成官方|官方源不可用|数据缺失)"
)

# Metrics where competing tool/news scopes are a known source of conflicts.
@dataclass(frozen=True)
class _MetricRule:
    key: str
    label: str
    pattern: re.Pattern[str]
    integer: bool = True
    tolerance: float = 0.0
    resolution: str = ""


_METRIC_RULES: tuple[_MetricRule, ...] = (
    _MetricRule(
        "limit_up_count",
        "涨停数/涨停池",
        re.compile(
            r"(?:(?:涨停数|涨停池|涨停股数|涨停家数|全市场涨停|当日涨停)"
            r"[^0-9\n，,。；;]{0,12}(\d+)\s*(?:只|家)"
            r"(?!\s*(?:热门股|题材股))"
            r"|(\d+)\s*(?:只|家)\s*(?:涨停股|涨停家数|涨停))"
        ),
        resolution=(
            "涨停数/涨停池以 get_limit_up_pool 的“共 N 只涨停”口径为准；"
            "get_hot_stocks 的 Total N stocks 是热门股/题材股池，不得改写为涨停数"
        ),
    ),
    _MetricRule(
        "announcement_count",
        "公司公告条数",
        re.compile(
            r"(?:公司公告|巨潮公告|公告窗口内)[^\n]{0,60}?"
            r"(?:共|合计|显示)\s*\**\s*(\d+)\s*\**\s*条"
        ),
        resolution=(
            "公告条数须按同一日期窗口和 get_company_announcements 工具统计头核对；"
            "不同回溯窗口的条数必须注明各自窗口，不得混用为同一事实"
        ),
    ),
    _MetricRule(
        "pe_ttm",
        "PE(TTM)",
        re.compile(
            r"(?:PE\s*[（(]?\s*TTM[）)]?|市盈率\s*[（(]?\s*TTM[）)]?)"
            r"\s*[:：=]?\s*(\d+(?:\.\d+)?)"
            r"(?![\d.])(?!\s*(?:年|年末|年度|季|季度|月|日|Q[1-4]|H[12]))"
            r"(?!\s*[–—~-]\s*\d)",
            re.IGNORECASE,
        ),
        integer=False,
        tolerance=0.15,
        resolution=(
            "PE(TTM) 须以同一分析日、同一估值口径（未复权价格/TTM EPS）为准；"
            "不得混用静态/动态/前瞻 PE 或不同日期快照"
        ),
    ),
    _MetricRule(
        "pb",
        "PB",
        re.compile(
            r"(?:(?<![A-Za-z])(?:P/B|PB)(?![A-Za-z])|市净率)"
            r"\s*(?:[（(][^）)\n]{0,12}[）)])?\s*[:：=]?\s*(\d+(?:\.\d+)?)"
            r"(?![\d.])(?!\s*(?:年|年末|年度|季|季度|月|日|Q[1-4]|H[12]))"
            r"(?!\s*[–—~-]\s*\d)",
            re.IGNORECASE,
        ),
        integer=False,
        tolerance=0.02,
        resolution=(
            "PB 须以同一分析日未复权收盘价与最新报告期每股净资产为准；"
            "不得混用不同报告期 BPS"
        ),
    ),
)
# Backward-compatible tuple view for callers/tests that inspect patterns.
_METRIC_PATTERNS = tuple(
    (rule.key, rule.label, rule.pattern) for rule in _METRIC_RULES
)
_METRIC_RULES_BY_KEY = {rule.key: rule for rule in _METRIC_RULES}
_QUOTED_TITLE_RE = re.compile(r"《([^》]{2,80})》")


def detect_quality_conflicts(
    reports: dict[str, str],
    evidence_records: Iterable[dict[str, Any]],
    analyst_names: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return deterministic cross-report conflicts with suggested resolutions."""
    names = analyst_names or {}
    records_by_id: dict[str, dict[str, Any]] = {}
    for record in evidence_records or []:
        if not isinstance(record, dict):
            continue
        record_id = str(record.get("id") or "").lower()
        if record_id:
            records_by_id[record_id] = record

    conflicts: list[dict[str, Any]] = []

    primary_records = [
        (record_id, record)
        for record_id, record in records_by_id.items()
        if classify_evidence_source(record) == "primary_verified"
    ]

    # 1) A report must not call a claim "official" when all of its cited
    # evidence is media/secondary/unknown.  Conversely, if another report in
    # the same run has primary evidence covering a quoted policy title, a
    # report must not claim the official source is unverified/absent.
    seen_source_claims: set[tuple[str, str]] = set()
    for analyst_type, report in (reports or {}).items():
        text = str(report or "")
        if not text:
            continue
        analyst_name = names.get(analyst_type, analyst_type)
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            ids = citation_ids(line)
            if not ids:
                continue
            tiers = [
                classify_evidence_source(records_by_id[item])
                for item in ids
                if item in records_by_id
            ]
            snippet = re.sub(r"\s+", " ", line)[:220]
            if _OFFICIAL_NEGATION_RE.search(line):
                # If a primary official record covers the quoted title,
                # "official source unavailable/unverified" contradicts the
                # evidence ledger (another report already has the official
                # document).
                titles = [
                    title.strip()
                    for title in _QUOTED_TITLE_RE.findall(line)
                    if title.strip()
                ]
                if titles and "primary_verified" not in tiers:
                    matched_ids = []
                    for record_id, record in primary_records:
                        content = str(record.get("content") or "")
                        preview = str(record.get("preview") or "")
                        haystack = content + "\n" + preview
                        if any(title in haystack for title in titles):
                            matched_ids.append(record_id)
                    if matched_ids:
                        key = (analyst_type, snippet[:80])
                        if key not in seen_source_claims:
                            seen_source_claims.add(key)
                            conflicts.append(
                                {
                                    "kind": "source_claim",
                                    "severity": "warning",
                                    "topic": snippet[:120],
                                    "metric": "",
                                    "reports": [analyst_name],
                                    "claims": [
                                        {
                                            "analyst": analyst_name,
                                            "text": snippet,
                                        }
                                    ],
                                    "evidence_ids": ids,
                                    "primary_evidence_ids": matched_ids,
                                    "evidence_tiers": sorted(set(tiers)),
                                    "resolution": (
                                        "同一次分析中已有官方一手证据 "
                                        + ", ".join(
                                            f"[{item}]" for item in matched_ids
                                        )
                                        + " 覆盖该政策标题；不得称官方原文/依据未核实或不存在，"
                                        "应统一核对并引用该官方一手证据。"
                                    ),
                                }
                            )
                continue
            if not _OFFICIAL_CLAIM_RE.search(line):
                continue
            if not tiers or "primary_verified" in tiers:
                continue
            key = (analyst_type, snippet[:80])
            if key in seen_source_claims:
                continue
            seen_source_claims.add(key)
            conflicts.append(
                {
                    "kind": "source_claim",
                    "severity": "warning",
                    "topic": snippet[:120],
                    "metric": "",
                    "reports": [analyst_name],
                    "claims": [
                        {
                            "analyst": analyst_name,
                            "text": snippet,
                        }
                    ],
                    "evidence_ids": ids,
                    "evidence_tiers": sorted(set(tiers)),
                    "resolution": (
                        "引用证据不包含官方一手已验证来源"
                        f"（{'、'.join(sorted(set(tiers)))}），"
                        "不得表述为官方确认；应改为“媒体线索/官方原文未核实”。"
                    ),
                }
            )

    # 2) Same metric with conflicting numbers inside one report or across
    # reports.  A report citing two different "涨停数/涨停池" values is a
    # classic mixed-scope conflict; valuation multiples use a small tolerance
    # so ordinary rounding (PB 0.75 vs 0.752) is not flagged.
    for rule in _METRIC_RULES:
        claims: list[dict[str, Any]] = []
        seen_claims: set[tuple[str, Any, str]] = set()
        for analyst_type, report in (reports or {}).items():
            text = str(report or "")
            if not text:
                continue
            analyst_name = names.get(analyst_type, analyst_type)
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                for match in rule.pattern.finditer(line):
                    if _is_peer_metric_context(line, match, rule):
                        continue
                    value = _metric_value_from_match(match, rule)
                    if value is None:
                        continue
                    snippet = re.sub(r"\s+", " ", line)[:220]
                    key = (analyst_type, value, snippet[:80])
                    if key in seen_claims:
                        continue
                    seen_claims.add(key)
                    claims.append(
                        {
                            "analyst": analyst_name,
                            "value": value,
                            "text": snippet,
                        }
                    )
        values = sorted({item["value"] for item in claims})
        if len(values) <= 1:
            continue
        if max(values) - min(values) <= rule.tolerance + 1e-9:
            continue
        conflicts.append(
            {
                "kind": "metric_conflict",
                "severity": "warning",
                "topic": rule.label,
                "metric": rule.key,
                "reports": sorted({item["analyst"] for item in claims}),
                "claims": claims[:12],
                "evidence_ids": [],
                "values": values,
                "resolution": (
                    f"同一指标出现多个数值 {values}；须按权威工具口径统一"
                    f"（{rule.resolution}），未统一前不得作为确定事实引用。"
                ),
            }
        )

    return conflicts


def format_quality_conflicts(conflicts: Iterable[dict[str, Any]] | None) -> str:
    """Render a compact, authoritative conflict notice for prompts."""
    items = [item for item in (conflicts or []) if isinstance(item, dict)]
    if not items:
        return ""
    lines = [
        "### 跨报告一致性检查（裁决优先）",
        "以下冲突项的决议优先于分析师原文；下游辩论与最终决策必须遵守，"
        "不得直接引用已冲突且未核实的数值或来源结论。",
    ]
    for item in items[:10]:
        kind = str(item.get("kind") or "conflict")
        topic = str(item.get("topic") or item.get("metric") or "")
        reports = "、".join(str(x) for x in item.get("reports") or [])
        resolution = str(item.get("resolution") or "")
        if kind == "metric_conflict":
            values = item.get("values") or []
            metric_key = str(item.get("metric") or "").strip()
            topic_label = (
                f"{topic}（metric={metric_key}）" if metric_key else topic
            )
            lines.append(
                f"- [{kind}] {topic_label}"
                + (f"（涉及：{reports}）" if reports else "")
                + f"：出现数值 {values}。裁决：{resolution}"
            )
        else:
            ids = ", ".join(f"[{x}]" for x in item.get("evidence_ids") or [])
            lines.append(
                f"- [{kind}] {topic}"
                + (f"（涉及：{reports}；证据：{ids}）" if reports or ids else "")
                + f" 裁决：{resolution}"
            )
    return "\n".join(lines)


_RESOLUTION_CUES = (
    "裁决",
    "口径",
    "冲突",
    "不一致",
    "存在分歧",
    "未统一",
    "统一为",
    "已统一",
    "为准",
    "以...为准",
)


_VALUATION_NOISE_RE = re.compile(
    r"(?:"
    r"行业|同业|同行|可比|中位|分位|排名|平均|对手|竞品|龙头|板块|"
    r"历史|估值变化|变化趋势|趋势|→|->|年末|年初|"
    r"合理区间|目标价|目标\s*(?:PE|PB)|对应\s*(?:PB|PE)|估值区间|区间|"
    r"情景|假设|敏感性|中枢|上行空间|下行空间|"
    r"若(?!干)|如果|倘若|假如|一旦|只有|仅在|除非|阈值"
    r")"
)


def _is_peer_metric_context(line: str, match: re.Match[str], rule: _MetricRule) -> bool:
    """Exclude non-current-company valuation values from PE/PB conflict checks.

    The same line can mention peer companies, historical valuation trends, or
    target/valuation-range assumptions.  Examples from real reports:

    * ``同日同业：中国移动 PE 17.54 / PB 1.61，中国电信 PE 22.29 / PB 1.37``
    * ``历史估值变化：PE(TTM) 2025年末20.85→...；PB 1.02→0.83→0.99``
    * ``合理区间 6.5–8.0 元（对应 PB 1.76–2.16x）``

    A line-level noise cue or multiple matches of the same multiple is treated
    as a comparison/valuation-analysis line and excluded.  Missing a conflict
    is safer than emitting a false warning that contaminates downstream nodes.
    """
    if rule.key not in {"pe_ttm", "pb"}:
        return False
    if _VALUATION_NOISE_RE.search(line):
        return True
    return len(rule.pattern.findall(line)) > 1


def _metric_value_from_match(
    match: re.Match[str], rule: _MetricRule
) -> int | float | None:
    raw_number = None
    if match.lastindex:
        for group_index in range(1, match.lastindex + 1):
            candidate = match.group(group_index)
            if candidate:
                raw_number = candidate
                break
    if raw_number is None:
        return None
    try:
        if rule.integer:
            return int(raw_number)
        return round(float(raw_number), 4)
    except (TypeError, ValueError):
        return None


def _extract_rule_values(text: str, rule: _MetricRule) -> set[int | float]:
    values: set[int | float] = set()
    for match in rule.pattern.finditer(text):
        value = _metric_value_from_match(match, rule)
        if value is not None:
            values.add(value)
    return values


def _metric_value_matches(
    value: int | float, targets: set[int | float], tolerance: float
) -> bool:
    return any(abs(float(value) - float(target)) <= tolerance + 1e-9 for target in targets)


def scan_final_decision_conflicts(
    final_decision: str, conflicts: Iterable[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Find unresolved conflict statements still present in the final decision.

    This is deliberately conservative: it only flags wording that repeats the
    conflicting metric values or official-source claim without an explicit
    resolution cue (口径/裁决/为准/...).  The caller appends a warning instead
    of rewriting the model's text.
    """
    text = str(final_decision or "")
    if not text:
        return []
    issues: list[dict[str, Any]] = []
    rules = _METRIC_RULES_BY_KEY
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    for item in conflicts or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        topic = str(item.get("topic") or item.get("metric") or "")
        if kind == "metric_conflict":
            metric_key = str(item.get("metric") or "")
            rule = rules.get(metric_key)
            if rule is None:
                continue
            raw_values: list[int | float] = []
            for value in item.get("values") or []:
                try:
                    raw_values.append(
                        int(value) if rule.integer else round(float(value), 4)
                    )
                except (TypeError, ValueError):
                    continue
            conflict_values = set(raw_values)
            matched_lines: list[str] = []
            matched_values: set[int | float] = set()
            for line in lines:
                found: set[int | float] = set()
                for match in rule.pattern.finditer(line):
                    if _is_peer_metric_context(line, match, rule):
                        continue
                    value = _metric_value_from_match(match, rule)
                    if value is not None:
                        found.add(value)
                hits = {
                    value
                    for value in found
                    if _metric_value_matches(value, conflict_values, rule.tolerance)
                }
                if not hits:
                    continue
                if any(cue in line for cue in _RESOLUTION_CUES):
                    continue
                matched_lines.append(re.sub(r"\s+", " ", line)[:220])
                matched_values.update(hits)
            if matched_lines:
                issues.append(
                    {
                        "kind": kind,
                        "topic": topic,
                        "detail": (
                            f"最终决策仍直接使用冲突口径数值 {sorted(matched_values)}，"
                            "未说明统一口径或裁决依据"
                        ),
                        "matched": matched_lines[:3],
                    }
                )
        elif kind == "source_claim":
            claims = item.get("claims") or []
            original = " ".join(
                str(claim.get("text") or "")
                for claim in claims
                if isinstance(claim, dict)
            ) or topic
            titles = [
                title.strip()
                for title in _QUOTED_TITLE_RE.findall(original)
                if title.strip()
            ]
            if not titles:
                continue
            has_primary = bool(item.get("primary_evidence_ids"))
            matched_lines = []
            for line in lines:
                if not any(title in line for title in titles):
                    continue
                if has_primary:
                    if _OFFICIAL_NEGATION_RE.search(line):
                        matched_lines.append(re.sub(r"\s+", " ", line)[:220])
                else:
                    if _OFFICIAL_CLAIM_RE.search(line) and not _OFFICIAL_NEGATION_RE.search(line):
                        matched_lines.append(re.sub(r"\s+", " ", line)[:220])
            if matched_lines:
                detail = (
                    "最终决策仍称已有官方一手证据覆盖的政策“未核实/未取得”，"
                    "与证据台账冲突"
                    if has_primary
                    else "最终决策仍把仅有媒体线索的政策称为“官方确认”，"
                    "证据台账不含官方一手来源"
                )
                issues.append(
                    {
                        "kind": kind,
                        "topic": topic,
                        "detail": detail,
                        "matched": matched_lines[:3],
                    }
                )
    return issues


def append_residual_conflict_warning(
    final_decision: str, conflicts: Iterable[dict[str, Any]] | None
) -> str:
    """Append an audit warning when the final decision still has conflicts."""
    text = str(final_decision or "")
    marker = "跨报告一致性残留告警"
    if not text or marker in text:
        return text
    issues = scan_final_decision_conflicts(text, conflicts)
    if not issues:
        return text
    warning = [
        f"\n\n> ⚠️ {marker}（自动扫描，未改写模型正文）："
        "最终决策仍出现与质量门控裁决不一致的表述，下游与存档应以裁决为准。"
    ]
    for issue in issues[:5]:
        matched = "；".join(issue.get("matched") or [])
        warning.append(
            f"> - [{issue['kind']}] {issue['topic']}: {issue['detail']}"
            + (f"（原文片段：{matched}）" if matched else "")
        )
    return text.rstrip() + "\n".join(warning)
