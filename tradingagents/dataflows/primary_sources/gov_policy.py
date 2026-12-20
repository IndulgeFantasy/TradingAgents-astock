"""gov.cn central policy library adapter.

The endpoint returns department / State Council documents as JSON.  Results
are normalized and strictly filtered by the published date; undated items are
excluded instead of being guessed into the analysis window.
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from .cache import cached_payload
from .pdf import extract_pdf_text

logger = logging.getLogger(__name__)

SOURCE = "中国政府网政策文件库"
SEARCH_URL = "https://sousuo.www.gov.cn/search-gov/data"
_CHINA_TZ = timezone(timedelta(hours=8))
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)
_LIBRARY_TYPES = (
    ("zhengcelibrary_gw", "国务院文件"),
    ("zhengcelibrary_bm", "部门文件"),
)
_AGENCY_ALIASES = {
    "工信部": "工业和信息化部",
    "证监会": "中国证券监督管理委员会",
    "发改委": "国家发展和改革委员会",
    "卫健委": "国家卫生健康委员会",
    "财政部": "财政部",
    "央行": "中国人民银行",
    "人民银行": "中国人民银行",
    "金融监管总局": "国家金融监督管理总局",
    "市场监管总局": "国家市场监督管理总局",
    "能源局": "国家能源局",
}
_ALLOWED_HOST_SUFFIXES = ("gov.cn",)
_POLICY_RESULT_VERSION = 4
_QUERY_STOPWORDS = frozenset(
    {
        "政策",
        "政策文件",
        "文件",
        "通知",
        "公告",
        "新闻",
        "动态",
        "最新",
        "相关",
        "消息",
        "policy",
        "news",
    }
)

_SESSION: requests.Session | None = None
_SESSION_LOCK = threading.RLock()
_LAST_REQUEST = 0.0
_MIN_INTERVAL = 0.35


def _session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": _UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://sousuo.www.gov.cn/",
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
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _response_text(response: Any) -> str:
    """Decode gov.cn pages whose headers omit charset (requests guesses latin-1)."""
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


def _parse_pub_date(item: dict[str, Any]) -> str | None:
    candidates = [item.get("pubtimeStr"), item.get("pubtime"), item.get("ptime")]
    for value in candidates:
        if value in (None, "", 0, "0"):
            continue
        text = str(value).strip()
        match = re.match(r"^(\d{4})[./-](\d{1,2})[./-](\d{1,2})", text)
        if match:
            try:
                return date(
                    int(match.group(1)),
                    int(match.group(2)),
                    int(match.group(3)),
                ).isoformat()
            except ValueError:
                continue
        try:
            raw = int(float(text))
        except (TypeError, ValueError):
            continue
        if raw <= 0:
            continue
        if raw > 10_000_000_000:
            raw //= 1000
        try:
            return datetime.fromtimestamp(raw, tz=_CHINA_TZ).date().isoformat()
        except (OSError, OverflowError, ValueError):
            continue
    return None


def _split_tokens(value: str) -> list[str]:
    return [
        token.strip()
        for token in re.split(r"[,，、;；]+", str(value or ""))
        if token.strip()
    ]


def _agency_matches(
    agency: str,
    wanted: str,
    *,
    server_filtered: bool = False,
) -> bool:
    needle = wanted.strip()
    if not needle:
        return True
    expanded = _AGENCY_ALIASES.get(needle, needle)
    if needle in agency or expanded in agency:
        return True
    # gov.cn facet filtering (bmfl) already constrained the result set; its
    # puborg display truncates multi-ministry issuers as "人社部等16部门".
    if server_filtered and "等" in str(agency or ""):
        return True
    return False


def _canonical_agency(token: str) -> str:
    """Map common short agency names to the gov.cn facet values."""
    text = str(token or "").strip()
    return _AGENCY_ALIASES.get(text, text)


def _query_tokens(query: str) -> list[str]:
    """Split a multi-keyword query into meaningful search tokens."""
    pieces = [
        piece.strip(" \t\"'“”‘’()（）[]【】")
        for piece in re.split(r"[\s,，、;；|｜]+", str(query or "").strip())
        if piece.strip()
    ]
    cleaned: list[str] = []
    for piece in pieces:
        token = _clean_text(piece)
        token = token.strip(" \"'“”‘’()（）[]【】")
        if not token:
            continue
        if token.casefold() in _QUERY_STOPWORDS:
            continue
        if token not in cleaned:
            cleaned.append(token)
    if cleaned:
        return cleaned
    # A query consisting only of a stopword should still search literally.
    return [piece for piece in pieces if piece] or [str(query or "").strip()]


def _policy_relevance(
    item: dict[str, Any],
    tokens: list[str],
    *,
    require_exact: bool = False,
) -> float:
    """Score how well an API row matches a multi-keyword query.

    gov.cn's search backend matches any character/bigram in a multi-word
    query, so "中央经济工作会议 信息通信 算力" returns unrelated documents
    mentioning only 信息/工作.  For multi-token queries: a title hit is
    strong relevance (ranked first); without a title hit, the summary must
    contain a majority of the exact query terms (at least two).  Rows below
    that threshold return 0 and are dropped.  Single-token top-level queries
    trust the official search ranking (semantic variants such as
    半导体/集成电路 must not be discarded); split-fallback subqueries use
    ``require_exact=True`` so each token actually appears in title/summary.
    """
    title = str(item.get("title") or "").casefold()
    summary = str(item.get("summary") or "").casefold()
    if len(tokens) <= 1:
        if not require_exact:
            return 1.0
        needle = str(tokens[0] if tokens else "").casefold()
        if not needle:
            return 0.0
        in_title = needle in title
        in_summary = needle in summary
        if not (in_title or in_summary):
            return 0.0
        return round(
            (3.0 if in_title else 0.0) + (1.0 if in_summary else 0.0) + 1.0,
            4,
        )
    matched = 0
    title_hits = 0
    summary_hits = 0
    for token in tokens:
        needle = token.casefold()
        in_title = needle in title
        in_summary = needle in summary
        if in_title:
            title_hits += 1
        if in_summary:
            summary_hits += 1
        if in_title or in_summary:
            matched += 1
    if title_hits == 0:
        required = max(2, (len(tokens) + 1) // 2)
        if matched < required:
            return 0.0
    return round(title_hits * 3.0 + summary_hits + matched / len(tokens), 4)


def _is_allowed_url(url: str) -> bool:
    if not url.lower().startswith(("http://", "https://")):
        return False
    m = re.match(r"^https?://([^/]+)", url, re.IGNORECASE)
    if not m:
        return False
    host = m.group(1).lower().split(":")[0]
    return any(host == suffix or host.endswith("." + suffix) for suffix in _ALLOWED_HOST_SUFFIXES)


def _query_library_page(
    query: str,
    *,
    library_type: str,
    start_date: str,
    end_date: str,
    page: int,
    page_size: int,
    agency_filter: str = "",
) -> dict[str, Any]:
    _throttle()
    params = {
        "t": library_type,
        "q": query,
        "p": str(page),
        "n": str(page_size),
        "timetype": "timezd",
        "mintime": start_date,
        "maxtime": end_date,
        "sort": "pubtime",
        "sortType": "1",
    }
    if agency_filter:
        # gov.cn facet filter; accepts one canonical agency per request
        # (comma-separated values return code 1001).
        params["bmfl"] = agency_filter
    response = _session().get(SEARCH_URL, params=params, timeout=20)
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError:
        rows = _parse_html_results(_response_text(response))
        return {
            "code": 200 if rows else 1001,
            "msg": "HTML fallback" if rows else "非 JSON 响应且未解析到结果",
            "searchVO": {
                "totalCount": len(rows),
                "listVO": rows,
            },
        }
    if not isinstance(data, dict):
        raise ValueError("gov.cn 政策接口返回非 JSON 对象")
    return data


def _extract_rows(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    search = payload.get("searchVO")
    if not isinstance(search, dict):
        return [], 0
    total = int(search.get("totalCount") or 0)
    rows = search.get("listVO")
    if not isinstance(rows, list):
        rows = []
    if not rows and isinstance(search.get("catMap"), dict):
        for category in search["catMap"].values():
            if isinstance(category, dict) and isinstance(category.get("listVO"), list):
                rows.extend(category["listVO"])
    return [row for row in rows if isinstance(row, dict)], total


def _normalize_policy_item(
    row: dict[str, Any],
    *,
    level: str,
) -> dict[str, Any] | None:
    publish_date = _parse_pub_date(row)
    if not publish_date:
        return None
    title = _clean_text(row.get("title"))
    url = str(row.get("url") or "").strip()
    if not title:
        return None
    agency = _clean_text(
        row.get("puborg") or row.get("fwdw") or row.get("source") or row.get("gname")
    )
    doc_number = _clean_text(row.get("pcode") or row.get("fwzh") or row.get("wenhao"))
    return {
        "document_id": str(row.get("id") or row.get("code") or url or title).strip(),
        "title": title,
        "agency": agency,
        "doc_number": doc_number,
        "publish_date": publish_date,
        "effective_date": "",
        "level": level,
        "child_type": _clean_text(row.get("childtype") or row.get("wjlx")),
        "summary": _clean_text(row.get("summary")),
        "url": url,
        "source": SOURCE,
        "source_level": "primary",
    }


def _parse_html_results(html_text: str) -> list[dict[str, Any]]:
    """Best-effort fallback when the JSON endpoint returns an HTML shell/page."""
    items: list[dict[str, Any]] = []
    try:
        from parsel import Selector

        selector = Selector(text=html_text)
        for anchor in selector.css("a[href]"):
            url = anchor.attrib.get("href", "").strip()
            if not _is_allowed_url(url):
                continue
            title = _clean_text(" ".join(anchor.css("::text").getall()))
            if len(title) < 4:
                continue
            parent = anchor.xpath("..")
            context = _clean_text(" ".join(parent.css("::text").getall()))
            date_match = re.search(
                r"(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})", context
            )
            publish_date = None
            if date_match:
                publish_date = (
                    f"{int(date_match.group(1)):04d}-"
                    f"{int(date_match.group(2)):02d}-"
                    f"{int(date_match.group(3)):02d}"
                )
            if not publish_date:
                continue
            items.append(
                {
                    "document_id": url,
                    "title": title,
                    "agency": "",
                    "doc_number": "",
                    "publish_date": publish_date,
                    "effective_date": "",
                    "level": "政策文件",
                    "child_type": "",
                    "summary": context[:300],
                    "url": url,
                    "source": SOURCE,
                    "source_level": "primary",
                }
            )
    except Exception:
        return []
    return items


def _fetch_official_body(url: str) -> dict[str, Any]:
    if not _is_allowed_url(url):
        return {
            "text_status": "disallowed_url",
            "body_text": "",
            "text_error": "仅允许 gov.cn 官方域名",
        }
    try:
        _throttle()
        response = _session().get(url, timeout=25)
        response.raise_for_status()
        content = response.content or b""
        ctype = str(response.headers.get("content-type") or "").lower()
        if "pdf" in ctype or url.lower().endswith(".pdf") or content[:4] == b"%PDF":
            extracted = extract_pdf_text(content)
            return {
                "text_status": extracted["text_status"],
                "body_text": extracted.get("text", ""),
                "text_parser": extracted.get("parser", "pypdf"),
                "text_error": extracted.get("error", ""),
                "page_count": extracted.get("page_count", 0),
            }
        raw_html = _response_text(response)
        try:
            from parsel import Selector

            cleaned_html = re.sub(
                r"<(script|style|noscript)\b[^>]*>.*?</\1>",
                " ",
                raw_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            # Some gov.cn templates close </html> before the policy body;
            # lxml would stop at the first closing tag and lose the article.
            cleaned_html = re.sub(
                r"</?(?:html|body|head)\b[^>]*>",
                " ",
                cleaned_html,
                flags=re.IGNORECASE,
            )
            selector = Selector(text=cleaned_html)
            text = ""
            for css in (
                "div.trs_editor_view",
                "div.pages_content",
                "div#UCAP-CONTENT",
                "div.policyLibraryOverview_content",
                "article",
                "div.content",
            ):
                nodes = selector.css(css)
                if not nodes:
                    continue
                lines = []
                for part in nodes[0].css("::text").getall():
                    cleaned = _clean_text(part)
                    if cleaned:
                        lines.append(cleaned)
                candidate = "\n".join(lines).strip()
                if len(candidate) > 50:
                    text = candidate
                    break
            if not text:
                lines = []
                for part in selector.css("body ::text").getall():
                    cleaned = _clean_text(part)
                    if cleaned:
                        lines.append(cleaned)
                text = "\n".join(lines).strip()
        except Exception:
            text = _clean_text(
                re.sub(
                    r"<script[\s\S]*?</script>|<style[\s\S]*?</style>",
                    " ",
                    raw_html,
                )
            )
        text = text.strip()
        if not text:
            return {
                "text_status": "empty",
                "body_text": "",
                "text_error": "页面未抽取到正文",
            }
        if len(text) > 12_000:
            text = text[:12_000]
            truncated = True
        else:
            truncated = False
        return {
            "text_status": "ok",
            "body_text": text,
            "text_parser": "html",
            "text_error": "",
            "text_truncated": truncated,
        }
    except Exception as exc:
        return {
            "text_status": "fetch_failed",
            "body_text": "",
            "text_error": f"{type(exc).__name__}: {exc}",
        }


def _with_body_text(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fetched = 0
    for item in items:
        if item.get("body_text"):
            # Official news/meeting items already carry their verified body.
            continue
        if fetched >= 3:
            item["text_status"] = "skipped_limit"
            item["body_text"] = ""
            continue
        fetched += 1
        item.update(_fetch_official_body(item.get("url", "")))
    return items


def _search_policy_library(
    query: str,
    query_tokens: list[str],
    *,
    start: date,
    cutoff: date,
    agency_tokens: list[str],
    level_tokens: list[str],
    limit: int,
    require_exact: bool = False,
) -> dict[str, Any]:
    """Run one policy-library query across library types and agency filters."""
    any_success = False
    errors: list[str] = []
    items_by_key: dict[str, dict[str, Any]] = {}
    scores_by_key: dict[str, float] = {}
    raw_total = 0
    dropped_after = 0
    dropped_undated = 0
    dropped_filtered = 0
    dropped_irrelevant = 0
    agency_filters = [
        _canonical_agency(token) for token in agency_tokens
    ] or [""]
    page_size = min(50, max(20, limit))
    max_pages = min(5, max(1, (limit + page_size - 1) // page_size + 1))
    for library_type, level in _LIBRARY_TYPES:
        for agency_filter in agency_filters:
            try:
                for page in range(1, max_pages + 1):
                    payload = _query_library_page(
                        query,
                        library_type=library_type,
                        start_date=start.isoformat(),
                        end_date=cutoff.isoformat(),
                        page=page,
                        page_size=page_size,
                        agency_filter=agency_filter,
                    )
                    if not isinstance(payload.get("searchVO"), dict):
                        code = payload.get("code")
                        if code not in (200, "200", 1001, "1001"):
                            errors.append(
                                f"{library_type}"
                                + (f"/{agency_filter}" if agency_filter else "")
                                + f": {payload.get('msg') or code}"
                            )
                            break
                        # 1001 means the official search succeeded with no rows.
                    any_success = True
                    rows, total = _extract_rows(payload)
                    raw_total += int(total or 0)
                    if not rows:
                        break
                    for row in rows:
                        item = _normalize_policy_item(row, level=level)
                        if item is None:
                            dropped_undated += 1
                            continue
                        if item["publish_date"] > cutoff.isoformat():
                            dropped_after += 1
                            continue
                        if item["publish_date"] < start.isoformat():
                            dropped_filtered += 1
                            continue
                        if agency_tokens and not any(
                            _agency_matches(
                                item["agency"],
                                token,
                                server_filtered=bool(agency_filter),
                            )
                            for token in agency_tokens
                        ):
                            dropped_filtered += 1
                            continue
                        if level_tokens and not any(
                            token in item["level"] or item["level"] in token
                            for token in level_tokens
                        ):
                            dropped_filtered += 1
                            continue
                        relevance = _policy_relevance(
                            item,
                            query_tokens,
                            require_exact=require_exact,
                        )
                        if relevance <= 0:
                            dropped_irrelevant += 1
                            continue
                        haystack = (
                            str(item.get("title") or "")
                            + " "
                            + str(item.get("summary") or "")
                        ).casefold()
                        matched_tokens = [
                            token
                            for token in query_tokens
                            if token.casefold() in haystack
                        ]
                        item = {
                            **item,
                            "document_kind": "policy",
                            "matched_tokens": matched_tokens,
                        }
                        dedupe_key = (
                            item["url"] or item["document_id"] or item["title"]
                        )
                        if dedupe_key not in items_by_key:
                            items_by_key[dedupe_key] = item
                            scores_by_key[dedupe_key] = relevance
                        else:
                            existing = items_by_key[dedupe_key]
                            merged_tokens = list(
                                dict.fromkeys(
                                    list(existing.get("matched_tokens") or [])
                                    + matched_tokens
                                )
                            )
                            existing["matched_tokens"] = merged_tokens
                            if relevance > scores_by_key.get(dedupe_key, 0.0):
                                scores_by_key[dedupe_key] = relevance
                    if len(rows) < page_size:
                        break
                    if len(items_by_key) >= limit:
                        break
            except Exception as exc:
                errors.append(
                    f"{library_type}"
                    + (f"/{agency_filter}" if agency_filter else "")
                    + f": {type(exc).__name__}: {exc}"
                )
                logger.warning(
                    "gov.cn policy query failed for %s (%s/%s): %s",
                    query,
                    library_type,
                    agency_filter or "-",
                    exc,
                )
    return {
        "any_success": any_success,
        "items_by_key": items_by_key,
        "scores_by_key": scores_by_key,
        "errors": errors,
        "raw_total": raw_total,
        "dropped_after": dropped_after,
        "dropped_undated": dropped_undated,
        "dropped_filtered": dropped_filtered,
        "dropped_irrelevant": dropped_irrelevant,
    }


def fetch_policy_documents(
    query: str,
    curr_date: str,
    look_back_days: int = 180,
    agencies: str = "",
    levels: str = "",
    limit: int = 20,
    include_full_text: bool = False,
    include_official_news: bool = True,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    """Search gov.cn policy library with a point-in-time publication window."""
    query = str(query or "").strip()
    if not query:
        return {
            "status": "invalid",
            "source": SOURCE,
            "error": "query 不能为空",
            "items": [],
        }
    try:
        cutoff = date.fromisoformat(str(curr_date)[:10])
    except ValueError:
        return {
            "status": "invalid",
            "source": SOURCE,
            "error": "curr_date 格式错误，应为 yyyy-mm-dd",
            "items": [],
        }
    look_back = max(1, min(3650, int(look_back_days or 180)))
    start = cutoff - timedelta(days=look_back)
    limit = max(1, min(50, int(limit or 20)))
    agency_tokens = _split_tokens(agencies)
    level_tokens = _split_tokens(levels)
    query_tokens = _query_tokens(query)
    key = [
        "policy_documents",
        _POLICY_RESULT_VERSION,
        query,
        cutoff.isoformat(),
        start.isoformat(),
        look_back,
        "|".join(sorted(agency_tokens)),
        "|".join(sorted(level_tokens)),
        limit,
        bool(include_full_text),
        bool(include_official_news),
    ]

    def _loader() -> dict[str, Any]:
        primary = _search_policy_library(
            query,
            query_tokens,
            start=start,
            cutoff=cutoff,
            agency_tokens=agency_tokens,
            level_tokens=level_tokens,
            limit=limit,
            require_exact=False,
        )
        errors = list(primary["errors"])
        if not primary["any_success"]:
            return {
                "status": "unavailable",
                "source": SOURCE,
                "source_level": "primary",
                "relevance_version": _POLICY_RESULT_VERSION,
                "query": query,
                "query_tokens": query_tokens,
                "searched_queries": [query],
                "fallback_split": False,
                "official_news_searched": False,
                "as_of": cutoff.isoformat(),
                "start_date": start.isoformat(),
                "end_date": cutoff.isoformat(),
                "error": "; ".join(errors) or "gov.cn 政策接口不可用",
                "items": [],
            }

        items_by_key = dict(primary["items_by_key"])
        scores_by_key = dict(primary["scores_by_key"])
        searched_queries = [query]
        fallback_split = False
        raw_total = primary["raw_total"]
        dropped_after = primary["dropped_after"]
        dropped_undated = primary["dropped_undated"]
        dropped_filtered = primary["dropped_filtered"]
        dropped_irrelevant = primary["dropped_irrelevant"]

        # Automatic split fallback: when the combined multi-keyword query
        # filters down to zero relevant policy rows, search each core token
        # separately, merge/dedupe, and rank title hits first.
        if not items_by_key and len(query_tokens) > 1:
            fallback_split = True
            any_split_success = False
            for token in query_tokens[:4]:
                searched_queries.append(token)
                split_result = _search_policy_library(
                    token,
                    [token],
                    start=start,
                    cutoff=cutoff,
                    agency_tokens=agency_tokens,
                    level_tokens=level_tokens,
                    limit=limit,
                    require_exact=True,
                )
                errors.extend(split_result["errors"])
                raw_total += split_result["raw_total"]
                dropped_after += split_result["dropped_after"]
                dropped_undated += split_result["dropped_undated"]
                dropped_filtered += split_result["dropped_filtered"]
                dropped_irrelevant += split_result["dropped_irrelevant"]
                if split_result["any_success"]:
                    any_split_success = True
                for key, item in split_result["items_by_key"].items():
                    score = split_result["scores_by_key"].get(key, 0.0)
                    if key not in items_by_key:
                        items_by_key[key] = item
                        scores_by_key[key] = score
                    else:
                        existing = items_by_key[key]
                        existing["matched_tokens"] = list(
                            dict.fromkeys(
                                list(existing.get("matched_tokens") or [])
                                + list(item.get("matched_tokens") or [])
                            )
                        )
                        scores_by_key[key] = max(
                            scores_by_key.get(key, 0.0), score
                        ) + 0.5
            if not any_split_success:
                return {
                    "status": "unavailable",
                    "source": SOURCE,
                    "source_level": "primary",
                    "relevance_version": _POLICY_RESULT_VERSION,
                    "query": query,
                    "query_tokens": query_tokens,
                    "searched_queries": searched_queries,
                    "fallback_split": True,
                    "official_news_searched": False,
                    "as_of": cutoff.isoformat(),
                    "start_date": start.isoformat(),
                    "end_date": cutoff.isoformat(),
                    "error": "; ".join(errors) or "gov.cn 拆词重查不可用",
                    "items": [],
                }

        official_news_searched = False
        official_news_available = True
        official_news_count = 0
        official_news_warnings: list[str] = []
        official_news_meta: dict[str, Any] = {}
        if include_official_news:
            from .official_news import (
                search_official_news,
                should_search_official_news,
            )

            if should_search_official_news(
                query, query_tokens, len(items_by_key)
            ):
                official_news_searched = True
                try:
                    news = search_official_news(
                        query,
                        query_tokens,
                        cutoff,
                        start,
                        limit=limit,
                    )
                except Exception as exc:
                    news = {
                        "searched": True,
                        "available": False,
                        "items": [],
                        "warnings": [
                            f"官方新闻检索异常: {type(exc).__name__}: {exc}"
                        ],
                    }
                official_news_meta = news if isinstance(news, dict) else {}
                official_news_available = bool(
                    official_news_meta.get("available", True)
                )
                official_news_warnings = [
                    str(item)
                    for item in (official_news_meta.get("warnings") or [])
                ]
                errors.extend(official_news_warnings)
                for item in official_news_meta.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    key = (
                        item.get("url")
                        or item.get("document_id")
                        or item.get("title")
                    )
                    if not key or key in items_by_key:
                        continue
                    item = dict(item)
                    title = str(item.get("title") or "").casefold()
                    body = str(item.get("body_text") or item.get("summary") or "")
                    body_folded = body.casefold()
                    title_hits = sum(
                        1
                        for token in query_tokens
                        if token.casefold() in title
                    )
                    body_hits = sum(
                        1
                        for token in query_tokens
                        if token.casefold() in body_folded
                    )
                    items_by_key[key] = item
                    scores_by_key[key] = (
                        2.0
                        + title_hits * 3.0
                        + body_hits
                        + min(len(body) / 1000.0, 2.0)
                    )
                    official_news_count += 1

        if not items_by_key and official_news_searched and not official_news_available:
            return {
                "status": "unavailable",
                "source": SOURCE,
                "source_level": "primary",
                "relevance_version": _POLICY_RESULT_VERSION,
                "query": query,
                "query_tokens": query_tokens,
                "searched_queries": searched_queries,
                "fallback_split": fallback_split,
                "official_news_searched": True,
                "official_news_count": 0,
                "official_news_warnings": official_news_warnings,
                "as_of": cutoff.isoformat(),
                "start_date": start.isoformat(),
                "end_date": cutoff.isoformat(),
                "error": "; ".join(errors) or "官方新闻源不可用",
                "items": [],
                "warnings": errors,
            }

        def _item_key(item: dict[str, Any]) -> str:
            return item["url"] or item["document_id"] or item["title"]

        items = sorted(
            items_by_key.values(),
            key=lambda item: (
                scores_by_key.get(_item_key(item), 0.0),
                item["publish_date"],
                item["document_id"],
            ),
            reverse=True,
        )[:limit]
        if include_full_text and items:
            items = _with_body_text(items)
        return {
            "status": "ok" if items else "empty",
            "source": SOURCE,
            "source_level": "primary",
            "relevance_version": _POLICY_RESULT_VERSION,
            "query": query,
            "query_tokens": query_tokens,
            "searched_queries": searched_queries,
            "fallback_split": fallback_split,
            "official_news_searched": official_news_searched,
            "official_news_count": official_news_count,
            "official_news_warnings": official_news_warnings,
            "official_news_raw_count": int(
                official_news_meta.get("raw_count") or 0
            ),
            "official_news_dropped_undated": int(
                official_news_meta.get("dropped_undated") or 0
            ),
            "official_news_dropped_after": int(
                official_news_meta.get("dropped_after") or 0
            ),
            "official_news_dropped_filtered": int(
                official_news_meta.get("dropped_filtered") or 0
            ),
            "official_news_dropped_irrelevant": int(
                official_news_meta.get("dropped_irrelevant") or 0
            ),
            "as_of": cutoff.isoformat(),
            "start_date": start.isoformat(),
            "end_date": cutoff.isoformat(),
            "look_back_days": look_back,
            "raw_total": raw_total,
            "dropped_after": dropped_after,
            "dropped_undated": dropped_undated,
            "dropped_filtered": dropped_filtered,
            "dropped_irrelevant": dropped_irrelevant,
            "items": items,
            "count": len(items),
            "warnings": errors,
        }

    ttl = 600 if cutoff >= date.today() else 86_400
    def _valid_cached(value: dict[str, Any]) -> bool:
        return (
            value.get("status") in ("ok", "empty")
            and value.get("relevance_version") == _POLICY_RESULT_VERSION
            and isinstance(value.get("items"), list)
            and bool(value.get("source"))
            and bool(value.get("as_of"))
            and bool(value.get("query"))
        )

    return cached_payload(
        "gov_policy_documents",
        key,
        ttl,
        _loader,
        refresh=refresh,
        validator=_valid_cached,
    )


__all__ = [
    "SOURCE",
    "fetch_policy_documents",
]
