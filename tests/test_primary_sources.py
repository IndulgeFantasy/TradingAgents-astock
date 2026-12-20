"""Tests for official primary-source adapters and tools."""

from __future__ import annotations

import json
import sys
import types
from datetime import date, datetime, timedelta, timezone

import pytest

from tradingagents.agents.utils import primary_source_tools as tools
from tradingagents.dataflows.primary_sources import (
    cache,
    cninfo,
    gov_policy,
    official_news,
    pdf,
)
from tradingagents.tool_catalog import ANALYST_TOOL_NAMES


def _ms(day: str) -> int:
    dt = datetime.fromisoformat(day).replace(tzinfo=timezone(timedelta(hours=8)))
    return int(dt.timestamp() * 1000)


IDENTITY = {
    "code": "600360",
    "name": "华微电子",
    "org_id": "gssh0600360",
    "category": "A股",
    "column": "sse",
}


def _pages_doc(text="", *, page_count=1, status="ok", error=""):
    pages = (
        [{"page": 1, "text": text}]
        if status == "ok" and text
        else []
    )
    return {
        "parser": "pypdf",
        "page_count": page_count,
        "pages_scanned": page_count,
        "pages": pages,
        "text_status": status,
        "error": error,
    }


@pytest.fixture(autouse=True)
def _isolate_primary_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "get_data_cache_dir", lambda: tmp_path)


def test_cninfo_timestamp_and_column_mapping():
    assert cninfo._timestamp_to_date(_ms("2026-12-01")) == "2026-12-01"
    assert cninfo._timestamp_to_date(0) is None
    assert cninfo._column_for("gssh0600360", "600360") == "sse"
    assert cninfo._column_for("gssz0000001", "000001") == "szse"
    assert cninfo._column_for("gsbj830799", "830799") == "bj"


def test_fetch_company_announcements_filters_and_sorts(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
        },
        {
            "announcementId": "a2",
            "announcementTitle": "关于减持计划的公告",
            "announcementTime": _ms("2026-11-30"),
            "adjunctUrl": "finalpage/2026-11-30/a2.PDF",
        },
        {
            "announcementId": "a3",
            "announcementTitle": "未来公告",
            "announcementTime": _ms("2026-12-03"),
        },
        {
            "announcementId": "a4",
            "announcementTitle": "无日期公告",
            "announcementTime": 0,
        },
        {
            "announcementId": "a5",
            "announcementTitle": "窗口外旧公告",
            "announcementTime": _ms("2026-11-01"),
        },
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": len(rows), "announcements": rows},
    )

    result = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=5,
        limit=10,
        refresh=True,
    )

    assert result["status"] == "ok"
    assert result["company_name"] == "华微电子"
    assert [item["document_id"] for item in result["items"]] == ["a1", "a2"]
    assert result["items"][0]["publish_date"] == "2026-12-01"
    assert result["items"][0]["url"] == (
        "https://static.cninfo.com.cn/finalpage/2026-12-01/a1.PDF"
    )
    assert result["items"][0]["source_level"] == "primary"
    assert result["dropped_after"] == 1
    assert result["dropped_undated"] == 1
    assert result["dropped_filtered"] == 1


def test_fetch_company_announcements_category_keyword_and_empty(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
        },
        {
            "announcementId": "a2",
            "announcementTitle": "控股股东减持计划公告",
            "announcementTime": _ms("2026-11-30"),
        },
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": len(rows), "announcements": rows},
    )
    result = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, category="减持", refresh=True
    )
    assert result["status"] == "ok"
    assert [i["document_id"] for i in result["items"]] == ["a2"]
    assert result["items"][0]["category"] == "减持"

    monkeypatch.setattr(
        cninfo, "_query_page", lambda *a, **kw: {"totalAnnouncement": 0, "announcements": []}
    )
    empty = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, keyword="不存在", refresh=True
    )
    assert empty["status"] == "empty"
    assert empty["items"] == []


def test_fetch_company_announcements_unavailable(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)

    def _boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(cninfo, "_query_page", _boom)
    result = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, refresh=True
    )
    assert result["status"] == "unavailable"
    assert "network down" in result["error"]
    assert result["items"] == []


def test_fetch_company_announcements_full_text(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {
            "totalAnnouncement": 1,
            "announcements": [
                {
                    "announcementId": "a1",
                    "announcementTitle": "年度报告",
                    "announcementTime": _ms("2026-12-01"),
                    "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
                }
            ],
        },
    )
    monkeypatch.setattr(cninfo, "_download_pdf", lambda url: (b"%PDF-fake", ""))
    monkeypatch.setattr(
        cninfo,
        "extract_pdf_pages",
        lambda content, **kwargs: _pages_doc("公告正文内容"),
    )
    result = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text=True, refresh=True
    )
    item = result["items"][0]
    assert item["text_status"] == "ok"
    assert item["text_parser"] == "pypdf"
    assert item["body_text"] == "公告正文内容"
    assert item["page_count"] == 1


def test_normalize_full_text_mode():
    assert cninfo.normalize_full_text_mode(True) == "always"
    assert cninfo.normalize_full_text_mode(False) == "never"
    assert cninfo.normalize_full_text_mode("auto") == "auto"
    assert cninfo.normalize_full_text_mode("always") == "always"
    assert cninfo.normalize_full_text_mode("false") == "never"
    assert cninfo.normalize_full_text_mode(None) == "auto"


