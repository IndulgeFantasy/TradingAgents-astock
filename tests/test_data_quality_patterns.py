"""quality_gate and missing_data must share one failure vocabulary."""

from __future__ import annotations

from tradingagents.agents import quality_gate
from tradingagents.dataflows import data_quality, missing_diagnosis


def test_quality_gate_uses_shared_markers():
    assert quality_gate.FAILURE_MARKERS is data_quality.FAILURE_MARKERS
    assert "无法获取" in data_quality.FAILURE_MARKERS
    assert "工具调用失败" in data_quality.FAILURE_MARKERS


def test_missing_diagnosis_uses_shared_patterns():
    assert missing_diagnosis._FAILURE_PATTERNS is data_quality.FAILURE_PATTERNS
    assert missing_diagnosis._EXPLICIT_MISSING_RE is data_quality.EXPLICIT_MISSING_RE
    assert missing_diagnosis._ERROR_PREFIX_RE is data_quality.ERROR_PREFIX_RE


def test_explicit_missing_regex():
    text = "PE: [数据缺失: ROE] | EPS: [数据缺失: 机构一致预期EPS]"
    assert data_quality.EXPLICIT_MISSING_RE.findall(text) == [
        "ROE",
        "机构一致预期EPS",
    ]


def test_common_failure_patterns():
    assert any(p.search("No balance sheet data found") for p in data_quality.FAILURE_PATTERNS)
    assert any(p.search("查询失败") for p in data_quality.FAILURE_PATTERNS)
    assert any(p.search("playwright_service 不可用") for p in data_quality.FAILURE_PATTERNS)


def test_fetch_exception_is_shared_failure_vocabulary():
    assert "获取异常" in data_quality.FAILURE_MARKERS
    assert any(
        p.search("[大盘数据] 获取异常: TimeoutError")
        for p in data_quality.FAILURE_PATTERNS
    )


def test_error_prefix_does_not_match_news_sentence():
    assert data_quality.ERROR_PREFIX_RE.search(
        "Error in the market: regulators announce a new policy"
    ) is None
    assert data_quality.ERROR_PREFIX_RE.search("Error: upstream timeout") is not None
