"""Structured F10 anomaly / CNINFO body-status metadata in evidence & gate."""

from __future__ import annotations

import types

from tradingagents.dataflows import evidence, evidence_metadata, field_parsers


F10_TEXT = """# F10 指标查询 | 600050 | 分析日 2026-12-16
# 页面: operate
# 数据源: 同花顺 F10 全量快照 | 2026-12-16T20:00:00
# 查询: 算力业务营业收入
# ⚠️ 异常值提示: 1 个指标期值存在 F10 异常（数据异常 1 项，数据可疑 0 项；已按级别标注）

### 累计值 | 算力业务营业收入(元)
- 2026-06-30: 2419.00亿 (= 241,900,000,000.00 元) [数据异常: F10 口径矛盾，请核对原文]
- 2026-03-31: 154.00亿 (= 15,400,000,000.00 元)
"""


ANNOUNCEMENTS_TEXT = """# 巨潮公告: 600050 中国联通 | 分析日 2026-12-16
# 数据源: 巨潮资讯网（证监会指定信息披露平台）
# 窗口: 2026-09-17 ~ 2026-12-16（历史分析仅保留公告日期不晚于分析日的记录）
# 分析日: 2026-12-16
# 共 2 条（工具返回条数；报告中的公告条数必须引用此数字）
# 结果: 显示 2 条
# 正文提取: auto（最多 3 条）；已抽取正文 1 条，未提取/失败 1 条

### 1. 2026-12-05 业绩（公告ID: a1）
三季度业绩说明会公告
  正文提取: pypdf，1377 字，状态 ok
### 2. 2026-11-30 其他（公告ID: a2）
扫描件公告
  正文提取: scanned（未抽取到文本）
"""


def test_f10_metrics_parser_extracts_structured_anomalies():
    parsed = field_parsers.parse_tool_fields("get_f10_metrics", F10_TEXT)
    assert parsed["anomaly_count"] == 1
    assert parsed["suspicious_count"] == 0
    assert parsed["anomalies"][0]["severity"] == "error"
    assert parsed["anomalies"][0]["period"] == "2026-06-30"
    assert "算力业务营业收入(元)" in parsed["anomalies"][0]["metric"]
    assert "F10 口径矛盾" in parsed["anomalies"][0]["reason"]

    metadata = evidence_metadata.parse_metadata(
        F10_TEXT, tool_name="get_f10_metrics"
    )
    assert metadata["anomaly_count"] == 1
    assert metadata["anomalies"][0]["period"] == "2026-06-30"


def test_company_announcements_parser_extracts_body_statuses():
    parsed = field_parsers.parse_tool_fields(
        "get_company_announcements", ANNOUNCEMENTS_TEXT
    )
    assert parsed["announcement_count"] == 2
    assert parsed["body_statuses"] == {"ok": 1, "scanned": 1}
    assert parsed["body_extracted_count"] == 1
    assert parsed["body_missing_count"] == 1
    assert parsed["full_text_mode"] == "auto"
    missing = [
        state
        for state in parsed["field_states"]
        if state.get("state") == "missing"
    ]
    assert any(state["field"] == "公告正文" for state in missing)
    assert any("scanned=1" in state["reason"] for state in missing)

    metadata = evidence_metadata.parse_metadata(
        ANNOUNCEMENTS_TEXT, tool_name="get_company_announcements"
    )
    assert metadata["body_statuses"] == {"ok": 1, "scanned": 1}
    assert metadata["body_missing_count"] == 1