def test_fetch_company_announcements_auto_limits_bodies_and_reuses_pdf_cache(
    monkeypatch,
):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
        },
        {
            "announcementId": "a2",
            "announcementTitle": "关于减持计划的公告",
            "announcementTime": _ms("2026-11-30"),
            "adjunctUrl": "finalpage/2026-11-30/a2.PDF",
        },
        {
            "announcementId": "a3",
            "announcementTitle": "关于限售股解禁上市流通的公告",
            "announcementTime": _ms("2026-11-29"),
            "adjunctUrl": "finalpage/2026-11-29/a3.PDF",
        },
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {
            "totalAnnouncement": len(rows),
            "announcements": rows,
        },
    )
    downloaded: list[str] = []

    def fake_download(url):
        downloaded.append(url)
        return ("PDF:" + url).encode("utf-8"), ""

    monkeypatch.setattr(cninfo, "_download_pdf", fake_download)
    monkeypatch.setattr(
        cninfo,
        "extract_pdf_pages",
        lambda content, **kwargs: _pages_doc("正文:" + content.decode("utf-8")),
    )

    result = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        limit=10,
        include_full_text="auto",
        full_text_limit=2,
        focus_keyword="解禁",
        refresh=True,
    )
    assert result["full_text_mode"] == "auto"
    assert result["full_text_limit"] == 2
    # focus keyword prioritizes the 解禁 announcement, then a1.
    assert {url.rsplit("/", 1)[-1] for url in downloaded} == {"a3.PDF", "a1.PDF"}
    by_id = {item["document_id"]: item for item in result["items"]}
    assert by_id["a3"]["text_status"] == "ok"
    assert "解禁" in by_id["a3"]["body_text"] or "a3.PDF" in by_id["a3"]["body_text"]
    assert by_id["a3"]["body_chars"] == len(by_id["a3"]["body_text"])
    assert by_id["a1"]["text_status"] == "ok"
    assert by_id["a2"]["text_status"] == "skipped_limit"
    assert by_id["a2"]["body_text"] == ""

    # Different limit -> outer cache miss, but URL-level PDF text cache avoids
    # re-downloading a1/a3; only a2 is fetched.
    expanded = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        limit=10,
        include_full_text="auto",
        full_text_limit=3,
        focus_keyword="解禁",
    )
    assert len(downloaded) == 3
    assert downloaded[-1].endswith("a2.PDF")
    assert all(item["text_status"] == "ok" for item in expanded["items"])

    # Explicit False never downloads PDFs.
    downloaded.clear()
    listed = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        limit=10,
        include_full_text=False,
        refresh=True,
    )
    assert downloaded == []
    assert listed["full_text_mode"] == "never"
    assert all("text_status" not in item for item in listed["items"])


def test_fetch_company_announcements_does_not_cache_pdf_download_failure(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
        }
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": 1, "announcements": rows},
    )
    attempts = {"n": 0}

    def flaky_download(url):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return None, "temporary reset"
        return b"%PDF-fake", ""

    monkeypatch.setattr(cninfo, "_download_pdf", flaky_download)
    monkeypatch.setattr(
        cninfo,
        "extract_pdf_pages",
        lambda content, **kwargs: _pages_doc("恢复后的公告正文"),
    )
    first = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text="auto"
    )
    assert first["items"][0]["text_status"] == "download_failed"
    assert first["items"][0]["body_text"] == ""

    second = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text="auto"
    )
    assert attempts["n"] == 2
    assert second["items"][0]["text_status"] == "ok"
    assert second["items"][0]["body_text"] == "恢复后的公告正文"


def test_company_announcements_tool_defaults_to_auto_and_forwards_limits(monkeypatch):
    captured = {}

    def fake_fetch(*args, **kwargs):
        captured.update(kwargs)
        return {
            "status": "ok",
            "source": "巨潮资讯网",
            "source_level": "primary",
            "ticker": "600360",
            "as_of": "2026-12-15",
            "start_date": "2026-11-15",
            "end_date": "2026-12-15",
            "full_text_mode": "auto",
            "full_text_limit": 3,
            "focus_keyword": kwargs.get("focus_keyword", ""),
            "items": [
                {
                    "document_id": "a1",
                    "title": "控股股东减持计划公告",
                    "publish_date": "2026-12-01",
                    "category": "减持",
                    "url": "https://static.cninfo.com.cn/finalpage/2026-12-01/a1.PDF",
                    "text_status": "ok",
                    "text_parser": "pypdf",
                    "body_text": "本次拟减持不超过总股本 1%。",
                    "body_chars": 16,
                }
            ],
        }

    monkeypatch.setattr(tools, "fetch_company_announcements", fake_fetch)
    text, artifact = tools.get_company_announcements.func(
        "600360", "2026-12-15", 30, "减持", "减持"
    )
    assert captured["include_full_text"] == "auto"
    assert captured["full_text_limit"] == 3
    assert captured["focus_keyword"] == "减持"
    assert "正文提取: auto（最多 3 条）" in text
    assert "本次拟减持不超过总股本 1%。" in text
    assert artifact is not None
    assert artifact.payload["full_text_mode"] == "auto"
    assert any("full_text_mode=auto" in note for note in artifact.provenance.notes)


def test_company_announcements_tool_forwards_document_id_and_refresh(monkeypatch):
    captured = {}

    def fake_fetch(*args, **kwargs):
        captured.update(kwargs)
        return {
            "status": "empty",
            "source": "巨潮资讯网",
            "ticker": "600360",
            "as_of": "2026-12-15",
            "start_date": "2026-11-15",
            "end_date": "2026-12-15",
            "items": [],
        }

    monkeypatch.setattr(tools, "fetch_company_announcements", fake_fetch)
    text, artifact = tools.get_company_announcements.func(
        "600360",
        "2026-12-15",
        document_id="a1",
        refresh=True,
        full_text_limit=7,
    )
    assert captured["document_id"] == "a1"
    assert captured["refresh"] is True
    assert captured["full_text_limit"] == 7
    assert artifact is not None
    assert "指定公告 a1 不在当前日期窗口内" in text


def test_company_announcements_renders_focus_window_and_status_failures():
    body = ("前文说明。" * 900) + "本次减持目标数量为 100 万股。" + ("补充条款。" * 400)
    result = {
        "status": "ok",
        "source": "巨潮资讯网",
        "ticker": "600360",
        "as_of": "2026-12-15",
        "start_date": "2026-11-15",
        "end_date": "2026-12-15",
        "full_text_mode": "auto",
        "full_text_limit": 3,
        "focus_keyword": "目标数量",
        "items": [
            {
                "document_id": "a1",
                "title": "减持计划公告",
                "publish_date": "2026-12-01",
                "category": "减持",
                "url": "https://static.cninfo.com.cn/a1.PDF",
                "text_status": "ok",
                "text_parser": "pypdf",
                "body_text": body,
                "body_chars": len(body),
            },
            {
                "document_id": "a2",
                "title": "扫描件公告",
                "publish_date": "2026-11-30",
                "category": "其他",
                "url": "https://static.cninfo.com.cn/a2.PDF",
                "text_status": "scanned",
                "text_error": "未抽取到文本（可能是扫描件/图片 PDF）",
                "body_text": "",
            },
        ],
    }
    text = tools._render_company_announcements(
        result,
        ticker="600360",
        include_full_text="auto",
    )
    assert (
        "# 正文提取: auto（最多 3 条）；已抽取正文 1 条，策略性跳过 0 条，"
        "失败/未抽取 1 条"
    ) in text
    assert "目标数量为 100 万股" in text
    assert "正文已截断" in text
    assert "正文提取: scanned（未抽取到文本" in text


