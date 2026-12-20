"""Optional PDF text extraction using pypdf.

pypdf is an optional dependency (``pip install -e ".[pdf]"``).  Callers can
still list official announcements without it; full-text extraction degrades to
an explicit ``parser_unavailable`` status instead of crashing.
"""

from __future__ import annotations

from io import BytesIO
from typing import Any

_DEFAULT_FOCUS_PAGES = 300
_DEFAULT_FOCUS_SNIPPETS = 8


def _result(
    *,
    text: str = "",
    parser: str = "pypdf",
    page_count: int = 0,
    truncated: bool = False,
    text_status: str = "ok",
    error: str = "",
    focus_keyword: str = "",
    focus_hits: int = 0,
    focus_pages: list[int] | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "parser": parser,
        "page_count": page_count,
        "text_chars": len(text),
        "truncated": bool(truncated),
        "text_status": text_status,
        "error": error,
        "focus_keyword": focus_keyword,
        "focus_hits": int(focus_hits),
        "focus_pages": list(focus_pages or []),
    }


def _document_result(
    *,
    pages: list[dict[str, Any]] | None = None,
    parser: str = "pypdf",
    page_count: int = 0,
    pages_scanned: int = 0,
    text_status: str = "ok",
    error: str = "",
) -> dict[str, Any]:
    return {
        "parser": parser,
        "page_count": int(page_count),
        "pages_scanned": int(pages_scanned),
        "pages": list(pages or []),
        "text_status": text_status,
        "error": error,
    }


def _normalize_page_text(raw: Any) -> str:
    return "\n".join(
        line.strip()
        for line in str(raw or "").replace("\x00", "").splitlines()
        if line.strip()
    )


def extract_pdf_pages(
    content: bytes,
    *,
    max_pages: int = _DEFAULT_FOCUS_PAGES,
) -> dict[str, Any]:
    """Extract normalized page texts up to ``max_pages`` for cache reuse."""
    if not content:
        return _document_result(text_status="parse_failed", error="empty PDF bytes")

    try:
        from pypdf import PdfReader
    except Exception as exc:  # optional dependency missing
        return _document_result(
            text_status="parser_unavailable",
            error=f"未安装 pypdf: {exc}",
        )

    try:
        reader = PdfReader(BytesIO(content))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception as exc:
                return _document_result(
                    text_status="parse_failed",
                    error=f"encrypted PDF: {exc}",
                )
        page_count = len(reader.pages)
        if page_count <= 0:
            return _document_result(
                text_status="empty", error="PDF has no pages"
            )
        scan_pages = min(page_count, max(1, int(max_pages)))
        pages: list[dict[str, Any]] = []
        failed_pages = 0
        for index in range(scan_pages):
            try:
                raw = reader.pages[index].extract_text() or ""
            except Exception:
                failed_pages += 1
                continue
            page_text = _normalize_page_text(raw)
            if not page_text:
                continue
            pages.append({"page": index + 1, "text": page_text})
        if not pages:
            if failed_pages < scan_pages:
                return _document_result(
                    page_count=page_count,
                    pages_scanned=scan_pages,
                    text_status="scanned",
                    error="未抽取到文本（可能是扫描件/图片 PDF）",
                )
            return _document_result(
                page_count=page_count,
                pages_scanned=scan_pages,
                text_status="parse_failed",
                error="PDF 页面文本抽取失败",
            )
        return _document_result(
            pages=pages,
            page_count=page_count,
            pages_scanned=scan_pages,
            text_status="ok",
        )
    except Exception as exc:
        return _document_result(
            text_status="parse_failed",
            error=f"{type(exc).__name__}: {exc}",
        )


def search_pdf_pages(
    pages: list[dict[str, Any]] | list[str],
    *,
    focus_keyword: str,
    max_chars: int = 20_000,
    max_snippets: int = _DEFAULT_FOCUS_SNIPPETS,
) -> dict[str, Any]:
    """Search all extracted pages for ``focus_keyword``.

    All hits and hit pages are counted even after the snippet cap is reached;
    ``truncated`` is true only when snippets/content are actually omitted.
    """
    keyword = str(focus_keyword or "").strip()
    if not keyword:
        return {
            "text": "",
            "focus_keyword": "",
            "focus_hits": 0,
            "focus_pages": [],
            "truncated": False,
        }
    keyword_folded = keyword.casefold()
    snippets: list[str] = []
    hit_pages: list[int] = []
    focus_hits = 0
    total = 0
    omitted_hit = False
    clipped = False
    snippet_cap = max(1, int(max_snippets))
    char_cap = max(1, int(max_chars))

    for index, item in enumerate(pages or []):
        if isinstance(item, dict):
            page_no = int(item.get("page") or index + 1)
            page_text = str(item.get("text") or "")
        else:
            page_no = index + 1
            page_text = str(item or "")
        if not page_text:
            continue
        lowered = page_text.casefold()
        pos = lowered.find(keyword_folded)
        if pos < 0:
            continue
        hit_pages.append(page_no)
        while pos >= 0:
            focus_hits += 1
            if len(snippets) < snippet_cap and not clipped:
                remaining = max(0, char_cap - total)
                if remaining <= 0:
                    clipped = True
                    omitted_hit = True
                else:
                    start = max(0, pos - 350)
                    end = min(len(page_text), pos + 450)
                    window = page_text[start:end]
                    snippet = (
                        f"[第{page_no}页] "
                        + ("..." if start > 0 else "")
                        + window
                        + ("..." if end < len(page_text) else "")
                    )
                    if len(snippet) > remaining:
                        snippet = snippet[:remaining]
                        clipped = True
                    snippets.append(snippet)
                    total += len(snippet) + 1
            else:
                omitted_hit = True
            pos = lowered.find(
                keyword_folded, pos + max(1, len(keyword_folded))
            )

    return {
        "text": "\n".join(snippets),
        "focus_keyword": keyword,
        "focus_hits": focus_hits,
        "focus_pages": hit_pages,
        "truncated": bool(clipped or omitted_hit),
    }


