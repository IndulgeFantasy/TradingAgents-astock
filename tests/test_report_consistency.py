"""Cross-report source/numeric consistency conflicts and downstream notice."""

from __future__ import annotations

import types

from tradingagents.agents import quality_gate
from tradingagents.agents.utils.report_consistency import (
    append_residual_conflict_warning,
    detect_quality_conflicts,
    format_quality_conflicts,
    scan_final_decision_conflicts,
)


def test_detect_quality_conflicts_flags_official_source_and_limit_up_mismatch():
    records = [
        {
            "id": "e1",
            "source_level": "media_report",
            "source_status": "",
            "status": "success",
        }
    ]
    reports = {
        "news": "工信部印发《新一代通信网建设实施方案》，列为官方政策 [e1]",
        "policy": "仅媒体摘要，官方原件未核实 [e1]",
        "hot_money": "当日 57 只涨停股；涨停池共 **50 只**，炸板若干。",
    }
    conflicts = detect_quality_conflicts(
        reports,
        records,
        {"news": "新闻分析师", "policy": "政策分析师", "hot_money": "游资追踪师"},
    )
    kinds = {item["kind"] for item in conflicts}
    assert "source_claim" in kinds
    assert "metric_conflict" in kinds
    source = next(item for item in conflicts if item["kind"] == "source_claim")
    assert source["reports"] == ["新闻分析师"]
    assert source["evidence_ids"] == ["e1"]
    metric = next(item for item in conflicts if item["kind"] == "metric_conflict")
    assert metric["values"] == [50, 57]
    notice = format_quality_conflicts(conflicts)
    assert "跨报告一致性检查" in notice
    assert "50" in notice and "57" in notice
    assert "不得表述为官方确认" in notice


def test_detect_quality_conflicts_accepts_explicit_media_disclaimer():
    records = [
        {
            "id": "e1",
            "source_level": "media_report",
            "source_status": "",
            "status": "success",
        }
    ]
    reports = {
        "policy": (
            "矿安〔2026〕90号仅有媒体和厂商信息，未获得官方原文核实，"
            "因此不作为官方依据 [e1]。"
        )
    }
    conflicts = detect_quality_conflicts(
        reports, records, {"policy": "政策分析师"}
    )
    assert [c for c in conflicts if c["kind"] == "source_claim"] == []


def test_detect_quality_conflicts_does_not_treat_hot_stock_pool_as_limit_up_count():
    records = [
        {
            "id": "e1",
            "source_level": "secondary",
            "source_status": "",
            "status": "success",
        }
    ]
    reports = {
        "hot_money": (
            "涨停池**共 62 只涨停**，主线为人形机器人 [e1]。\n"
            "002479 不在涨停池；当日 **65 只热门股**名单中亦无 002479 [e1]。\n"
            "| 涨停池/热门股 | 62 只涨停、65 只热门股均不含 002479 [e1] |"
        )
    }
    conflicts = detect_quality_conflicts(
        reports, records, {"hot_money": "游资追踪师"}
    )
    assert [c for c in conflicts if c["kind"] == "metric_conflict"] == []


def test_detect_quality_conflicts_ignores_hypothetical_valuation_scenario():
    records = [
        {
            "id": "e1",
            "source_level": "media_report",
            "source_status": "",
            "status": "success",
        }
    ]
    reports = {
        "fundamentals": (
            "当前 PB 0.77x 已反映 ROE 折价 [e1]。\n"
            "若 2027E EPS 被下修至 0.22 以下，则 PB 0.7x 仍不便宜。"
        ),
        "lockup": (
            "只有股价回到 PB=1（约 5.22 元）以上，破净限制才失效；"
            "当前 PB 0.97<1 触发禁售 [e1]。"
        ),
    }
    conflicts = detect_quality_conflicts(
        reports, records, {"fundamentals": "基本面分析师"}
    )
    assert [c for c in conflicts if c["kind"] == "metric_conflict"] == []