def test_company_announcements_renderer_separates_skipped_limit_from_failures():
    result = {
        "status": "ok",
        "source": "巨潮资讯网",
        "ticker": "600360",
        "as_of": "2026-12-15",
        "start_date": "2026-11-15",
        "end_date": "2026-12-15",
        "full_text_mode": "auto",
        "full_text_limit": 1,
        "items": [
            {
                "document_id": "a1",
                "title": "业绩公告",
                "publish_date": "2026-12-01",
                "category": "业绩",
                "url": "https://static.cninfo.com.cn/a1.PDF",
                "text_status": "ok",
                "body_text": "正文",
                "body_chars": 2,
            },
            {
                "document_id": "a2",
                "title": "其他公告",
                "publish_date": "2026-11-30",
                "category": "其他",
                "url": "https://static.cninfo.com.cn/a2.PDF",
                "text_status": "skipped_limit",
            },
        ],
    }
    text = tools._render_company_announcements(
        result, ticker="600360", include_full_text="auto"
    )
    assert "已抽取正文 1 条，策略性跳过 1 条，失败/未抽取 0 条" in text


def test_company_announcements_document_id_out_of_window_message(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {
            "totalAnnouncement": 1,
            "announcements": [
                {
                    "announcementId": "a1",
                    "announcementTitle": "近期公告",
                    "announcementTime": _ms("2026-12-01"),
                    "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
                }
            ],
        },
    )
    result = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        document_id="old-id",
    )
    assert result["status"] == "empty"
    assert result["document_lookup"] == "not_in_window"
    assert "old-id" in result["document_lookup_message"]
    text = tools._render_company_announcements(
        result, ticker="600360", include_full_text="never"
    )
    assert "old-id" in text
    assert "不在当前日期窗口" in text


def test_pdf_extract_focus_keyword_scans_deep_pages(monkeypatch):
    fake = types.ModuleType("pypdf")

    class _Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class PdfReader:
        def __init__(self, stream):
            self.pages = [
                _Page(f"第{i}页普通内容" + "填充" * 20) for i in range(1, 31)
            ]
            self.pages[24] = _Page("第25页 前文 目标数量为100万股 后文")
            self.is_encrypted = False

    fake.PdfReader = PdfReader
    monkeypatch.setitem(sys.modules, "pypdf", fake)
    result = pdf.extract_pdf_text(
        b"%PDF-fake",
        max_pages=20,
        max_chars=5000,
        focus_keyword="目标数量",
    )
    assert result["text_status"] == "ok"
    assert result["focus_hits"] >= 1
    assert 25 in result["focus_pages"]
    assert "第25页" in result["text"]
    assert "目标数量为100万股" in result["text"]


def test_pdf_focus_counts_all_hits_and_pages_beyond_snippet_cap(monkeypatch):
    fake = types.ModuleType("pypdf")

    class _Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class PdfReader:
        def __init__(self, stream):
            self.pages = [
                _Page(f"第{i}页 目标 命中") for i in range(1, 13)
            ]
            self.is_encrypted = False

    fake.PdfReader = PdfReader
    monkeypatch.setitem(sys.modules, "pypdf", fake)
    many = pdf.extract_pdf_text(
        b"%PDF-fake", max_pages=20, max_chars=20_000, focus_keyword="目标"
    )
    assert many["focus_hits"] == 12
    assert many["focus_pages"] == list(range(1, 13))
    lines = [
        line for line in many["text"].splitlines() if line.startswith("[第")
    ]
    assert len(lines) == 8
    assert many["truncated"] is True

    class ExactEightReader(PdfReader):
        def __init__(self, stream):
            self.pages = [
                _Page(f"第{i}页 目标 命中") for i in range(1, 9)
            ]
            self.is_encrypted = False

    fake.PdfReader = ExactEightReader
    exact = pdf.extract_pdf_text(
        b"%PDF-fake", max_pages=20, max_chars=20_000, focus_keyword="目标"
    )
    assert exact["focus_hits"] == 8
    assert exact["focus_pages"] == list(range(1, 9))
    assert len(
        [line for line in exact["text"].splitlines() if line.startswith("[第")]
    ) == 8
    assert exact["truncated"] is False


def test_company_announcements_focus_queries_share_document_cache(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于减持计划的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
        }
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": 1, "announcements": rows},
    )
    calls = {"download": 0, "extract": 0}

    def fake_download(url):
        calls["download"] += 1
        return b"%PDF-fake", ""

    def fake_pages(content, **kwargs):
        calls["extract"] += 1
        return {
            "parser": "pypdf",
            "page_count": 2,
            "pages_scanned": 2,
            "pages": [
                {"page": 1, "text": "前文 目标A 内容"},
                {"page": 2, "text": "后文 目标B 内容"},
            ],
            "text_status": "ok",
            "error": "",
        }

    monkeypatch.setattr(cninfo, "_download_pdf", fake_download)
    monkeypatch.setattr(cninfo, "extract_pdf_pages", fake_pages)

    first = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        include_full_text="auto",
        focus_keyword="目标A",
    )
    item_a = first["items"][0]
    assert item_a["text_status"] == "ok"
    assert "目标A" in item_a["body_text"]
    assert item_a["focus_pages"] == [1]

    second = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        include_full_text="auto",
        focus_keyword="目标B",
    )
    item_b = second["items"][0]
    assert item_b["text_status"] == "ok"
    assert "目标B" in item_b["body_text"]
    assert item_b["focus_pages"] == [2]
    # A different focus keyword reuses the cached page document.
    assert calls == {"download": 1, "extract": 1}

    refreshed = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        include_full_text="auto",
        focus_keyword="目标B",
        refresh=True,
    )
    assert refreshed["items"][0]["text_status"] == "ok"
    assert calls == {"download": 2, "extract": 2}


