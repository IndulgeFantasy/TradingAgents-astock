"""Track data tool calls that returned missing or failed data.

The analysis graph can continue even when a vendor endpoint returns an error or
partial result.  This module keeps those gaps visible after the LLM report is
finished, and lets the Web UI retry the exact tool calls later.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any

from langchain_core.messages import ToolMessage

from tradingagents.analysis_stages import ANALYST_STAGES
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.dataflows.data_quality import (
    ERROR_PREFIX_RE as _ERROR_PREFIX_RE,
    EXPLICIT_MISSING_RE as _EXPLICIT_MISSING_RE,
    FAILURE_PATTERNS as _FAILURE_PATTERNS,
)
from tradingagents.dataflows.evidence import (
    evidence_header,
    parse_metadata,
    record_tool_evidence,
)
from tradingagents.dataflows.field_parsers import parse_tool_fields
from tradingagents.dataflows.utils import safe_ticker_component


_MISSING_DATA_TASKS_FILE = Path.home() / ".tradingagents" / "missing_data_tasks.json"
_MISSING_DATA_CACHE_DIR = Path.home() / ".tradingagents" / "missing_data_cache"
_INDEX_LOCK = threading.RLock()
# Keep the parsed index in memory between ToolNode calls.  The cache is
# invalidated after writes and also notices external changes through the file
# stat signature, so a long-running Streamlit process does not repeatedly parse
# the same JSON file while still seeing edits made by another process.
_INDEX_CACHE: dict[Path, tuple[tuple[int, int] | None, list[dict[str, Any]]]] = {}


STAGE_LABELS = {
    s["id"]: (s["stage_name"], s["report_key"]) for s in ANALYST_STAGES
}

TOOL_LABELS = {
    "get_stock_data": "K线行情",
    "get_indicators": "技术指标",
    "get_fundamentals": "综合基本面",
    "get_balance_sheet": "资产负债表",
    "get_cashflow": "现金流量表",
    "get_income_statement": "利润表",
    "get_news": "个股新闻",
    "get_global_news": "宏观新闻",
    "get_company_events": "公司大事/股东变动",
    "get_profit_forecast": "机构一致预期",
    "get_hot_stocks": "热门股题材",
    "get_northbound_flow": "北向资金",
    "get_concept_blocks": "概念板块",
    "get_fund_flow": "个股资金流",
    "get_dragon_tiger_board": "龙虎榜",
    "get_lockup_expiry": "限售解禁",
    "get_industry_comparison": "行业对比",
    # A-share fork specific tools
    "get_chip_distribution": "筹码分布",
    "get_limit_up_pool": "涨停池",
    "get_stock_basic": "个股基础信息",
    "get_stock_homepage": "综合概要",
    "get_stock_industry_peers": "同业对标",
    "get_stock_holder": "股东研究",
    "get_stock_dividend": "分红融资",
    "get_stock_equity_history": "股本历史",
    "get_stock_position": "个股持仓",
    "get_market_context": "大盘环境",
    "get_stock_kline_full": "增强K线",
    "get_financial_quarterly": "季频财务",
    "get_stock_levels": "支撑压力位",
    "get_industry_hotmap": "行业热力图",
    "get_web_search": "网页搜索",
    "get_article_content": "文章正文",
    "get_stock_news": "个股新闻（东财）",
    "get_f10_news": "F10新闻",
    "analyze_pattern": "K线形态",
    "verify_stock_valuation": "估值验算",
}

# Registry order is also the retry/display order. Keep names (not tool objects)
# here so adding a tool only touches one list; the actual callables are looked
# up lazily from agent_utils to avoid an import cycle at module load.
_REGISTERED_TOOL_NAMES: tuple[str, ...] = (
    "get_stock_data",
    "get_indicators",
    "get_fundamentals",
    "get_balance_sheet",
    "get_cashflow",
    "get_income_statement",
    "get_news",
    "get_global_news",
    "get_company_events",
    "get_profit_forecast",
    "get_hot_stocks",
    "get_northbound_flow",
    "get_concept_blocks",
    "get_fund_flow",
    "get_dragon_tiger_board",
    "get_lockup_expiry",
    "get_industry_comparison",
    "get_chip_distribution",
    "get_limit_up_pool",
    "get_stock_basic",
    "get_stock_homepage",
    "get_stock_industry_peers",
    "get_stock_holder",
    "get_stock_dividend",
    "get_stock_equity_history",
    "get_stock_position",
    "get_market_context",
    "get_stock_kline_full",
    "get_financial_quarterly",
    "get_stock_levels",
    "get_industry_hotmap",
    "get_web_search",
    "get_article_content",
    "get_stock_news",
    "get_f10_news",
    "analyze_pattern",
    "verify_stock_valuation",
)

# Failure patterns / explicit-missing regex live in data_quality.py so
# quality_gate and missing_data share the same vocabulary.


def _index_transaction(func):
    """Serialize read-modify-write operations from parallel graph nodes."""

    @wraps(func)
    def _locked(*args, **kwargs):
        with _INDEX_LOCK:
            return func(*args, **kwargs)

    return _locked


def _cache_path(task_id: str) -> Path:
    return _MISSING_DATA_CACHE_DIR / f"{task_id}.txt"


def _write_cached_output(task_id: str, content: Any) -> Path:
    path = _cache_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("" if content is None else str(content))
    tmp.replace(path)
    return path


def _read_cached_output(task_id: str) -> str | None:
    path = _cache_path(task_id)
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _index_file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _load_index() -> list[dict[str, Any]]:
    path = _MISSING_DATA_TASKS_FILE
    signature = _index_file_signature(path)
    cached = _INDEX_CACHE.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]

    if signature is None:
        entries: list[dict[str, Any]] = []
    else:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            data = []

        entries = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                ticker = str(item.get("ticker", "")).strip().upper()
                trade_date = str(item.get("trade_date", "")).strip()
                task_id = str(item.get("id", "")).strip()
                if not ticker or not trade_date or not task_id:
                    continue
                item["ticker"] = ticker
                item["trade_date"] = trade_date
                item["id"] = task_id
                entries.append(item)

    _INDEX_CACHE[path] = (signature, entries)
    return entries


def _save_index(entries: list[dict[str, Any]]) -> None:
    path = _MISSING_DATA_TASKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2, default=str)
    tmp.replace(path)
    # The next read can reuse the just-written in-memory list without parsing
    # the JSON again.  Copy the list so callers cannot mutate the cache behind
    # the index lock.
    _INDEX_CACHE[path] = (_index_file_signature(path), list(entries))


def _normalize_args(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return dict(args)
    return {"value": args}


def _task_id(
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: dict[str, Any],
    run_id: str = "",
) -> str:
    raw = json.dumps(
        {
            "run_id": run_id,
            "ticker": ticker.upper(),
            "trade_date": trade_date,
            "stage": stage,
            "tool_name": tool_name,
            "args": args,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return "md_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _text_preview(text: str, limit: int = 500) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _diagnose_result(
    content: Any,
    *,
    status: str = "success",
    tool_name: str = "",
) -> dict[str, Any] | None:
    text = "" if content is None else str(content)
    dedicated = parse_tool_fields(tool_name, text, status=status)
    markers = sorted({m.strip() for m in _EXPLICIT_MISSING_RE.findall(text) if m.strip()})
    markers.extend(
        item
        for item in dedicated.get("missing_items", [])
        if item and item not in markers
    )
    stripped = text.strip()
    # A successful tool may return a news article whose title starts with
    # ``Error``.  Treat that prefix as a failure only for short, structured
    # error responses; actual ToolMessage errors are covered by ``status`` and
    # the more specific patterns below.
    error_prefix = bool(
        stripped
        and len(stripped) <= 200
        and _ERROR_PREFIX_RE.search(stripped)
    )
    failed = (
        status == "error"
        or error_prefix
        or dedicated.get("failed", False)
        or any(pattern.search(text) for pattern in _FAILURE_PATTERNS)
    )

    dedicated_missing = [
        state
        for state in dedicated.get("field_states", [])
        if isinstance(state, dict) and state.get("state") == "missing"
    ]
    if not markers and not failed and not dedicated_missing:
        return None

    if not markers and failed:
        markers = ["接口返回失败或空数据"]

    severity = "failed" if failed and not _EXPLICIT_MISSING_RE.search(text) else "partial"
    metadata = parse_metadata(text, status=status, tool_name=tool_name)
    field_states = []
    seen_fields: set[str] = set()
    for state in metadata.get("field_states", []):
        if not isinstance(state, dict):
            continue
        field = str(state.get("field", "")).strip()
        if not field or field in seen_fields:
            continue
        seen_fields.add(field)
        retryable = state.get("retryable")
        if retryable is None:
            retryable = severity == "failed"
        field_states.append(
            {
                "field": field,
                "state": str(state.get("state", "missing")),
                "severity": severity,
                "retryable": bool(retryable),
                "reason": state.get("reason") or _text_preview(text, limit=160),
            }
        )
    for item in markers:
        if item in seen_fields:
            continue
        seen_fields.add(item)
        field_states.append(
            {
                "field": item,
                "state": "missing",
                "severity": severity,
                "retryable": severity == "failed",
                "reason": _text_preview(text, limit=160),
            }
        )
    return {
        "severity": severity,
        "missing_items": sorted(set(markers) | set(metadata.get("missing_items", []))),
        "field_states": field_states,
        "source": metadata.get("source", ""),
        "as_of": metadata.get("as_of", ""),
        "revision": metadata.get("revision"),
        "fallback": metadata.get("fallback", ""),
        "message": _text_preview(text) or "工具调用没有返回可用内容",
    }


def _same_run(entry: dict[str, Any], ticker: str, trade_date: str, run_id: str = "") -> bool:
    return (
        str(entry.get("ticker", "")).upper() == ticker.upper()
        and str(entry.get("trade_date", "")) == trade_date
        and (not run_id or str(entry.get("run_id", "")) == run_id)
    )


@_index_transaction
def reset_missing_tasks_for_run(ticker: str, trade_date: str, run_id: str = "") -> None:
    """Clear prior active tasks when a fresh full analysis starts.

    Resolved retry outputs are preserved so the next full reanalysis can reuse
    the data that was just recovered from flaky endpoints.
    """
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    entries = [
        entry
        for entry in _load_index()
        if not _same_run(entry, ticker, trade_date, run_id)
        or entry.get("status") == "resolved"
    ]
    _save_index(entries)


@_index_transaction
def record_tool_result(
    *,
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: Any,
    content: Any,
    status: str = "success",
    retry_attempt: bool = False,
    run_id: str = "",
) -> dict[str, Any] | None:
    """Record or resolve a missing-data task based on one tool result."""
    ticker = (ticker or "").strip().upper()
    trade_date = (trade_date or "").strip()
    run_id = str(run_id or "").strip()
    if not ticker or not trade_date or not tool_name:
        return None

    normalized_args = _normalize_args(args)
    task_id = _task_id(ticker, trade_date, stage, tool_name, normalized_args, run_id)
    diagnosis = _diagnose_result(content, status=status, tool_name=tool_name)
    entries = _load_index()
    now = time.time()

    if diagnosis is None:
        changed = False
        for entry in entries:
            if entry.get("id") != task_id or entry.get("status") != "active":
                continue
            entry["status"] = "resolved"
            entry["resolved_at"] = now
            entry["updated_at"] = now
            entry["last_result_preview"] = _text_preview(str(content))
            if retry_attempt:
                cached_path = _write_cached_output(task_id, content)
                entry["resolved_output_path"] = str(cached_path)
                entry["resolved_output_chars"] = len("" if content is None else str(content))
                entry["retry_attempts"] = int(entry.get("retry_attempts", 0)) + 1
                entry["last_retry_at"] = now
            changed = True
        if changed:
            _save_index(entries)
        return None

    stage_label, report_key = STAGE_LABELS.get(
        stage, (stage or "未知分析段", "")
    )
    existing = next((entry for entry in entries if entry.get("id") == task_id), None)
    task = existing or {
        "id": task_id,
        "run_id": run_id,
        "ticker": ticker,
        "trade_date": trade_date,
        "stage": stage,
        "stage_label": stage_label,
        "report_key": report_key,
        "tool_name": tool_name,
        "tool_label": TOOL_LABELS.get(tool_name, tool_name),
        "args": normalized_args,
        "first_seen": now,
        "retry_attempts": 0,
    }

    task.update(
        {
            "status": "active",
            "run_id": run_id,
            "severity": diagnosis["severity"],
            "missing_items": diagnosis["missing_items"],
            "field_states": diagnosis.get("field_states", []),
            "source": diagnosis.get("source", ""),
            "as_of": diagnosis.get("as_of", ""),
            "revision": diagnosis.get("revision"),
            "fallback": diagnosis.get("fallback", ""),
            "message": diagnosis["message"],
            "updated_at": now,
            "resolved_at": None,
        }
    )
    if retry_attempt:
        task["retry_attempts"] = int(task.get("retry_attempts", 0)) + 1
        task["last_retry_at"] = now

    if existing is None:
        entries.append(task)

    entries.sort(key=lambda item: float(item.get("updated_at", 0)), reverse=True)
    _save_index(entries)
    return task


@_index_transaction
def cached_retry_output(
    *,
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: Any,
    run_id: str = "",
) -> str | None:
    """Return a successful retry output for the exact tool call, if any."""
    ticker = (ticker or "").strip().upper()
    trade_date = (trade_date or "").strip()
    if not ticker or not trade_date or not tool_name:
        return None

    normalized_args = _normalize_args(args)
    task_id = _task_id(ticker, trade_date, stage, tool_name, normalized_args, run_id)
    entries = _load_index()
    for entry in entries:
        if entry.get("id") != task_id or entry.get("status") != "resolved":
            continue
        output = _read_cached_output(task_id)
        if output is not None:
            entry["used_in_reanalysis_at"] = time.time()
            _save_index(entries)
            return output
    return None


def _request_context(stage: str, request: Any) -> tuple[str, str, str, dict[str, Any], str, str]:
    state = getattr(request, "state", None) or {}
    ticker = str(state.get("company_of_interest", "")).strip().upper()
    trade_date = str(state.get("trade_date", "")).strip()
    run_id = str(state.get("evidence_run_id", "")).strip()
    tool_call = getattr(request, "tool_call", {}) or {}
    tool_name = str(tool_call.get("name", ""))
    args = tool_call.get("args", {})
    tool_call_id = str(tool_call.get("id", ""))
    return ticker, trade_date, tool_name, _normalize_args(args), tool_call_id, run_id


def make_tool_call_recorder(stage: str):
    """Create a ToolNode wrapper that records evidence and missing data."""

    def _prefix(item: Any, record: dict[str, Any] | None) -> Any:
        if record is None or not isinstance(item, ToolMessage):
            return item
        try:
            return item.model_copy(
                update={"content": evidence_header(record, content=str(item.content or ""))}
            )
        except Exception:
            return item

    def _wrapper(request: Any, execute: Any) -> Any:
        ticker, trade_date, tool_name, args, tool_call_id, run_id = _request_context(
            stage, request
        )
        cached = (
            cached_retry_output(
                ticker=ticker,
                trade_date=trade_date,
                stage=stage,
                tool_name=tool_name,
                args=args,
                run_id=run_id,
            )
            if tool_call_id
            else None
        )
        if cached is not None and tool_call_id:
            try:
                record = record_tool_evidence(
                    ticker=ticker,
                    trade_date=trade_date,
                    stage=stage,
                    tool_name=tool_name,
                    args=args,
                    content=cached,
                    status="success",
                    tool_call_id=tool_call_id,
                    run_id=run_id,
                )
            except Exception:
                record = None
            content = (
                evidence_header(record, content=str(cached))
                if record is not None
                else cached
            )
            return ToolMessage(
                content=content,
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )

        response = execute(request)
        try:
            items = response if isinstance(response, list) else [response]
            updated = []
            for item in items:
                content = getattr(item, "content", "")
                status = getattr(item, "status", "success")
                try:
                    record_tool_result(
                        ticker=ticker,
                        trade_date=trade_date,
                        stage=stage,
                        tool_name=tool_name,
                        args=args,
                        content=content,
                        status=status,
                        run_id=run_id,
                    )
                except Exception:
                    pass
                try:
                    record = record_tool_evidence(
                        ticker=ticker,
                        trade_date=trade_date,
                        stage=stage,
                        tool_name=tool_name,
                        args=args,
                        content=content,
                        status=status,
                        tool_call_id=tool_call_id,
                        run_id=run_id,
                    )
                except Exception:
                    record = None
                updated.append(_prefix(item, record))
            return updated if isinstance(response, list) else updated[0]
        except Exception:
            # Bookkeeping must never break the analysis graph.
            return response

    return _wrapper


@_index_transaction
def get_missing_tasks(
    ticker: str,
    trade_date: str,
    *,
    active_only: bool = True,
    run_id: str = "",
) -> list[dict[str, Any]]:
    """Return missing-data tasks for one ticker/date (and run, when given)."""
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    tasks = [
        entry
        for entry in _load_index()
        if _same_run(entry, ticker, trade_date, run_id)
        and (not active_only or entry.get("status") == "active")
    ]
    tasks.sort(key=lambda item: (str(item.get("stage", "")), str(item.get("tool_name", ""))))
    return tasks


@_index_transaction
def mark_resolved_tasks_consumed(
    ticker: str, trade_date: str, run_id: str = ""
) -> None:
    """Archive resolved retry outputs after a fresh full analysis completes."""
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    entries = _load_index()
    changed = False
    now = time.time()

    for entry in entries:
        if (
            not _same_run(entry, ticker, trade_date, run_id)
            or entry.get("status") != "resolved"
            or not entry.get("used_in_reanalysis_at")
        ):
            continue
        entry["status"] = "consumed"
        entry["consumed_at"] = now
        cache_path = entry.get("resolved_output_path")
        if cache_path:
            try:
                Path(cache_path).unlink(missing_ok=True)
            except OSError:
                pass
        changed = True

    if changed:
        _save_index(entries)


def attach_missing_data_snapshot(
    final_state: dict[str, Any],
    ticker: str,
    trade_date: str,
    *,
    requires_reanalysis: bool = False,
    run_id: str = "",
) -> dict[str, Any]:
    """Attach the current active missing-data snapshot to a final state."""
    run_id = str(run_id or "").strip()
    tasks = get_missing_tasks(ticker, trade_date, active_only=True, run_id=run_id)
    final_state["missing_data_run_id"] = run_id
    final_state["missing_data_tasks"] = tasks
    final_state["missing_data_complete"] = len(tasks) == 0
    final_state["missing_data_requires_reanalysis"] = bool(requires_reanalysis)
    final_state["missing_data_updated_at"] = time.time()
    return final_state


def analysis_log_path(ticker: str, trade_date: str) -> Path:
    safe_ticker = safe_ticker_component(ticker)
    return (
        Path(DEFAULT_CONFIG["results_dir"])
        / safe_ticker
        / "TradingAgentsStrategy_logs"
        / f"full_states_log_{trade_date}.json"
    )


def sync_missing_snapshot_to_analysis_log(
    ticker: str,
    trade_date: str,
    *,
    requires_reanalysis: bool | None = None,
    run_id: str = "",
) -> None:
    """Update an already-saved report JSON with the latest missing-data snapshot."""
    path = analysis_log_path(ticker, trade_date)
    if not path.exists():
        return

    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError):
        return

    if requires_reanalysis is None:
        requires_reanalysis = bool(state.get("missing_data_requires_reanalysis", False))
    attach_missing_data_snapshot(
        state,
        ticker,
        trade_date,
        requires_reanalysis=bool(requires_reanalysis),
        run_id=run_id,
    )
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=4, default=str)
    tmp.replace(path)


def _tool_registry() -> dict[str, Any]:
    from tradingagents.agents.utils import agent_utils

    missing = [name for name in _REGISTERED_TOOL_NAMES if not hasattr(agent_utils, name)]
    if missing:
        raise ImportError(
            "missing_data tool registry references names not exported by "
            f"agent_utils: {', '.join(missing)}"
        )
    return {name: getattr(agent_utils, name) for name in _REGISTERED_TOOL_NAMES}


def _with_required_date(tool: Any, args: Any, trade_date: str) -> Any:
    """升级前记下的调用可能没传 curr_date 或传了空值（v0.5.21 起财报三表必填），按任务的分析日补上。

    只用于这次重试调用；记录结果时仍用原参数，才能对上原来的任务。
    """
    if not isinstance(args, dict) or str(args.get("curr_date") or "").strip():
        return args
    schema = getattr(tool, "args_schema", None)
    required = schema.model_json_schema().get("required") if hasattr(schema, "model_json_schema") else None
    if isinstance(required, list) and "curr_date" in required:
        return {**args, "curr_date": trade_date}
    return args


def retry_missing_tasks(
    ticker: str,
    trade_date: str,
    *,
    task_ids: list[str] | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Retry active missing-data tool calls.

    Returns a summary with resolved/unresolved task records.  The analysis report
    itself is not mutated here; if all missing tasks resolve, the Web UI can kick
    off a fresh full analysis so downstream decisions are regenerated from the
    now-complete data.
    """
    selected = set(task_ids or [])
    tasks = [
        task
        for task in get_missing_tasks(ticker, trade_date, active_only=True, run_id=run_id)
        if not selected or task["id"] in selected
    ]

    registry = _tool_registry()
    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    for task in tasks:
        tool = registry.get(task.get("tool_name"))
        if tool is None:
            task["message"] = f"找不到工具: {task.get('tool_name')}"
            unresolved.append(task)
            continue

        try:
            output = tool.invoke(_with_required_date(tool, task.get("args") or {}, trade_date))
            new_task = record_tool_result(
                ticker=ticker,
                trade_date=trade_date,
                stage=str(task.get("stage", "")),
                tool_name=str(task.get("tool_name", "")),
                args=task.get("args") or {},
                content=output,
                status="success",
                retry_attempt=True,
                run_id=run_id,
            )
            if new_task is None:
                resolved.append({**task, "last_result_preview": _text_preview(str(output))})
            else:
                unresolved.append(new_task)
        except Exception as exc:
            new_task = record_tool_result(
                ticker=ticker,
                trade_date=trade_date,
                stage=str(task.get("stage", "")),
                tool_name=str(task.get("tool_name", "")),
                args=task.get("args") or {},
                content=f"{type(exc).__name__}: {exc}",
                status="error",
                retry_attempt=True,
                run_id=run_id,
            )
            unresolved.append(new_task or task)

    remaining = get_missing_tasks(
        ticker, trade_date, active_only=True, run_id=run_id
    )
    sync_missing_snapshot_to_analysis_log(
        ticker,
        trade_date,
        requires_reanalysis=True if resolved else None,
        run_id=run_id,
    )
    return {
        "attempted": len(tasks),
        "resolved": resolved,
        "unresolved": unresolved,
        "remaining": remaining,
        "remaining_count": len(remaining),
        "resolved_count": len(resolved),
    }
