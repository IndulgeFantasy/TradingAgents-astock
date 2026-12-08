"""Run-scoped evidence ledger for tool results.

Every tool result gets a short id (``e1``, ``e2`` ...) and the tool result the
model reads starts with that id plus its provenance.  Reports can then cite
``[e1]`` and the quality gate/PDF can render a source list.  The full result
is kept under ``~/.tradingagents/evidence`` for audit; the analysis JSON gets
the source metadata (not the whole payload).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from tradingagents.dataflows.data_quality import EXPLICIT_MISSING_RE

_EVIDENCE_DIR = Path(
    os.environ.get("TRADINGAGENTS_EVIDENCE_DIR", str(Path.home() / ".tradingagents" / "evidence"))
).expanduser()
_EVIDENCE_LOCK = threading.RLock()
_EVIDENCE_CACHE: dict[tuple[str, str], list[dict[str, Any]]] = {}

_CITATION_RE = re.compile(r"\[(e[1-9]\d*)\]", re.IGNORECASE)
_SOURCE_RE = re.compile(r"(?:数据源|来源|source)\s*[:：]\s*([^\n\r]{1,200})", re.IGNORECASE)
_AS_OF_RE = re.compile(
    r"(?:分析日|数据日期|截至|报告期|as\s+of|date)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_REVISION_RE = re.compile(r"(最终|final|预估|preliminary|provisional)", re.IGNORECASE)
_MAX_CONTENT = 200_000


def _safe(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(value).strip())
    return cleaned.strip("._-") or "unknown"


def evidence_path(ticker: str, trade_date: str) -> Path:
    return _EVIDENCE_DIR / f"{_safe(ticker)}_{_safe(trade_date)}.json"


def _normalize_args(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return dict(args)
    return {"value": args}


def _load_unlocked(ticker: str, trade_date: str) -> list[dict[str, Any]]:
    key = (ticker.upper(), trade_date)
    if key in _EVIDENCE_CACHE:
        return list(_EVIDENCE_CACHE[key])
    path = evidence_path(ticker, trade_date)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = []
    records = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    _EVIDENCE_CACHE[key] = records
    return list(records)


def _save_unlocked(ticker: str, trade_date: str, records: list[dict[str, Any]]) -> None:
    path = evidence_path(ticker, trade_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(records, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    tmp.replace(path)
    _EVIDENCE_CACHE[(ticker.upper(), trade_date)] = list(records)


def reset_evidence_for_run(ticker: str, trade_date: str) -> None:
    """Start a fresh run: remove previous ids so citations cannot collide."""
    if not ticker or not trade_date:
        return
    with _EVIDENCE_LOCK:
        _EVIDENCE_CACHE.pop((ticker.upper(), trade_date), None)
        try:
            evidence_path(ticker, trade_date).unlink(missing_ok=True)
        except OSError:
            pass


def parse_metadata(content: Any, *, status: str = "success") -> dict[str, Any]:
    text = "" if content is None else str(content)
    source_match = _SOURCE_RE.search(text)
    as_of_match = _AS_OF_RE.search(text)
    revision_match = _REVISION_RE.search(text[:2000])
    missing = sorted({item.strip() for item in EXPLICIT_MISSING_RE.findall(text) if item.strip()})
    revision = None
    if revision_match:
        revision = "provisional" if revision_match.group(1).lower().startswith(("预估", "preliminary", "provisional")) else "final"
    field_states = [
        {
            "field": item,
            "state": "missing",
            "reason": "tool reported a missing value",
            "retryable": status == "error",
        }
        for item in missing
    ]
    return {
        "source": source_match.group(1).strip() if source_match else "",
        "as_of": as_of_match.group(1) if as_of_match else "",
        "revision": revision,
        "missing_items": missing,
        "field_states": field_states,
    }


def record_tool_evidence(
    *,
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: Any,
    content: Any,
    status: str = "success",
    tool_call_id: str = "",
) -> dict[str, Any] | None:
    """Append one tool result and return its evidence record."""
    ticker = str(ticker or "").strip().upper()
    trade_date = str(trade_date or "").strip()
    if not ticker or not trade_date or not tool_name:
        return None
    text = "" if content is None else str(content)
    normalized_args = _normalize_args(args)
    metadata = parse_metadata(text, status=status)
    with _EVIDENCE_LOCK:
        records = _load_unlocked(ticker, trade_date)
        next_id = 1
        for record in records:
            match = re.fullmatch(r"e(\d+)", str(record.get("id", "")))
            if match:
                next_id = max(next_id, int(match.group(1)) + 1)
        record = {
            "id": f"e{next_id}",
            "ticker": ticker,
            "trade_date": trade_date,
            "stage": stage,
            "tool": tool_name,
            "args": normalized_args,
            "status": status,
            "tool_call_id": tool_call_id,
            "source": metadata["source"],
            "as_of": metadata["as_of"],
            "revision": metadata["revision"],
            "missing_items": metadata["missing_items"],
            "field_states": metadata["field_states"],
            "chars": len(text),
            "preview": re.sub(r"\s+", " ", text).strip()[:500],
            "content": text[:_MAX_CONTENT],
            "created_at": time.time(),
        }
        records.append(record)
        _save_unlocked(ticker, trade_date, records)
    return record


def get_evidence(ticker: str, trade_date: str) -> list[dict[str, Any]]:
    with _EVIDENCE_LOCK:
        return _load_unlocked(ticker, trade_date)


def evidence_sources(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for record in records:
        sources.append(
            {
                "id": record.get("id", ""),
                "tool": record.get("tool", ""),
                "args": record.get("args", {}),
                "stage": record.get("stage", ""),
                "source": record.get("source", ""),
                "as_of": record.get("as_of", ""),
                "revision": record.get("revision"),
                "missing_items": record.get("missing_items", []),
                "field_states": record.get("field_states", []),
                "status": record.get("status", ""),
            }
        )
    return sources


def attach_evidence_snapshot(
    final_state: dict[str, Any], ticker: str, trade_date: str
) -> dict[str, Any]:
    records = get_evidence(ticker, trade_date)
    final_state["evidence_records"] = [
        {
            "id": record.get("id", ""),
            "tool": record.get("tool", ""),
            "args": record.get("args", {}),
            "stage": record.get("stage", ""),
            "source": record.get("source", ""),
            "as_of": record.get("as_of", ""),
            "revision": record.get("revision"),
            "missing_items": record.get("missing_items", []),
            "field_states": record.get("field_states", []),
            "status": record.get("status", ""),
            "preview": record.get("preview", ""),
        }
        for record in records
    ]
    final_state["evidence_sources"] = evidence_sources(records)
    final_state["evidence_count"] = len(records)
    return final_state


def source_line(source: dict[str, Any]) -> str:
    parts = [str(source.get("source") or "unknown source")]
    if source.get("as_of"):
        parts.append(f"as of {source['as_of']}")
    if source.get("revision"):
        parts.append(str(source["revision"]))
    args = source.get("args") or {}
    arg_text = ", ".join(f"{key}={value}" for key, value in args.items())
    missing = source.get("missing_items") or []
    missing_text = f" | missing: {', '.join(str(item) for item in missing)}" if missing else ""
    return (
        f"[{source.get('id', '')}] {source.get('tool', '')}"
        f"({arg_text}) ({', '.join(parts)}){missing_text}"
    )


def format_sources(records: Iterable[dict[str, Any]]) -> str:
    lines = [source_line(source) for source in evidence_sources(records)]
    return "\n".join(lines)


def evidence_header(record: dict[str, Any], *, content: str) -> str:
    """The line prepended to a ToolMessage so the model can cite it."""
    parts = [f"[{record['id']}] {record.get('tool', '')}"]
    if record.get("as_of"):
        parts.append(f"as of {record['as_of']}")
    if record.get("source"):
        parts.append(f"source: {record['source']}")
    if record.get("revision"):
        parts.append(str(record["revision"]))
    missing = record.get("missing_items") or []
    if missing:
        parts.append("missing: " + ", ".join(str(item) for item in missing))
    return " | ".join(parts) + "\n" + content


def citation_ids(text: str) -> list[str]:
    return list(dict.fromkeys(match.group(1).lower() for match in _CITATION_RE.finditer(text or "")))


def citation_summary(ticker: str, trade_date: str, reports: dict[str, str]) -> dict[str, Any]:
    known = {record["id"]: record for record in get_evidence(ticker, trade_date)}
    cited: set[str] = set()
    unknown: set[str] = set()
    uncited_reports: list[str] = []
    for key, text in reports.items():
        ids = citation_ids(str(text or ""))
        if not ids and str(text or "").strip():
            uncited_reports.append(key)
        for evidence_id in ids:
            if evidence_id in known:
                cited.add(evidence_id)
            else:
                unknown.add(evidence_id)
    return {
        "evidence_count": len(known),
        "cited_count": len(cited),
        "cited_ids": sorted(cited, key=lambda item: int(item[1:])),
        "unknown_ids": sorted(unknown),
        "uncited_reports": uncited_reports,
    }
