"""Track data tool calls that returned missing or failed data.

The analysis graph can continue even when a vendor endpoint returns an error or
partial result.  This module keeps those gaps visible after the LLM report is
finished, and lets the Web UI retry the exact tool calls later.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from langchain_core.messages import ToolMessage

from tradingagents.analysis_stages import ANALYST_STAGES
from tradingagents.config.paths import resolve_paths
from tradingagents.contracts.limits import MODEL_TOOL_MESSAGE_MAX_CHARS
from tradingagents.dataflows.analysis_date import CUTOFF_ARGS, clamp_tool_args
from tradingagents.dataflows.config import get_results_dir
from tradingagents.dataflows.evidence import (
    evidence_header,
    record_tool_evidence,
)
from tradingagents.dataflows.missing_diagnosis import (
    _diagnose_result,
    _text_preview,
)
from tradingagents.dataflows.utils import safe_ticker_component
from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for
from tradingagents.utils.file_lock import file_lock
from tradingagents.tool_catalog import (
    REGISTERED_TOOL_NAMES as _REGISTERED_TOOL_NAMES,
    TOOL_LABELS,
)


_PATHS = resolve_paths()
_MISSING_DATA_TASKS_FILE = _PATHS.missing_data_tasks
_MISSING_DATA_CACHE_DIR = _PATHS.missing_data_cache
_INDEX_LOCK = threading.RLock()
# Keep the parsed index in memory between ToolNode calls.  The cache is
# invalidated after writes and also notices external changes through the file
# stat signature, so a long-running Streamlit process does not repeatedly parse
# the same JSON file while still seeing edits made by another process.
_INDEX_CACHE: dict[Path, tuple[tuple[int, int] | None, list[dict[str, Any]]]] = {}


STAGE_LABELS = {
    s["id"]: (s["stage_name"], s["report_key"]) for s in ANALYST_STAGES
}

# TOOL_LABELS / _REGISTERED_TOOL_NAMES come from tradingagents/tool_catalog.py
# (single source of truth shared with ANALYST_TOOLSETS).



# Failure patterns / explicit-missing regex live in data_quality.py so
# quality_gate and missing_data share the same vocabulary.


def _index_transaction(func):
    """Serialize read-modify-write operations across threads and processes.

    ``_INDEX_LOCK`` protects concurrent nodes within one process (the Web
    worker); ``file_lock`` protects against a second process (e.g. a retry
    worker or a CLI run) reading a stale index and overwriting another
    process's update.
    """

    @wraps(func)
    def _locked(*args, **kwargs):
        with _INDEX_LOCK:
            lock_path = Path(_MISSING_DATA_TASKS_FILE).with_suffix(".lock")
            with file_lock(lock_path):
                return func(*args, **kwargs)

    return _locked


def _cache_path(task_id: str) -> Path:
    return _MISSING_DATA_CACHE_DIR / f"{task_id}.txt"


def _write_cached_output(task_id: str, content: Any) -> Path:
    path = _cache_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path_for(path)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("" if content is None else str(content))
    replace_with_retry(tmp, path)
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
    tmp = temp_path_for(path)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2, default=str)
    replace_with_retry(tmp, path)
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


# 取数口径改过的工具：之前补回来的缓存是按旧口径取的，版本对不上就重新取。
# v0.5.24（#123）起复盘历史日期时 get_fundamentals 不再给实时估值、get_profit_forecast 整段略去，
# 而 v0.5.23 补回来的缓存里还是今天的数。以后再改哪个工具的历史口径，就把它的版本加一。
_TOOL_OUTPUT_RULES = {"get_fundamentals": 3, "get_profit_forecast": 2}


def _output_rule(tool_name: str) -> int:
    return _TOOL_OUTPUT_RULES.get(tool_name, 1)


# A 股市场日（北京时间），和 a_stock._is_historical 判断「是不是复盘历史」用的是同一个。
_MARKET_TZ = timezone(timedelta(hours=8))


def _market_today() -> date:
    return datetime.now(_MARKET_TZ).date()


def _parse_day(value: Any) -> date | None:
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _tool_as_of(args: dict[str, Any], trade_date: str) -> date | None:
    """工具实际看到哪天为止：模型填的截止日截到分析日（见 clamp_tool_args），漏填按分析日。"""
    limit = _parse_day(trade_date)
    if limit is None:
        return None
    asked = [_parse_day(args.get(name)) for name in CUTOFF_ARGS if args.get(name)]
    return min([limit, *(day for day in asked if day is not None)])


def _fetched_day(entry: dict[str, Any]) -> date | None:
    """这份补数是哪个市场日取的。旧版没记，按补数时间换算。"""
    day = _parse_day(entry.get("output_market_day") or "")
    if day is not None:
        return day
    stamp = entry.get("last_retry_at") or entry.get("resolved_at")
    try:
        return datetime.fromtimestamp(float(stamp), _MARKET_TZ).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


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
                entry["output_as_of"] = trade_date   # 取数时已截到分析日，见 cached_retry_output
                entry["output_rule"] = _output_rule(tool_name)
                entry["output_market_day"] = _market_today().isoformat()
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
        # 没有这个标记的是旧版补回来的，里面可能有分析日以后的数据，重新取
        if entry.get("output_as_of") != trade_date:
            continue
        if tool_name in _TOOL_OUTPUT_RULES:
            fetched = _fetched_day(entry)
            as_of = _tool_as_of(normalized_args, trade_date)
            if fetched is None or as_of is None:
                continue
            if as_of >= fetched:
                # 补数那天就是分析日，拿到的是那天的实时数：同一个市场日里照用（不管哪一版补的），
                # 过了这天再复盘就按历史口径重新取
                if fetched != _market_today():
                    continue
            elif entry.get("output_rule", 1) != _output_rule(tool_name):
                # 补数时已在复盘历史，按旧口径取的（没有标记的算第 1 版），重新取
                continue
        output = _read_cached_output(task_id)
        if output is not None:
            entry["used_in_reanalysis_at"] = time.time()
            _save_index(entries)
            return output
    return None


_TOOL_CACHE_ENV = "TRADINGAGENTS_TOOL_CACHE_DIR"
# Bump whenever a cached tool's output semantics change (adjustment
# convention, as-of filtering, unit, ...).  Existing entries stay on disk but
# stop matching, so an evaluation cannot silently mix old and new results.
_TOOL_CACHE_VERSION = 3


class ToolResultCache:
    """Content-addressed SQLite cache for evaluation tool results.

    Opt-in via ``TRADINGAGENTS_TOOL_CACHE_DIR``; live analyses need fresh data.
    Entries live in ``<dir>/sqlite/ephemeral.sqlite3`` with version, age and
    size limits so repeated evaluations cannot grow without bound.
    """

    def __init__(self, root: Path):
        self.root = Path(root)

    @classmethod
    def from_env(cls) -> "ToolResultCache | None":
        raw = os.environ.get(_TOOL_CACHE_ENV, "").strip()
        return cls(Path(raw).expanduser()) if raw else None

    def _limits(self) -> tuple[int, int, int]:
        try:
            max_files = int(
                os.environ.get("TRADINGAGENTS_TOOL_CACHE_MAX_FILES", "5000")
            )
            max_bytes = int(
                os.environ.get(
                    "TRADINGAGENTS_TOOL_CACHE_MAX_BYTES", "200000000"
                )
            )
            max_age_days = int(
                os.environ.get("TRADINGAGENTS_TOOL_CACHE_MAX_AGE_DAYS", "30")
            )
        except (TypeError, ValueError):
            max_files, max_bytes, max_age_days = 5000, 200_000_000, 30
        return max_files, max_bytes, max(0, max_age_days)

    def get(self, tool_name: str, args: dict[str, Any]) -> str | None:
        from tradingagents.dataflows import cache_store

        try:
            hit = cache_store.cache_get(
                self.root,
                "tool",
                "tool_result",
                [str(tool_name), args],
                version=_TOOL_CACHE_VERSION,
            )
        except Exception:
            return None
        if hit is None or not isinstance(hit.value, dict):
            return None
        content = hit.value.get("content")
        return str(content) if content is not None else None

    def set(
        self,
        tool_name: str,
        args: dict[str, Any],
        content: Any,
        status: str = "success",
    ) -> None:
        from tradingagents.dataflows import cache_store

        max_files, max_bytes, max_age_days = self._limits()
        max_age_seconds = max_age_days * 86_400 if max_age_days > 0 else 0
        try:
            cache_store.cache_put(
                self.root,
                "tool",
                "tool_result",
                [str(tool_name), args],
                {
                    "tool": str(tool_name),
                    "args": args,
                    "content": "" if content is None else str(content),
                    "status": status,
                },
                version=_TOOL_CACHE_VERSION,
                ttl_seconds=max_age_days * 86_400 if max_age_days > 0 else None,
                max_files=max_files,
                max_bytes=max_bytes,
                max_age_seconds=max_age_seconds,
            )
        except Exception:
            return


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


def _model_tool_message_cap() -> int:
    raw = os.environ.get("TRADINGAGENTS_TOOL_MESSAGE_MAX_CHARS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    try:
        from tradingagents.dataflows.config import get_config

        value = get_config().get(
            "tool_message_max_chars", MODEL_TOOL_MESSAGE_MAX_CHARS
        )
        if value is None:
            return MODEL_TOOL_MESSAGE_MAX_CHARS
        return max(0, int(value))
    except (TypeError, ValueError):
        return MODEL_TOOL_MESSAGE_MAX_CHARS


def _cap_model_tool_content(
    text: str, max_chars: int, record: dict[str, Any] | None = None
) -> str:
    """Soft-cap the model-facing ToolMessage while the ledger keeps full text."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    evidence_id = str((record or {}).get("id") or "")
    ref = f"证据记录 [{evidence_id}]" if evidence_id else "证据记录"
    marker = (
        f"\n[... 模型侧输出已截断：完整内容共 {len(text)} 字符，"
        f"已保存在{ref}；仅发送前段内容给模型 ...]"
    )
    lines = text.split("\n")
    has_header = bool(lines and re.match(r"^\[e\d+\]", lines[0]))
    header = lines[0] if has_header else ""
    body_lines = lines[1:] if has_header else lines
    prefix_len = (len(header) + 1) if has_header else 0
    budget = max(1, max_chars - prefix_len - len(marker))
    if len(body_lines) <= 1:
        body = body_lines[0] if body_lines else ""
        cut = body[:budget]
        return (f"{header}\n" if has_header else "") + cut + marker
    kept: list[str] = []
    used = 0
    for line in body_lines:
        cost = len(line) + (1 if kept else 0)
        if not kept and cost > budget:
            kept.append(line[:budget])
            break
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    omitted = len(body_lines) - len(kept)
    suffix = f"\n[... 另有 {omitted} 行未发送]"
    joined = "\n".join(kept) + suffix + marker
    return (f"{header}\n" if has_header else "") + joined


