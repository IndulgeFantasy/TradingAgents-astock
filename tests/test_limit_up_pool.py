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
