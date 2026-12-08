"""The seven analyst stages must come from one shared registry."""

from __future__ import annotations

from tradingagents.agents import quality_gate
from tradingagents.agents.utils.agent_states import AgentState
from tradingagents.analysis_stages import (
    ANALYST_REPORT_KEYS,
    ANALYST_STAGE_IDS,
    ANALYST_STAGES,
)
from tradingagents.dataflows import missing_data
from web import pdf_export, progress, runner, stock_display
from web.components import report_viewer


EXPECTED_IDS = [
    "market", "social", "news", "fundamentals", "policy", "hot_money", "lockup",
]


def test_registry_order_and_uniqueness():
    assert list(ANALYST_STAGE_IDS) == EXPECTED_IDS
    assert len(ANALYST_REPORT_KEYS) == len(set(ANALYST_REPORT_KEYS)) == 7
    assert [s["id"] for s in ANALYST_STAGES] == EXPECTED_IDS


def test_agent_state_has_every_report_key():
    annotations = set(AgentState.__annotations__)
    assert set(ANALYST_REPORT_KEYS) <= annotations


def test_quality_gate_uses_registry():
    assert quality_gate.REPORT_FIELDS == {
        s["id"]: s["report_key"] for s in ANALYST_STAGES
    }
    assert quality_gate.ANALYST_NAMES == {
        s["id"]: s["quality_label"] for s in ANALYST_STAGES
    }


def test_missing_data_stage_labels_use_registry():
    assert missing_data.STAGE_LABELS == {
        s["id"]: (s["stage_name"], s["report_key"]) for s in ANALYST_STAGES
    }


def test_progress_uses_registry_for_analyst_prefix():
    expected = [
        {
            "id": s["id"],
            "name": s["stage_name"],
            "icon": s["icon"],
            "report_key": s["report_key"],
        }
        for s in ANALYST_STAGES
    ]
    assert progress.PIPELINE_STAGES[:7] == expected
    assert progress.STAGE_IDS[:7] == EXPECTED_IDS
    assert progress.STAGE_IDS[7:] == [
        "quality_gate", "debate", "trader", "risk", "pm",
    ]


def test_runner_analyst_keys_use_registry():
    assert runner._ANALYST_REPORT_KEYS == list(ANALYST_REPORT_KEYS)


def test_report_viewer_titles_use_registry():
    assert report_viewer._ANALYST_SECTIONS == [
        (s["report_key"], f"{s['icon']} {s['viewer_title']}")
        for s in ANALYST_STAGES
    ]


def test_pdf_titles_use_registry():
    assert pdf_export._REPORT_SECTIONS == [
        (s["report_key"], s["pdf_title"]) for s in ANALYST_STAGES
    ]


def test_stock_display_analyst_keys_use_registry():
    assert stock_display._REPORT_TEXT_KEYS[:7] == ANALYST_REPORT_KEYS
