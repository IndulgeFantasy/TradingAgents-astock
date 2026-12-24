"""Eastmoney limit-up pool field parsing."""

from __future__ import annotations

from tradingagents.dataflows import a_stock


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def test_limit_up_pool_reads_eastmoney_short_keys(monkeypatch):
    payload = {
        "data": {
            "pool": [
                {
                    "c": "000721",
                    "n": "西安饮食",
                    "p": 9140,
                    "zdp": 9.98796558380127,
                    "lbc": 5,
                    "fbt": 92500,
                    "lbt": 92500,
                    "fund": 371787780,
                    "zbc": 0,
                    "hybk": "酒店餐饮",
                }
            ]
        }
    }
    monkeypatch.setattr(
        a_stock, "_em_get", lambda *args, **kwargs: _FakeResponse(payload)
    )

    text = a_stock.get_astock_limit_up_pool("2026-12-13", n=5)

    assert "000721" in text
    assert "西安饮食" in text
    assert "9.14" in text
    assert "酒店餐饮" in text
    assert "09:25:00" in text
    assert "5连板" in text


def test_limit_up_pool_drops_suspended_anomaly_rows(monkeypatch):
    payload = {
        "data": {
            "pool": [
                {
                    "c": "000721",
                    "n": "西安饮食",
                    "p": 9140,
                    "zdp": 9.98796558380127,
                    "amount": 123456,
                    "lbc": 5,
                    "fbt": 92500,
                    "lbt": 92500,
                    "fund": 371787780,
                    "zbc": 0,
                    "hybk": "酒店餐饮",
                },
                {
                    # Eastmoney historical pool may retain a suspended stock
                    # with -100%, zero amount/seal time/fund but lbc=2.
                    "c": "603360",
                    "n": "百傲化学",
                    "p": 13130,
                    "zdp": -100.0,
                    "amount": 0,
                    "lbc": 2,
                    "fbt": 0,
                    "lbt": 0,
                    "fund": 0,
                    "zbc": 0,
                    "hybk": "农化制品",
                },
            ]
        }
    }
    monkeypatch.setattr(
        a_stock, "_em_get", lambda *args, **kwargs: _FakeResponse(payload)
    )

    text = a_stock.get_astock_limit_up_pool("2026-12-22", n=20)

    assert "共 1 只涨停" in text
    assert "已剔除 1 条" in text
    assert "603360" not in text
    assert "-100.0%" not in text
    assert "N/A" not in text
    assert "5连板(1只)" in text
    assert "2连板" not in text


def test_limit_up_pool_retries_corrupted_duplicate_page(monkeypatch):
    def row(code: str, name: str, boards: int = 1) -> dict:
        return {
            "c": code,
            "m": 0,
            "n": name,
            "p": 10000,
            "zdp": 10.0,
            "amount": 1000,
            "lbc": boards,
            "fbt": 93000,
            "lbt": 93000,
            "fund": 1000000,
            "zbc": 0,
            "hybk": "测试",
        }

    responses = [
        {"data": {"pool": [row("000001", "A"), row("000001", "A")]}},
        {"data": {"pool": [row("000001", "A"), row("000002", "B")]}},
    ]
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(1)
        return _FakeResponse(responses[min(len(calls) - 1, 1)])

    monkeypatch.setattr(a_stock, "_em_get", fake_get)

    text = a_stock.get_astock_limit_up_pool("2026-12-22", n=20)

    assert len(calls) == 2
    assert "共 2 只涨停" in text
    assert "000001" in text and "000002" in text
    assert "已剔除" not in text


def test_limit_up_pool_retries_corrupted_page_up_to_two_times(monkeypatch):
    def row(code: str, name: str) -> dict:
        return {
            "c": code,
            "m": 0,
            "n": name,
            "p": 10000,
            "zdp": 10.0,
            "amount": 1000,
            "lbc": 1,
            "fbt": 93000,
            "lbt": 93000,
            "fund": 1000000,
            "zbc": 0,
            "hybk": "测试",
        }

    responses = [
        {"data": {"pool": [row("000001", "A"), row("000001", "A")]}},
        {"data": {"pool": [row("000001", "A"), row("000002", "B"), row("000001", "A")]}},
        {"data": {"pool": [row("000001", "A"), row("000002", "B")]}},
    ]
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(1)
        return _FakeResponse(responses[min(len(calls) - 1, len(responses) - 1)])

    monkeypatch.setattr(a_stock, "_em_get", fake_get)

    text = a_stock.get_astock_limit_up_pool("2026-12-22", n=20)

    assert len(calls) == 3
    assert "共 2 只涨停" in text
    assert "数据完整性警告" not in text
    assert "source_status: partial" not in text


def test_limit_up_pool_dedupes_when_retry_stays_duplicated(monkeypatch):
    row = {
        "c": "000001",
        "m": 0,
        "n": "A",
        "p": 10000,
        "zdp": 10.0,
        "amount": 1000,
        "lbc": 1,
        "fbt": 93000,
        "lbt": 93000,
        "fund": 1000000,
        "zbc": 0,
        "hybk": "测试",
    }
    payload = {"data": {"pool": [row, dict(row)]}}
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(1)
        return _FakeResponse(payload)

    monkeypatch.setattr(a_stock, "_em_get", fake_get)

    text = a_stock.get_astock_limit_up_pool("2026-12-22", n=20)

    assert len(calls) == 3
    assert "共 1 只涨停" in text
    assert "已剔除 1 条" in text
    assert "source_status: partial" in text
    assert "数据完整性警告" in text
    assert "已尝试 3 次" in text

    from tradingagents.dataflows.evidence_metadata import parse_metadata

    metadata = parse_metadata(text, tool_name="get_limit_up_pool")
    assert metadata["source_status"] == "partial"
    assert "涨停池完整性" in metadata["missing_items"]
    state = next(
        item
        for item in metadata["field_states"]
        if item["field"] == "涨停池完整性"
    )
    assert state["state"] == "missing"
    assert state["retryable"] is False
    assert "重复/缺行异常页" in state["reason"]