def make_tool_call_recorder(stage: str):
    """Create a ToolNode wrapper that records evidence and missing data."""

    def _prefix(item: Any, record: dict[str, Any] | None) -> Any:
        if not isinstance(item, ToolMessage):
            return item
        try:
            content = str(item.content or "")
            if record is not None:
                content = evidence_header(record, content=content)
            content = _cap_model_tool_content(
                content, _model_tool_message_cap(), record
            )
            if content == str(item.content or ""):
                return item
            return item.model_copy(update={"content": content})
        except Exception:
            return item

    def _wrapper(request: Any, execute: Any) -> Any:
        ticker, trade_date, tool_name, args, tool_call_id, run_id = _request_context(
            stage, request
        )
        tool_cache = ToolResultCache.from_env()
        from tradingagents.dataflows import run_memo
        from tradingagents.dataflows.config import get_config

        # 模型填的日期不得晚于分析日。记账仍用原参数，才能对上同一条任务；
        # 但本地新增的 memo / ToolResultCache 必须按**实际执行**的参数做键，
        # 否则同一请求在别的分析日会被跨日复用（截到哪一天并未进入键里）。
        effective_args = args
        tool_obj = getattr(request, "tool", None)
        raw_tool_call = getattr(request, "tool_call", None)
        if tool_obj is not None and isinstance(raw_tool_call, dict):
            fixed = clamp_tool_args(
                tool_obj, raw_tool_call.get("args"), trade_date
            )
            if fixed != raw_tool_call.get("args"):
                request = request.override(
                    tool_call={**raw_tool_call, "args": fixed}
                )
                effective_args = _normalize_args(fixed)

        memo_scope = run_memo.scope_for(ticker, trade_date, run_id)
        memo_disabled = os.environ.get(
            "TRADINGAGENTS_DISABLE_TOOL_MEMO", ""
        ).strip().lower() in ("1", "true", "yes")
        memo_enabled = bool(
            get_config().get("tool_memoization_enabled", True)
        ) and not memo_disabled

        def _cached_response(value: Any) -> ToolMessage:
            try:
                record = record_tool_evidence(
                    ticker=ticker,
                    trade_date=trade_date,
                    stage=stage,
                    tool_name=tool_name,
                    args=args,
                    content=value,
                    status="success",
                    tool_call_id=tool_call_id,
                    run_id=run_id,
                )
            except Exception:
                record = None
            message = ToolMessage(
                content=str(value),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
            return _prefix(message, record)

        def _memo_response(value: Any, artifact: Any) -> Any:
            # A memo hit is still a successful call for the run: record it so
            # a previously missing task can resolve, and give it a fresh
            # evidence id for citations.
            try:
                record_tool_result(
                    ticker=ticker,
                    trade_date=trade_date,
                    stage=stage,
                    tool_name=tool_name,
                    args=args,
                    content=value,
                    status="success",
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
                    content=value,
                    status="success",
                    tool_call_id=tool_call_id,
                    run_id=run_id,
                    artifact=artifact,
                )
            except Exception:
                record = None
            message = ToolMessage(
                content=str(value),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
                artifact=artifact,
            )
            return _prefix(message, record)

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
            return _cached_response(cached)

        if tool_call_id and tool_cache is not None:
            cached_tool = tool_cache.get(tool_name, effective_args)
            if cached_tool is not None:
                return _cached_response(cached_tool)

        if memo_enabled and tool_call_id:
            memo = run_memo.get(memo_scope, tool_name, effective_args)
            if memo is not None:
                return _memo_response(*memo)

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
                        artifact=getattr(item, "artifact", None),
                    )
                except Exception:
                    record = None
                if len(items) == 1 and status == "success":
                    if tool_cache is not None:
                        try:
                            tool_cache.set(
                                tool_name, effective_args, content, status
                            )
                        except Exception:
                            pass
                    if memo_enabled and tool_call_id:
                        try:
                            run_memo.set(
                                memo_scope,
                                tool_name,
                                effective_args,
                                content,
                                getattr(item, "artifact", None),
                            )
                        except Exception:
                            pass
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
        get_results_dir()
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
    tmp = temp_path_for(path)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=4, default=str)
    replace_with_retry(tmp, path)


def _tool_registry() -> dict[str, Any]:
    from tradingagents.services.missing_retry import build_tool_registry

    return build_tool_registry()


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
            output = tool.invoke(clamp_tool_args(tool, task.get("args") or {}, trade_date))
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
