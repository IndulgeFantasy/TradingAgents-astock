"""Regression tests for historical-date (as-of) filtering helpers."""

from __future__ import annotations

from datetime import date

from tradingagents.agents.utils.playwright_tools import (
    _fetch_days_covering,
    _filter_klines_as_of,
    _filter_quarterly_as_of,
    _filter_statement_periods_as_of,
    _statement_deadline,
)


def test_fetch_days_covering_old_date_fetches_more():
    assert _fetch_days_covering(30, date.today().isoformat()) == 30
    old = _fetch_days_covering(30, "2020-01-02")
    assert 30 < old <= 5000


def test_filter_klines_as_of_keeps_only_past_and_last_n():
    records = [
        {"date": "2026-09-25", "close": 1},
        {"date": "2026-09-26", "close": 2},
        {"date": "2026-09-29", "close": 3},
        {"date": "2026-09-30", "close": 4},
        {"date": "2026-10-08", "close": 5},
    ]
    out = _filter_klines_as_of(records, "2026-09-30", 3)
    assert [r["date"] for r in out] == ["2026-09-26", "2026-09-29", "2026-09-30"]


def test_statement_deadline_is_conservative_month_end():
    assert _statement_deadline("2026-03-31") == date(2026, 4, 30)
    assert _statement_deadline("2026-06-30") == date(2026, 8, 31)
    assert _statement_deadline("2026-09-30") == date(2026, 10, 31)
    assert _statement_deadline("2026-12-31") == date(2027, 4, 30)
    assert _statement_deadline("not-a-date") is None


def test_filter_quarterly_as_of_excludes_unpublished_q3():
    data = [
        {"period": "2026Q3", "report_date": "2026-09-30", "Revenue": 3},
        {"period": "2026Q2", "report_date": "2026-06-30", "Revenue": 2},
        {"period": "2026Q1", "report_date": "2026-03-31", "Revenue": 1},
    ]
    # On 2026-09-30, Q3 (deadline 10-31) is not yet treated as published.
    assert [e["period"] for e in _filter_quarterly_as_of(data, "2026-09-30")] == [
        "2026Q2",
        "2026Q1",
    ]
    # After the statutory deadline it is included.
    assert [e["period"] for e in _filter_quarterly_as_of(data, "2026-11-01")] == [
        "2026Q3",
        "2026Q2",
        "2026Q1",
    ]


def test_filter_statement_periods_keeps_item_alignment():
    st = {
        "periods": ["2026-09-30", "2026-06-30", "2026-03-31"],
        "items": {"Revenue": [3, 2, 1]},
        "yoy": {"Revenue": [30, 20, 10]},
    }
    out = _filter_statement_periods_as_of(st, "2026-09-30")
    assert out["periods"] == ["2026-06-30", "2026-03-31"]
    assert out["items"]["Revenue"] == [2, 1]
    assert out["yoy"]["Revenue"] == [20, 10]
