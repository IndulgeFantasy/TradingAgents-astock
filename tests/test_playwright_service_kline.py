"""Regression tests for playwright_service K-line routing/parsing.

These cover two real-data bugs found during a live smoke test:

- ``000001`` is Ping An Bank (Shenzhen), but the service treated it as the
  Shanghai Composite index because it was in ``_INDEX_CODES``.
- Beijing Stock Exchange codes (920xxx) were routed to the Shanghai page;
  active BSE K-lines therefore came back empty.  Legacy 4/8 BSE codes return
  a 10-field K-line row while active stocks return 11 fields.
"""

from __future__ import annotations

from playwright_service.server import (
    _INDEX_CODES,
    _kline_page_route,
    _parse_kline_record,
)


def test_000001_is_stock_not_index():
    assert "000001" not in _INDEX_CODES
    assert _kline_page_route("000001") == ("sz", "0")


def test_index_whitelist_routes():
    assert _kline_page_route("000300") == ("zs", "1")
    assert _kline_page_route("000905") == ("zs", "1")
    assert _kline_page_route("399001") == ("zs", "0")


def test_shanghai_and_shenzhen_stock_routes():
    assert _kline_page_route("600519") == ("sh", "1")
    assert _kline_page_route("688017") == ("sh", "1")
    assert _kline_page_route("000858") == ("sz", "0")
    assert _kline_page_route("002594") == ("sz", "0")
    assert _kline_page_route("300750") == ("sz", "0")


def test_beijing_stock_routes():
    # New BSE codes use quote.eastmoney.com/bj/920819.html (secid 0.920819).
    assert _kline_page_route("920819") == ("bj/", "0")
    # Legacy BSE codes use the sz page, but still secid 0.xxx.
    assert _kline_page_route("832000") == ("sz", "0")
    assert _kline_page_route("430047") == ("sz", "0")
    # 900xxx Shanghai B-shares must remain Shanghai, not BSE.
    assert _kline_page_route("900901") == ("sh", "1")


def test_parse_eleven_field_row():
    record = _parse_kline_record(
        "2026-12-08,1535.0,1512.47,1535.0,1510.15,20615,"
        "3134574217.0,1.62,-1.33,0.0,0.16"
    )
    assert record is not None
    assert record["date"] == "2026-12-08"
    assert record["close"] == 1512.47
    assert record["pctChg"] == -1.33
    assert record["turnover"] == 0.16


def test_parse_ten_field_legacy_bse_row():
    record = _parse_kline_record(
        "2017-03-29,2.18,2.18,2.18,2.18,400,100000.00,0.00,0.00,0.00"
    )
    assert record is not None
    assert record["close"] == 2.18
    assert record["turnover"] == 0.0


def test_parse_short_row_returns_none():
    assert _parse_kline_record("2026-12-08,1,2") is None
