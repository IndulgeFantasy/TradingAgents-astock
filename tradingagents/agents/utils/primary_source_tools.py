"""Official primary-source tools: CNINFO announcements and gov.cn policies."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated

from langchain_core.tools import tool

from tradingagents.contracts.tools import Provenance, ToolResult
from tradingagents.dataflows.data_quality import VERIFIED_ZERO_SUFFIX
from tradingagents.dataflows.primary_sources import (
    fetch_company_announcements,
    fetch_policy_documents,
    normalize_full_text_mode,
)

_ANNOUNCEMENT_BODY_EXCERPT_CHARS = 6000


def _announcement_body_excerpt(
    body: str,
    focus_keyword: str = "",
    max_chars: int = _ANNOUNCEMENT_BODY_EXCERPT_CHARS,
) -> str:
    """Return the first max_chars, or a window around focus_keyword when set."""
    text = str(body or "")
    limit = max(500, int(max_chars or _ANNOUNCEMENT_BODY_EXCERPT_CHARS))
    if len(text) <= limit:
        return text
    keyword = str(focus_keyword or "").strip()
    start = 0
    if keyword:
        pos = text.lower().find(keyword.lower())
        if pos >= 0:
            start = max(0, pos - limit // 3)
    excerpt = text[start:start + limit]
    if start > 0:
        excerpt = "..." + excerpt
    return excerpt


def _parse_curr_date(curr_date: str) -> date | None:
    text = str(curr_date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _invalid_ticker(tool_name: str, ticker: str) -> str:
    return (
        f"Invalid ticker for `{tool_name}`: {ticker!r}. "
        "This tool only accepts a 6-digit A-stock code, not Chinese text, "
        "company names, sectors, concepts, or search keywords."
    )


def _dropped_note(result: dict) -> str:
    notes = []
    if result.get("dropped_after"):
        notes.append(f"晚于分析日 {result['dropped_after']} 条")
    if result.get("dropped_undated"):
        notes.append(f"无可靠日期 {result['dropped_undated']} 条")
    if result.get("dropped_filtered"):
        notes.append(f"不符合窗口/筛选条件 {result['dropped_filtered']} 条")
    if result.get("dropped_irrelevant"):
        notes.append(f"与查询相关性不足 {result['dropped_irrelevant']} 条")
    if not notes:
        return ""
    return "# 已过滤: " + "；".join(notes)


def _render_company_announcements(
    result: dict,
    *,
    ticker: str,
    include_full_text: bool | str,
    focus_keyword: str = "",
) -> str:
    status = str(result.get("status") or "")
    as_of = str(result.get("as_of") or "")
    name = str(result.get("company_name") or "").strip()
    name_part = f" {name}" if name else ""
    full_text_mode = normalize_full_text_mode(
        result.get("full_text_mode") or include_full_text
    )
    show_body = full_text_mode in ("auto", "always")
    result_items = result.get("items") or []
    has_body_fields = any(
        item.get("text_status") or item.get("body_text")
        for item in result_items
        if isinstance(item, dict)
    )
    lines = [
        f"# 巨潮公告: {ticker}{name_part} | 分析日 {as_of}",
        "# 数据源: 巨潮资讯网（证监会指定信息披露平台）",
        (
            f"# 窗口: {result.get('start_date', '')} ~ {result.get('end_date', '')}"
            "（历史分析仅保留公告日期不晚于分析日的记录）"
        ),
    ]
    if status == "unavailable":
        lines.extend(
            [
                f"# 分析日: {as_of}",
                f"[巨潮公告] 数据源不可用: {result.get('error', '')}",
                "# 官方公告源查询失败，不能视为窗口内没有公告。",
            ]
        )
        return "\n".join(lines)
    if status == "invalid":
        lines.append(f"[巨潮公告] {result.get('error', '请求参数无效')}")
        return "\n".join(lines)

    dropped = _dropped_note(result)
    item_count = len(result.get("items") or [])
    show_body_fields = show_body and has_body_fields
    lines.extend(
        [
            f"# 分析日: {as_of}",
            f"# 共 {item_count} 条（工具返回条数；报告中的公告条数必须引用此数字）",
            f"# 结果: 显示 {item_count} 条"
            + (
                f"（接口返回窗口内记录约 {result.get('raw_total')} 条）"
                if result.get("raw_total")
                else ""
            ),
        ]
    )
    if show_body_fields:
        ok_count = sum(
            1
            for item in result_items
            if str(item.get("text_status") or "") in ("ok", "scanned")
            and item.get("body_text")
        )
        skipped_limit_count = sum(
            1
            for item in result_items
            if str(item.get("text_status") or "") == "skipped_limit"
        )
        failed_count = max(0, item_count - ok_count - skipped_limit_count)
        limit_text = result.get("full_text_limit")
        lines.append(
            f"# 正文提取: {full_text_mode}"
            + (f"（最多 {limit_text} 条）" if limit_text else "")
            + f"；已抽取正文 {ok_count} 条，策略性跳过 {skipped_limit_count} 条，"
            + f"失败/未抽取 {failed_count} 条"
        )
    if dropped:
        lines.append(dropped)
    if status == "empty":
        if result.get("document_lookup") == "not_in_window" or result.get("document_id"):
            lines.append(
                str(result.get("document_lookup_message") or "")
                or (
                    f"指定公告 {result.get('document_id', '')} 不在当前日期窗口内"
                    "（可能早于回溯窗口、晚于分析日或公告 ID 不存在）；"
                    "请确认公告日期或扩大 look_back_days。"
                )
            )
        else:
            lines.append(f"窗口内未检索到巨潮公告{VERIFIED_ZERO_SUFFIX}。")
        return "\n".join(lines)

    effective_focus = str(
        focus_keyword or result.get("focus_keyword") or ""
    ).strip()
    for index, item in enumerate(result.get("items") or [], 1):
        category = str(item.get("category") or "其他")
        doc_id = str(item.get("document_id") or "")
        lines.append("")
        lines.append(
            f"### {index}. {item.get('publish_date', '')} {category}"
            + (f"（公告ID: {doc_id}）" if doc_id else "")
        )
        lines.append(str(item.get("title") or ""))
        if item.get("raw_type"):
            lines.append(f"  类型: {item['raw_type']}")
        if item.get("url"):
            lines.append(f"  原文: {item['url']}")
        if show_body_fields:
            text_status = str(item.get("text_status") or "not_requested")
            body = str(item.get("body_text") or "")
            if body:
                parser = item.get("text_parser") or "pypdf"
                total_chars = int(item.get("body_chars") or len(body))
                trunc = "，已截断" if item.get("text_truncated") else ""
                lines.append(
                    f"  正文提取: {parser}，{total_chars} 字，状态 {text_status}{trunc}"
                )
                focus_hit_keyword = str(
                    item.get("focus_keyword") or effective_focus or ""
                ).strip()
                if focus_hit_keyword:
                    focus_hits = int(item.get("focus_hits") or 0)
                    focus_pages = item.get("focus_pages") or []
                    page_text = (
                        "，第 " + ", ".join(str(p) for p in focus_pages[:10]) + " 页"
                        if focus_pages
                        else ""
                    )
                    lines.append(
                        f"  关键词命中: {focus_hit_keyword} — {focus_hits} 处{page_text}"
                    )
                excerpt = _announcement_body_excerpt(body, effective_focus)
                lines.append("  正文:")
                lines.extend("    " + line for line in excerpt.splitlines())
                if len(body) > len(excerpt):
                    lines.append("    ...（正文已截断）")
            else:
                err = item.get("text_error") or ""
                lines.append(
                    f"  正文提取: {text_status}"
                    + (f"（{err}）" if err else "")
                )
    return "\n".join(lines)


def _render_policy_documents(result: dict, *, include_full_text: bool) -> str:
    status = str(result.get("status") or "")
    as_of = str(result.get("as_of") or "")
    query = str(result.get("query") or "")
    lines = [
        f"# 政策文件: {query} | 分析日 {as_of}",
        "# 数据源: 中国政府网政策文件库（gov.cn）",
        (
            f"# 窗口: {result.get('start_date', '')} ~ {result.get('end_date', '')}"
            "（历史分析仅保留发布日期不晚于分析日的政策）"
        ),
    ]
    if status == "unavailable":
        lines.extend(
            [
                f"# 分析日: {as_of}",
                f"[政策文件] 数据源不可用: {result.get('error', '')}",
                "# 官方政策源查询失败，不能视为窗口内没有相关政策文件。",
            ]
        )
        return "\n".join(lines)
    if status == "invalid":
        lines.append(f"[政策文件] {result.get('error', '请求参数无效')}")
        return "\n".join(lines)

    dropped = _dropped_note(result)
    item_count = len(result.get("items") or [])
    lines.extend(
        [
            f"# 分析日: {as_of}",
            f"# 共 {item_count} 条（工具返回条数；报告中的政策条数必须引用此数字）",
            f"# 结果: 显示 {item_count} 条"
            + (
                f"（接口返回窗口内记录约 {result.get('raw_total')} 条）"
                if result.get("raw_total")
                else ""
            ),
        ]
    )
    if dropped:
        lines.append(dropped)
    searched_queries = result.get("searched_queries") or []
    if result.get("fallback_split"):
        lines.append(
            "# 检索方式: 多关键词组合无高相关结果，已自动拆词重查并合并去重"
        )
    if isinstance(searched_queries, list) and len(searched_queries) > 1:
        lines.append(
            "# 实际查询: "
            + "; ".join(f'query="{str(q)}"' for q in searched_queries[:6])
        )
    if result.get("official_news_searched"):
        lines.append(
            "# 官方新闻/会议通稿补充: 已检索 gov.cn 官方域名来源"
            f"（原始候选 {result.get('official_news_raw_count', 0)} 条，"
            f"采用 {result.get('official_news_count', 0)} 条）"
        )
    warnings = result.get("warnings") or []
    if warnings:
        lines.append("# 部分来源告警: " + "；".join(str(w) for w in warnings[:3]))
    if status == "empty":
        lines.append(f"窗口内未检索到相关政策文件{VERIFIED_ZERO_SUFFIX}。")
        query_tokens = result.get("query_tokens") or []
        if result.get("fallback_split"):
            lines.append(
                "# 多关键词已自动拆词并分别检索官方政策库，仍无高相关结果。"
            )
        elif isinstance(query_tokens, list) and len(query_tokens) > 1:
            suggestions = "、".join(
                f'query="{str(token)}"' for token in query_tokens[:4]
            )
            lines.append(
                f"# 建议: 当前查询包含多个概念，可拆分为 {suggestions} 分别调用 "
                "get_policy_documents，避免多个关键词无共同高相关文件时返回空。"
            )
        if result.get("official_news_searched"):
            lines.append(
                "# 官方新闻/会议通稿检索已完成（gov.cn 官方域名），"
                "窗口内未发现可核实的相关官方原文。"
            )
        else:
            lines.append(
                "# 提示: gov.cn 政策文件库不收录会议通稿/新华社稿；"
                "如核实中央经济工作会议、部委实施方案等，请用 get_web_search 检索"
                "官方域名链接，并必须调用 get_article_content 抓取原文核实，"
                "不得把搜索摘要当作官方原文。"
            )
        return "\n".join(lines)

    for index, item in enumerate(result.get("items") or [], 1):
        lines.append("")
        header = f"### {index}. {item.get('publish_date', '')} {item.get('level', '')}"
        if item.get("agency"):
            header += f" {item['agency']}"
        if item.get("doc_number"):
            header += f"（{item['doc_number']}）"
        lines.append(header)
        lines.append(str(item.get("title") or ""))
        if item.get("child_type"):
            lines.append(f"  分类: {item['child_type']}")
        if item.get("document_kind") not in ("", "policy") and item.get("source"):
            lines.append(f"  来源: {item['source']}")
        if item.get("url"):
            lines.append(f"  原文: {item['url']}")
        if item.get("summary"):
            summary = str(item["summary"])
            lines.append("  摘要: " + summary[:600])
        if include_full_text or item.get("document_kind") not in ("", "policy"):
            text_status = str(item.get("text_status") or "not_requested")
            body = str(item.get("body_text") or "")
            if body:
                parser = item.get("text_parser") or "html"
                trunc = "，已截断" if item.get("text_truncated") else ""
                lines.append(
                    f"  正文提取: {parser}，{len(body)} 字，状态 {text_status}{trunc}"
                )
                excerpt = body[:4000]
                lines.append("  正文:")
                lines.extend("    " + line for line in excerpt.splitlines())
                if len(body) > len(excerpt):
                    lines.append("    ...（正文已截断）")
            else:
                err = item.get("text_error") or ""
                lines.append(
                    f"  正文提取: {text_status}"
                    + (f"（{err}）" if err else "")
                )
    return "\n".join(lines)


@tool("get_company_announcements", response_format="content_and_artifact")
def get_company_announcements(
    ticker: Annotated[str, "6 位 A 股代码（如 600360）；必须是数字代码，不是公司名或中文描述"],
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析必须传，按公告日期截断"],
    look_back_days: Annotated[int, "向前回溯天数，默认 90"] = 90,
    category: Annotated[str, "可选公告类别过滤，如 业绩/减持/解禁/质押/回购/分红/监管问询/重大合同"] = "",
    keyword: Annotated[str, "可选标题关键词过滤（在标题与类别中匹配）"] = "",
    limit: Annotated[int, "最多返回条数 1-50，默认 20"] = 20,
    include_full_text: Annotated[
        bool | str,
        "是否下载并抽取公告 PDF 正文：默认 auto（自动抽取前 full_text_limit 条）；"
        "True/always 开启；False/never 只返回公告列表",
    ] = "auto",
    full_text_limit: Annotated[int, "自动/开启正文时最多解析的 PDF 条数 1-10，默认 3"] = 3,
    focus_keyword: Annotated[str, "可选：全文检索该关键词并优先展示命中页附近段落；默认沿用 keyword"] = "",
    document_id: Annotated[str, "可选：指定巨潮公告 ID，只返回并提取该公告"] = "",
    refresh: Annotated[bool, "是否强制绕过公告列表与 PDF 正文缓存重新获取"] = False,
) -> tuple[str, ToolResult | None]:
    """获取巨潮资讯网（CNINFO）官方公告及自动正文提取。

    这是证监会指定信息披露平台的直连一手来源，返回公告日期、类别、标题、
    公告 ID、原文链接与正文；历史分析严格按公告日期不晚于 curr_date 截断。
    include_full_text 默认 auto：自动下载并解析前 full_text_limit（默认 3，
    最大 10）条公告 PDF（需安装可选依赖 pypdf），正文展示最多约 6000 字。
    focus_keyword 会在全 PDF 范围内检索关键词并返回命中页片段；扫描件、
    下载失败、未安装解析依赖会明确标注，不会伪造正文。
    """
    ticker_text = str(ticker or "").strip()
    if not re.fullmatch(r"\d{6}", ticker_text):
        return _invalid_ticker("get_company_announcements", ticker_text), None
    if _parse_curr_date(curr_date) is None:
        return (
            f"[巨潮公告] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd",
            None,
        )
    mode = normalize_full_text_mode(include_full_text)
    try:
        full_text_limit_value = max(1, min(10, int(full_text_limit or 3)))
    except (TypeError, ValueError):
        full_text_limit_value = 3
    effective_focus = str(focus_keyword or keyword or "").strip() if mode != "never" else ""
    wanted_doc_id = str(document_id or "").strip()
    try:
        result = fetch_company_announcements(
            ticker_text,
            str(curr_date)[:10],
            look_back_days=look_back_days,
            category=category,
            keyword=keyword,
            limit=limit,
            include_full_text=include_full_text,
            full_text_limit=full_text_limit_value,
            focus_keyword=effective_focus,
            document_id=wanted_doc_id,
            refresh=bool(refresh),
        )
    except Exception as exc:
        result = {
            "status": "unavailable",
            "source": "巨潮资讯网",
            "ticker": ticker_text,
            "as_of": str(curr_date)[:10],
            "start_date": "",
            "end_date": str(curr_date)[:10],
            "full_text_mode": mode,
            "full_text_limit": full_text_limit_value if mode != "never" else 0,
            "focus_keyword": effective_focus,
            "error": f"{type(exc).__name__}: {exc}",
            "items": [],
        }
    if isinstance(result, dict):
        result = dict(result)
        result.setdefault("source_level", "primary")
        result.setdefault("full_text_mode", mode)
        result.setdefault(
            "full_text_limit", full_text_limit_value if mode != "never" else 0
        )
        result.setdefault("focus_keyword", effective_focus)
        result.setdefault("document_id", wanted_doc_id)
    text = _render_company_announcements(
        result,
        ticker=ticker_text,
        include_full_text=include_full_text,
        focus_keyword=effective_focus,
    )
    provenance = Provenance(
        source=str(result.get("source") or "巨潮资讯网"),
        as_of=str(result.get("as_of") or str(curr_date)[:10]),
        fallback="",
        subject=ticker_text,
        notes=(
            f"status={result.get('status')}",
            f"full_text_mode={result.get('full_text_mode')}",
        ),
        source_level="primary",
        source_status=str(result.get("status") or ""),
    )
    return (
        text,
        ToolResult(text=text, provenance=provenance, payload=result),
    )


@tool("get_policy_documents", response_format="content_and_artifact")
def get_policy_documents(
    query: Annotated[str, "政策检索关键词，如 功率半导体 / 先进封装 / 汽车芯片"],
    curr_date: Annotated[str, "分析日期 yyyy-mm-dd；历史分析必须传，按发布日期截断"],
    look_back_days: Annotated[int, "向前回溯天数，默认 180"] = 180,
    agencies: Annotated[str, "可选发布机关过滤，多个用逗号分隔，如 工信部,证监会"] = "",
    levels: Annotated[str, "可选政策层级过滤，如 国务院文件/部门文件"] = "",
    limit: Annotated[int, "最多返回条数 1-50，默认 20"] = 20,
    include_full_text: Annotated[bool, "是否按需抓取官方原文正文，默认 False"] = False,
    include_official_news: Annotated[
        bool,
        "是否在会议/方案主题或政策库空结果时自动补充检索 gov.cn 官方新闻/会议通稿，默认 True",
    ] = True,
) -> tuple[str, ToolResult | None]:
    """获取中国政府网政策文件库及官方新闻/会议通稿。

    返回发布日期、发布机关、文号、政策层级/官方新闻类型、标题、摘要和官方
    URL；多关键词组合查询无高相关结果时会自动拆词重查并合并去重。会议通稿、
    部委实施方案等政策库不收录内容会自动从 gov.cn 官方域名检索并抓正文。
    历史分析严格按官方发布日期不晚于 curr_date 截断，无可靠日期的条目略去。
    官方源不可用时会明确报错，不会把它当作“没有政策”。
    """
    query_text = str(query or "").strip()
    if not query_text:
        return "[政策文件] query 不能为空", None
    if _parse_curr_date(curr_date) is None:
        return (
            f"[政策文件] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd",
            None,
        )
    try:
        result = fetch_policy_documents(
            query_text,
            str(curr_date)[:10],
            look_back_days=look_back_days,
            agencies=agencies,
            levels=levels,
            limit=limit,
            include_full_text=include_full_text,
            include_official_news=include_official_news,
        )
    except Exception as exc:
        result = {
            "status": "unavailable",
            "source": "中国政府网政策文件库",
            "query": query_text,
            "as_of": str(curr_date)[:10],
            "start_date": "",
            "end_date": str(curr_date)[:10],
            "error": f"{type(exc).__name__}: {exc}",
            "items": [],
        }
    if isinstance(result, dict):
        result = dict(result)
        result.setdefault("source_level", "primary")
    text = _render_policy_documents(result, include_full_text=include_full_text)
    provenance = Provenance(
        source=str(result.get("source") or "中国政府网政策文件库"),
        as_of=str(result.get("as_of") or str(curr_date)[:10]),
        fallback="",
        subject=query_text,
        notes=(f"status={result.get('status')}",),
        source_level="primary",
        source_status=str(result.get("status") or ""),
    )
    return (
        text,
        ToolResult(text=text, provenance=provenance, payload=result),
    )


__all__ = ["get_company_announcements", "get_policy_documents"]
