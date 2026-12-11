"""Historical news tools must not leak items published after the analysis date."""

from __future__ import annotations

from datetime import date

import pytest

from tradingagents.dataflows.news_time import (
    filter_news_as_of,
    parse_publish_date,
)


def test_parse_full_and_chinese_dates():
    ref = date(2026, 1, 5)
    assert parse_publish_date("2026-01-04 09:30:00", ref_date=ref) == date(2026, 1, 4)
    assert parse_publish_date("2026-01-04T09:30", ref_date=ref) == date(2026, 1, 4)
    assert parse_publish_date("2026年1月4日", ref_date=ref) == date(2026, 1, 4)
    assert parse_publish_date("1月4日", ref_date=ref) == date(2026, 1, 4)
    assert parse_publish_date("01-04 09:30", ref_date=ref) == date(2026, 1, 4)
    assert parse_publish_date("20260104", ref_date=ref) == date(2026, 1, 4)
    assert parse_publish_date("20260104093000", ref_date=ref) == date(2026, 1, 4)


def test_month_day_rolls_back_to_previous_year():
    ref = date(2026, 1, 5)
    # A December item read in January belongs to the previous year.
    assert parse_publish_date("12-20", ref_date=ref) == date(2025, 12, 20)


def test_infer_date_from_known_article_urls():
    from tradingagents.dataflows.news_time import infer_publish_date_from_url

    assert (
        infer_publish_date_from_url(
            "https://finance.eastmoney.com/a/202612113953264364.html"
        )
        == date(2026, 12, 11)
    )
    assert (
        infer_publish_date_from_url(
            "https://finance.sina.com.cn/stock/2026-01-05/doc-abc.shtml"
        )
        == date(2026, 1, 5)
    )
    assert infer_publish_date_from_url("https://example.com/a") is None


def test_relative_and_time_only_are_only_usable_today():
    today = date.today()
    assert parse_publish_date("3天前", ref_date=today) == today
    assert parse_publish_date("09:30", ref_date=today) == today
    assert parse_publish_date("3天前", ref_date=date(2026, 1, 5)) is None
    assert parse_publish_date("09:30", ref_date=date(2026, 1, 5)) is None


def test_filter_keeps_as_of_window_and_drops_undated_for_history():
    items = [
        {"title": "old", "time": "2025-12-01"},
        {"title": "kept", "time": "2026-01-04"},
        {"title": "future", "time": "2026-02-01"},
        {"title": "undated"},
    ]
    kept, dropped = filter_news_as_of(
        items, curr_date="2026-01-05", look_back_days=7, keys=("time",)
    )
    assert [item["title"] for item in kept] == ["kept"]
    assert dropped == 3


def test_filter_keeps_undated_items_for_today():
    today = date.today()
    items = [{"title": "now"}, {"title": "dated", "time": "2025-01-01"}]
    kept, dropped = filter_news_as_of(
        items, curr_date=today.isoformat(), look_back_days=7, keys=("time",)
    )
    assert len(kept) == 2
    assert dropped == 0


def test_get_news_filters_month_day_dates_and_undated_items(monkeypatch):
    from tradingagents.dataflows import a_stock

    monkeypatch.setattr(
        a_stock,
        "_fetch_news_eastmoney",
        lambda code: [
            {"title": "as-of news", "time": "01-04 09:00", "content": "", "url": ""},
            {"title": "future news", "time": "02-01 09:00", "content": "", "url": ""},
            {"title": "undated news", "time": "", "content": "", "url": ""},
        ],
    )

    text = a_stock.get_news("600519", "2026-01-01", "2026-01-05")

    assert "as-of news" in text
    assert "future news" not in text
    assert "undated news" not in text
    assert "略去 2 条" in text


def test_get_news_keeps_undated_items_for_today(monkeypatch):
    from datetime import timedelta

    from tradingagents.dataflows import a_stock

    today = date.today()
    monkeypatch.setattr(
        a_stock,
        "_fetch_news_eastmoney",
        lambda code: [
            {"title": "today news", "time": "09:30", "content": "", "url": ""},
            {"title": "undated news", "time": "", "content": "", "url": ""},
        ],
    )

    text = a_stock.get_news(
        "600519",
        (today - timedelta(days=7)).isoformat(),
        today.isoformat(),
    )

    assert "today news" in text
    assert "undated news" in text


def test_global_news_omits_current_items_for_historical_day(monkeypatch):
    from tradingagents.dataflows import a_stock

    class FakeClient:
        def global_news_cls(self, limit):
            return {
                "success": True,
                "data": [
                    {"title": "as-of item", "content": "", "time": "2026-01-04 10:00:00"},
                    {"title": "future item", "content": "", "time": "2026-02-01 10:00:00"},
                ],
            }

        def global_news_em(self, limit):
            return {
                "success": True,
                "data": [
                    {"title": "em as-of", "content": "", "time": "2026-01-03 10:00:00"},
                ],
            }

    monkeypatch.setattr("playwright_service.client.PlaywrightClient", FakeClient)

    text = a_stock.get_global_news("2026-01-05", look_back_days=7, limit=20)

    assert "as-of item" in text
    assert "future item" not in text
    assert "略去 1 条" in text