def test_company_announcements_parse_failure_cached_briefly_and_cache_errors_fall_back(
    monkeypatch,
):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
        }
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": 1, "announcements": rows},
    )
    calls = {"download": 0, "extract": 0}

    def fake_download(url):
        calls["download"] += 1
        return b"%PDF-fake", ""

    def parse_failed_pages(content, **kwargs):
        calls["extract"] += 1
        return _pages_doc(
            "", status="parse_failed", error="encrypted PDF"
        )

    monkeypatch.setattr(cninfo, "_download_pdf", fake_download)
    monkeypatch.setattr(cninfo, "extract_pdf_pages", parse_failed_pages)
    first = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text="auto"
    )
    second = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text="auto"
    )
    assert first["items"][0]["text_status"] == "parse_failed"
    assert second["items"][0]["text_status"] == "parse_failed"
    # Deterministic parse failure is cached with short TTL, avoiding a second
    # download/extraction.
    assert calls == {"download": 1, "extract": 1}

    original_cached_payload = cninfo.cached_payload

    def broken_document_cache(namespace, *args, **kwargs):
        if namespace == "cninfo_pdf_document":
            raise OSError("cache disk failure")
        return original_cached_payload(namespace, *args, **kwargs)

    monkeypatch.setattr(cninfo, "cached_payload", broken_document_cache)
    monkeypatch.setattr(
        cninfo,
        "extract_pdf_pages",
        lambda content, **kwargs: _pages_doc("缓存故障时仍可解析的正文"),
    )
    fallback = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        include_full_text="auto",
        refresh=True,
    )
    item = fallback["items"][0]
    assert item["text_status"] == "ok"
    assert "缓存故障时仍可解析的正文" in item["body_text"]

    def exploding_pages(content, **kwargs):
        raise RuntimeError("parser blew up")

    monkeypatch.setattr(cninfo, "extract_pdf_pages", exploding_pages)
    failed = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        include_full_text="auto",
        refresh=True,
    )
    failed_item = failed["items"][0]
    assert failed_item["text_status"] == "parse_failed"
    assert "parser blew up" in failed_item["text_error"]


def test_company_announcements_document_id_and_category_priority(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "其他事项公告",
            "announcementTime": _ms("2026-12-03"),
            "adjunctUrl": "finalpage/2026-12-03/a1.PDF",
        },
        {
            "announcementId": "a2",
            "announcementTitle": "关于减持计划的公告",
            "announcementTime": _ms("2026-12-02"),
            "adjunctUrl": "finalpage/2026-12-02/a2.PDF",
        },
        {
            "announcementId": "a3",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a3.PDF",
        },
        {
            "announcementId": "a4",
            "announcementTitle": "关于限售股解禁的公告",
            "announcementTime": _ms("2026-11-30"),
            "adjunctUrl": "finalpage/2026-11-30/a4.PDF",
        },
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": len(rows), "announcements": rows},
    )
    downloaded: list[str] = []

    def fake_download(url):
        downloaded.append(url)
        return b"%PDF-fake", ""

    monkeypatch.setattr(cninfo, "_download_pdf", fake_download)
    monkeypatch.setattr(
        cninfo,
        "extract_pdf_pages",
        lambda content, **kwargs: _pages_doc("正文内容"),
    )
    only = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-05",
        look_back_days=10,
        include_full_text="auto",
        document_id="a2",
        refresh=True,
    )
    assert [item["document_id"] for item in only["items"]] == ["a2"]
    assert only["items"][0]["text_status"] == "ok"

    downloaded.clear()
    prioritized = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-05",
        look_back_days=10,
        include_full_text="auto",
        full_text_limit=1,
        refresh=True,
    )
    # Without focus keyword, material 业绩 category beats newer 其他/减持 items.
    assert [url.rsplit("/", 1)[-1] for url in downloaded] == ["a3.PDF"]
    by_id = {item["document_id"]: item for item in prioritized["items"]}
    assert by_id["a3"]["text_status"] == "ok"
    assert by_id["a1"]["text_status"] == "skipped_limit"


def test_company_announcements_refresh_bypasses_pdf_cache(monkeypatch):
    monkeypatch.setattr(cninfo, "resolve_company_identity", lambda *a, **k: IDENTITY)
    rows = [
        {
            "announcementId": "a1",
            "announcementTitle": "关于业绩说明会的公告",
            "announcementTime": _ms("2026-12-01"),
            "adjunctUrl": "finalpage/2026-12-01/a1.PDF",
        }
    ]
    monkeypatch.setattr(
        cninfo,
        "_query_page",
        lambda *a, **kw: {"totalAnnouncement": 1, "announcements": rows},
    )
    calls = {"n": 0}

    def fake_download(url):
        calls["n"] += 1
        return b"%PDF-fake", ""

    monkeypatch.setattr(cninfo, "_download_pdf", fake_download)
    monkeypatch.setattr(
        cninfo,
        "extract_pdf_pages",
        lambda content, **kwargs: _pages_doc("公告正文"),
    )
    first = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text="auto"
    )
    second = cninfo.fetch_company_announcements(
        "600360", "2026-12-02", look_back_days=10, include_full_text="auto"
    )
    assert first["count"] == second["count"] == 1
    assert calls["n"] == 1
    refreshed = cninfo.fetch_company_announcements(
        "600360",
        "2026-12-02",
        look_back_days=10,
        include_full_text="auto",
        refresh=True,
    )
    assert refreshed["count"] == 1
    assert calls["n"] == 2


def test_pdf_extract_with_fake_pypdf(monkeypatch):
    fake = types.ModuleType("pypdf")

    class _Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class PdfReader:
        def __init__(self, stream):
            self.pages = [_Page("第一页文本"), _Page("第二页文本"), _Page("第三页文本")]
            self.is_encrypted = False

    fake.PdfReader = PdfReader
    monkeypatch.setitem(sys.modules, "pypdf", fake)
    result = pdf.extract_pdf_text(b"%PDF-fake", max_pages=2, max_chars=200)
    assert result["text_status"] == "ok"
    assert result["page_count"] == 3
    assert result["truncated"] is True
    assert result["text_chars"] <= 200

    class EmptyReader(PdfReader):
        def __init__(self, stream):
            self.pages = [_Page("")] * 2
            self.is_encrypted = False

    fake.PdfReader = EmptyReader
    empty = pdf.extract_pdf_text(b"%PDF-fake")
    assert empty["text_status"] == "scanned"

    monkeypatch.setitem(sys.modules, "pypdf", None)
    missing = pdf.extract_pdf_text(b"%PDF-fake")
    assert missing["text_status"] == "parser_unavailable"


