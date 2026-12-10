"""Interactive CLI must cover all seven analysts and use the canonical run lifecycle."""

from __future__ import annotations

import inspect

from cli.main import MessageBuffer, save_report_to_disk
from cli.models import AnalystType
from cli.utils import ANALYST_AGENT_NAMES, ANALYST_ORDER, ANALYST_REPORT_MAP
from tradingagents.analysis_stages import ANALYST_STAGE_IDS, ANALYST_STAGES


def test_interactive_registry_matches_all_seven_stages():
    assert set(AnalystType) == {AnalystType(stage["id"]) for stage in ANALYST_STAGES}
    assert [value.value for _label, value in ANALYST_ORDER] == list(ANALYST_STAGE_IDS)
    assert set(ANALYST_AGENT_NAMES) == set(ANALYST_STAGE_IDS)
    assert ANALYST_REPORT_MAP == {
        stage["id"]: stage["report_key"] for stage in ANALYST_STAGES
    }


def test_message_buffer_builds_sections_for_all_analysts():
    buffer = MessageBuffer()
    buffer.init_for_analysis(list(ANALYST_STAGE_IDS))
    for report_key in ANALYST_REPORT_MAP.values():
        assert report_key in buffer.report_sections
        buffer.report_sections[report_key] = f"{report_key} body"

    buffer._update_final_report()
    final_report = buffer.final_report or ""

    assert "Policy Analysis" in final_report
    assert "Hot Money / Capital Flow" in final_report
    assert "Lockup / Reduction" in final_report


def test_save_report_writes_all_analyst_files(tmp_path):
    final_state = {
        report_key: f"{report_key} body"
        for report_key in ANALYST_REPORT_MAP.values()
    }
    report_file = save_report_to_disk(final_state, "600519", tmp_path)

    analysts_dir = tmp_path / "1_analysts"
    for report_key in ANALYST_REPORT_MAP.values():
        file_name = report_key.removesuffix("_report") + ".md"
        assert (analysts_dir / file_name).exists(), file_name

    text = report_file.read_text(encoding="utf-8")
    assert "Policy Analyst" in text
    assert "Hot Money Tracker" in text
    assert "Lockup Watcher" in text
    assert "policy_report body" in text


def test_interactive_run_uses_canonical_lifecycle():
    """Structural guard: do not reintroduce the hand-written finalization path."""
    import cli.main as cli_main

    src = inspect.getsource(cli_main.run_analysis)
    assert "prepare_graph_run(" in src
    assert "finalize_graph_run(" in src
    assert "create_initial_state(" not in src
    assert "attach_evidence_snapshot(" not in src