def _plain_text_from_pages(
    pages: list[dict[str, Any]] | list[str],
    *,
    page_count: int,
    max_pages: int,
    max_chars: int,
) -> dict[str, Any]:
    page_map: dict[int, str] = {}
    for index, item in enumerate(pages or []):
        if isinstance(item, dict):
            page_no = int(item.get("page") or index + 1)
            text = str(item.get("text") or "").strip()
        else:
            page_no = index + 1
            text = str(item or "").strip()
        if text:
            page_map[page_no] = text
    pages_to_read = min(page_count, max(1, int(max_pages)))
    chunks: list[str] = []
    total = 0
    truncated = page_count > pages_to_read
    for page_no in range(1, pages_to_read + 1):
        text = page_map.get(page_no, "")
        if not text:
            continue
        remaining = max(0, int(max_chars) - total)
        if remaining <= 0:
            truncated = True
            break
        piece = text[:remaining]
        chunks.append(piece)
        total += len(piece)
        if len(text) > remaining or total >= int(max_chars):
            truncated = True
            if len(text) > remaining:
                break
    joined = "\n".join(chunks).strip()
    if truncated and len(joined) > max_chars:
        joined = joined[:max_chars]
    return {"text": joined, "truncated": truncated}


def render_pdf_pages(
    document: dict[str, Any],
    *,
    focus_keyword: str = "",
    max_pages: int = 20,
    max_chars: int = 20_000,
    max_focus_snippets: int = _DEFAULT_FOCUS_SNIPPETS,
) -> dict[str, Any]:
    """Render a cached page-document into the standard extraction result."""
    parser = str(document.get("parser") or "pypdf")
    page_count = int(document.get("page_count") or 0)
    pages_scanned = int(document.get("pages_scanned") or 0)
    keyword = str(focus_keyword or "").strip()
    text_status = str(document.get("text_status") or "parse_failed")
    error = str(document.get("error") or "")
    pages = list(document.get("pages") or [])
    if text_status != "ok":
        return _result(
            parser=parser,
            page_count=page_count,
            truncated=page_count > pages_scanned,
            text_status=text_status,
            error=error,
            focus_keyword=keyword,
            focus_hits=0,
            focus_pages=[],
        )

    if keyword:
        focus = search_pdf_pages(
            pages,
            focus_keyword=keyword,
            max_chars=max_chars,
            max_snippets=max_focus_snippets,
        )
        if focus["text"]:
            return _result(
                text=str(focus["text"]),
                parser=parser,
                page_count=page_count,
                truncated=bool(
                    focus["truncated"] or page_count > pages_scanned
                ),
                text_status="ok",
                focus_keyword=keyword,
                focus_hits=int(focus["focus_hits"]),
                focus_pages=list(focus["focus_pages"]),
            )

    plain = _plain_text_from_pages(
        pages,
        page_count=page_count,
        max_pages=max_pages,
        max_chars=max_chars,
    )
    if not plain["text"]:
        return _result(
            parser=parser,
            page_count=page_count,
            truncated=bool(plain["truncated"]),
            text_status="scanned",
            error="未抽取到文本（可能是扫描件/图片 PDF）",
            focus_keyword=keyword,
            focus_hits=0,
            focus_pages=[],
        )
    return _result(
        text=str(plain["text"]),
        parser=parser,
        page_count=page_count,
        truncated=bool(
            plain["truncated"]
            or (max_pages > pages_scanned and page_count > pages_scanned)
        ),
        text_status="ok",
        focus_keyword=keyword,
        focus_hits=0,
        focus_pages=[],
    )


def extract_pdf_text(
    content: bytes,
    *,
    max_pages: int = 20,
    max_chars: int = 20_000,
    focus_keyword: str = "",
) -> dict[str, Any]:
    """Extract text from a PDF, returning an explicit status on any gap."""
    keyword = str(focus_keyword or "").strip()
    scan_pages = (
        max(_DEFAULT_FOCUS_PAGES, max(1, int(max_pages)))
        if keyword
        else max(1, int(max_pages))
    )
    document = extract_pdf_pages(content, max_pages=scan_pages)
    return render_pdf_pages(
        document,
        focus_keyword=keyword,
        max_pages=max_pages,
        max_chars=max_chars,
    )


__all__ = [
    "extract_pdf_pages",
    "extract_pdf_text",
    "render_pdf_pages",
    "search_pdf_pages",
]