def test_company_announcements_tool_validation_and_artifact(monkeypatch):
    result = {
        "status": "ok",
        "source": "巨潮资讯网",
        "source_level": "primary",
        "ticker": "600360",
        "company_name": "华微电子",
        "as_of": "2026-12-15",
        "start_date": "2026-11-15",
        "end_date": "2026-12-15",
        "items": [
            {
                "document_id": "1225696005",
                "title": "吉林华微电子股份有限公司关于召开2026年第三季度业绩说明会的公告",
                "publish_date": "2026-12-01",
                "category": "业绩",
                "url": "https://static.cninfo.com.cn/finalpage/2026-12-01/1225696005.PDF",
            }
        ],
    }
    monkeypatch.setattr(tools, "fetch_company_announcements", lambda *a, **k: result)
    text, artifact = tools.get_company_announcements.func(
        "600360", "2026-12-15", 30, "", "", 10, False
    )
    assert "巨潮资讯网" in text
    assert "2026-12-01" in text
    assert "数据源" in text
    assert artifact is not None
    assert artifact.provenance.source == "巨潮资讯网"
    assert artifact.provenance.as_of == "2026-12-15"
    assert artifact.provenance.source_level == "primary"
    assert artifact.provenance.source_status == "ok"

    invalid, invalid_artifact = tools.get_company_announcements.func(
        "华微电子", "2026-12-15"
    )
    assert invalid.startswith("Invalid ticker")
    assert invalid_artifact is None


def test_policy_documents_filters_merge_and_agency_alias(monkeypatch):
    gw_rows = [
        {
            "id": "gw1",
            "title": "国务院关于集成电路产业发展的通知",
            "puborg": "国务院",
            "pcode": "国发〔2026〕1号",
            "pubtimeStr": "2026.12.01",
            "summary": "政策摘要",
            "url": "https://www.gov.cn/zhengce/content/202612/content_1.htm",
        },
        {
            "id": "future",
            "title": "未来文件",
            "puborg": "国务院",
            "pubtimeStr": "2026.12.20",
        },
    ]
    bm_rows = [
        {
            "id": "bm1",
            "title": "工业和信息化部关于功率半导体产业的通知",
            "puborg": "工业和信息化部办公厅",
            "pcode": "工信厅函〔2026〕9号",
            "pubtimeStr": "2026.12.02",
            "url": "https://www.gov.cn/zhengce/zhengceku/202612/content_2.htm",
        },
        {
            "id": "undated",
            "title": "无日期政策",
            "puborg": "工业和信息化部",
            "pubtimeStr": "",
            "pubtime": 0,
        },
    ]

    def _query(query, *, library_type, **kwargs):
        rows = gw_rows if library_type == "zhengcelibrary_gw" else bm_rows
        return {
            "code": 200,
            "searchVO": {"totalCount": len(rows), "listVO": rows},
        }

    monkeypatch.setattr(gov_policy, "_query_library_page", _query)
    result = gov_policy.fetch_policy_documents(
        "半导体", "2026-12-10", look_back_days=30, refresh=True
    )
    assert result["status"] == "ok"
    assert [i["document_id"] for i in result["items"]] == ["bm1", "gw1"]
    assert result["items"][0]["level"] == "部门文件"
    assert result["items"][1]["level"] == "国务院文件"
    assert result["items"][1]["publish_date"] == "2026-12-01"
    assert result["items"][0]["agency"] == "工业和信息化部办公厅"
    assert result["dropped_after"] == 1
    assert result["dropped_undated"] == 1

    filtered = gov_policy.fetch_policy_documents(
        "半导体",
        "2026-12-10",
        look_back_days=30,
        agencies="工信部",
        levels="部门",
        refresh=True,
    )
    assert [i["document_id"] for i in filtered["items"]] == ["bm1"]


def test_policy_documents_empty_and_unavailable(monkeypatch):
    monkeypatch.setattr(
        gov_policy,
        "_query_library_page",
        lambda *a, **kw: {"code": 200, "searchVO": {"totalCount": 0, "listVO": []}},
    )
    empty = gov_policy.fetch_policy_documents("无匹配政策", "2026-12-10", refresh=True)
    assert empty["status"] == "empty"

    def _boom(*args, **kwargs):
        raise RuntimeError("gov.cn down")

    monkeypatch.setattr(gov_policy, "_query_library_page", _boom)
    unavailable = gov_policy.fetch_policy_documents(
        "半导体", "2026-12-10", refresh=True
    )
    assert unavailable["status"] == "unavailable"
    assert "gov.cn down" in unavailable["error"]


def test_policy_multi_keyword_empty_auto_splits_and_merges(monkeypatch):
    calls: list[str] = []

    def fake_query(query, *, library_type, **kwargs):
        calls.append(query)
        if query == "信息通信 算力":
            rows = [
                {
                    "id": "noise",
                    "title": "无关城市治理文件",
                    "puborg": "某部",
                    "pubtimeStr": "2026.12.01",
                    "summary": "完全无关内容",
                    "url": "https://www.gov.cn/zhengce/content/noise.htm",
                }
            ]
        elif query == "信息通信":
            rows = [
                {
                    "id": "info",
                    "title": "工业和信息化部关于推进信息通信业发展的通知",
                    "puborg": "工业和信息化部",
                    "pubtimeStr": "2026.12.01",
                    "summary": "推动信息通信业高质量发展",
                    "url": "https://www.gov.cn/zhengce/zhengceku/info.htm",
                }
            ]
        elif query == "算力":
            rows = [
                {
                    "id": "power",
                    "title": "国家发展改革委关于算力基础设施建设的通知",
                    "puborg": "国家发展和改革委员会",
                    "pubtimeStr": "2026.12.02",
                    "summary": "统筹算力基础设施布局",
                    "url": "https://www.gov.cn/zhengce/zhengceku/power.htm",
                }
            ]
        else:
            rows = []
        return {
            "code": 200,
            "searchVO": {"totalCount": len(rows), "listVO": rows},
        }

    monkeypatch.setattr(gov_policy, "_query_library_page", fake_query)
    result = gov_policy.fetch_policy_documents(
        "信息通信 算力",
        "2026-12-10",
        look_back_days=30,
        limit=10,
        include_official_news=False,
        refresh=True,
    )
    assert result["status"] == "ok"
    assert result["fallback_split"] is True
    assert result["searched_queries"] == ["信息通信 算力", "信息通信", "算力"]
    assert {item["document_id"] for item in result["items"]} == {"info", "power"}
    by_id = {item["document_id"]: item for item in result["items"]}
    assert by_id["info"]["matched_tokens"] == ["信息通信"]
    assert by_id["power"]["matched_tokens"] == ["算力"]
    assert "信息通信" in calls and "算力" in calls