def test_stock_news_drops_future_and_undated_items(monkeypatch):
    from tradingagents.agents.utils import playwright_tools as pt

    class FakeClient:
        def stock_news_em(self, limit):
            return {
                "success": True,
                "total": 3,
                "data": [
                    {"title": "as-of", "time": "01-04 09:00", "section": "股市聚焦"},
                    {"title": "future", "time": "12-10 09:00", "section": "股市聚焦"},
                    {"title": "undated", "time": "", "section": "股市聚焦"},
                ],
            }

    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())
    text = pt.get_stock_news.invoke({"curr_date": "2026-01-05", "limit": 10})

    assert "as-of" in text
    assert "future" not in text
    assert "undated" not in text
    assert "已按发布日期过滤，略去 2 条" in text


def test_f10_news_drops_future_news_and_research(monkeypatch):
    from tradingagents.agents.utils import playwright_tools as pt

    class FakeClient:
        def stock_news_f10(self, code, limit):
            return {
                "success": True,
                "data": {
                    "total": 2,
                    "news": [
                        {"title": "as-of news", "date": "2026-01-04", "source": "iNews"},
                        {"title": "future news", "date": "2026-02-01", "source": "iNews"},
                    ],
                    "research_reports": [
                        {"rating": "买入", "report": "old report", "institution": "A", "date": "2025-12-01"},
                        {"rating": "买入", "report": "future report", "institution": "B", "date": "2026-02-01"},
                    ],
                },
            }

    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())
    text = pt.get_f10_news.invoke({"code": "600519", "curr_date": "2026-01-05", "limit": 10})

    assert "as-of news" in text
    assert "old report" in text
    assert "future news" not in text
    assert "future report" not in text


def test_web_search_drops_ai_summary_and_future_results(monkeypatch):
    from tradingagents.agents.utils import playwright_tools as pt
    from tradingagents.dataflows import config as config_module

    class FakeClient:
        def search_quark(self, query, count):
            return {
                "success": True,
                "count": 3,
                "ai_summary": "current summary",
                "results": [
                    {"title": "as-of result", "publish_time": "2026-01-04", "url": "u1"},
                    {"title": "future result", "publish_time": "2026-02-01", "url": "u2"},
                    {"title": "undated result", "publish_time": "", "url": "u3"},
                ],
            }

    monkeypatch.setattr(config_module, "get_config", lambda: {"search_engine": "quark"})
    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())

    text = pt.get_web_search.invoke(
        {"curr_date": "2026-01-05", "query": "test", "count": 10}
    )

    assert "as-of result" in text
    assert "future result" not in text
    assert "undated result" not in text
    assert "current summary" not in text
    assert "已略去 2 条" in text


def test_article_content_refuses_future_or_undated_for_history(monkeypatch):
    from tradingagents.agents.utils import playwright_tools as pt

    class FakeClient:
        def __init__(self, publish_time):
            self.publish_time = publish_time

        def fetch_article(self, url, max_chars):
            return {
                "success": True,
                "title": "article",
                "source_domain": "example.com",
                "publish_time": self.publish_time,
                "text": "BODY TEXT",
            }

    future = FakeClient("2026-02-01 10:00:00")
    monkeypatch.setattr(pt, "_get_client", lambda: future)
    text = pt.get_article_content.invoke(
        {"curr_date": "2026-01-05", "url": "https://example.com/future"}
    )
    assert "BODY TEXT" not in text
    assert "晚于分析日" in text

    undated = FakeClient("")
    monkeypatch.setattr(pt, "_get_client", lambda: undated)
    text = pt.get_article_content.invoke(
        {"curr_date": "2026-01-05", "url": "https://example.com/undated"}
    )
    assert "BODY TEXT" not in text
    assert "无法确认发布日期" in text

    as_of = FakeClient("2025-12-01 10:00:00")
    monkeypatch.setattr(pt, "_get_client", lambda: as_of)
    text = pt.get_article_content.invoke(
        {"curr_date": "2026-01-05", "url": "https://example.com/asof"}
    )
    assert "BODY TEXT" in text


def test_article_content_infers_date_from_eastmoney_url(monkeypatch):
    from tradingagents.agents.utils import playwright_tools as pt

    class FakeClient:
        def fetch_article(self, url, max_chars):
            return {
                "success": True,
                "title": "article",
                "source_domain": "finance.eastmoney.com",
                "publish_time": "",
                "text": "BODY TEXT",
            }

    monkeypatch.setattr(pt, "_get_client", lambda: FakeClient())
    text = pt.get_article_content.invoke(
        {
            "curr_date": "2026-01-05",
            "url": "https://finance.eastmoney.com/a/202612113953264364.html",
        }
    )
    assert "BODY TEXT" not in text
    assert "2026-12-11" in text
    assert "晚于分析日" in text
