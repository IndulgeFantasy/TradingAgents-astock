"""Evaluation CLI: plan mode is offline and never calls a model."""

from __future__ import annotations

import json


def test_pipeline_plan_prints_grid_without_models(capsys):
    from scripts.evaluate_signals import main

    code = main(
        [
            "--plan",
            "--start",
            "2026-01-01",
            "--end",
            "2026-02-01",
            "--max-runs",
            "2",
            "--tickers",
            "600519",
            "--pricing",
            "0.14,0.28",
        ]
    )

    assert code == 0
    output = capsys.readouterr().out
    assert "Signal evaluation plan" in output
    assert "runs:" in output
    assert "max-tokens=32768" in output
    assert "mootdx:" in output
    assert "tool cache:" in output
    assert "plan only" in output
    assert "rough cost" in output


def test_saved_logs_plan_counts_rows(tmp_path, capsys):
    logs = tmp_path / "logs"
    target = logs / "600519" / "TradingAgentsStrategy_logs"
    target.mkdir(parents=True)
    (target / "full_states_log_2026-01-05.json").write_text(
        json.dumps(
            {
                "trade_date": "2026-01-05",
                "company_of_interest": "600519",
                "final_trade_decision": "Rating: Buy",
            }
        ),
        encoding="utf-8",
    )

    from scripts.evaluate_signals import main

    code = main(["--from-logs", "--plan", "--logs-dir", str(logs)])

    assert code == 0
    output = capsys.readouterr().out
    assert "saved rows:   1" in output
    assert "no LLM calls" in output