def test_policy_combined_query_hit_skips_split(monkeypatch):
    calls: list[str] = []

    def fake_query(query, *, library_type, **kwargs):
        calls.append(query)
        rows = [
            {
                "id": "both",
                "title": "信息通信与算力协同发展行动方案",
                "puborg": "工业和信息化部",
                "pubtimeStr": "2026.12.02",
                "summary": "统筹信息通信和算力基础设施建设",
                "url": "https://www.gov.cn/zhengce/zhengceku/both.htm",
            }
        ]
        return {
            "code": 200,
            "searchVO": {"totalCount": len(rows), "listVO": rows},
        }

    monkeypatch.setattr(gov_policy, "_query_library_page", fake_query)
    result = gov_policy.fetch_policy_documents(
        "信息通信 算力",
        "2026-12-10",
        look_back_days=30,
        include_official_news=False,
        refresh=True,
    )
    assert result["status"] == "ok"
    assert result["fallback_split"] is False
    assert result["searched_queries"] == ["信息通信 算力"]
    assert set(calls) == {"信息通信 算力"}


def test_policy_split_partial_failure_returns_items_with_warning(monkeypatch):
    def fake_query(query, *, library_type, **kwargs):
        if query == "算力":
            raise RuntimeError("power backend down")
        if query == "信息通信":
            rows = [
                {
                    "id": "info",
                    "title": "信息通信业发展通知",
                    "puborg": "工业和信息化部",
                    "pubtimeStr": "2026.12.01",
                    "summary": "推动信息通信业发展",
                    "url": "https://www.gov.cn/zhengce/zhengceku/info.htm",
                }
            ]
        else:
            rows = [
                {
                    "id": "noise",
                    "title": "无关文件",
                    "puborg": "某部",
                    "pubtimeStr": "2026.12.01",
                    "summary": "无关",
                    "url": "https://www.gov.cn/zhengce/content/noise.htm",
                }
            ]
        return {
            "code": 200,
            "searchVO": {"totalCount": len(rows), "listVO": rows},
        }

    monkeypatch.setattr(gov_policy, "_query_library_page", fake_query)
    result = gov_policy.fetch_policy_documents(
        "信息通信 算力",
        "2026-12-10",
        look_back_days=30,
        include_official_news=False,
        refresh=True,
    )
    assert result["status"] == "ok"
    assert result["fallback_split"] is True
    assert [item["document_id"] for item in result["items"]] == ["info"]
    assert any("power backend down" in warning for warning in result["warnings"])

    def all_split_fail(query, *, library_type, **kwargs):
        if query == "信息通信 算力":
            rows = [
                {
                    "id": "noise",
                    "title": "无关文件",
                    "puborg": "某部",
                    "pubtimeStr": "2026.12.01",
                    "summary": "无关",
                    "url": "https://www.gov.cn/zhengce/content/noise.htm",
                }
            ]
            return {"code": 200, "searchVO": {"totalCount": 1, "listVO": rows}}
        raise RuntimeError("split backend down")

    monkeypatch.setattr(gov_policy, "_query_library_page", all_split_fail)
    failed = gov_policy.fetch_policy_documents(
        "信息通信 算力",
        "2026-12-10",
        look_back_days=30,
        include_official_news=False,
        refresh=True,
    )
    assert failed["status"] == "unavailable"
    assert failed["fallback_split"] is True
    assert "split backend down" in failed["error"]


def test_official_news_should_search_trigger():
    assert official_news.should_search_official_news(
        "中央经济工作会议 信息通信 算力", ["中央经济工作会议", "信息通信", "算力"], 0
    )
    assert official_news.should_search_official_news(
        "新一代通信网建设实施方案", ["新一代通信网建设实施方案"], 0
    )
    assert official_news.should_search_official_news(
        "信息通信 算力", ["信息通信", "算力"], 0
    )
    assert not official_news.should_search_official_news(
        "无匹配政策", ["无匹配政策"], 0
    )
    assert not official_news.should_search_official_news(
        "信息通信 算力", ["信息通信", "算力"], 5
    )


def test_official_news_search_filters_domains_dates_and_collects_body(monkeypatch):
    search_results = [
        {
            "url": "https://www.gov.cn/zhengce/202612/content_1.htm",
            "title": "搜索标题",
            "publish_time": "2026-12-11",
        },
        {
            "url": "https://example.com/fake.html",
            "title": "非官方",
        },
        {
            "url": "https://www.gov.cn/future.htm",
            "title": "未来文章",
        },
        {
            "url": "https://www.gov.cn/undated.htm",
            "title": "无日期文章",
        },
    ]
    pages = {
        "https://www.gov.cn/zhengce/202612/content_1.htm": {
            "success": True,
            "url": "https://www.gov.cn/zhengce/202612/content_1.htm",
            "title": "中央经济工作会议在北京举行",
            "source_domain": "www.gov.cn",
            "publish_time": "2026-12-11",
            "text": "中央经济工作会议12月10日至11日在北京举行，会议部署信息通信和算力基础设施建设。",
            "text_parser": "html",
            "truncated": False,
        },
        "https://www.gov.cn/future.htm": {
            "success": True,
            "url": "https://www.gov.cn/future.htm",
            "title": "未来会议",
            "source_domain": "www.gov.cn",
            "publish_time": "2026-12-20",
            "text": "中央经济工作会议未来内容",
        },
        "https://www.gov.cn/undated.htm": {
            "success": True,
            "url": "https://www.gov.cn/undated.htm",
            "title": "无日期",
            "source_domain": "www.gov.cn",
            "publish_time": "",
            "text": "无日期内容",
        },
    }
    monkeypatch.setattr(
        official_news,
        "_search_official_links",
        lambda query, count=8: {"ok": True, "results": search_results, "error": ""},
    )
    monkeypatch.setattr(
        official_news,
        "_fetch_official_article",
        lambda url, max_chars=12000: pages.get(
            url,
            {
                "success": False,
                "url": url,
                "error": "missing fixture",
                "source_domain": official_news._host_of(url),
            },
        ),
    )
    result = official_news.search_official_news(
        "中央经济工作会议 信息通信 算力",
        ["中央经济工作会议", "信息通信", "算力"],
        date(2026, 12, 16),
        date(2025, 12, 16),
        limit=8,
    )
    assert result["searched"] is True
    assert result["available"] is True
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["document_kind"] == "meeting"
    assert item["level"] == "会议通稿"
    assert item["agency"] == "中国政府网"
    assert item["publish_date"] == "2026-12-11"
    assert "中央经济工作会议" in item["body_text"]
    assert item["source_level"] == "primary"
    assert result["dropped_off_domain"] == 1
    assert result["dropped_after"] == 1
    assert result["dropped_undated"] == 1


