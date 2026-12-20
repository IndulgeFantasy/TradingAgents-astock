"""Official government news / meeting communiqué adapter.

The gov.cn policy-file library covers State Council and ministry documents but
not meeting communiqués, Xinhua releases, or many ministry implementation
plans.  This adapter discovers candidate links through the existing Playwright
search service with a ``site:gov.cn`` constraint, admits only official
``*.gov.cn`` domains, opens the official page, verifies a publication date
inside the as-of window, and extracts the page body.  Search snippets are
never returned as official content.
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from datetime import date
from typing import Any

import requests

logger = logging.getLogger(__name__)

SOURCE = "中国政府网/部委官网官方新闻"
_ALLOWED_HOST_SUFFIXES = ("gov.cn",)
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)
_SESSION: requests.Session | None = None
_SESSION_LOCK = threading.RLock()
_LAST_REQUEST = 0.0
_MIN_INTERVAL = 0.25

_MEETING_KEYWORDS = (
    "中央经济工作会议",
    "政治局会议",
    "国务院常务会议",
    "中央全会",
    "全会",
    "通稿",
    "答记者问",
    "新闻发布会",
    "会议",
)
_PLAN_KEYWORDS = (
    "实施方案",
    "行动方案",
    "指导意见",
    "若干措施",
    "规划",
)

_HOST_AGENCY = {
    "www.gov.cn": "中国政府网",
    "gov.cn": "中国政府网",
    "miit.gov.cn": "工业和信息化部",
    "shca.miit.gov.cn": "上海市通信管理局",
    "shxca.miit.gov.cn": "陕西省通信管理局",
    "mofcom.gov.cn": "商务部",
    "mof.gov.cn": "财政部",
    "ndrc.gov.cn": "国家发展和改革委员会",
    "csrc.gov.cn": "中国证券监督管理委员会",
    "pbc.gov.cn": "中国人民银行",
    "stats.gov.cn": "国家统计局",
    "nhc.gov.cn": "国家卫生健康委员会",
    "mee.gov.cn": "生态环境部",
    "mot.gov.cn": "交通运输部",
    "most.gov.cn": "科学技术部",
    "moe.gov.cn": "教育部",
    "mohrss.gov.cn": "人力资源和社会保障部",
    "mara.gov.cn": "农业农村部",
    "nea.gov.cn": "国家能源局",
    "cnipa.gov.cn": "国家知识产权局",
    "nmpa.gov.cn": "国家药品监督管理局",
}

_BODY_SELECTORS = (
    "div.trs_editor_view",
    "div.pages_content",
    "div#UCAP-CONTENT",
    "div.policyLibraryOverview_content",
    "div.article-content",
    "div.article_content",
    "div.content",
    "article",
    "main",
)

# gov.cn 的 HTML 有时畸形，lxml 会把正文容器解析到 <body> 之外；CSS
# 相对选择器会漏掉它，绝对 XPath 仍能找到节点。
_BODY_XPATHS = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' trs_editor_view ')]",
    "//div[@id='UCAP-CONTENT']",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' pages_content ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' policyLibraryOverview_content ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' article-content ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' article_content ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' content ')]",
    "//article",
    "//main",
)

_NAV_MARKERS = (
    "首页",
    "个人中心",
    "无障碍",
    "登录",
    "退出",
    "邮箱",
    "简",
    "繁",
    "EN",
)


def should_search_official_news(
    query: str,
    query_tokens: list[str],
    policy_item_count: int,
) -> bool:
    """Decide whether to add official news/communiqué retrieval."""
    text = str(query or "")
    if any(keyword in text for keyword in _MEETING_KEYWORDS):
        return True
    if any(keyword in text for keyword in _PLAN_KEYWORDS):
        return True
    if policy_item_count == 0 and len(query_tokens) > 1:
        return True
    return False


def _session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": _UA,
                    "Accept": "text/html,application/xhtml+xml,application/json,*/*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                }
            )
            _SESSION = session
        return _SESSION


def _throttle() -> None:
    global _LAST_REQUEST
    with _SESSION_LOCK:
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - _LAST_REQUEST)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST = time.monotonic()


def _clean_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _response_text(response: Any) -> str:
    raw = getattr(response, "content", b"") or b""
    encoding = getattr(response, "encoding", None)
    if not encoding or str(encoding).lower() in ("iso-8859-1", "latin-1"):
        match = re.search(rb"charset\s*=\s*[\"']?([A-Za-z0-9_-]+)", raw[:4096], re.I)
        if match:
            encoding = match.group(1).decode("ascii", "ignore")
        else:
            encoding = getattr(response, "apparent_encoding", None) or "utf-8"
    try:
        return raw.decode(str(encoding), errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _host_of(url: str) -> str:
    match = re.match(r"^https?://([^/:]+)", str(url or "").strip(), re.IGNORECASE)
    return match.group(1).lower().rstrip(".") if match else ""


def _is_allowed_url(url: str) -> bool:
    if not str(url or "").lower().startswith(("http://", "https://")):
        return False
    host = _host_of(url)
    return bool(
        host
        and any(host == suffix or host.endswith("." + suffix) for suffix in _ALLOWED_HOST_SUFFIXES)
    )


def _agency_for_host(host: str) -> str:
    host = str(host or "").lower()
    if host in _HOST_AGENCY:
        return _HOST_AGENCY[host]
    for suffix, agency in _HOST_AGENCY.items():
        if suffix in ("gov.cn", "www.gov.cn"):
            continue
        if host.endswith("." + suffix):
            return agency
    return host or "官方域名"


def _parse_date_value(text: Any) -> str | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", raw)
    if not match:
        return None
    try:
        return date(
            int(match.group(1)), int(match.group(2)), int(match.group(3))
        ).isoformat()
    except ValueError:
        return None


def _meta_map(html_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tag in re.findall(r"<meta\b[^>]*>", html_text, re.IGNORECASE):
        attrs = {
            key.lower(): value
            for key, value in re.findall(
                r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag
            )
        }
        name = str(attrs.get("name") or attrs.get("property") or "").strip().lower()
        content = str(attrs.get("content") or "").strip()
        if name and content and name not in out:
            out[name] = content
    return out


def _extract_publish_date(html_text: str, body_text: str) -> str | None:
    # Prefer an explicit publish-date label in the page body (MIIT pages put
    # 发布时间：2026-11-26 there while <meta PubDate> is the generated time).
    for source in (body_text[:4000], str(html_text or "")[:20000]):
        match = re.search(
            r"(?:发布时间|发布日期|成文日期|发文日期)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2})",
            source,
        )
        if match:
            parsed = _parse_date_value(match.group(1))
            if parsed:
                return parsed
    meta = _meta_map(str(html_text or ""))
    for key in (
        "firstpublishedtime",
        "firstpublished_time",
        "publishdate",
        "pubdate",
        "publish_date",
        "article:published_time",
        "og:published_time",
        "articledate",
        "date",
    ):
        if meta.get(key):
            parsed = _parse_date_value(meta[key])
            if parsed:
                return parsed
    match = re.search(
        r'"(?:publishTime|pubDate|publishDate|firstPublishedTime)"\s*:\s*"([^"]+)"',
        str(html_text or ""),
        re.IGNORECASE,
    )
    if match:
        return _parse_date_value(match.group(1))
    return None


def _extract_title(html_text: str, fallback: str = "") -> str:
    meta = _meta_map(html_text)
    for key in ("articletitle", "og:title", "title"):
        if meta.get(key):
            return _clean_text(meta[key])
    match = re.search(r"<h1\b[^>]*>(.*?)</h1>", html_text, re.IGNORECASE | re.DOTALL)
    if match:
        title = _clean_text(match.group(1))
        if title:
            return title
    match = re.search(r"<title\b[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    if match:
        title = _clean_text(match.group(1))
        if title:
            return title
    return _clean_text(fallback)


def _html_to_text(html_text: str) -> str:
    cleaned = re.sub(
        r"<(script|style|noscript)\b[^>]*>.*?</\1>",
        " ",
        str(html_text or ""),
        flags=re.IGNORECASE | re.DOTALL,
    )
    try:
        from parsel import Selector

        selector = Selector(text=cleaned)
        for xpath in _BODY_XPATHS:
            for node in selector.xpath(xpath):
                lines = []
                for part in node.xpath(".//text()").getall():
                    line = re.sub(
                        r"\s+", " ", html.unescape(str(part))
                    ).strip()
                    if line:
                        lines.append(line)
                candidate = "\n".join(lines).strip()
                if len(candidate) >= 80:
                    return candidate
        for fallback_xpath in ("//body//text()", "//text()"):
            lines = [
                re.sub(r"\s+", " ", html.unescape(str(part))).strip()
                for part in selector.xpath(fallback_xpath).getall()
                if str(part).strip()
            ]
            candidate = "\n".join(line for line in lines if line).strip()
            if len(candidate) >= 80:
                return candidate
        return ""
    except Exception:
        text = re.sub(r"<[^>]+>", " ", cleaned)
        return re.sub(r"\n{2,}", "\n", re.sub(r"[ \t]+", " ", html.unescape(text))).strip()


def _looks_like_navigation_text(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    if not compact:
        return True
    if len(compact) >= 300:
        return False
    hits = sum(1 for marker in _NAV_MARKERS if marker in compact)
    return hits >= 3 and len(compact) < 200


def _fetch_official_article(url: str, max_chars: int = 12_000) -> dict[str, Any]:
    """Fetch an official gov.cn/ministry page; requests first, Playwright fallback."""
    url = str(url or "").strip()
    if not _is_allowed_url(url):
        return {
            "success": False,
            "url": url,
            "error": "仅允许 gov.cn 或其子域名官方页面",
            "source_domain": _host_of(url),
        }
    host = _host_of(url)
    html_text = ""
    title = ""
    body_text = ""
    publish_date: str | None = None
    errors: list[str] = []
    try:
        _throttle()
        session = _session()
        try:
            response = session.get(url, timeout=15)
        except requests.exceptions.SSLError:
            # Some ministry sites have incomplete intermediate chains.
            response = session.get(url, timeout=15, verify=False)
        response.raise_for_status()
        html_text = _response_text(response)
        title = _extract_title(html_text)
        body_text = _html_to_text(html_text)
        publish_date = _extract_publish_date(html_text, body_text)
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")

    if not body_text or not publish_date or _looks_like_navigation_text(body_text):
        # Browser fallback for JS-rendered / anti-bot / malformed official pages.
        try:
            from playwright_service.client import PlaywrightClient

            fetched = PlaywrightClient().fetch_article(url, max_chars)
            if isinstance(fetched, dict) and fetched.get("success"):
                fallback_body = str(fetched.get("text") or "").strip()
                if fallback_body and (
                    not body_text or len(fallback_body) > len(body_text)
                ):
                    body_text = fallback_body
                if not title:
                    title = _clean_text(fetched.get("title") or "")
                if not publish_date:
                    publish_date = _extract_publish_date(
                        html_text, fallback_body
                    ) or _parse_date_value(fetched.get("publish_time"))
                if not errors and fetched.get("error"):
                    errors.append(str(fetched.get("error")))
        except Exception as exc:
            errors.append(f"Playwright: {type(exc).__name__}: {exc}")

    if not body_text or _looks_like_navigation_text(body_text):
        return {
            "success": False,
            "url": url,
            "title": title,
            "source_domain": host,
            "publish_time": publish_date or "",
            "text": "",
            "error": "; ".join(errors) or "官方页面正文抽取失败（仅导航文本）",
        }
    truncated = False
    limit = max(500, int(max_chars or 12_000))
    if len(body_text) > limit:
        body_text = body_text[:limit]
        truncated = True
    return {
        "success": True,
        "url": url,
        "title": title or _clean_text(body_text.splitlines()[0] if body_text else ""),
        "source_domain": host,
        "publish_time": publish_date or "",
        "text": body_text,
        "text_status": "ok",
        "text_parser": "html",
        "truncated": truncated,
        "error": "; ".join(errors),
    }


def _search_official_links(query: str, count: int = 8) -> dict[str, Any]:
    """Find candidate official links via Playwright search, constrained to gov.cn."""
    search_query = f"{query} site:gov.cn"
    try:
        from playwright_service.client import PlaywrightClient

        client = PlaywrightClient()
        result = client.search_quark(search_query, count)
        if not (isinstance(result, dict) and result.get("success")):
            result = client.search_bing(search_query, count)
        if not isinstance(result, dict) or not result.get("success"):
            error = (result or {}).get("error") if isinstance(result, dict) else ""
            return {"ok": False, "results": [], "error": str(error or "搜索服务不可用")}
        return {"ok": True, "results": list(result.get("results") or []), "error": ""}
    except Exception as exc:
        return {
            "ok": False,
            "results": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def _document_kind(query: str, title: str) -> str:
    haystack = f"{query} {title}"
    if any(keyword in haystack for keyword in _MEETING_KEYWORDS):
        return "meeting"
    if any(keyword in haystack for keyword in _PLAN_KEYWORDS):
        return "implementation_plan"
    return "official_news"


def search_official_news(
    query: str,
    query_tokens: list[str],
    cutoff: date,
    start: date,
    *,
    limit: int = 20,
    max_items: int = 3,
) -> dict[str, Any]:
    """Search and verify official gov.cn news / meeting articles as of cutoff."""
    raw_limit = max(5, min(10, int(limit or 20)))
    search = _search_official_links(query, raw_limit)
    if not search.get("ok"):
        return {
            "searched": True,
            "available": False,
            "items": [],
            "raw_count": 0,
            "warnings": [f"官方新闻检索失败: {search.get('error', '')}"],
            "dropped_off_domain": 0,
            "dropped_undated": 0,
            "dropped_after": 0,
            "dropped_filtered": 0,
            "dropped_irrelevant": 0,
            "fetch_failed": 0,
        }

    raw_results = list(search.get("results") or [])
    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    dropped_off_domain = 0
    for result in raw_results:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        if not _is_allowed_url(url):
            dropped_off_domain += 1
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        candidates.append(result)

    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    dropped_undated = 0
    dropped_after = 0
    dropped_filtered = 0
    dropped_irrelevant = 0
    fetch_failed = 0
    fetched_ok = 0
    tokens = [str(token).strip() for token in query_tokens if str(token).strip()]
    max_fetch = min(4, max(2, max_items))
    for result in candidates[:max_fetch]:
        url = str(result.get("url") or "").strip()
        fetched = _fetch_official_article(url)
        if not fetched.get("success"):
            fetch_failed += 1
            warnings.append(
                f"{url}: {fetched.get('error') or '官方页面抓取失败'}"
            )
            continue
        source_domain = str(fetched.get("source_domain") or "").lower()
        if not (
            source_domain == "gov.cn" or source_domain.endswith(".gov.cn")
        ):
            dropped_off_domain += 1
            continue
        fetched_ok += 1
        body = str(fetched.get("text") or "").strip()
        title = _clean_text(
            fetched.get("title") or result.get("title") or ""
        )
        if not title or not body:
            continue
        published = _parse_date_value(fetched.get("publish_time"))
        if not published:
            dropped_undated += 1
            continue
        if published > cutoff.isoformat():
            dropped_after += 1
            continue
        if published < start.isoformat():
            dropped_filtered += 1
            continue
        haystack = (title + " " + body).casefold()
        matched = [
            token for token in tokens if token.casefold() in haystack
        ]
        if tokens and not matched:
            dropped_irrelevant += 1
            continue
        kind = _document_kind(query, title)
        level_labels = {
            "meeting": "会议通稿",
            "official_news": "官方新闻",
            "implementation_plan": "实施方案",
        }
        host = source_domain or _host_of(url)
        item = {
            "document_id": f"news:{url}",
            "title": title,
            "agency": _agency_for_host(host),
            "doc_number": "",
            "publish_date": published,
            "effective_date": "",
            "level": level_labels.get(kind, "官方新闻"),
            "child_type": level_labels.get(kind, "官方新闻"),
            "document_kind": kind,
            "summary": _clean_text(body)[:400],
            "url": url,
            "source": f"官方新闻（{host}）",
            "source_level": "primary",
            "text_status": "ok",
            "body_text": body,
            "text_parser": str(fetched.get("text_parser") or "html"),
            "body_chars": len(body),
            "text_truncated": bool(fetched.get("truncated", False)),
            "text_error": "",
            "matched_tokens": matched,
        }
        items.append(item)
        if len(items) >= max(1, int(max_items or 3)):
            break

    # If candidate pages were found but every fetch failed, the official news
    # source is unavailable rather than verified-empty.
    available = not (
        candidates and fetched_ok == 0 and fetch_failed > 0
    )
    if candidates and fetched_ok == 0 and fetch_failed > 0:
        warnings.append("官方新闻候选页面全部抓取失败，不能视为已核实无结果")
    return {
        "searched": True,
        "available": available,
        "items": items,
        "raw_count": len(raw_results),
        "candidate_count": len(candidates),
        "warnings": warnings,
        "dropped_off_domain": dropped_off_domain,
        "dropped_undated": dropped_undated,
        "dropped_after": dropped_after,
        "dropped_filtered": dropped_filtered,
        "dropped_irrelevant": dropped_irrelevant,
        "fetch_failed": fetch_failed,
        "fetched_ok": fetched_ok,
    }


__all__ = [
    "SOURCE",
    "search_official_news",
    "should_search_official_news",
]