def test_detect_quality_conflicts_flags_unverified_claim_when_primary_exists():
    records = [
        {"id": "e1", "source_level": "media_report", "status": "success"},
        {
            "id": "e2",
            "source_level": "primary",
            "source_status": "ok",
            "status": "success",
            "content": "三部门关于印发《新一代通信网建设实施方案》的通知",
        },
    ]
    reports = {
        "policy": "《新一代通信网建设实施方案》官方原件未取得正文 [e1]",
    }
    conflicts = detect_quality_conflicts(reports, records, {"policy": "政策分析师"})
    source = next(item for item in conflicts if item["kind"] == "source_claim")
    assert source["primary_evidence_ids"] == ["e2"]
    assert "e2" in source["resolution"]


def test_quality_gate_emits_structured_conflicts_and_summary(monkeypatch):
    records = [
        {
            "id": "e1",
            "source_level": "media_report",
            "source_status": "",
            "status": "success",
        }
    ]
    state = {
        "trade_date": "2026-12-18",
        "company_of_interest": "600050",
        "news_report": "官方政策发布 [e1]",
        "hot_money_report": "涨停数57只；涨停池50只",
        **{
            field: "分析内容 [e1]"
            for field in quality_gate.REPORT_FIELDS.values()
        },
    }
    state["news_report"] = "官方政策发布 [e1]"
    state["hot_money_report"] = "涨停数57只；涨停池50只"
    monkeypatch.setattr(quality_gate, "get_evidence", lambda *a, **k: records)
    gate = quality_gate.create_quality_gate(
        types.SimpleNamespace(
            invoke=lambda prompt: types.SimpleNamespace(content="review")
        )
    )
    result = gate(state)
    assert {item["kind"] for item in result["quality_conflicts"]} >= {
        "source_claim",
        "metric_conflict",
    }
    assert "跨报告一致性检查" in result["data_quality_summary"]
    assert "涨停数/涨停池" in result["data_quality_summary"]


def _metric_and_source_conflicts():
    records = [
        {
            "id": "e1",
            "source_level": "media_report",
            "source_status": "",
            "status": "success",
        }
    ]
    reports = {
        "news": "官方政策发布 [e1]",
        "hot_money": "涨停数57只；涨停池50只",
    }
    return detect_quality_conflicts(
        reports,
        records,
        {"news": "新闻分析师", "hot_money": "游资追踪师"},
    )


def test_final_decision_residual_conflict_scan_flags_unresolved_metric():
    conflicts = _metric_and_source_conflicts()
    decision = "最终建议：今日涨停数57只，市场情绪强，给予增持。"
    issues = scan_final_decision_conflicts(decision, conflicts)
    assert any(issue["kind"] == "metric_conflict" for issue in issues)
    warned = append_residual_conflict_warning(decision, conflicts)
    assert warned.startswith(decision.rstrip())
    assert "跨报告一致性残留告警" in warned
    assert "涨停数" in warned


def test_final_decision_residual_conflict_scan_accepts_explicit_resolution():
    conflicts = _metric_and_source_conflicts()
    decision = (
        "最终建议：涨停数存在 50/57 两个口径，按 get_limit_up_pool 的 50 只为准，"
        "不应使用 57 只。"
    )
    assert scan_final_decision_conflicts(decision, conflicts) == []
    assert append_residual_conflict_warning(decision, conflicts) == decision


def test_quality_gate_merges_optional_llm_json_resolution(monkeypatch):
    records = [
        {
            "id": "e1",
            "source_level": "media_report",
            "source_status": "",
            "status": "success",
        }
    ]
    state = {
        "trade_date": "2026-12-18",
        "company_of_interest": "600050",
        "hot_money_report": "涨停数57只；涨停池50只 [e1]",
        **{
            field: "分析与数据 [e1] " * 20
            for field in quality_gate.REPORT_FIELDS.values()
        },
    }
    state["hot_money_report"] = "涨停数57只；涨停池50只 [e1]"
    monkeypatch.setattr(quality_gate, "get_evidence", lambda *a, **k: records)
    review = (
        "## 数据质量审核报告\n\n| 分析师 | 评级 |\n|---|---|\n"
        "\n```json\n"
        '{"conflict_resolutions": [{"metric": "limit_up_count", '
        '"resolution": "以 get_limit_up_pool 的 50 只为权威口径", '
        '"evidence_ids": ["e1"]}]}\n'
        "```"
    )
    gate = quality_gate.create_quality_gate(
        types.SimpleNamespace(
            invoke=lambda prompt: types.SimpleNamespace(content=review)
        )
    )
    result = gate(state)
    metric = next(
        item
        for item in result["quality_conflicts"]
        if item["kind"] == "metric_conflict"
    )
    assert "LLM复审裁决补充" in metric["resolution"]
    assert "50 只" in metric["resolution"]
    assert "LLM复审裁决补充" in result["data_quality_summary"]