def test_official_news_fetch_failure_is_unavailable(monkeypatch):
    monkeypatch.setattr(
        official_news,
        "_search_official_links",
        lambda query, count=8: {
            "ok": True,
            "results": [{"url": "https://www.gov.cn/a.htm", "title": "官方"}],
            "error": "",
        },
    )
    monkeypatch.setattr(
        official_news,
        "_fetch_official_article",
        lambda url, max_chars=12000: {
            "success": False,
            "url": url,
            "error": "blocked",
            "source_domain": "www.gov.cn",
        },
    )
    result = official_news.search_official_news(
        "中央经济工作会议",
        ["中央经济工作会议"],
        date(2026, 12, 16),
        date(2025, 12, 16),
    )
    assert result["available"] is False
    assert any("抓取失败" in warning for warning in result["warnings"])


def test_official_news_html_to_text_handles_content_outside_body():
    body = "中央经济工作会议12月9日至10日在北京举行，部署2027年经济工作。" * 5
    html_text = (
        "<html><head><meta name='firstpublishedtime' content='2026-12-14-17:41:00'>"
        "</head><body><div>首页 | 简 | 繁 | EN | 登录 | 个人中心 | 退出 | 邮箱 | 无障碍</div>"
        "</body></html>"
        f"<div class='pages_content' id='UCAP-CONTENT'><div class='trs_editor_view'>"
        f"<p>{body}</p></div></div>"
    )
    extracted = official_news._html_to_text(html_text)
    assert "中央经济工作会议" in extracted
    assert len(extracted) > 100
    nav_only = (
        "首页\n|\n简\n|\n繁\n|\nEN\n|\n登录\n个人中心\n退出\n|\n邮箱\n|\n无障碍\nEN\nhttps://www.gov.cn/"
    )
    assert official_news._looks_like_navigation_text(nav_only)
    assert not official_news._looks_like_navigation_text(
        "中央经济工作会议12月10日至11日在北京举行，会议部署信息通信和算力基础设施建设。"
    )


def test_official_news_falls_back_to_playwright_for_navigation_only_page(monkeypatch):
    class FakeResponse:
        content = (
            "<html><head><title>会议通稿</title>"
            "<meta name='firstpublishedtime' content='2026-12-14-17:41:00'>"
            "</head><body>"
            "<div>首页 | 简 | 繁 | EN | 登录 | 个人中心 | 退出 | 邮箱 | 无障碍</div>"
            "</body></html>"
        ).encode("utf-8")
        encoding = "utf-8"
        apparent_encoding = "utf-8"

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, url, timeout=15, **kwargs):
            return FakeResponse()

    full_body = "中央经济工作会议12月9日至10日在北京举行，部署2027年经济工作。" * 5

    class FakePlaywrightClient:
        def fetch_article(self, url, max_chars=3000):
            return {
                "success": True,
                "title": "会议通稿",
                "publish_time": "2026-12-14",
                "text": full_body,
                "truncated": False,
            }

    monkeypatch.setattr(official_news, "_session", lambda: FakeSession())
    import playwright_service.client as pw_client

    monkeypatch.setattr(pw_client, "PlaywrightClient", FakePlaywrightClient)
    result = official_news._fetch_official_article(
        "https://www.gov.cn/zhengce/202612/content_7088743.htm"
    )
    assert result["success"] is True
    assert result["publish_time"] == "2026-12-14"
    assert "中央经济工作会议" in result["text"]
    assert len(result["text"]) > 100


def test_official_news_parse_helpers_reject_non_gov_domains():
    assert official_news._is_allowed_url("https://www.gov.cn/a.htm")
    assert official_news._is_allowed_url("https://shca.miit.gov.cn/a.htm")
    assert not official_news._is_allowed_url("https://example.com/a.htm")
    html_text = (
        "<html><head><meta name='firstpublishedtime' content='2026-12-14-17:41:00'>"
        "</head><body><div>正文</div></body></html>"
    )
    assert official_news._extract_publish_date(html_text, "") == "2026-12-14"
    assert (
        official_news._extract_publish_date(
            "", "发布时间：2026-11-26 15:43 来源：工业和信息化部"
        )
        == "2026-11-26"
    )
    assert official_news._agency_for_host("shca.miit.gov.cn") == "上海市通信管理局"
    assert official_news._agency_for_host("unknown.local.gov.cn") == "unknown.local.gov.cn"


def test_policy_fetch_integrates_official_news_and_renders_body(monkeypatch):
    monkeypatch.setattr(
        gov_policy,
        "_query_library_page",
        lambda *a, **kw: {"code": 200, "searchVO": {"totalCount": 0, "listVO": []}},
    )
    monkeypatch.setattr(
        official_news,
        "search_official_news",
        lambda *a, **kw: {
            "searched": True,
            "available": True,
            "items": [
                {
                    "document_id": "news:https://www.gov.cn/meeting.htm",
                    "title": "中央经济工作会议在北京举行",
                    "agency": "中国政府网",
                    "doc_number": "",
                    "publish_date": "2026-12-16",
                    "level": "会议通稿",
                    "child_type": "会议通稿",
                    "document_kind": "meeting",
                    "summary": "会议部署信息通信和算力",
                    "url": "https://www.gov.cn/meeting.htm",
                    "source": "官方新闻（www.gov.cn）",
                    "source_level": "primary",
                    "text_status": "ok",
                    "body_text": "中央经济工作会议部署信息通信和算力基础设施建设。",
                    "text_parser": "html",
                    "body_chars": 30,
                    "text_truncated": False,
                    "text_error": "",
                    "matched_tokens": ["中央经济工作会议", "信息通信", "算力"],
                }
            ],
            "raw_count": 5,
            "warnings": [],
            "dropped_undated": 0,
            "dropped_after": 0,
            "dropped_filtered": 0,
            "dropped_irrelevant": 0,
        },
    )
    result = gov_policy.fetch_policy_documents(
        "中央经济工作会议 信息通信 算力",
        "2026-12-16",
        look_back_days=365,
        limit=8,
        refresh=True,
    )
    assert result["status"] == "ok"
    assert result["fallback_split"] is True
    assert result["official_news_searched"] is True
    assert result["official_news_count"] == 1
    assert result["items"][0]["document_kind"] == "meeting"

    text = tools._render_policy_documents(result, include_full_text=False)
    assert "检索方式: 多关键词组合无高相关结果，已自动拆词重查并合并去重" in text
    assert '实际查询: query="中央经济工作会议 信息通信 算力"; query="中央经济工作会议"; query="信息通信"; query="算力"' in text
    assert "官方新闻/会议通稿补充" in text
    assert "会议通稿 中国政府网" in text
    assert "来源: 官方新闻（www.gov.cn）" in text
    assert "中央经济工作会议部署信息通信和算力基础设施建设。" in text


