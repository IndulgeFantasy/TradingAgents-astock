"""Optional PDF text extraction using pypdf.

pypdf is an optional dependency (``pip install -e ".[pdf]"``).  Callers can
still list official announcements without it; full-text extraction degrades to
an explicit ``parser_unavailable`` status instead of crashing.
"""

from __future__ import annotations

from io import BytesIO
from typing import Any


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


def extract_pdf_text(
    content: bytes,
    *,
    max_pages: int = 20,
    max_chars: int = 20_000,
    focus_keyword: str = "",
) -> dict[str, Any]:
    """Extract text from a PDF, returning an explicit status on any gap."""
    if not content:
        return _result(text_status="parse_failed", error="empty PDF bytes")

    try:
        from pypdf import PdfReader
    except Exception as exc:  # optional dependency missing
        return _result(
            text_status="parser_unavailable",
            error=f"未安装 pypdf: {exc}",
        )

    try:
        reader = PdfReader(BytesIO(content))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception as exc:
                return _result(
                    text_status="parse_failed",
                    error=f"encrypted PDF: {exc}",
                )
        page_count = len(reader.pages)
        if page_count <= 0:
            return _result(text_status="empty", error="PDF has no pages")
        keyword = str(focus_keyword or "").strip()
        if keyword:
            scan_pages = min(page_count, 300)
            keyword_folded = keyword.casefold()
            snippets: list[str] = []
            hit_pages: list[int] = []
            focus_hits = 0
            total = 0
            truncated = page_count > scan_pages
            for index in range(scan_pages):
                try:
                    raw = reader.pages[index].extract_text() or ""
                except Exception:
                    continue
                page_text = "\n".join(
                    line.strip()
                    for line in str(raw).replace("\x00", "").splitlines()
                    if line.strip()
                )
                if not page_text:
                    continue
                lowered = page_text.casefold()
                pos = lowered.find(keyword_folded)
                if pos < 0:
                    continue
                hit_pages.append(index + 1)
                while pos >= 0:
                    focus_hits += 1
                    if len(snippets) < 8:
                        start = max(0, pos - 350)
                        end = min(len(page_text), pos + 450)
                        window = page_text[start:end]
                        snippet = (
                            f"[第{index + 1}页] "
                            + ("..." if start > 0 else "")
                            + window
                            + ("..." if end < len(page_text) else "")
                        )
                        remaining = max(0, int(max_chars) - total)
                        if remaining <= 0:
                            truncated = True
                            break
                        if len(snippet) > remaining:
                            snippet = snippet[:remaining]
                            truncated = True
                        snippets.append(snippet)
                        total += len(snippet) + 1
                        if total >= int(max_chars) or len(snippets) >= 8:
                            truncated = True
                            break
                    pos = lowered.find(keyword_folded, pos + max(1, len(keyword_folded)))
                if truncated and (total >= int(max_chars) or len(snippets) >= 8):
                    break
            if snippets:
                return _result(
                    text="\n".join(snippets),
                    page_count=page_count,
                    truncated=truncated,
                    text_status="ok",
                    focus_keyword=keyword,
                    focus_hits=focus_hits,
                    focus_pages=hit_pages,
                )
        pages_to_read = min(page_count, max(1, int(max_pages)))
        chunks: list[str] = []
        total = 0
        truncated = page_count > pages_to_read
        failed_pages = 0
        for index in range(pages_to_read):
            try:
                raw = reader.pages[index].extract_text() or ""
            except Exception:
                failed_pages += 1
                continue
            text = str(raw).replace("\x00", "").strip()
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
        text = "\n".join(chunks).strip()
        if not text:
            return _result(
                page_count=page_count,
                truncated=truncated,
                text_status="scanned" if failed_pages < pages_to_read else "parse_failed",
                error="未抽取到文本（可能是扫描件/图片 PDF）",
                focus_keyword=keyword,
                focus_hits=0,
                focus_pages=[],
            )
        if truncated and len(text) > max_chars:
            text = text[:max_chars]
        return _result(
            text=text,
            page_count=page_count,
            truncated=truncated,
            text_status="ok",
            focus_keyword=keyword,
            focus_hits=0,
            focus_pages=[],
        )
    except Exception as exc:
        return _result(text_status="parse_failed", error=f"{type(exc).__name__}: {exc}")


__all__ = ["extract_pdf_text"]
