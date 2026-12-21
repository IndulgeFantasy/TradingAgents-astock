"""Run status files and process-tree cancellation helpers.

The Web UI runs each analysis in a child process.  This module is the shared
plumbing: both the Streamlit parent and the worker write/read the same JSON
status file, and only the parent terminates processes.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from tradingagents.config.paths import resolve_paths


def runs_dir() -> Path:
    return resolve_paths().home / "runs"


def new_run_dir(run_id: str) -> Path:
    path = runs_dir() / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def status_path(run_id: str) -> Path:
    return new_run_dir(run_id) / "status.json"


def config_path(run_id: str) -> Path:
    return new_run_dir(run_id) / "config.json"


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically, retrying Windows file-lock collisions."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, default=str)
    tmp = path.with_suffix(path.suffix + ".tmp")
    for attempt in range(4):
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt >= 3:
                raise
            time.sleep(0.1 * (attempt + 1))
    # Unreachable, kept for type checkers.
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def reconcile_stale_runs() -> None:
    """Mark status files whose worker PID disappeared (server restart/crash)."""
    root = runs_dir()
    if not root.exists():
        return
    for status_file in root.glob("*/status.json"):
        data = read_json(status_file)
        if str(data.get("status") or "") != "running":
            continue
        try:
            pid = int(data.get("pid") or 0)
            age = time.time() - float(data.get("updated_at") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or age < 10 or pid_alive(pid):
            continue
        data["status"] = "error"
        data["error"] = "分析子进程已退出，可从未完成任务继续。"
        data["updated_at"] = time.time()
        try:
            write_json_atomic(status_file, data)
            from web.history import record_incomplete_task

            ticker = str(data.get("ticker") or "")
            trade_date = str(data.get("trade_date") or "")
            if ticker and trade_date:
                record_incomplete_task(
                    ticker,
                    trade_date,
                    status="error",
                    error=data["error"],
                    completed_stages=list(data.get("completed_stages") or []),
                )
        except OSError:
            continue


def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(
            process_query_limited_information, False, int(pid)
        )
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def terminate_process_tree(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Kill a worker and its children; safe to call more than once."""
    if proc is None:
        return
    pid = int(getattr(proc, "pid", 0) or 0)
    if pid <= 0:
        return
    if os.name == "nt":
        # taskkill /T also catches Claude CLI / helper subprocesses.
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if result.returncode != 0:
                try:
                    proc.kill()
                except OSError:
                    pass
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(os.getpgid(pid), 15)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(pid), 9)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass


def terminate_pid_tree(pid: int, timeout: float = 5.0) -> bool:
    """Terminate a process tree by PID (used for orphaned queue workers)."""
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, timeout),
                check=False,
            )
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    try:
        os.killpg(os.getpgid(pid), 15)
        return True
    except OSError:
        try:
            os.kill(pid, 15)
            return True
        except OSError:
            return False


def post_run_event(session_id: str, event_type: str, **payload) -> None:
    """Append a terminal event if the worker did not get to write it."""
    if not session_id:
        return
    try:
        from tradingagents.events import EventEmitter
        from tradingagents.sessions import SessionStore

        store = SessionStore()
        events = store.load(session_id)
        if events and events[-1].get("type") == event_type:
            return
        summary = store.summary(session_id)
        start_seq = int((summary or {}).get("next_seq", 2))
        EventEmitter(session_id, store=store, start_seq=start_seq).emit(
            event_type, **payload
        )
    except Exception:
        return


def post_cancel_event(session_id: str, *, reason: str = "user stopped") -> None:
    """Append analysis.cancelled if the worker did not get to do it."""
    from tradingagents.events import EventType

    post_run_event(session_id, EventType.ANALYSIS_CANCELLED, reason=reason)
