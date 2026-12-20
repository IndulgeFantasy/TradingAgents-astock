"""The playwright profit-forecast vendor must not leak current consensus."""

from __future__ import annotations

from tradingagents.dataflows import playwright_vendor


def test_historical_profit_forecast_only_returns_dated_research_samples(monkeypatch, tmp_path):
    from tradingagents.dataflows import pit_store

    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    calls = {"count": 0}

    class FakeClient:
        def eps_forecast(self, ticker):
            calls["count"] += 1
            return {
                "success": True,
                "data": {
                    "summary_text": "当前摘要不可用",
                    "eps_summary": [
                        {"year": "2026", "avg": "9.99", "institution_count": 99}
                    ],
                    "np_summary": [{"year": "2026", "avg": "888.8"}],
                    "rating_distribution": [
                        {"rating": "买入", "count": 99},
                        {"rating": "卖出", "count": 1},
                    ],
                    "research_summaries": ["当前观点摘要"],
                    "rating_details": [
                        {
                            "rating": "买入",
                            "institution": "历史机构",
                            "date": "2025-12-20",
                            "title": "历史研报标题",
                        },
                        {
                            "rating": "卖出",
                            "institution": "未来机构",
                            "date": "2026-02-01",
                            "title": "未来研报标题",
                        },
                        {
                            "rating": "增持",
                            "institution": "无日期机构",
                            "date": "",
                            "title": "无日期研报标题",
                        },
                    ],
                    "institution_forecasts": [
                        {
                            "institution": "历史机构",
                            "analyst": "研究员A",
                            "report_date": "2025-12-20",
                            "eps_2026E": "1.23",
                        },
                        {
                            "institution": "未来机构",
                            "report_date": "2026-02-01",
                            "eps_2026E": "9.99",
                        },
                    ],
                },
            }

    monkeypatch.setattr(playwright_vendor, "_get_client", lambda: FakeClient())

    text = playwright_vendor.get_profit_forecast_playwright(
        "600519", "2026-01-05"
    )

    assert calls["count"] == 1
    assert "未来函数警告" in text
    assert "非一致预期" in text
    assert "历史研报标题" in text
    assert "历史机构" in text
    assert "未来研报标题" not in text
    assert "未来机构" not in text
    assert "无日期机构" not in text
    assert "9.99" not in text
    assert "888.8" not in text
    assert "当前观点摘要" not in text
    assert "Forward PE" not in text


def test_historical_profit_forecast_without_dated_samples_keeps_notice(monkeypatch, tmp_path):
    from tradingagents.dataflows import pit_store

    monkeypatch.setattr(pit_store, "get_data_cache_dir", lambda: tmp_path)
    class FakeClient:
        def eps_forecast(self, ticker):
            return {
                "success": True,
                "data": {
                    "eps_summary": [{"year": "2026", "avg": "9.99"}],
                    "rating_details": [
                        {
                            "rating": "买入",
                            "institution": "未来机构",
                            "date": "2026-02-01",
                            "title": "未来研报标题",
                        }
                    ],
                },
            }

    monkeypatch.setattr(playwright_vendor, "_get_client", lambda: FakeClient())
    text = playwright_vendor.get_profit_forecast_playwright(
        "600519", "2026-01-05"
    )
    assert "未来函数警告" in text
    assert "未找到截至分析日可确认发布日期的历史研报样本" in text
    assert "9.99" not in text
    assert "未来研报标题" not in text
