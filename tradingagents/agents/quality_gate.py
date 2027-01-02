import json
import re
from typing import Annotated

from tradingagents.analysis_stages import ANALYST_STAGES
from tradingagents.agents.utils.analyst_summary import (
    audit_summary_evidence,
    parse_analyst_summary,
)
from tradingagents.agents.utils.report_consistency import (
    detect_quality_conflicts,
    format_quality_conflicts,
)
from tradingagents.utils.prompt_safety import detect_injection, safety_instruction
from tradingagents.dataflows.data_quality import FAILURE_MARKERS
from tradingagents.dataflows.evidence import (
    audit_report_citations,
    audit_report_counts,
    citation_summary,
    classify_evidence_source,
    evidence_sources,
    evidence_tool_counts,
    get_evidence,
    source_level_summary,
    source_line,
)

REPORT_FIELDS = {s["id"]: s["report_key"] for s in ANALYST_STAGES}

ANALYST_NAMES = {s["id"]: s["quality_label"] for s in ANALYST_STAGES}

MIN_REPORT_LENGTH = 200


def _extract_llm_conflict_resolutions(review_text: str) -> list[dict]:
    """Read the optional fenced JSON conflict-resolution block from LLM review."""
    text = str(review_text or "")
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    for raw in reversed(blocks):
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        items = payload.get("conflict_resolutions")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _merge_llm_conflict_resolutions(
    conflicts: list[dict], review_text: str
) -> list[dict]:
    """Attach optional structured LLM resolutions without dropping deterministic ones."""
    items = _extract_llm_conflict_resolutions(review_text)
    if not conflicts or not items:
        return conflicts
    merged = [dict(item) for item in conflicts]
    used: set[int] = set()
    for resolution in items:
        target: int | None = None
        metric = str(resolution.get("metric") or "").strip()
        topic = str(resolution.get("topic") or "").strip()
        index_value = resolution.get("index")
        if isinstance(index_value, int) and 1 <= index_value <= len(merged):
            candidate = index_value - 1
            if candidate not in used:
                target = candidate
        if target is None and metric:
            for index, item in enumerate(merged):
                if index in used:
                    continue
                if str(item.get("metric") or "").strip() == metric:
                    target = index
                    break
        if target is None and topic:
            for index, item in enumerate(merged):
                if index in used:
                    continue
                existing_topic = str(item.get("topic") or "")
                if topic == existing_topic or topic in existing_topic or existing_topic in topic:
                    target = index
                    break
        if target is None:
            continue
        decision = str(
            resolution.get("resolution") or resolution.get("decision") or ""
        ).strip()
        if not decision:
            continue
        used.add(target)
        decision = decision[:500]
        merged[target]["llm_resolution"] = decision
        base = str(merged[target].get("resolution") or "").strip()
        merged[target]["resolution"] = (
            f"{base} LLM复审裁决补充：{decision}" if base else decision
        )
        evidence_ids = resolution.get("evidence_ids")
        if isinstance(evidence_ids, list):
            merged[target]["llm_evidence_ids"] = [
                str(item) for item in evidence_ids[:10] if str(item).strip()
            ]
    return merged


def _hard_check_report(analyst_type: str, report: str) -> tuple:
    """Run hard checks on a single report. Returns (grade, detail)."""
    if not report or not report.strip():
        return ("F", "报告为空")

    length = len(report.strip())
    if length < MIN_REPORT_LENGTH:
        return ("D", f"报告过短 ({length} chars < {MIN_REPORT_LENGTH})")

    failure_count = sum(1 for m in FAILURE_MARKERS if m in report)
    stripped = report
    for m in FAILURE_MARKERS:
        stripped = stripped.replace(m, "")
    if failure_count > 0 and len(stripped.strip()) < MIN_REPORT_LENGTH:
        return ("D", f"报告主要由失败信息构成 ({failure_count} 处)")

    has_table = "|" in report and "---" in report
    missing_count = report.count("[数据缺失")

    issues = []
    if not has_table:
        issues.append("缺少汇总表格")
    if missing_count > 0:
        issues.append(f"{missing_count} 处数据缺失")

    if missing_count >= 3:
        return ("C", "；".join(issues))
    if not has_table or missing_count > 0:
        return ("B", "；".join(issues) if issues else "基本合格")

    return ("A", f"完整 ({length} chars)")


