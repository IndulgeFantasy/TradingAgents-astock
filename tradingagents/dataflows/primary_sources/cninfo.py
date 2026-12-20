"""CNINFO (巨潮资讯网) official disclosure query adapter.

This is the designated disclosure platform for A-share listed companies.
Announcement dates are converted from CNINFO's millisecond timestamps in
Asia/Shanghai and strictly filtered to the as-of window.
"""

from __future__ import annotations

import html
import importlib.util
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from .cache import cached_payload
from .pdf import extract_pdf_pages, render_pdf_pages

logger = logging.getLogger(__name__)

SOURCE = "巨潮资讯网"
STOCK_MAP_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
STATIC_BASE = "https://static.cninfo.com.cn/"
DETAIL_URL = "https://www.cninfo.com.cn/new/disclosure/detail"
_CHINA_TZ = timezone(timedelta(hours=8))

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)
_SESSION: requests.Session | None = None
_SESSION_LOCK = threading.RLock()
_LAST_REQUEST = 0.0
_MIN_INTERVAL = 0.35
_MAX_STOCK_MAP_AGE = 86_400
_PDF_TEXT_TTL = 7 * 86_400
_PDF_PARSE_FAILURE_TTL = 3_600
_PDF_DOCUMENT_MAX_PAGES = 300
_DEFAULT_FULL_TEXT_LIMIT = 3
_MAX_FULL_TEXT_LIMIT = 10
_CATEGORY_PRIORITY = {
    "业绩": 0,
    "监管问询": 1,
    "减持": 2,
    "解禁": 3,
    "重大合同": 4,
    "回购": 5,
    "分红": 6,
    "股东大会": 7,
    "其他": 8,
}


def normalize_full_text_mode(value: Any) -> str:
    """Normalize include_full_text into ``auto`` / ``always`` / ``never``.

    ``auto`` extracts the body of the top ``full_text_limit`` announcements
    (the tool default); explicit ``False`` disables PDF downloads.
    """
    if isinstance(value, bool):
        return "always" if value else "never"
    text = str(value or "").strip().lower()
    if text in {"true", "1", "yes", "always", "full", "on"}:
        return "always"
    if text in {"false", "0", "no", "never", "off", "none"}:
        return "never"
    return "auto"

_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("业绩", ("业绩预告", "业绩快报", "业绩说明会", "季度报告", "半年度报告", "年度报告")),
    ("减持", ("减持", "拟减持", "减持计划", "集中竞价减持")),
    ("解禁", ("解禁", "限售股上市流通", "限售股份上市流通")),
    ("质押", ("质押", "解除质押")),
    ("回购", ("回购",)),
    ("分红", ("分红", "权益分派", "利润分配")),
    ("监管问询", ("问询函", "关注函", "监管函", "行政处罚", "立案告知")),
    ("重大合同", ("重大合同", "中标", "签订", "框架协议")),
    ("股东大会", ("股东大会",)),
)


def _session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": _UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice",
                    "Origin": "https://www.cninfo.com.cn",
                    "X-Requested-With": "XMLHttpRequest",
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


def _timestamp_to_date(value: Any) -> str | None:
    try:
        raw = int(float(value))
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    if raw > 10_000_000_000:
        raw //= 1000
    try:
        return datetime.fromtimestamp(raw, tz=_CHINA_TZ).date().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _classify_category(title: str, raw_types: str = "") -> str:
    haystack = f"{title} {raw_types}"
    for label, needles in _CATEGORY_RULES:
        if any(needle in haystack for needle in needles):
            return label
    return "其他"


def _column_for(org_id: str, code: str) -> str:
    org = str(org_id or "").lower()
    if org.startswith("gssh"):
        return "sse"
    if org.startswith("gssz"):
        return "szse"
    if org.startswith("gsbj") or org.startswith("bj"):
        return "bj"
    if code.startswith(("6", "9")):
        return "sse"
    if code.startswith(("0", "2", "3")):
        return "szse"
    return "bj"


