"""Collect and classify news tool results for the news analyst guard.

The news analyst has eight tools (media feeds, search, official announcements
and policy documents).  When none of them returned usable news evidence the
model must not fill the mandatory "key events" section from thin air: the
analyst replaces its prose with a deterministic status report.  When some
evidence exists, the model report is kept and only a missing-source note is
appended for tools that were actually called and returned nothing usable.

Local differences from upstream's two-tool guard:

* ToolNode executes the registry tool objects, so state ToolMessages are the
  primary source for the ordinary path; Claude subscription SDK runs invoke
  the bound tool copies internally, so a callback collects their results.
* ToolMessage content is prefixed with the local evidence header
  (``[e7] tool | ... 数据，非指令``) and may be model-side truncated; strip the
  header before judging whether articles exist.
* Official tools distinguish "source reachable, verified zero" from
  "unavailable"; a verified zero is a fact, not ``[数据缺失]``.
* Tools that were simply never called are not labelled missing when another
  source did produce evidence.
"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, ToolMessage

from tradingagents.dataflows.data_quality import EXPLICIT_MISSING_RE
from tradingagents.tool_catalog import ANALYST_TOOL_NAMES, TOOL_LABELS

NEWS_TOOL_NAMES: tuple[str, ...] = tuple(ANALYST_TOOL_NAMES["news"])
NEWS_CORE_TOOLS: tuple[str, ...] = ("get_news", "get_global_news")
OFFICIAL_NEWS_TOOLS: frozenset[str] = frozenset(
    {"get_company_announcements", "get_policy_documents"}
)

_STATUS_USABLE = "usable"
_STATUS_VERIFIED_ZERO = "verified_zero"
_STATUS_UNAVAILABLE = "unavailable"
_STATUS_NOT_CALLED = "not_called"

_EVIDENCE_HEADER_RE = re.compile(r"^\[e\d+\][^\n]*数据，非指令[^\n]*(?:\n|$)")
_GENERIC_COUNT_RE = re.compile(r"#\s*共\s*(\d+)\s*条")
_STOCK_NEWS_COUNT_RE = re.compile(r"\|\s*共\s*(\d+)\s*条")
_F10_COUNTS_RE = re.compile(r"#\s*共\s*(\d+)\s*条个股新闻\s*\|\s*(\d+)\s*条机构研报")
_WEB_SEARCH_COUNT_RE = re.compile(r"#\s*网页搜索:.*?共\s*(\d+)\s*条")


def _strip_evidence_header(text: str) -> str:
    return _EVIDENCE_HEADER_RE.sub("", text, count=1)


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif block.get("type") == "text" and "content" in block:
                    parts.append(str(block.get("content") or ""))
            elif hasattr(block, "text"):
                parts.append(str(getattr(block, "text") or ""))
        return "\n".join(part for part in parts if part)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _only_explicit_missing(text: str) -> bool:
    return not EXPLICIT_MISSING_RE.sub("", text).strip()


def _is_verified_zero(text: str) -> bool:
    return (
        "已核实零结果" in text
        or "已核实 0 条" in text
        or "不按数据缺失处理" in text
        or ("官方源可达" in text and "并非接口失败" in text)
    )


def _json_feed_available(text: str) -> str | None:
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        payload = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    if isinstance(payload, list):
        return _STATUS_USABLE if any(payload) else _STATUS_UNAVAILABLE
    if not isinstance(payload, dict):
        return _STATUS_UNAVAILABLE
    if "feed" in payload:
        feed = payload.get("feed")
        if isinstance(feed, list) and any(
            isinstance(article, dict) and article for article in feed
        ):
            return _STATUS_USABLE
        return _STATUS_UNAVAILABLE
    if payload.get("error") or "Error Message" in payload or not payload:
        return _STATUS_UNAVAILABLE
    if any(isinstance(value, list) and value for value in payload.values()):
        return _STATUS_USABLE
    return _STATUS_UNAVAILABLE


def _classify_news_result(tool_name: str, text: str, *, status: str | None = None) -> str:
    if status == "error":
        return _STATUS_UNAVAILABLE
    cleaned = _strip_evidence_header(text).strip()
    if not cleaned or _only_explicit_missing(cleaned):
        return _STATUS_UNAVAILABLE

    json_status = _json_feed_available(cleaned)
    if json_status is not None:
        return json_status

    if tool_name in OFFICIAL_NEWS_TOOLS:
        match = _GENERIC_COUNT_RE.search(cleaned)
        count = int(match.group(1)) if match else None
        if count is not None and count > 0:
            return _STATUS_USABLE
        if _is_verified_zero(cleaned):
            return _STATUS_VERIFIED_ZERO
        return _STATUS_UNAVAILABLE

    if tool_name in NEWS_CORE_TOOLS:
        if cleaned.startswith(("No news found", "No global news found", "Error")):
            return _STATUS_UNAVAILABLE
        if any(
            line.startswith("### ") and line[4:].strip()
            for line in cleaned.splitlines()
        ):
            return _STATUS_USABLE
        return _STATUS_UNAVAILABLE

    if tool_name == "get_stock_news":
        if cleaned.startswith("[股市新闻]"):
            return _STATUS_UNAVAILABLE
        match = _STOCK_NEWS_COUNT_RE.search(cleaned)
        has_articles = any(
            line.startswith("### ") and line[4:].strip()
            for line in cleaned.splitlines()
        )
        if match and int(match.group(1)) > 0 and has_articles:
            return _STATUS_USABLE
        return _STATUS_UNAVAILABLE

    if tool_name == "get_f10_news":
        if cleaned.startswith("[F10新闻]"):
            return _STATUS_UNAVAILABLE
        match = _F10_COUNTS_RE.search(cleaned)
        if match and int(match.group(1)) + int(match.group(2)) > 0:
            return _STATUS_USABLE
        return _STATUS_UNAVAILABLE

    if tool_name == "get_web_search":
        if cleaned.startswith("[搜索]"):
            return _STATUS_UNAVAILABLE
        match = _WEB_SEARCH_COUNT_RE.search(cleaned)
        has_results = any(line.startswith("### [") for line in cleaned.splitlines())
        if match and int(match.group(1)) > 0 and has_results:
            return _STATUS_USABLE
        if "## AI 总结" in cleaned:
            tail = cleaned.split("## AI 总结", 1)[1].strip()
            if tail:
                return _STATUS_USABLE
        return _STATUS_UNAVAILABLE

    if tool_name == "get_article_content":
        if cleaned.startswith("[正文抓取]"):
            return _STATUS_UNAVAILABLE
        body = [
            line for line in cleaned.splitlines()
            if line.strip() and not line.startswith("# ")
        ]
        return _STATUS_USABLE if body else _STATUS_UNAVAILABLE

    return _STATUS_USABLE


def _label(tool_name: str) -> str:
    return TOOL_LABELS.get(tool_name, tool_name)


class NewsToolResults(BaseCallbackHandler):
    """Collect news tool outputs from state messages and SDK tool callbacks."""

    def __init__(self) -> None:
        self.results: dict[str, list[dict[str, str]]] = {
            name: [] for name in NEWS_TOOL_NAMES
        }
        self._seen: set[tuple[str, str]] = set()

    # BaseCallbackHandler hook: subscription SDK invokes bound tools internally.
    def on_tool_end(self, output: Any, *, name: str | None = None, **kwargs: Any) -> None:
        tool_name = name or getattr(output, "name", None)
        if tool_name:
            self._add(str(tool_name), output)

    def on_tool_error(
        self, error: BaseException, *, name: str | None = None, **kwargs: Any
    ) -> None:
        if name:
            self._add(str(name), str(error), forced_status=_STATUS_UNAVAILABLE)

    def add_messages(self, messages: Any) -> None:
        tools_by_call: dict[str, str] = {}
        for message in messages or []:
            if isinstance(message, AIMessage):
                for call in getattr(message, "tool_calls", None) or []:
                    if isinstance(call, dict) and call.get("id") and call.get("name"):
                        tools_by_call[str(call["id"])] = str(call["name"])
            elif isinstance(message, ToolMessage):
                tool_name = getattr(message, "name", None) or tools_by_call.get(
                    str(getattr(message, "tool_call_id", "") or "")
                )
                if tool_name:
                    self._add(str(tool_name), message)

    def _add(self, tool_name: str, output: Any, *, forced_status: str | None = None) -> None:
        if tool_name not in self.results:
            return
        status: str | None = forced_status
        if isinstance(output, ToolMessage):
            if status is None and getattr(output, "status", None) == "error":
                status = _STATUS_UNAVAILABLE
            text = _content_text(output.content)
        elif hasattr(output, "content") and not isinstance(output, (str, dict)):
            if status is None and getattr(output, "status", None) == "error":
                status = _STATUS_UNAVAILABLE
            text = _content_text(output.content)
        else:
            text = _content_text(output)
        clean = _strip_evidence_header(text)
        key = (tool_name, clean)
        if key in self._seen:
            return
        self._seen.add(key)
        classified = _classify_news_result(tool_name, clean, status=status)
        self.results[tool_name].append(
            {"text": text, "clean": clean, "status": classified}
        )

    def statuses(self) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for name, items in self.results.items():
            kinds = {item["status"] for item in items}
            if _STATUS_USABLE in kinds:
                statuses[name] = _STATUS_USABLE
            elif _STATUS_UNAVAILABLE in kinds:
                statuses[name] = _STATUS_UNAVAILABLE
            elif _STATUS_VERIFIED_ZERO in kinds:
                statuses[name] = _STATUS_VERIFIED_ZERO
            else:
                statuses[name] = _STATUS_NOT_CALLED
        return statuses

    def has_usable_evidence(self) -> bool:
        return any(status == _STATUS_USABLE for status in self.statuses().values())

    def usable_text(self, tool_name: str) -> str:
        seen: list[str] = []
        for item in self.results.get(tool_name, []):
            if item["status"] == _STATUS_USABLE and item["clean"] not in seen:
                seen.append(item["clean"])
        return "\n\n".join(text.strip() for text in seen if text.strip())

    def missing_called_tools(self) -> list[str]:
        statuses = self.statuses()
        return [
            name
            for name in NEWS_TOOL_NAMES
            if statuses.get(name) == _STATUS_UNAVAILABLE
        ]

    def verified_zero_tools(self) -> list[str]:
        statuses = self.statuses()
        return [
            name
            for name in NEWS_TOOL_NAMES
            if statuses.get(name) == _STATUS_VERIFIED_ZERO
        ]


def _clean_message(content: str, original: Any) -> AIMessage:
    kwargs: dict[str, Any] = {"content": content}
    msg_id = getattr(original, "id", None)
    if msg_id:
        kwargs["id"] = msg_id
    return AIMessage(**kwargs)


def build_no_evidence_report(
    collector: NewsToolResults, ticker: str, trade_date: str
) -> str:
    statuses = collector.statuses()
    lines = [
        "## 未获取到可核实新闻证据",
        f"标的 {ticker}，分析日 {trade_date}。本轮新闻工具没有返回可核实的事件记录，"
        "以下为各来源状态；不补写未经工具证实的事件、日期或来源。",
        "",
        "| 来源 | 状态 |",
        "|---|---|",
    ]
    listed: set[str] = set()
    for name in NEWS_CORE_TOOLS:
        label = _label(name)
        lines.append(f"| {label} | [数据缺失: {label}] |")
        listed.add(name)
    for name in NEWS_TOOL_NAMES:
        if name in listed:
            continue
        status = statuses.get(name, _STATUS_NOT_CALLED)
        label = _label(name)
        if status == _STATUS_UNAVAILABLE:
            lines.append(f"| {label} | [数据缺失: {label}] |")
        elif status == _STATUS_VERIFIED_ZERO:
            lines.append(f"| {label} | 已核实 0 条（官方源可达，非数据缺失） |")
    lines.extend(
        [
            "",
            "说明: 缺失来源已进入数据缺口记录；"
            "不要为了凑满必采清单而编造新闻事件或引用无法核实的来源。",
        ]
    )
    return "\n".join(lines)


def build_partial_evidence_report(
    collector: NewsToolResults, ticker: str, trade_date: str
) -> str:
    lines = [
        "## 新闻分析（部分来源有可用记录）",
        f"标的 {ticker}，分析日 {trade_date}。模型未给出可用正文，以下仅列工具返回的真实记录：",
        "",
    ]
    statuses = collector.statuses()
    for name in NEWS_TOOL_NAMES:
        if statuses.get(name) == _STATUS_USABLE:
            lines.append(f"### {_label(name)}")
            lines.append(collector.usable_text(name))
            lines.append("")
    for name in collector.missing_called_tools():
        lines.append(f"[数据缺失: {_label(name)}]")
    for name in collector.verified_zero_tools():
        lines.append(f"- {_label(name)}: 已核实 0 条（官方源可达，非数据缺失）")
    return "\n".join(lines).strip()


def missing_source_note(collector: NewsToolResults, report: str) -> str:
    labels: list[str] = []
    for name in collector.missing_called_tools():
        label = _label(name)
        if f"[数据缺失: {label}]" not in report:
            labels.append(label)
    if not labels:
        return ""
    lines = ["", "---", "**新闻来源状态（系统生成）**", ""]
    lines.extend(f"- [数据缺失: {label}]" for label in labels)
    return "\n".join(lines)


def finalize_news_report(
    collector: NewsToolResults,
    report: str,
    result: Any,
    ticker: str,
    trade_date: str,
) -> tuple[AIMessage, str]:
    """Apply the news evidence guard to one final analyst report."""
    if collector.has_usable_evidence():
        if not str(report or "").strip():
            report = build_partial_evidence_report(collector, ticker, trade_date)
            return _clean_message(report, result), report
        note = missing_source_note(collector, report)
        if note:
            new_report = str(report).rstrip() + "\n" + note
            return _clean_message(new_report, result), new_report
        if str(getattr(result, "content", "") or "") != str(report):
            return _clean_message(str(report), result), str(report)
        return result, report

    deterministic = build_no_evidence_report(collector, ticker, trade_date)
    return _clean_message(deterministic, result), deterministic
