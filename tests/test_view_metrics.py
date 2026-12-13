"""View-aware evaluation: relative alpha vs absolute raw."""

from __future__ import annotations

from tradingagents.evaluation.metrics import summarize
from tradingagents.evaluation.report import render_report


def _record(
    *,
    rating: str,
    absolute: str,
    rel20: str,
    rel60: str,
    alpha20: float,
    alpha60: float,
    raw20: float = 0.0,
    raw60: float,
    pos20: str | None = None,
    pos60: str | None = None,
    position_horizons: str = "legacy",
    conflict: bool = False,
    views: str = "dual",
):
    return {
        "date": "2026-08-24",
        "ticker": "600519",
        "rating": rating,
        "absolute_rating": absolute,
        "relative_rating_20d": rel20,
        "relative_rating_60d": rel60,
        "position_rating_20d": pos20,
        "position_rating_60d": pos60,
        "position_horizons": position_horizons,
        "conflict": conflict,
        "views": views,
        "outcomes": {
            "5": {"alpha": 0.0, "raw": 0.0},
            "20": {"alpha": alpha20, "raw": raw20},
            "60": {"alpha": alpha60, "raw": raw60},
        },
    }


def test_relative_alpha_uses_the_matching_horizon_rating():
    records = [
        _record(
            rating="Hold",
            absolute="Underweight",
            rel20="Outperform",
            rel60="Outperform",
            alpha20=0.02,
            alpha60=0.03,
            raw20=0.02,
            raw60=-0.01,
            pos20="Underweight",
            pos60="Hold",
            position_horizons="dual",
            conflict=True,
        ),
        _record(
            rating="Buy",
            absolute="Overweight",
            rel20="Underperform",
            rel60="Underperform",
            alpha20=0.01,
            alpha60=0.02,
            raw20=-0.01,
            raw60=0.04,
            pos20="Overweight",
            pos60="Overweight",
            position_horizons="dual",
            conflict=True,
        ),
        _record(
            rating="Hold",
            absolute="Hold",
            rel20="Neutral",
            rel60="Neutral",
            alpha20=0.01,
            alpha60=0.01,
            raw20=0.01,
            raw60=0.01,
            pos20="Hold",
            pos60="Hold",
            position_horizons="dual",
        ),
    ]

    summary = summarize(records, horizons=(5, 20, 60))
    views = summary["views"]

    # Relative 20d: +2% (Outperform) and -1% (Underperform), Neutral excluded.
    assert views["relative"]["20d"]["alpha"]["n"] == 2
    assert views["relative"]["20d"]["alpha"]["mean"] == 0.005
    # Relative 60d uses the 60d rating, not the 20d one.
    assert views["relative"]["60d"]["alpha"]["n"] == 2
    assert views["relative"]["60d"]["alpha"]["mean"] == 0.005
    # No relative rating at 5d.
    assert views["relative"].get("5d") is None

    # Absolute raw 60d: Underweight on -1% -> +1%, Overweight on +4% -> +4%.
    assert views["absolute"]["60"]["raw"]["n"] == 2
    assert views["absolute"]["60"]["raw"]["mean"] == 0.025
    assert views["absolute"]["primary_horizon"] == 60

    # Explicit position horizons: each rating is scored at its own horizon.
    # 20d: Underweight on +2%, Overweight on -1% -> 0% direction, n=2.
    assert views["position"]["20d"]["direction"]["n"] == 2
    assert views["position"]["20d"]["direction"]["mean"] == 0.0
    assert views["position"]["20d"]["raw"]["n"] == 2
    assert views["position"]["20d"]["raw"]["mean"] == -0.015
    # 60d: only the non-Hold record is directional, and it is right.
    assert views["position"]["60d"]["direction"]["n"] == 1
    assert views["position"]["60d"]["direction"]["mean"] == 1.0
    assert views["position"]["60d"]["raw"]["mean"] == 0.04
    # 5d is diagnostic only.
    assert views["position"]["5d"]["raw"]["n"] == 3
    assert views["position"]["5d"].get("diagnostic") is True
    assert views["position_modes"]["dual"] == 3

    # Both records disagree between absolute and relative views.
    assert views["conflict"]["n_both"] == 2
    assert views["conflict"]["n_sign_conflict"] == 2
    assert views["conflict"]["sign_conflict_rate"] == 1.0

    # 60d matrix: one both-right, one absolute-right/relative-wrong.
    matrix = views["matrix_60d"]
    assert matrix["n"] == 2
    assert matrix["abs_right_rel_right"] == 1
    assert matrix["abs_right_rel_wrong"] == 1
    assert matrix["abs_wrong_rel_right"] == 0
    assert matrix["abs_wrong_rel_wrong"] == 0


def test_legacy_records_have_no_relative_view():
    legacy = {
        "date": "2026-08-24",
        "ticker": "600519",
        "rating": "Buy",
        "absolute_rating": "Buy",
        "relative_rating_20d": None,
        "relative_rating_60d": None,
        "position_rating_20d": None,
        "position_rating_60d": None,
        "position_horizons": "legacy",
        "views": "legacy",
        "outcomes": {
            "5": {"alpha": 0.01, "raw": 0.01},
            "20": {"alpha": 0.02, "raw": 0.02},
            "60": {"alpha": 0.03, "raw": 0.03},
        },
    }
    summary = summarize([legacy], horizons=(5, 20, 60))
    views = summary["views"]
    assert views["relative"]["20d"]["alpha"]["n"] == 0
    assert views["relative"]["60d"]["alpha"]["n"] == 0
    assert views["absolute"]["60"]["raw"]["n"] == 1
    assert views["position"]["20d"]["direction"]["n"] == 0
    assert views["position"]["60d"]["direction"]["n"] == 0
    assert views["position_modes"]["legacy"] == 1
    assert views["modes"]["legacy"] == 1


def test_report_shows_both_position_horizons_without_picking_one():
    records = [
        _record(
            rating="Overweight",
            absolute="Hold",
            rel20="Neutral",
            rel60="Outperform",
            alpha20=-0.01,
            alpha60=0.03,
            raw20=-0.02,
            raw60=0.04,
            pos20="Underweight",
            pos60="Overweight",
            position_horizons="dual",
        )
    ]
    summary = summarize(records, horizons=(5, 20, 60))
    text = render_report(
        eval_id="smoke",
        dates=["2026-08-24"],
        tickers=["601318"],
        mode="pipeline",
        summary=summary,
        records=records,
        pipeline="x",
        model="x",
        horizons=(5, 20, 60),
    )
    assert "### Position horizon views" in text
    assert "20d tactical" in text
    assert "60d medium" in text
    assert "5d diagnostic" in text
    assert "neither is selected" in text
    assert "Position horizon modes: dual=1" in text