def test_detect_quality_conflicts_extended_metric_rules_and_tolerance():
    reports = {
        "news": "公司公告：**共 5 条**；PE(TTM) 21.12、PB 0.75。",
        "lockup": (
            "巨潮公告窗口 2026-08-20~12-18 **共 6 条**；"
            "PE(TTM) 23.50、PB 0.85。"
        ),
        "fundamentals": "PE(TTM) 21.20、PB 0.76（四舍五入差异，不构成冲突）",
    }
    conflicts = detect_quality_conflicts(
        reports,
        [],
        {"news": "新闻分析师", "lockup": "解禁监控师", "fundamentals": "基本面分析师"},
    )
    by_metric = {
        item["metric"]: item
        for item in conflicts
        if item["kind"] == "metric_conflict"
    }
    assert by_metric["announcement_count"]["values"] == [5, 6]
    assert "get_company_announcements" in by_metric["announcement_count"]["resolution"]
    assert 23.5 in by_metric["pe_ttm"]["values"]
    assert 21.12 in by_metric["pe_ttm"]["values"]
    assert 0.75 in by_metric["pb"]["values"]
    assert 0.85 in by_metric["pb"]["values"]


def test_detect_quality_conflicts_ignores_valuation_rounding_only():
    reports = {
        "fundamentals": "PE(TTM) 21.12、PB 0.75。",
        "lockup": "PE(TTM) 21.20、PB 0.76。",
    }
    conflicts = detect_quality_conflicts(
        reports, [], {"fundamentals": "基本面分析师", "lockup": "解禁监控师"}
    )
    assert conflicts == []


def test_detect_quality_conflicts_ignores_peer_valuation_context():
    reports = {
        "fundamentals": (
            "目标公司 PE(TTM) 21.12、PB 0.75。\n"
            "同日同业：中国移动 PE 17.54 / PB 1.61，中国电信 PE 22.29 / "
            "PB 1.37，中位数 PE 19.91、PB 1.49；目标 PE 分位 67%、PB 分位 33%。"
        ),
        "lockup": "PE(TTM) 21.12、PB 0.75。",
    }
    conflicts = detect_quality_conflicts(
        reports, [], {"fundamentals": "基本面分析师", "lockup": "解禁监控师"}
    )
    assert [item for item in conflicts if item["kind"] == "metric_conflict"] == []


def test_final_decision_residual_scan_supports_valuation_metrics():
    conflicts = detect_quality_conflicts(
        {
            "fundamentals": "PE(TTM) 21.12、PB 0.75。",
            "lockup": "PE(TTM) 23.50、PB 0.85。",
        },
        [],
        {"fundamentals": "基本面分析师", "lockup": "解禁监控师"},
    )
    decision = "最终建议：PB 0.85 仍被高估，给予 Underweight。"
    issues = scan_final_decision_conflicts(decision, conflicts)
    assert any(issue["topic"] == "PB" for issue in issues)
    resolved = "最终建议：PB 存在 0.75/0.85 两个口径，以 0.75 为准。"
    assert scan_final_decision_conflicts(resolved, conflicts) == []


