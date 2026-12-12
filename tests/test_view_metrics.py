"""View-aware evaluation: relative alpha vs absolute raw."""

from __future__ import annotations

from tradingagents.evaluation.metrics import summarize


def _record(
    *,
    rating: str,
    absolute: str,
    rel20: str,
    rel60: str,
    alpha20: float,
    alpha60: float,
    raw60: float,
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
        "conflict": conflict,
        "views": views,
        "outcomes": {
            "5": {"alpha": 0.0, "raw": 0.0},
            "20": {"alpha": alpha20, "raw": 0.0},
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
            raw60=-0.01,
            conflict=True,
        ),
        _record(
            rating="Buy",
            absolute="Overweight",
            rel20="Underperform",
            rel60="Underperform",
            alpha20=0.01,
            alpha60=0.02,
            raw60=0.04,
            conflict=True,
        ),
        _record(
            rating="Hold",
            absolute="Hold",
            rel20="Neutral",
            rel60="Neutral",
            alpha20=0.01,
            alpha60=0.01,
            raw60=0.01,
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
    assert views["modes"]["legacy"] == 1