def test_evidence_artifact_payload_overrides_text_parsed_body_statuses(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600050", "2026-12-16")
    artifact = evidence.ToolResult(
        text="ignored",
        payload={
            "status": "ok",
            "body_statuses": {"ok": 2, "skipped_limit": 1},
            "body_extracted_count": 2,
            "body_missing_count": 0,
            "full_text_mode": "auto",
        },
    )
    record = evidence.record_tool_evidence(
        ticker="600050",
        trade_date="2026-12-16",
        stage="policy",
        tool_name="get_company_announcements",
        args={},
        content=ANNOUNCEMENTS_TEXT,
        artifact=artifact,
    )
    assert record["body_statuses"] == {"ok": 2, "skipped_limit": 1}
    assert record["body_extracted_count"] == 2
    assert record["body_missing_count"] == 0


def test_evidence_artifact_full_content_overrides_short_model_text(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600050", "2026-12-16")
    full_text = "全量财务数据\n" + ("row | value\n" * 30_000)
    artifact = evidence.ToolResult(
        text="滑块摘要文本",
        payload={"full_content": full_text, "full_content_chars": len(full_text)},
    )
    record = evidence.record_tool_evidence(
        ticker="600050",
        trade_date="2026-12-16",
        stage="fundamentals",
        tool_name="get_financial_quarterly",
        args={},
        content="滑块摘要文本",
        artifact=artifact,
    )
    assert record["chars"] == len(full_text)
    assert record["content"] == full_text


def test_company_announcements_skipped_limit_is_not_missing():
    text = ANNOUNCEMENTS_TEXT.replace(
        "  正文提取: scanned（未抽取到文本）",
        "  正文提取: skipped_limit",
    )
    parsed = field_parsers.parse_tool_fields(
        "get_company_announcements", text
    )
    assert parsed["body_statuses"] == {"ok": 1, "skipped_limit": 1}
    assert parsed["body_missing_count"] == 0
    missing = [
        state
        for state in parsed["field_states"]
        if state.get("state") == "missing"
    ]
    assert missing == []
    assert any(
        state.get("state") == "empty"
        for state in parsed["field_states"]
    )


def test_evidence_records_store_anomalies_and_body_statuses(monkeypatch, tmp_path):
    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600050", "2026-12-16")
    f10_record = evidence.record_tool_evidence(
        ticker="600050",
        trade_date="2026-12-16",
        stage="fundamentals",
        tool_name="get_f10_metrics",
        args={"code": "600050"},
        content=F10_TEXT,
    )
    ann_record = evidence.record_tool_evidence(
        ticker="600050",
        trade_date="2026-12-16",
        stage="policy",
        tool_name="get_company_announcements",
        args={"ticker": "600050"},
        content=ANNOUNCEMENTS_TEXT,
    )
    assert f10_record["anomaly_count"] == 1
    assert f10_record["suspicious_count"] == 0
    assert f10_record["anomalies"][0]["period"] == "2026-06-30"
    assert ann_record["body_statuses"] == {"ok": 1, "scanned": 1}
    assert ann_record["body_missing_count"] == 1
    sources = evidence.evidence_sources([f10_record, ann_record])
    assert sources[0]["anomaly_count"] == 1
    assert sources[1]["body_statuses"] == {"ok": 1, "scanned": 1}


def test_quality_gate_summarizes_f10_anomalies_and_body_statuses(
    monkeypatch, tmp_path
):
    from tradingagents.agents import quality_gate

    monkeypatch.setattr(evidence, "_EVIDENCE_DIR", tmp_path / "evidence")
    evidence._EVIDENCE_CACHE.clear()
    evidence.reset_evidence_for_run("600050", "2026-12-16")
    evidence.record_tool_evidence(
        ticker="600050",
        trade_date="2026-12-16",
        stage="fundamentals",
        tool_name="get_f10_metrics",
        args={},
        content=F10_TEXT,
    )
    evidence.record_tool_evidence(
        ticker="600050",
        trade_date="2026-12-16",
        stage="policy",
        tool_name="get_company_announcements",
        args={},
        content=ANNOUNCEMENTS_TEXT,
    )
    report = (
        "分析报告 [e1] [e2]\n\n| 项目 | 值 |\n|---|---|\n| 测试 | 1 |\n\n"
        + "说明内容 " * 40
    )
    state = {
        "trade_date": "2026-12-16",
        "company_of_interest": "600050",
        **{field: report for field in quality_gate.REPORT_FIELDS.values()},
    }
    summary = quality_gate.create_quality_gate(
        types.SimpleNamespace(
            invoke=lambda prompt: types.SimpleNamespace(content="review")
        )
    )(state)["data_quality_summary"]
    assert "F10 数据异常: 数据异常 1 项、数据可疑 0 项" in summary
    assert "公告正文提取状态: ok=1，scanned=1" in summary