def test_policy_fetch_official_news_unavailable_returns_unavailable(monkeypatch):
    monkeypatch.setattr(
        gov_policy,
        "_query_library_page",
        lambda *a, **kw: {"code": 200, "searchVO": {"totalCount": 0, "listVO": []}},
    )
    monkeypatch.setattr(
        official_news,
        "search_official_news",
        lambda *a, **kw: {
            "searched": True,
            "available": False,
            "items": [],
            "warnings": ["官方新闻检索失败: blocked"],
        },
    )
    result = gov_policy.fetch_policy_documents(
        "中央经济工作会议 信息通信 算力",
        "2026-12-16",
        look_back_days=365,
        limit=8,
        refresh=True,
    )
    assert result["status"] == "unavailable"
    assert "blocked" in result["error"]
    assert result["official_news_searched"] is True


def test_policy_html_fallback_parser():
    html = (
        "<html><body><div class='item'>"
        "<a href='https://www.gov.cn/zhengce/content/202612/content_1.htm'>"
        "关于开展集成电路产业扶持的通知</a>"
        "<span>2026-12-01</span></div>"
        "<a href='https://example.com/not-official'>无关</a>"
        "</body></html>"
    )
    rows = gov_policy._parse_html_results(html)
    assert len(rows) == 1
    assert rows[0]["publish_date"] == "2026-12-01"
    assert "集成电路" in rows[0]["title"]


def test_policy_body_fetch_handles_gov_cn_encoding_and_malformed_html(monkeypatch):
    html = (
        "<html><head><meta charset='utf-8'></head><body>"
        "<div>导航</div></html>"
        "<div class='policyLibraryOverview_content'>"
        "<div class='trs_editor_view'><p>工业和信息化部通知正文。</p>"
        "<p>第二段内容足够长，用于验证正文抽取。</p></div></div>"
        "<script>var x = 'not body';</script>"
        "</body></html>"
    )

    class _Response:
        content = html.encode("utf-8")
        encoding = "ISO-8859-1"
        apparent_encoding = "utf-8"
        headers = {"content-type": "text/html"}

        def raise_for_status(self):
            return None

    class _Session:
        def get(self, url, timeout=25):
            return _Response()

    monkeypatch.setattr(gov_policy, "_session", lambda: _Session())
    result = gov_policy._fetch_official_body(
        "https://www.gov.cn/zhengce/zhengceku/202612/content_1.htm"
    )
    assert result["text_status"] == "ok"
    assert result["text_parser"] == "html"
    assert "工业和信息化部通知正文" in result["body_text"]
    assert "not body" not in result["body_text"]


def test_policy_documents_tool_render_and_provenance(monkeypatch):
    result = {
        "status": "ok",
        "source": "中国政府网政策文件库",
        "query": "半导体",
        "as_of": "2026-12-15",
        "start_date": "2026-10-16",
        "end_date": "2026-12-15",
        "items": [
            {
                "document_id": "bm1",
                "title": "关于功率半导体产业的通知",
                "agency": "工业和信息化部办公厅",
                "doc_number": "工信厅函〔2026〕9号",
                "publish_date": "2026-12-02",
                "level": "部门文件",
                "summary": "摘要",
                "url": "https://www.gov.cn/zhengce/zhengceku/202612/content_2.htm",
            }
        ],
    }
    monkeypatch.setattr(tools, "fetch_policy_documents", lambda *a, **k: result)
    text, artifact = tools.get_policy_documents.func(
        "半导体", "2026-12-15", 60, "", "", 10, False
    )
    assert "中国政府网政策文件库" in text
    assert "工信厅函〔2026〕9号" in text
    assert artifact is not None
    assert artifact.provenance.source == "中国政府网政策文件库"
    assert artifact.provenance.source_level == "primary"
    assert artifact.provenance.source_status == "ok"


def test_primary_source_tools_are_assigned_to_planned_roles():
    for role in ("policy", "news", "lockup"):
        assert "get_company_announcements" in ANALYST_TOOL_NAMES[role]
    assert "get_policy_documents" in ANALYST_TOOL_NAMES["policy"]
    assert "get_policy_documents" in ANALYST_TOOL_NAMES["news"]
    assert "get_company_announcements" not in ANALYST_TOOL_NAMES["fundamentals"]
    assert "get_policy_documents" not in ANALYST_TOOL_NAMES["fundamentals"]
    assert "get_web_search" in ANALYST_TOOL_NAMES["policy"]


def test_cached_payload_does_not_cache_unavailable_and_self_heals(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "get_data_cache_dir", lambda: tmp_path)
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        return {"status": "unavailable", "items": []}

    first = cache.cached_payload("test", ["unavailable"], 60, loader)
    second = cache.cached_payload("test", ["unavailable"], 60, loader)
    assert first["status"] == second["status"] == "unavailable"
    assert calls["n"] == 2

    ok_calls = {"n": 0}

    def ok_loader():
        ok_calls["n"] += 1
        return {"status": "ok", "items": [{"id": "1"}]}

    cached_payload = cache.cached_payload("test", ["ok"], 60, ok_loader)
    cached_again = cache.cached_payload("test", ["ok"], 60, ok_loader)
    assert cached_payload["items"] == cached_again["items"]
    assert ok_calls["n"] == 1

    # Corrupt the stored SQLite value: next call must discard it and reload.
    import sqlite3

    from tradingagents.dataflows import cache_store

    db_path = cache_store.ephemeral_db_path(tmp_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE cache_entries SET value=? WHERE cache='primary' AND namespace='test'",
            (sqlite3.Binary(b"{bad json"),),
        )
        conn.commit()
    finally:
        conn.close()
    healed = cache.cached_payload("test", ["ok"], 60, ok_loader)
    assert healed["status"] == "ok"
    assert ok_calls["n"] == 2

    # A structurally incomplete cache value must be rejected by the validator.
    bad_calls = {"n": 0}

    def bad_ok_loader():
        bad_calls["n"] += 1
        return {"status": "ok", "items": [{"id": str(bad_calls["n"])}]}

    first = cache.cached_payload(
        "test",
        ["validator"],
        60,
        bad_ok_loader,
        validator=lambda v: False,
    )
    second = cache.cached_payload(
        "test",
        ["validator"],
        60,
        bad_ok_loader,
        validator=lambda v: False,
    )
    assert first["items"][0]["id"] == "1"
    assert second["items"][0]["id"] == "2"
    assert bad_calls["n"] == 2