def _build_review_prompt(
    reports: dict,
    trade_date: str,
    ticker: str,
    run_id: str = "",
    conflicts: list[dict] | None = None,
    selected_analysts: list[str] | None = None,
) -> str:
    """Build the LLM review prompt."""
    selected_set = set(selected_analysts or REPORT_FIELDS.keys())
    active_types = [item for item in REPORT_FIELDS if item in selected_set]
    report_sections = []
    for analyst_type in active_types:
        field = REPORT_FIELDS[analyst_type]
        name = ANALYST_NAMES[analyst_type]
        content = reports.get(field, "（未运行）")
        if not content:
            content = "（报告为空）"
        if len(content) > 15000:
            head = content[:9000]
            tail = content[-5000:]
            content = f"{head}\n\n...[中略 {len(content) - 14000} 字符]...\n\n{tail}"
        report_sections.append(f"### {name} ({analyst_type})\n{content}")

    table_rows = []
    for index, analyst_type in enumerate(active_types):
        name = ANALYST_NAMES[analyst_type]
        if index == 0:
            table_rows.append(
                f'| {name} | A/B/C/D/F | 是否匹配交易日 | '
                '逐项列出具体缺失数据（如"筹码分布"、"MACD"、"龙虎榜席位"），'
                '无缺失填"无" | 简要说明 |'
            )
        else:
            table_rows.append(f"| {name} | ... | ... | ... | ... |")
    table_text = "\n".join(table_rows)

    all_reports = "\n\n".join(report_sections)
    evidence_records = get_evidence(ticker, trade_date, run_id)
    # Include the whole evidence ledger, not only its first 40 entries:
    # reports routinely cite e41+ and the reviewer must be able to verify them.
    sources = evidence_sources(evidence_records)
    source_text = "\n".join(source_line(source) for source in sources) or "（本次没有记录证据）"
    count_rows = evidence_tool_counts(evidence_records)
    count_text = "\n".join(
        f"- [{row['id']}] {row['tool']}: 工具返回条数 "
        + " / ".join(str(value) for value in row["counts"])
        + " 条"
        for row in count_rows
    ) or "（工具未给出条数统计头）"
    conflict_text = format_quality_conflicts(conflicts)
    conflict_block = (
        "\n---\n\n确定性跨报告冲突（系统已检出；请核对证据并在 JSON 裁决中使用对应 metric）：\n"
        + conflict_text
        + "\n"
        if conflict_text
        else ""
    )

    return f"""你是数据质量审核员。以下是 {len(active_types)} 位分析师对 {ticker} 在 {trade_date} 的研究报告。请逐一审核。

{all_reports}

---

可引用证据（报告中的 [eN] 应来自这里）：
{source_text}

---

工具返回条数统计头（报告中的新闻/公告/政策/研报条数必须与此一致；不一致要在备注中指出）：
{count_text}
{conflict_block}
---

请按以下格式输出审核结果（不要输出其他内容）：

## 数据质量审核报告

**标的**: {ticker} | **日期**: {trade_date}

| 分析师 | 评级 | 数据时效 | 缺失项 | 备注 |
|--------|------|----------|--------|------|
{table_text}

**缺失项要求**：必须具体到数据点名称，禁止写"部分数据缺失"、"若干项"等模糊描述。若报告中有 `[数据缺失: xxx]` 标注，直接引用 xxx；若报告未提但必采清单要求的项也要列出。

**官方源与来源口径要求（务必逐条检查）**：
- 证据行里的 `level: primary` 表示官方一手来源（巨潮公告 / gov.cn 政策文件 / gov.cn 或部委官网原文）；`level: media_report` 表示媒体/搜索线索；`level: secondary` 表示其他数据源。
- `status: ok`（官方源返回结果）与 `status: empty`（官方源可达但窗口内无记录）属于已核实口径。`primary_empty` 是已核实零结果：0 家机构覆盖、0 条相关公告、窗口内 0 条政策文件/新闻都属于事实性零，不是数据缺失，不得在“缺失项”中列为缺失，也不得因此降低该报告评级；不要把“官方源可达且明确返回 0 条”写成“取数失败/数据缺失”。
- `status: unavailable/invalid/error`（`primary_unavailable`）表示官方源查询失败/接口异常，属于数据缺失；若报告没有标注 `[数据缺失: 官方源不可用]`，或把它写成“确认不存在/没有相关政策/没有公告”，必须在备注中明确指出并谨慎降级。
- 媒体或搜索结果只能作为线索，不能替代官方公告/政策原文；搜索命中官方链接（gov.cn / miit.gov.cn 等）后未抓取原文、只引用摘要的，要在备注中指出。
- 报告中的新闻/公告/政策/研报条数必须与“工具返回条数统计头”一致（如工具显示 20 条而报告写 26 条，应在备注中指出数量不一致）；不得因模型自行合计/估算改变评级依据。
- 若证据或报告文本含 F10 `[数据异常]` / `[数据可疑]` 标记，请检查报告对应数值是否仍被当作确定事实、是否说明异常或核对原文；未说明时在备注中指出并谨慎降级。
- 公告正文状态为 `scanned` / `download_failed` / `parse_failed` / `parser_unavailable` 时，报告必须标 `[数据缺失: 公告正文未抽取]`，不能只凭公告标题写具体数字；`skipped_limit` 属于策略性未提取，不按数据缺失扣分。

**整体评级**: A/B/C/D/F
**数据可信度**: 高/中/低
**建议**: （如有数据缺失，提醒辩论阶段谨慎使用该报告，并指出哪些具体数据缺失影响哪类判断）

**可选结构化冲突裁决（仅当发现跨报告/来源口径冲突时）**：
可在报告末尾附加一个 ```json 代码块，仅写入已根据证据核实的裁决，例如：
```json
{{"conflict_resolutions": [{{"metric": "limit_up_count", "topic": "", "resolution": "以 get_limit_up_pool 的 50 只为权威口径", "evidence_ids": ["e12"]}}]}}
```
无法核实时不要输出该代码块；不要编造证据 id。

评级标准：
- A: 必采清单全部覆盖，数据时效匹配，有汇总表格
- B: 缺少 1-2 项非关键数据，整体可用
- C: 缺少 3+ 项或有数据时效问题，需谨慎使用
- D: 大量缺失或主要为失败信息，可信度低
- F: 报告为空或完全无效
""" + safety_instruction()