def test_quality_gate_prompt_includes_deterministic_conflicts(monkeypatch):
    records = [
        {"id": "e1", "source_level": "media_report", "status": "success"}
    ]
    state = {
        "trade_date": "2026-12-18",
        "company_of_interest": "600050",
        "hot_money_report": "涨停数57只；涨停池50只 [e1]",
        **{
            field: "分析与数据 [e1] " * 20
            for field in quality_gate.REPORT_FIELDS.values()
        },
    }
    state["hot_money_report"] = "涨停数57只；涨停池50只 [e1]"
    monkeypatch.setattr(quality_gate, "get_evidence", lambda *a, **k: records)
    captured = {}

    def _invoke(prompt):
        captured["prompt"] = prompt
        return types.SimpleNamespace(content="review")

    gate = quality_gate.create_quality_gate(types.SimpleNamespace(invoke=_invoke))
    gate(state)
    prompt = captured["prompt"]
    assert "确定性跨报告冲突" in prompt
    assert "metric=limit_up_count" in prompt
    assert "50" in prompt and "57" in prompt


def test_valuation_rules_ignore_historical_trend_and_target_ranges():
    # Real 002479 wording: PE year suffix and historical PB trend must not be
    # treated as current valuation conflicts.
    reports_002479 = {
        "fundamentals": (
            "PE(TTM) 10.37、PB 0.99，TTM EPS 0.50元、BPS 5.22元。\n"
            "历史估值变化：PE(TTM) 2025年末20.85→2026Q1 24.69→"
            "Q2 10.78→当前10.37；PB 1.02→0.83→0.99；当前PB低于2025年末的1.02。"
        ),
        "lockup": "分析日破净（PB 0.99），价格 5.19 元低于 BPS 5.22 元。",
    }
    conflicts_002479 = detect_quality_conflicts(
        reports_002479,
        [],
        {"fundamentals": "基本面分析师", "lockup": "解禁监控师"},
    )
    assert [
        item for item in conflicts_002479 if item["kind"] == "metric_conflict"
    ] == []

    # Real 600360 wording: target/valuation-range PB is not the current PB.
    reports_600360 = {
        "fundamentals": (
            "现价 9.84 元对应 PE(TTM) 51.39x、PB 2.66x。\n"
            "合理区间 6.5–8.0 元（对应 PB 1.76–2.16x、扣非 TTM PE 48–60x），"
            "较 9.84 元有 19%–34% 下行。"
        ),
        "lockup": "分析日未复权收盘价 9.84 元，PE(TTM) 51.39、PB 2.66、BPS 3.70。",
    }
    conflicts_600360 = detect_quality_conflicts(
        reports_600360,
        [],
        {"fundamentals": "基本面分析师", "lockup": "解禁监控师"},
    )
    assert [
        item for item in conflicts_600360 if item["kind"] == "metric_conflict"
    ] == []


def test_valuation_rules_still_detect_real_current_pe_pb_conflict():
    conflicts = detect_quality_conflicts(
        {
            "fundamentals": "当前 PE(TTM) 10.37、PB 0.99。",
            "lockup": "当前 PE(TTM) 15.20、PB 1.30。",
        },
        [],
        {"fundamentals": "基本面分析师", "lockup": "解禁监控师"},
    )
    by_metric = {
        item["metric"]: item
        for item in conflicts
        if item["kind"] == "metric_conflict"
    }
    assert by_metric["pe_ttm"]["values"] == [10.37, 15.2]
    assert by_metric["pb"]["values"] == [0.99, 1.3]


def test_valuation_rules_do_not_extract_period_numbers_as_pe_pb():
    from tradingagents.agents.utils.report_consistency import _METRIC_RULES_BY_KEY, _extract_rule_values

    pe = _METRIC_RULES_BY_KEY["pe_ttm"]
    pb = _METRIC_RULES_BY_KEY["pb"]
    assert _extract_rule_values("PE(TTM) 2025年末20.85", pe) == set()
    assert _extract_rule_values("PE(TTM) 2025Q4 20.85", pe) == set()
    assert _extract_rule_values("PB 1.76–2.16x", pb) == set()
    assert _extract_rule_values("PE(TTM) 21.12、PB 0.75x", pe) == {21.12}
    assert _extract_rule_values("PE(TTM) 21.12、PB 0.75x", pb) == {0.75}
