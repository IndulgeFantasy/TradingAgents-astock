from typing import Annotated

from tradingagents.analysis_stages import ANALYST_STAGES
from tradingagents.utils.prompt_safety import detect_injection, safety_instruction
from tradingagents.dataflows.data_quality import FAILURE_MARKERS
from tradingagents.dataflows.evidence import (
    audit_report_citations,
    citation_summary,
    evidence_sources,
    get_evidence,
    source_line,
)

REPORT_FIELDS = {s["id"]: s["report_key"] for s in ANALYST_STAGES}

ANALYST_NAMES = {s["id"]: s["quality_label"] for s in ANALYST_STAGES}

MIN_REPORT_LENGTH = 200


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
    reports: dict, trade_date: str, ticker: str, run_id: str = ""
) -> str:
    """Build the LLM review prompt."""
    report_sections = []
    for analyst_type, field in REPORT_FIELDS.items():
        name = ANALYST_NAMES[analyst_type]
        content = reports.get(field, "（未运行）")
        if not content:
            content = "（报告为空）"
        if len(content) > 15000:
            head = content[:9000]
            tail = content[-5000:]
            content = f"{head}\n\n...[中略 {len(content) - 14000} 字符]...\n\n{tail}"
        report_sections.append(f"### {name} ({analyst_type})\n{content}")

    all_reports = "\n\n".join(report_sections)
    sources = evidence_sources(get_evidence(ticker, trade_date, run_id))[:40]
    source_text = "\n".join(source_line(source) for source in sources) or "（本次没有记录证据）"

    return f"""你是数据质量审核员。以下是 7 位分析师对 {ticker} 在 {trade_date} 的研究报告。请逐一审核。

{all_reports}

---

可引用证据（报告中的 [eN] 应来自这里）：
{source_text}

---

请按以下格式输出审核结果（不要输出其他内容）：

## 数据质量审核报告

**标的**: {ticker} | **日期**: {trade_date}

| 分析师 | 评级 | 数据时效 | 缺失项 | 备注 |
|--------|------|----------|--------|------|
| 技术分析师 | A/B/C/D/F | 是否匹配交易日 | 逐项列出具体缺失数据（如"筹码分布"、"MACD"、"龙虎榜席位"），无缺失填"无" | 简要说明 |
| 情绪分析师 | ... | ... | ... | ... |
| 新闻分析师 | ... | ... | ... | ... |
| 基本面分析师 | ... | ... | ... | ... |
| 政策分析师 | ... | ... | ... | ... |
| 游资追踪师 | ... | ... | ... | ... |
| 解禁监控师 | ... | ... | ... | ... |

**缺失项要求**：必须具体到数据点名称，禁止写"部分数据缺失"、"若干项"等模糊描述。若报告中有 `[数据缺失: xxx]` 标注，直接引用 xxx；若报告未提但必采清单要求的项也要列出。

**整体评级**: A/B/C/D/F
**数据可信度**: 高/中/低
**建议**: （如有数据缺失，提醒辩论阶段谨慎使用该报告，并指出哪些具体数据缺失影响哪类判断）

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

        evidence_records = get_evidence(ticker, trade_date, run_id)
        known_ids = {str(record.get("id", "")) for record in evidence_records}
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

        hard_results = {}
        for analyst_type, field in REPORT_FIELDS.items():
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
            hard_results[analyst_type] = (grade, detail)

        hard_summary_lines = []
        for analyst_type, (grade, detail) in hard_results.items():
            name = ANALYST_NAMES[analyst_type]
            hard_summary_lines.append(f"- {name}: [{grade}] {detail}")
        hard_summary = "\n".join(hard_summary_lines)

        fail_count = sum(
            1 for _, (g, _) in hard_results.items() if g in ("F", "D")
        )

        citations = citation_summary(ticker, trade_date, reports, run_id)
        citation_lines = [
            f"- 证据记录: {citations['evidence_count']} 条",
            f"- 报告引用: {citations['cited_count']} 个 id"
            + (f"（{', '.join(citations['cited_ids'])}）" if citations["cited_ids"] else ""),
        ]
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

        llm_review = ""
        if fail_count < 4:
            try:
                review_prompt = _build_review_prompt(reports, trade_date, ticker, run_id)
                response = llm.invoke(review_prompt)
                llm_review = response.content
            except Exception as e:
                llm_review = f"（LLM 复审失败: {type(e).__name__}: {e}）"

        summary = (
            f"## 数据质量门控结果\n\n"
            f"**标的**: {ticker} | **交易日**: {trade_date}\n\n"
            f"### 硬检查结果\n{hard_summary}\n\n"
            f"### 证据引用\n{citation_summary_text}\n\n"
            f"### LLM 复审\n"
            f"{llm_review if llm_review else '（跳过 — 多数报告未通过硬检查）'}\n"
        )

        return {"data_quality_summary": summary}

    return quality_gate_node