def create_quality_gate(llm):
    """Factory for the data quality gate node.

    Sits between the last analyst Msg Clear and Bull Researcher.
    Layer 1: hard checks (code). Layer 2: LLM review (one call).
    Writes data_quality_summary to state for downstream consumers.
    """

    def quality_gate_node(state) -> dict:
        trade_date = state["trade_date"]
        ticker = state["company_of_interest"]
        run_id = str(state.get("evidence_run_id", "") or "")

        reports = {}
        for analyst_type, field in REPORT_FIELDS.items():
            reports[field] = state.get(field, "")

        selected = state.get("selected_analysts")
        if selected:
            selected_set = {str(item) for item in selected}
            active_ids = [
                stage["id"]
                for stage in ANALYST_STAGES
                if stage["id"] in selected_set
            ]
        else:
            active_ids = [stage["id"] for stage in ANALYST_STAGES]
        active_set = set(active_ids)

        evidence_records = get_evidence(ticker, trade_date, run_id)
        known_ids = {str(record.get("id", "")) for record in evidence_records}
        tool_counts = evidence_tool_counts(evidence_records)
        empty_evidence_ids = {
            str(record.get("id", ""))
            for record in evidence_records
            if classify_evidence_source(record) == "primary_empty"
        }
        primary_empty_misuse: list[str] = []
        for analyst_type, field in REPORT_FIELDS.items():
            report_text = str(reports.get(field, "") or "")
            for line in report_text.splitlines():
                if "[数据缺失" not in line:
                    continue
                if any(
                    evidence_id and f"[{evidence_id}]" in line
                    for evidence_id in empty_evidence_ids
                ):
                    primary_empty_misuse.append(ANALYST_NAMES[analyst_type])
                    break
        injection_count = sum(
            1
            for record in evidence_records
            if (record.get("injection_flags") or {}).get("suspicious")
        )
        report_injection_count = sum(
            1
            for field in REPORT_FIELDS.values()
            if detect_injection(reports.get(field, ""))["suspicious"]
        )
        audits = {
            analyst_type: audit_report_citations(
                reports[field], known_ids=known_ids
            )
            for analyst_type, field in REPORT_FIELDS.items()
        }
        count_audits = {
            analyst_type: audit_report_counts(reports[field], tool_counts)
            for analyst_type, field in REPORT_FIELDS.items()
        }

        summary_audits = {
            analyst_type: parse_analyst_summary(reports[field])
            for analyst_type, field in REPORT_FIELDS.items()
        }

        hard_results = {}
        for analyst_type, field in REPORT_FIELDS.items():
            if analyst_type not in active_set:
                hard_results[analyst_type] = ("未运行", "本次未选择该分析师")
                continue
            grade, detail = _hard_check_report(analyst_type, reports[field])
            audit = audits[analyst_type]
            if (
                grade == "A"
                and known_ids
                and audit["numbers"] >= 2
                and audit["cited_numbers"] == 0
            ):
                grade = "B"
                detail = f"{detail}；数字未引用证据"
            summary = summary_audits.get(analyst_type)
            unknown_summary_ids = audit_summary_evidence(summary, known_ids)
            if unknown_summary_ids:
                if grade in ("A", "B"):
                    grade = "B"
                detail = (
                    f"{detail}；结构化小结引用未知证据: "
                    + ", ".join(unknown_summary_ids[:5])
                )
            mismatches = count_audits.get(analyst_type) or []
            if mismatches:
                if grade in ("A", "B"):
                    grade = "B"
                mismatch_text = "；".join(
                    f"{item['kind']} 声称 {item['claimed']} 条，"
                    f"工具返回 {'/'.join(str(v) for v in item['known'])} 条"
                    for item in mismatches[:3]
                )
                detail = f"{detail}；条数口径不一致: {mismatch_text}"
            hard_results[analyst_type] = (grade, detail)

        hard_summary_lines = []
        for analyst_type, (grade, detail) in hard_results.items():
            name = ANALYST_NAMES[analyst_type]
            hard_summary_lines.append(f"- {name}: [{grade}] {detail}")
        hard_summary = "\n".join(hard_summary_lines)

        fail_count = sum(
            1
            for analyst_type, (g, _) in hard_results.items()
            if analyst_type in active_set and g in ("F", "D")
        )

        citations = citation_summary(ticker, trade_date, reports, run_id)
        levels = source_level_summary(evidence_records)
        parsed_summary_count = sum(1 for value in summary_audits.values() if value)
        citation_lines = [
            f"- 证据记录: {citations['evidence_count']} 条",
            f"- 报告引用: {citations['cited_count']} 个 id"
            + (f"（{', '.join(citations['cited_ids'])}）" if citations["cited_ids"] else ""),
            (
                f"- 结构化小结: {parsed_summary_count}/{len(active_ids)} "
                "份报告解析成功"
                if parsed_summary_count
                else "- 结构化小结: 0 份报告包含可解析小结（不扣分，兼容旧报告/自由文本）"
            ),
            (
                "- 来源口径: 官方一手已验证 "
                f"{levels['primary_verified']} 条；官方一手空结果 "
                f"{levels['primary_empty']} 条；官方一手不可用 "
                f"{levels['primary_unavailable']} 条；媒体/搜索 "
                f"{levels['media_report']} 条；其他二级 {levels['secondary']} 条；"
                f"未分类 {levels.get('unknown', 0)} 条"
            ),
        ]
        if levels["primary_empty"]:
            citation_lines.append(
                f"- 官方空结果口径: {levels['primary_empty']} 条为官方源可达且已核实"
                "无记录/为零（事实性零），不计入缺失数据，不因此扣分"
            )
        if levels["primary_unavailable"]:
            citation_lines.append(
                f"- ⚠️ 官方源不可用: {levels['primary_unavailable']} 条官方查询失败，"
                "需检查报告是否误写为“确认不存在/没有相关公告或政策”并标注数据缺失"
            )
        if tool_counts:
            citation_lines.append(
                "- 工具返回条数统计头: "
                + "；".join(
                    f"{row['tool']}[{row['id']}]="
                    + "/".join(str(value) for value in row["counts"])
                    + "条"
                    for row in tool_counts[:10]
                )
            )
        f10_errors = sum(
            int(record.get("anomaly_count") or 0) for record in evidence_records
        )
        f10_warnings = sum(
            int(record.get("suspicious_count") or 0) for record in evidence_records
        )
        if f10_errors or f10_warnings:
            citation_lines.append(
                f"- ⚠️ F10 数据异常: 数据异常 {f10_errors} 项、数据可疑 "
                f"{f10_warnings} 项（报告引用对应指标时必须保留异常提示并核对原文）"
            )
        body_status_totals: dict[str, int] = {}
        for record in evidence_records:
            statuses = record.get("body_statuses") or {}
            if isinstance(statuses, dict):
                for code, count in statuses.items():
                    try:
                        body_status_totals[str(code)] = (
                            body_status_totals.get(str(code), 0) + int(count)
                        )
                    except (TypeError, ValueError):
                        continue
        if body_status_totals:
            citation_lines.append(
                "- 公告正文提取状态: "
                + "，".join(
                    f"{code}={count}"
                    for code, count in sorted(body_status_totals.items())
                )
            )
        for analyst_type, mismatches in count_audits.items():
            if mismatches:
                citation_lines.append(
                    f"- ⚠️ {ANALYST_NAMES[analyst_type]} 条数口径不一致: "
                    + "；".join(
                        f"{item['kind']} 声称 {item['claimed']} 条，"
                        f"工具返回 {'/'.join(str(v) for v in item['known'])} 条"
                        for item in mismatches[:3]
                    )
                )
        if primary_empty_misuse:
            citation_lines.append(
                "- ⚠️ 官方空结果误标: "
                + "、".join(dict.fromkeys(primary_empty_misuse))
                + " 在引用官方空结果（primary_empty）证据的同一行标注了数据缺失；"
                "官方源可达的 0 条为已核实事实，不应按缺失处理"
            )
        if citations["unknown_ids"]:
            citation_lines.append(
                f"- ⚠️ 未知引用: {', '.join(citations['unknown_ids'])}"
            )
        if citations["uncited_reports"]:
            citation_lines.append(
                f"- ⚠️ 未引用任何证据的报告: {', '.join(citations['uncited_reports'])}"
            )
        for analyst_type, audit in audits.items():
            if audit["numbers"] and audit["coverage"] < 1:
                citation_lines.append(
                    f"- {ANALYST_NAMES[analyst_type]}: 数字 {audit['numbers']} 个，"
                    f"带证据引用 {audit['cited_numbers']} 个"
                    f"（{audit['coverage']:.0%}）"
                )
        if citations["evidence_count"] == 0:
            citation_lines.append("- ⚠️ 本次没有记录任何工具证据")
        if injection_count:
            citation_lines.append(
                f"- ⚠️ 外部文本告警: {injection_count} 条工具结果含指令性内容，"
                "已按数据处理，未执行"
            )
        if report_injection_count:
            citation_lines.append(
                f"- ⚠️ 报告文本告警: {report_injection_count} 份分析师报告含指令性文本，"
                "已按数据处理，未执行"
            )
        citation_summary_text = "\n".join(citation_lines)
        quality_conflicts = detect_quality_conflicts(
            {
                analyst_type: str(reports.get(field) or "")
                for analyst_type, field in REPORT_FIELDS.items()
            },
            evidence_records,
            ANALYST_NAMES,
        )
        llm_review = ""
        if fail_count < 4:
            try:
                review_prompt = _build_review_prompt(
                    reports,
                    trade_date,
                    ticker,
                    run_id,
                    quality_conflicts,
                    selected_analysts=active_ids,
                )
                response = llm.invoke(review_prompt)
                llm_review = response.content
            except Exception as e:
                llm_review = f"（LLM 复审失败: {type(e).__name__}: {e}）"
        quality_conflicts = _merge_llm_conflict_resolutions(
            quality_conflicts, str(llm_review or "")
        )
        quality_conflict_text = format_quality_conflicts(quality_conflicts)

        conflict_section = (
            f"{quality_conflict_text}\n\n" if quality_conflict_text else ""
        )
        summary = (
            f"## 数据质量门控结果\n\n"
            f"**标的**: {ticker} | **交易日**: {trade_date}\n\n"
            f"### 硬检查结果\n{hard_summary}\n\n"
            f"### 证据引用\n{citation_summary_text}\n\n"
            f"{conflict_section}"
            f"### LLM 复审\n"
            f"{llm_review if llm_review else '（跳过 — 多数报告未通过硬检查）'}\n"
        )

        return {
            "data_quality_summary": summary,
            "quality_conflicts": quality_conflicts,
        }

    return quality_gate_node