def _load_stock_map(refresh: bool = False) -> dict[str, dict[str, str]]:
    session = _session()
    response = session.get(STOCK_MAP_URL, timeout=20)
    response.raise_for_status()
    data = response.json()
    rows = data.get("stockList") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("巨潮股票映射为空")
    mapping: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        org_id = str(row.get("orgId") or "").strip()
        if re.fullmatch(r"\d{6}", code) and org_id:
            mapping[code] = {
                "code": code,
                "name": _clean_text(row.get("zwjc") or row.get("name") or ""),
                "org_id": org_id,
                "category": _clean_text(row.get("category") or ""),
            }
    if not mapping:
        raise ValueError("巨潮股票映射缺少有效记录")
    return mapping


def resolve_company_identity(
    code: str,
    *,
    refresh: bool = False,
) -> dict[str, str]:
    """Resolve A-share code -> CNINFO orgId/name/column from the cached map."""
    code = str(code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("必须是 6 位 A 股代码")

    map_path_cache: dict[str, dict[str, str]] = {}
    try:
        from tradingagents.dataflows.config import get_data_cache_dir
        from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for

        path = (
            get_data_cache_dir()
            / "primary_sources"
            / "cninfo_stock_map.json"
        )
        if not refresh and path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                age = time.time() - float(payload.get("fetched_at_ts", 0))
                if age < _MAX_STOCK_MAP_AGE and isinstance(payload.get("map"), dict):
                    map_path_cache = payload["map"]
            except (OSError, ValueError, json.JSONDecodeError):
                map_path_cache = {}
        if not map_path_cache:
            map_path_cache = _load_stock_map(refresh=refresh)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = temp_path_for(path)
                tmp.write_text(
                    json.dumps(
                        {
                            "contract_version": 1,
                            "fetched_at_ts": time.time(),
                            "map": map_path_cache,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                replace_with_retry(tmp, path)
            except OSError:
                pass
    except Exception:
        if not map_path_cache:
            map_path_cache = _load_stock_map(refresh=refresh)

    row = map_path_cache.get(code)
    if not row:
        # Fallback: parse orgId from the stock page (server-rendered).
        try:
            response = _session().get(
                f"https://www.cninfo.com.cn/new/disclosure/stock?stockCode={code}",
                timeout=15,
            )
            match = re.search(r'var\s+orgId\s*=\s*"([^"]+)"', response.text or "")
            plate = re.search(r'var\s+plate\s*=\s*"([^"]+)"', response.text or "")
            if match:
                row = {
                    "code": code,
                    "name": "",
                    "org_id": match.group(1),
                    "category": "A股",
                }
                if plate and plate.group(1) in ("sse", "szse", "bj"):
                    row["column"] = plate.group(1)
        except Exception:
            row = None
    if not row:
        raise ValueError(f"巨潮未找到 A 股 {code} 的 orgId")
    category = str(row.get("category") or "")
    if category and "A股" not in category:
        raise ValueError(f"巨潮代码 {code} 不是 A 股（category={category}）")
    out = dict(row)
    out.setdefault("column", _column_for(out.get("org_id", ""), code))
    return out


def _query_page(
    identity: dict[str, str],
    *,
    start_date: str,
    end_date: str,
    page_num: int,
    page_size: int,
) -> dict[str, Any]:
    _throttle()
    form = {
        "stock": f"{identity['code']},{identity['org_id']}",
        "tabName": "fulltext",
        "pageSize": str(page_size),
        "pageNum": str(page_num),
        "column": identity.get("column") or _column_for(
            identity.get("org_id", ""), identity.get("code", "")
        ),
        "category": "",
        "plate": "",
        "seDate": f"{start_date}~{end_date}",
        "searchkey": "",
        "secid": "",
        "sortName": "",
        "sortType": "",
        "isHLtitle": "false",
    }
    response = _session().post(QUERY_URL, data=form, timeout=20)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("巨潮公告接口返回非 JSON 对象")
    return data


def _announcement_url(record: dict[str, Any], identity: dict[str, str]) -> str:
    adjunct = str(record.get("adjunctUrl") or "").strip()
    if adjunct:
        if adjunct.startswith(("http://", "https://")):
            return adjunct
        return STATIC_BASE + adjunct.lstrip("/")
    ann_id = str(record.get("announcementId") or "").strip()
    if ann_id:
        return (
            f"{DETAIL_URL}?stockCode={identity.get('code', '')}"
            f"&announcementId={ann_id}&orgId={identity.get('org_id', '')}"
        )
    return ""


def _normalize_record(
    record: dict[str, Any],
    identity: dict[str, str],
) -> dict[str, Any] | None:
    publish_date = _timestamp_to_date(record.get("announcementTime"))
    if not publish_date:
        return None
    title = _clean_text(record.get("announcementTitle") or record.get("title"))
    raw_type = _clean_text(record.get("announcementTypeName") or "")
    type_codes = _clean_text(record.get("announcementType") or "")
    return {
        "document_id": str(
            record.get("announcementId") or record.get("id") or ""
        ).strip(),
        "ticker": str(record.get("secCode") or identity.get("code") or "").strip(),
        "company_name": _clean_text(
            record.get("secName") or identity.get("name") or ""
        ),
        "title": title,
        "publish_date": publish_date,
        "category": _classify_category(title, f"{raw_type} {type_codes}"),
        "raw_type": raw_type,
        "url": _announcement_url(record, identity),
        "source": SOURCE,
        "source_level": "primary",
    }


def _download_pdf(url: str) -> tuple[bytes | None, str]:
    if not url:
        return None, "missing URL"
    if not url.lower().startswith(("http://", "https://")):
        return None, "invalid URL"
    try:
        _throttle()
        response = _session().get(
            url,
            timeout=30,
            headers={"Accept": "application/pdf,*/*"},
        )
        response.raise_for_status()
        content = response.content or b""
        if not content:
            return None, "empty PDF response"
        return content, ""
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _pdf_parser_key() -> str:
    parser = "pypdf" if importlib.util.find_spec("pypdf") is not None else "none"
    return f"{parser}-pages-v1"


def _pdf_document_error_result(
    text_status: str,
    error: str,
) -> dict[str, Any]:
    return {
        "status": "ok" if text_status in ("ok", "scanned", "parse_failed") else "error",
        "text_status": text_status,
        "parser": "",
        "error": error,
        "page_count": 0,
        "pages_scanned": 0,
        "pages": [],
    }


def _load_pdf_document_cached(
    url: str,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    """Download + page-extract one PDF once; subsequent focus queries reuse it."""
    parser_key = _pdf_parser_key()

    def _loader() -> dict[str, Any]:
        pdf, error = _download_pdf(url)
        if pdf is None:
            return _pdf_document_error_result("download_failed", error)
        try:
            document = extract_pdf_pages(
                pdf, max_pages=_PDF_DOCUMENT_MAX_PAGES
            )
        except Exception as exc:
            return _pdf_document_error_result(
                "parse_failed",
                f"extract_pages failed: {type(exc).__name__}: {exc}",
            )
        if not isinstance(document, dict):
            return _pdf_document_error_result(
                "parse_failed", "extract_pages returned invalid result"
            )
        text_status = str(document.get("text_status") or "parse_failed")
        return {
            "status": (
                "ok"
                if text_status in ("ok", "scanned", "parse_failed")
                else "error"
            ),
            "text_status": text_status,
            "parser": str(document.get("parser") or ""),
            "error": str(document.get("error") or ""),
            "page_count": int(document.get("page_count") or 0),
            "pages_scanned": int(document.get("pages_scanned") or 0),
            "pages": list(document.get("pages") or []),
        }

    def _valid(value: dict[str, Any]) -> bool:
        return (
            bool(value.get("text_status"))
            and isinstance(value.get("pages"), list)
        )

    def _ttl_for_value(value: dict[str, Any]) -> int:
        if str(value.get("text_status") or "") == "parse_failed":
            return _PDF_PARSE_FAILURE_TTL
        return _PDF_TEXT_TTL

    try:
        return cached_payload(
            "cninfo_pdf_document",
            [url, parser_key],
            _PDF_TEXT_TTL,
            _loader,
            refresh=refresh,
            validator=_valid,
            ttl_for_value=_ttl_for_value,
        )
    except Exception as exc:
        logger.warning(
            "CNINFO PDF document cache failed for %s: %s", url, exc
        )
        try:
            return _loader()
        except Exception as inner:
            return _pdf_document_error_result(
                "parse_failed",
                f"loader failed: {type(inner).__name__}: {inner}",
            )


def _format_extract_result(
    rendered: dict[str, Any],
    keyword: str,
) -> dict[str, Any]:
    text_status = str(rendered.get("text_status") or "parse_failed")
    return {
        "status": "ok" if text_status in ("ok", "scanned") else "error",
        "text_status": text_status,
        "text_parser": str(rendered.get("parser") or ""),
        "text_error": str(rendered.get("error") or ""),
        "page_count": int(rendered.get("page_count") or 0),
        "text_truncated": bool(rendered.get("truncated", False)),
        "body_text": str(rendered.get("text") or ""),
        "focus_keyword": str(rendered.get("focus_keyword") or keyword),
        "focus_hits": int(rendered.get("focus_hits") or 0),
        "focus_pages": list(rendered.get("focus_pages") or []),
    }


def _extract_pdf_cached(
    url: str,
    *,
    focus_keyword: str = "",
    refresh: bool = False,
) -> dict[str, Any]:
    """Render focus/plain text from layered document + focus caches."""
    keyword = str(focus_keyword or "").strip()
    parser_key = _pdf_parser_key()
    max_chars = 20_000

    def _loader() -> dict[str, Any]:
        document = _load_pdf_document_cached(url, refresh=refresh)
        rendered = render_pdf_pages(
            document,
            focus_keyword=keyword,
            max_pages=20,
            max_chars=max_chars,
        )
        return _format_extract_result(rendered, keyword)

    def _valid(value: dict[str, Any]) -> bool:
        return bool(value.get("text_status"))

    try:
        return cached_payload(
            "cninfo_pdf_focus",
            [url, parser_key, keyword.casefold(), max_chars],
            _PDF_TEXT_TTL,
            _loader,
            refresh=refresh,
            validator=_valid,
        )
    except Exception as exc:
        logger.warning("CNINFO PDF focus cache failed for %s: %s", url, exc)
        try:
            return _loader()
        except Exception as inner:
            return {
                "status": "error",
                "text_status": "parse_failed",
                "text_parser": "",
                "text_error": f"loader failed: {type(inner).__name__}: {inner}",
                "page_count": 0,
                "text_truncated": False,
                "body_text": "",
                "focus_keyword": keyword,
                "focus_hits": 0,
                "focus_pages": [],
            }


def _with_full_text(
    items: list[dict[str, Any]],
    *,
    max_items: int = _DEFAULT_FULL_TEXT_LIMIT,
    focus_keyword: str = "",
    refresh: bool = False,
) -> list[dict[str, Any]]:
    max_items = max(
        1, min(_MAX_FULL_TEXT_LIMIT, int(max_items or _DEFAULT_FULL_TEXT_LIMIT))
    )
    focus = str(focus_keyword or "").strip().lower()
    if focus:
        order = sorted(
            range(len(items)),
            key=lambda index: (
                0
                if focus in (
                    str(items[index].get("title") or "")
                    + " "
                    + str(items[index].get("category") or "")
                ).lower()
                else 1,
                _CATEGORY_PRIORITY.get(str(items[index].get("category") or ""), 99),
                index,
            ),
        )
    else:
        # Without a focus keyword prioritize material announcement categories
        # (业绩/监管问询/减持/解禁/重大合同...) before "其他".
        order = sorted(
            range(len(items)),
            key=lambda index: (
                _CATEGORY_PRIORITY.get(str(items[index].get("category") or ""), 99),
                index,
            ),
        )
    selected = order[:max_items]
    selected_set = set(selected)
    for index, item in enumerate(items):
        if index not in selected_set:
            item["text_status"] = "skipped_limit"
            item["text_error"] = ""
            item["body_text"] = ""
            item["body_chars"] = 0
            item["focus_keyword"] = focus_keyword
            item["focus_hits"] = 0
            item["focus_pages"] = []
    if selected:
        from concurrent.futures import ThreadPoolExecutor

        def _fetch_one(index: int) -> tuple[int, dict[str, Any]]:
            item = items[index]
            extracted = _extract_pdf_cached(
                str(item.get("url") or ""),
                focus_keyword=focus_keyword,
                refresh=refresh,
            )
            return index, extracted

        max_workers = min(3, max(1, len(selected)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(_fetch_one, selected))
        for index, extracted in results:
            item = items[index]
            body = str(extracted.get("body_text") or "")
            item["text_status"] = str(
                extracted.get("text_status") or "parse_failed"
            )
            item["text_parser"] = str(extracted.get("text_parser") or "")
            item["text_error"] = str(extracted.get("text_error") or "")
            item["page_count"] = int(extracted.get("page_count") or 0)
            item["text_truncated"] = bool(
                extracted.get("text_truncated", False)
            )
            item["body_text"] = body
            item["body_chars"] = len(body)
            item["focus_keyword"] = str(
                extracted.get("focus_keyword") or focus_keyword
            )
            item["focus_hits"] = int(extracted.get("focus_hits") or 0)
            item["focus_pages"] = list(extracted.get("focus_pages") or [])
    return items


def fetch_company_announcements(
    ticker: str,
    curr_date: str,
    look_back_days: int = 90,
    category: str = "",
    keyword: str = "",
    limit: int = 20,
    include_full_text: bool | str = False,
    full_text_limit: int = _DEFAULT_FULL_TEXT_LIMIT,
    focus_keyword: str = "",
    document_id: str = "",
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    """Fetch official CNINFO announcements filtered to the as-of window."""
    ticker = str(ticker or "").strip()
    if not re.fullmatch(r"\d{6}", ticker):
        return {
            "status": "invalid",
            "source": SOURCE,
            "error": "ticker 必须是 6 位 A 股代码",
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
    look_back = max(1, min(1460, int(look_back_days or 90)))
    start = cutoff - timedelta(days=look_back)
    limit = max(1, min(50, int(limit or 20)))
    full_text_mode = normalize_full_text_mode(include_full_text)
    full_text_enabled = full_text_mode != "never"
    try:
        full_text_limit_value = max(
            1,
            min(
                _MAX_FULL_TEXT_LIMIT,
                int(full_text_limit or _DEFAULT_FULL_TEXT_LIMIT),
            ),
        )
    except (TypeError, ValueError):
        full_text_limit_value = _DEFAULT_FULL_TEXT_LIMIT
    focus_text = str(focus_keyword or "").strip()
    wanted_doc_id = str(document_id or "").strip()

    try:
        identity = resolve_company_identity(ticker, refresh=refresh)
    except Exception as exc:
        return {
            "status": "unavailable",
            "source": SOURCE,
            "ticker": ticker,
            "as_of": cutoff.isoformat(),
            "start_date": start.isoformat(),
            "end_date": cutoff.isoformat(),
            "full_text_mode": full_text_mode,
            "full_text_limit": full_text_limit_value if full_text_enabled else 0,
            "focus_keyword": focus_text if full_text_enabled else "",
            "error": f"{type(exc).__name__}: {exc}",
            "items": [],
        }

    list_key = [
        "company_announcements_list",
        2,
        ticker,
        cutoff.isoformat(),
        start.isoformat(),
        look_back,
        str(category or "").strip(),
        str(keyword or "").strip().lower(),
        wanted_doc_id,
        limit,
    ]

    def _loader() -> dict[str, Any]:
        try:
            page_size = 30
            max_pages = min(10, max(2, (limit + page_size - 1) // page_size + 2))
            raw_total = 0
            items_by_id: dict[str, dict[str, Any]] = {}
            dropped_after = 0
            dropped_undated = 0
            dropped_filtered = 0
            for page_num in range(1, max_pages + 1):
                payload = _query_page(
                    identity,
                    start_date=start.isoformat(),
                    end_date=cutoff.isoformat(),
                    page_num=page_num,
                    page_size=page_size,
                )
                raw_total = int(payload.get("totalAnnouncement") or raw_total or 0)
                rows = payload.get("announcements") or []
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    item = _normalize_record(row, identity)
                    if item is None:
                        dropped_undated += 1
                        continue
                    if item["publish_date"] > cutoff.isoformat():
                        dropped_after += 1
                        continue
                    if item["publish_date"] < start.isoformat():
                        dropped_filtered += 1
                        continue
                    wanted_category = str(category or "").strip()
                    if wanted_category and wanted_category not in item["category"]:
                        dropped_filtered += 1
                        continue
                    wanted_keyword = str(keyword or "").strip().lower()
                    if wanted_keyword and wanted_keyword not in (
                        item["title"] + " " + item["category"]
                    ).lower():
                        dropped_filtered += 1
                        continue
                    if wanted_doc_id and str(item.get("document_id") or "") != wanted_doc_id:
                        dropped_filtered += 1
                        continue
                    doc_id = item["document_id"] or item["url"] or item["title"]
                    if doc_id and doc_id not in items_by_id:
                        items_by_id[doc_id] = item
                if len(rows) < page_size:
                    break
                if len(items_by_id) >= limit and page_num >= 1:
                    break
            items = sorted(
                items_by_id.values(),
                key=lambda item: (item["publish_date"], item["document_id"]),
                reverse=True,
            )
            items = items[:limit]
            return {
                "announcement_list_version": 2,
                "status": "ok" if items else "empty",
                "source": SOURCE,
                "source_level": "primary",
                "ticker": ticker,
                "company_name": identity.get("name", ""),
                "as_of": cutoff.isoformat(),
                "start_date": start.isoformat(),
                "end_date": cutoff.isoformat(),
                "look_back_days": look_back,
                "raw_total": raw_total,
                "dropped_after": dropped_after,
                "dropped_undated": dropped_undated,
                "dropped_filtered": dropped_filtered,
                "items": items,
                "count": len(items),
            }
        except Exception as exc:
            logger.warning("CNINFO announcement query failed for %s: %s", ticker, exc)
            return {
                "announcement_list_version": 2,
                "status": "unavailable",
                "source": SOURCE,
                "ticker": ticker,
                "company_name": identity.get("name", ""),
                "as_of": cutoff.isoformat(),
                "start_date": start.isoformat(),
                "end_date": cutoff.isoformat(),
                "error": f"{type(exc).__name__}: {exc}",
                "items": [],
            }

    ttl = 600 if cutoff >= date.today() else 86_400

    def _valid_cached(value: dict[str, Any]) -> bool:
        return (
            value.get("announcement_list_version") == 2
            and value.get("status") in ("ok", "empty")
            and isinstance(value.get("items"), list)
            and bool(value.get("source"))
            and bool(value.get("as_of"))
            and bool(value.get("ticker"))
        )

    list_result = cached_payload(
        "cninfo_announcements",
        list_key,
        ttl,
        _loader,
        refresh=refresh,
        validator=_valid_cached,
    )
    if not isinstance(list_result, dict):
        return {
            "status": "unavailable",
            "source": SOURCE,
            "error": "巨潮公告返回格式异常",
            "items": [],
        }
    result = dict(list_result)
    items = [
        dict(item)
        for item in (list_result.get("items") or [])
        if isinstance(item, dict)
    ]
    if full_text_enabled and items:
        items = _with_full_text(
            items,
            max_items=full_text_limit_value,
            focus_keyword=focus_text,
            refresh=refresh,
        )
    result["items"] = items
    result["count"] = len(items)
    result["full_text_mode"] = full_text_mode
    result["full_text_limit"] = full_text_limit_value if full_text_enabled else 0
    result["focus_keyword"] = focus_text if full_text_enabled else ""
    result["document_id"] = wanted_doc_id
    if wanted_doc_id and not items:
        result["document_lookup"] = "not_in_window"
        result["document_lookup_message"] = (
            f"指定公告 {wanted_doc_id} 不在当前日期窗口 {start.isoformat()} ~ "
            f"{cutoff.isoformat()} 内（可能早于回溯窗口、晚于分析日或公告 ID 不存在）；"
            "请确认公告日期或扩大 look_back_days。"
        )
    if full_text_enabled:
        statuses: dict[str, int] = {}
        for item in items:
            code = str(item.get("text_status") or "")
            if code:
                statuses[code] = statuses.get(code, 0) + 1
        result["body_statuses"] = statuses
        result["body_extracted_count"] = statuses.get("ok", 0)
        result["body_missing_count"] = sum(
            statuses.get(code, 0)
            for code in ("download_failed", "parse_failed", "parser_unavailable", "scanned")
        )
    return result


__all__ = [
    "SOURCE",
    "fetch_company_announcements",
    "normalize_full_text_mode",
    "resolve_company_identity",
]
