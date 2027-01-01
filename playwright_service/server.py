#!/usr/bin/env python3
"""
Playwright 数据服务
===================
在独立环境 (worktrade2) 中运行，为主项目提供 A 股数据。
所有数据通过 playwright + Chrome CDP 抓取（同花顺F10/问财/东财行情），
不依赖 akshare。

启动:
    conda activate worktrade2
    python playwright_service/server.py [--port 8765]

支持的环境变量:
    AKD_PORT=8765        监听端口 (默认 8765)
    AKD_HOST=0.0.0.0     监听地址 (默认 127.0.0.1)
    AKD_CACHE_TTL=300    缓存过期秒数 (默认 300, 0=禁用)
    WENCAI_CDP=http://127.0.0.1:9222  Chrome CDP 地址
"""

import asyncio
import json
import time
import os
import sys
import argparse
import traceback
import threading
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import unquote, urlparse, parse_qs
from functools import wraps
from datetime import datetime, timedelta

try:
    from playwright_service.policies import (
        DEFAULT_LIMIT,
        POOL_SIZES,
        QUEUE_TIMEOUT,
        ROUTE_LIMITS,
        get_route_limit,
    )
except Exception:
    from policies import (
        DEFAULT_LIMIT,
        POOL_SIZES,
        QUEUE_TIMEOUT,
        ROUTE_LIMITS,
        get_route_limit,
    )

# ═══════════════════════════════════════════════════════════
# 补丁: mcp_query_table 问财解析 ARRAY 类型（所属概念/所属行业）
# ═══════════════════════════════════════════════════════════
try:
    import mcp_query_table.sites.iwencai as _iwencai
    _orig_convert = _iwencai.convert_type
    def _patched_convert(type):
        if type == 'ARRAY':
            return str  # ARRAY 转为字符串，兼容下游处理
        return _orig_convert(type)
    _iwencai.convert_type = _patched_convert
except Exception:
    pass


# ── 配置 ──
HOST = os.getenv("AKD_HOST", "127.0.0.1")
PORT = int(os.getenv("AKD_PORT", "8765"))
CACHE_TTL = int(os.getenv("AKD_CACHE_TTL", "300"))

logger = logging.getLogger("playwright_service")

# Windows GBK console cannot encode ⚠/emoji in startup prints (crashes when
# stdout is redirected). Force UTF-8 output so the service never dies on print.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass


def _setup_file_logging() -> str:
    """Attach a rotating file handler to the playwright_service logger.

    Standalone service (own conda env), so it cannot import the main
    project's logging_setup; keep a small local copy here.
    """
    level = getattr(logging, os.getenv("AKD_LOG_LEVEL", "INFO").strip().upper(),
                    logging.INFO)
    # Keep all service logs in the repository-level logs/ directory (same as
    # CLI / Web / web_worker), overridable for deployments outside a checkout.
    configured = os.getenv("TRADINGAGENTS_PLAYWRIGHT_LOG_DIR", "").strip()
    log_dir = (
        Path(configured).expanduser()
        if configured
        else Path(__file__).resolve().parent.parent / "logs"
    )
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "playwright_service.log"
    if not any(
        isinstance(h, RotatingFileHandler)
        and Path(getattr(h, "baseFilename", "")).resolve() == log_path.resolve()
        for h in logger.handlers
    ):
        handler = RotatingFileHandler(
            log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return str(log_path)

# 指数白名单：000xxx 同时是沪市指数与深市主板股票代码
# （如 000963 华东医药）。000001 是平安银行（深市股票），**不能**放进
# 指数白名单；上证指数的 K 线由 market_overview 单独抓取，不走本函数。
# 其余 000/002/300/301 开头一律按深市个股处理。
_INDEX_CODES = {"000010", "000016", "000300", "000688", "000852",
                "000905", "000906", "399001", "399006", "399106", "399303"}


def _kline_page_route(code: str) -> tuple[str, str]:
    """Return (Eastmoney page prefix, market id) for stock_kline_full.

    - 000/399 index whitelist: ``zs`` page.
    - 920xxx (Beijing Stock Exchange new codes): ``bj/`` page, secid 0.xxx.
    - 43/83/87/88xxxx (legacy BSE codes): ``sz`` page, secid 0.xxx.
    - 6/9 (Shanghai, incl. 900 B-shares): ``sh`` page, secid 1.xxx.
    - everything else (000/001/002/003/300/301): ``sz`` page, secid 0.xxx.
    """
    if code in _INDEX_CODES:
        return ("zs", "1" if code.startswith("000") else "0")
    if code.startswith("92"):
        return ("bj/", "0")
    if code.startswith(("4", "8")):
        return ("sz", "0")
    if code.startswith(("6", "9")):
        return ("sh", "1")
    return ("sz", "0")


def _parse_kline_record(line: str) -> dict | None:
    """Parse one Eastmoney kline row.

    Active stocks return 11 comma-separated fields
    (date, open, close, high, low, volume, amount, amplitude, pctChg,
    unknown, turnover).  Some legacy/delisted BSE rows only have 10 fields,
    with turnover at index 9.  Accept both instead of silently dropping the row.
    """
    parts = str(line).split(",")
    if len(parts) < 10:
        return None
    turnover_idx = 10 if len(parts) >= 11 else 9
    try:
        return {
            "date": parts[0],
            "open": float(parts[1]),
            "close": float(parts[2]),
            "high": float(parts[3]),
            "low": float(parts[4]),
            "volume": float(parts[5]),
            "amount": float(parts[6]),
            "amplitude": float(parts[7]),
            "pctChg": float(parts[8]),
            "turnover": float(parts[turnover_idx]),
        }
    except (ValueError, TypeError, IndexError):
        return None


_cache = {}

# ── SWR 缓存控制 ──
# 缓存条目结构: {"ts", "data", "fresh_until", "hard_until", "is_error"}
#   fresh_until 前        → fresh, 直接返回
#   fresh_until..hard     → stale, 返回旧数据 + 后台刷新(请求零等待)
#   hard_until 后         → miss, single-flight 合并并发冷调用
# 失败结果也缓存(负缓存, _FAIL_CACHE_TTL 秒), 避免失败风暴反复打 Chrome
_HARD_TTL_FACTOR = float(os.getenv("AKD_HARD_TTL_FACTOR", "6"))
_FAIL_CACHE_TTL = float(os.getenv("AKD_FAIL_CACHE_TTL", "15"))
_TRANSIENT_ERROR_CACHE_TTL = float(os.getenv("AKD_TRANSIENT_ERROR_TTL", "2"))
_cache_lock = threading.Lock()    # 保护 _cache / _refresh_workers / _single_flight
_refresh_workers = set()          # 后台刷新单飞行: key 集合
_single_flight = {}               # key -> {"event": threading.Event, "data": result}

# Chrome CDP 地址（playwright 通过 CDP 连接浏览器）
_WENCAI_CDP = os.getenv("WENCAI_CDP", "http://127.0.0.1:9222")


class PagePool:
    """Bounded concurrency pool with stats and bounded queue wait."""

    def __init__(self, name: str, max_size: int):
        self.name = name
        self.max_size = max(1, int(max_size))
        self._sem = threading.BoundedSemaphore(self.max_size)
        self._stat_lock = threading.Lock()
        self.active = 0
        self.waiting = 0

    def acquire(self, timeout: float | None = None) -> bool:
        with self._stat_lock:
            self.waiting += 1
        try:
            try:
                ok = self._sem.acquire(timeout=max(0.0, float(timeout or 0.0)))
            except TypeError:
                ok = self._sem.acquire(blocking=False)
            with self._stat_lock:
                if ok:
                    self.active += 1
            return bool(ok)
        finally:
            with self._stat_lock:
                self.waiting = max(0, self.waiting - 1)

    def release(self) -> None:
        with self._stat_lock:
            self.active = max(0, self.active - 1)
        self._sem.release()

    def stats(self) -> dict:
        with self._stat_lock:
            return {
                "max": self.max_size,
                "active": self.active,
                "waiting": self.waiting,
            }


_POOLS: dict[str, PagePool] = {
    name: PagePool(name, size) for name, size in POOL_SIZES.items()
}
_REQUEST_LOCAL = threading.local()


def _route_path_for_func(func) -> str:
    """Resolve a route path from a route function (including wrapped funcs)."""
    raw = getattr(func, "__wrapped__", func)
    target = raw if not callable(raw) else func
    routes = globals().get("ROUTES") or {}
    for path, route in routes.items():
        if route[1] is func or route[1] is raw or getattr(route[1], "__wrapped__", None) is raw:
            return path
    name = getattr(func, "__name__", "")
    for path, route in routes.items():
        if getattr(route[1], "__name__", "") == name or getattr(
            getattr(route[1], "__wrapped__", route[1]), "__name__", ""
        ) == name:
            return path
    return ""


def _pool_stats() -> dict:
    return {name: pool.stats() for name, pool in _POOLS.items()}


def _timeout_result(route: str, timeout: float) -> dict:
    return {
        "success": False,
        "error": f"route timeout after {float(timeout):.1f}s",
        "error_code": "timeout",
        "retryable": True,
        "route": route,
        "timeout_s": round(float(timeout), 2),
    }


def _busy_result(pool: str, route: str, waited: float) -> dict:
    return {
        "success": False,
        "error": f"Playwright {pool} pool busy (waited {waited:.1f}s)",
        "error_code": "busy",
        "retryable": True,
        "route": route,
        "pool": pool,
        "queue_wait_s": round(float(waited), 2),
    }


def _begin_request_context(path: str, client_timeout_ms: float | None = None) -> dict:
    limit = get_route_limit(path)
    server_timeout = float(limit.get("server_timeout") or DEFAULT_LIMIT["server_timeout"])
    client_timeout = float(limit.get("client_timeout") or DEFAULT_LIMIT["client_timeout"])
    if client_timeout_ms is not None and client_timeout_ms > 0:
        try:
            client_timeout = max(1.0, float(client_timeout_ms) / 1000.0)
        except (TypeError, ValueError):
            pass
    total_timeout = min(server_timeout, max(0.2, client_timeout - 1.5))
    ctx = {
        "path": path,
        "route": path,
        "pool": limit.get("pool") or DEFAULT_LIMIT["pool"],
        "server_timeout": server_timeout,
        "client_timeout": client_timeout,
        "total_timeout": total_timeout,
        "deadline": time.monotonic() + total_timeout,
    }
    _REQUEST_LOCAL.ctx = ctx
    return ctx


def _clear_request_context() -> None:
    try:
        del _REQUEST_LOCAL.ctx
    except AttributeError:
        pass


def _current_context() -> dict | None:
    return getattr(_REQUEST_LOCAL, "ctx", None)


def _remaining_seconds() -> float | None:
    ctx = _current_context()
    if not ctx:
        return None
    return max(0.0, float(ctx.get("deadline", 0.0)) - time.monotonic())


def _run_async(_do_query):
    """Run a route coroutine under the request's remaining hard deadline.

    ``asyncio.wait_for`` cancels the coroutine on expiry; route functions close
    their pages in ``finally`` blocks so cancellation also releases Chrome pages.
    """
    ctx = _current_context()
    route = str((ctx or {}).get("route") or "")
    if ctx is not None:
        remaining = float(ctx.get("deadline", 0.0)) - time.monotonic()
        if remaining <= 0:
            return _timeout_result(route, float(ctx.get("total_timeout", 0.0)))
        timeout = max(0.05, remaining)
    else:
        timeout = float(DEFAULT_LIMIT.get("server_timeout", 60.0))
    try:
        return asyncio.run(asyncio.wait_for(_do_query(), timeout=timeout))
    except (asyncio.TimeoutError, TimeoutError):
        return _timeout_result(route, timeout)


def _validate_code(code: str) -> str | None:
    """校验股票代码格式: 必须为 6 位数字。返回 None 表示合法，否则返回错误信息。"""
    import re
    if not code or not re.match(r'^\d{6}$', str(code)):
        return f"无效的股票代码: {code}（必须为6位数字）"
    return None


def _parse_sse_lines(text: str):
    """解析 SSE 流中所有 data: 行的 JSON，单行畸形跳过不影响整体。"""
    for line in text.strip().split("\n"):
        if not line.startswith("data:"):
            continue
        try:
            yield json.loads(line[5:])
        except (json.JSONDecodeError, ValueError):
            continue


def _extract_wencai_components(data_list):
    """Extract components list from iwencai response.

    Supports two API formats:
    - v2 JSON (get-robot-data): data.answer[0].txt[0].content.components
    - Legacy SSE (stream-query): each line has section.result_page.components
    """
    all_comps = []
    for d in data_list:
        # v2 JSON format: top-level {status_code, data: {answer: [...]}}
        # also handle case where d itself is the inner data dict
        root = d.get("data", d)
        answer = root.get("answer", []) if isinstance(root, dict) else []
        if answer:
            txt = answer[0].get("txt", [])
            if txt:
                comps = txt[0].get("content", {}).get("components", [])
                all_comps.extend(comps)
        # Legacy SSE format (fallback)
        comps = d.get("section", {}).get("result_page", {}).get("components", [])
        all_comps.extend(comps)
    return all_comps


async def _fetch_wencai_page(page, code):
    """Navigate to iwencai and capture the API response.

    Supports both v2 (get-robot-data, JSON) and legacy (stream-query, SSE).
    Returns a list of parsed JSON dicts.
    """
    async with page.expect_event(
        "response",
        predicate=lambda r: "get-robot-data" in r.url or "stream-query" in r.url,
        timeout=20000,
    ) as event_info:
        await page.goto(
            f"https://www.iwencai.com/unifiedwap/result?w={code}",
            wait_until="domcontentloaded",
        )
    response = await event_info.value
    text = await response.text()

    # v2 JSON format: single JSON object
    import json
    try:
        data = json.loads(text)
        return [data]
    except (json.JSONDecodeError, ValueError):
        pass

    # Legacy SSE format: multiple "data: {...}" lines
    results = []
    for line in text.strip().split("\n"):
        if not line.startswith("data:"):
            continue
        try:
            results.append(json.loads(line[5:]))
        except (json.JSONDecodeError, ValueError):
            continue
    return results


# ── 缓存装饰器 (SWR: stale-while-revalidate + single-flight + 负缓存) ──
def _cache_key(func_name, args, kwargs):
    """Build cache key matching @cached decorator."""
    return f"{func_name}:{args}:{ {k: v for k, v in kwargs.items() if v is not None} }"


def _is_transient_error(result) -> bool:
    if not isinstance(result, dict):
        return False
    code = str(result.get("error_code") or "").strip().lower()
    if code in ("timeout", "busy", "cancelled"):
        return True
    if result.get("retryable") and ("timeout" in str(result.get("error", "")).lower()):
        return True
    return False


def _store_cache(key, result, ttl, is_error=False, hard=None):
    """写缓存条目(线程安全)。失败结果也缓存(负缓存, 短 TTL)。"""
    now = time.time()
    if is_error:
        err_ttl = _TRANSIENT_ERROR_CACHE_TTL if _is_transient_error(result) else _FAIL_CACHE_TTL
        fresh_until = now + err_ttl
        entry = {"ts": now, "data": result, "is_error": True,
                 "fresh_until": fresh_until, "hard_until": fresh_until}
    else:
        if hard:
            hard_until = now + hard
        else:
            hard_until = now + max(ttl * _HARD_TTL_FACTOR, ttl + 300)
        entry = {"ts": now, "data": result, "is_error": False,
                 "fresh_until": now + ttl, "hard_until": hard_until}
    with _cache_lock:
        _cache[key] = entry


def _fmt_fetched_at(ts: float) -> str:
    """缓存条目时间戳 → 人类可读 (供 stale 标注)。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _mark_stale(data, ts):
    """stale 命中时给返回副本注入标注(不污染缓存内原始 dict)。"""
    if isinstance(data, dict):
        marked = dict(data)
        marked["stale"] = True
        marked["fetched_at"] = _fmt_fetched_at(ts)
        return marked
    return data


def _cache_status(func, args=(), kwargs=None):
    """缓存状态检查(线程安全). Returns (status, data, ts), status ∈ fresh/stale/miss."""
    kwargs = kwargs or {}
    ttl = getattr(func, '_cached_ttl', 0)
    if ttl <= 0:
        return "miss", None, None
    key = _cache_key(func.__name__, args, kwargs)
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
    if not entry:
        return "miss", None, None
    if now < entry["fresh_until"]:
        return "fresh", entry["data"], entry["ts"]
    if now < entry["hard_until"]:
        return "stale", entry["data"], entry["ts"]
    return "miss", None, None


def _refresh_in_background(key, func, args, kwargs, ttl):
    """stale 后台刷新(每 key 单飞行): 池满时跳过, 不阻塞前台请求。"""
    with _cache_lock:
        if key in _refresh_workers:
            return
        _refresh_workers.add(key)

    def worker():
        path = _route_path_for_func(func)
        limit = get_route_limit(path) if path else dict(DEFAULT_LIMIT)
        pool_name = limit.get("pool") or DEFAULT_LIMIT["pool"]
        pool = _POOLS.get(pool_name) or _POOLS["interactive"]
        acquired = False
        try:
            # Background refresh must never fight foreground traffic for slots.
            if not pool.acquire(timeout=0.05):
                return
            acquired = True
            _begin_request_context(
                path,
                client_timeout_ms=(float(limit.get("server_timeout", 60.0)) + 3.0) * 1000.0,
            )
            raw = getattr(func, "__wrapped__", func)
            result = raw(*args, **kwargs)
            ok = isinstance(result, dict) and result.get("success")
            if _cache_result_allowed(func, result):
                _store_cache(key, result, ttl, is_error=not ok,
                             hard=getattr(func, "_cached_hard", None))
        except Exception as e:
            _store_cache(key, {"success": False,
                               "error": f"{type(e).__name__}: {str(e)[:200]}"},
                         ttl, is_error=True,
                         hard=getattr(func, "_cached_hard", None))
        finally:
            _clear_request_context()
            if acquired:
                pool.release()
            with _cache_lock:
                _refresh_workers.discard(key)

    threading.Thread(target=worker, daemon=True,
                     name=f"swr-refresh-{key[:40]}").start()


def _single_flight_fetch(func, args, kwargs, ttl):
    """缓存 miss 的并发合并；leader 获取分池槽位并按请求 deadline 执行。"""
    key = _cache_key(func.__name__, args, kwargs)
    with _cache_lock:
        is_leader = key not in _single_flight
        if is_leader:
            waiter = _single_flight[key] = {"event": threading.Event(), "data": None}
        else:
            waiter = _single_flight[key]
    if not is_leader:
        remaining = _remaining_seconds()
        wait_timeout = 120.0 if remaining is None else max(0.05, min(120.0, remaining))
        waiter["event"].wait(timeout=wait_timeout)
        if waiter["data"] is None:
            return _timeout_result(_route_path_for_func(func), wait_timeout)
        return waiter["data"]
    try:
        path = _route_path_for_func(func)
        limit = get_route_limit(path) if path else dict(DEFAULT_LIMIT)
        pool_name = limit.get("pool") or DEFAULT_LIMIT["pool"]
        pool = _POOLS.get(pool_name) or _POOLS["interactive"]
        remaining = _remaining_seconds()
        if remaining is not None and remaining <= 0:
            result = _timeout_result(path, float(limit.get("server_timeout", 0.0)))
        else:
            if remaining is None:
                queue_timeout = QUEUE_TIMEOUT
            else:
                queue_timeout = min(QUEUE_TIMEOUT, max(0.05, remaining - 0.25))
            if not pool.acquire(timeout=queue_timeout):
                result = _busy_result(pool_name, path, queue_timeout)
            else:
                try:
                    raw = getattr(func, "__wrapped__", func)
                    result = raw(*args, **kwargs)
                finally:
                    pool.release()
        ok = isinstance(result, dict) and result.get("success")
        if _cache_result_allowed(func, result):
            _store_cache(key, result, ttl, is_error=not ok,
                         hard=getattr(func, "_cached_hard", None))
        waiter["data"] = result
    except Exception as e:
        result = {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        waiter["data"] = result
    finally:
        waiter["event"].set()
        with _cache_lock:
            _single_flight.pop(key, None)
    return waiter["data"]


def _serve_cached(func, args, kwargs):
    """统一缓存服务入口: fresh → 直返; stale → 标注副本 + 后台刷新(请求零等待);
    miss → single-flight 合并并发冷调用。"""
    status, cached_data, ts = _cache_status(func, args, kwargs)
    if status == "fresh":
        return cached_data
    ttl = getattr(func, "_cached_ttl", 0) or CACHE_TTL
    if status == "stale":
        _refresh_in_background(
            _cache_key(func.__name__, args, kwargs), func, args, kwargs, ttl)
        return _mark_stale(cached_data, ts)
    return _single_flight_fetch(func, args, kwargs, ttl)


def _cache_result_allowed(func, result) -> bool:
    predicate = getattr(func, "_cached_cache_if", None)
    if predicate is None:
        return True
    try:
        return bool(predicate(result))
    except Exception:
        return False


def cached(ttl=None, hard=None, cache_if=None):
    ttl = ttl or CACHE_TTL
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if ttl <= 0:
                return func(*args, **kwargs)
            key = _cache_key(func.__name__, args, kwargs)
            now = time.time()
            with _cache_lock:
                entry = _cache.get(key)
            if entry and now < entry["fresh_until"]:
                return entry["data"]
            if entry and now < entry["hard_until"]:
                # SWR: 返回标注副本(stale/fetched_at) + 后台刷新(单飞行), 请求零等待
                _refresh_in_background(key, func, args, kwargs, ttl)
                return _mark_stale(entry["data"], entry["ts"])
            # miss/hard-expired: 当前线程执行(调用方持锁或走 single-flight)
            result = func(*args, **kwargs)
            ok = isinstance(result, dict) and result.get("success")
            if _cache_result_allowed(func, result):
                _store_cache(key, result, ttl, is_error=not ok, hard=hard)
            return result
        wrapper._cached_ttl = ttl
        wrapper._cached_hard = hard
        wrapper._cached_cache_if = cache_if
        func._cached_cache_if = cache_if
        return wrapper
    return decorator


async def _wait_for_ready(page, check, timeout=12.0, poll_ms=250, confirm_rounds=2):
    """信号驱动等待：轮询 `check`（async callable，返回真值=数据就绪）直到满足或超时。

    替代固定 wait_for_timeout：页面数据就绪即返回（通常 0.5~2s），
    慢时最多等到 timeout（与原固定等待同量级，不改变提取兜底逻辑）。
    confirm_rounds: 连续 N 次轮询都为真才认为就绪（SPA 渐进渲染防抖）。
    返回 True=就绪，False=超时（调用方走原有兜底）。
    """
    deadline = time.time() + timeout
    hits = 0
    while time.time() < deadline:
        try:
            ok = await check()
        except Exception:
            ok = False
        if ok:
            hits += 1
            if hits >= confirm_rounds:
                return True
        else:
            hits = 0
        await page.wait_for_timeout(poll_ms)
    return hits >= confirm_rounds


# ── fetch_stock_basic: 股本结构（同花顺 equity.html）──
@cached(ttl=3600)
def fetch_stock_basic(code: str):
    """通过 playwright 访问同花顺 equity 页面，获取股本信息。"""
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://basic.10jqka.com.cn/{code}/equity.html",
                    wait_until="domcontentloaded", timeout=20000
                )
                # 信号等待: 等"总股本"数据渲染完成（固定 6s -> 通常 0.5~2s）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(document.body && document.body.innerText.includes('总股本'))"
                    ),
                    timeout=12.0,
                )

                # 提取股本表格 + 多期历史
                equity = await page.evaluate("""() => {
                    const tables = document.querySelectorAll('table');
                    const result = { totalShares: null, floatShares: null,
                                     restrictedShares: null, shareHistory: [] };

                    // 1. 当前股本（搜索所有 table）
                    for (const table of tables) {
                        for (const tr of table.querySelectorAll('tr')) {
                            const cells = tr.querySelectorAll('td, th');
                            if (cells.length >= 2) {
                                const label = cells[0].textContent.trim();
                                const val = cells[1].textContent.trim();
                                if (label.includes('A股总股本') || label.includes('变动后A股总股本'))
                                    if (!result.totalShares) result.totalShares = val;
                                if (label.includes('流通A股') || label.includes('变动后流通A股'))
                                    if (!result.floatShares) result.floatShares = val;
                                if (label.includes('限售A股') || label.includes('变动后限售A股'))
                                    if (!result.restrictedShares) result.restrictedShares = val;
                            }
                        }
                    }
                    // fallback: table[1] 总股本(股)
                    if (!result.totalShares && tables.length >= 2) {
                        for (const tr of tables[1].querySelectorAll('tr')) {
                            const cells = tr.querySelectorAll('td, th');
                            if (cells.length >= 2 && cells[0].textContent.trim().includes('总股本')) {
                                result.totalShares = cells[1].textContent.trim();
                            }
                        }
                    }

                    // 2. 多期历史 (table[1] 股份构成)
                    if (tables.length >= 2) {
                        const headerCells = tables[1].querySelectorAll('th');
                        const dates = [];
                        for (let i = 1; i < headerCells.length; i++) {
                            const d = headerCells[i].textContent.trim();
                            if (d) dates.push(d);
                        }
                        for (const tr of tables[1].querySelectorAll('tr')) {
                            const cells = tr.querySelectorAll('td, th');
                            if (cells.length >= 2 && cells[0].textContent.trim().includes('总股本')) {
                                for (let i = 1; i < cells.length && i-1 < dates.length; i++) {
                                    const v = cells[i].textContent.trim();
                                    if (v) result.shareHistory.push({ date: dates[i-1], value: v });
                                }
                            }
                        }
                    }
                    return result;
                }""")
                if not equity or not equity.get("totalShares"):
                    return {"success": False, "error": f"equity.html 无 {code} 股本数据"}

                # 从页面标题取股票名
                name = await page.evaluate("() => document.title.split('(')[0].trim()")

                # 解析亿/万单位
                import re
                def parse_shares(s):
                    if not s: return None
                    s = s.replace(",", "").replace(" ", "").strip()
                    neg = 1
                    if s.startswith("-"): neg = -1; s = s[1:]
                    unit = 1
                    if "万亿" in s: unit = 1e4; s = s.replace("万亿", "")
                    elif "亿" in s: unit = 1; s = s.replace("亿", "")
                    elif "万" in s: unit = 0.0001; s = s.replace("万", "")
                    m = re.search(r'[\d.]+', s)
                    if m:
                        try: return round(neg * float(m.group()) * unit, 4)
                        except ValueError: return None
                    return None

                ts = parse_shares(equity.get("totalShares"))
                fs = parse_shares(equity.get("floatShares"))
                rs = parse_shares(equity.get("restrictedShares"))

                data = {"code": code, "name": name or ""}
                if ts is not None:
                    data["总股本"] = ts  # 亿
                    data["总股本(亿)"] = f"{ts:.2f}"
                if fs is not None:
                    data["流通股本"] = fs  # 亿
                    data["流通股本(亿)"] = f"{fs:.2f}"
                if rs is not None:
                    data["限售A股"] = rs  # 亿

                # 多期历史股本变化（表格里“总股本”和“A股总股本”两行都匹配，
                # 同一日期会重复出现，按日期去重）
                history = equity.get("shareHistory", [])
                if history:
                    parsed = []
                    seen_dates = set()
                    for h in history:
                        date_key = h.get("date", "")
                        if date_key in seen_dates:
                            continue
                        pv = parse_shares(h.get("value"))
                        if pv is not None:
                            seen_dates.add(date_key)
                            parsed.append({"date": date_key, "totalShares": pv})
                    if parsed:
                        data["shareHistory"] = parsed

                return {"success": True, "data": data, "source": "同花顺F10"}

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_market_overview: 大盘概览（东财 zs 页面）──
def _select_margin_fin_balance(items):
    """Select the market-total FIN_BALANCE (融资余额, yuan) from RPT_MARGIN rows.

    The page's datacenter response (RPT_MARGIN_MARGINPROFILE) has separate rows
    for 京市/沪市/深市/两市/三市.  ``MARGIN_BALANCE`` is 融资融券余额 (financing +
    securities lending), not 融资余额, and the first row is 京市 only.  Never
    fall back to either of those: return (value, date) or (None, "").
    """
    if not isinstance(items, list):
        return None, ""
    rows = [item for item in items if isinstance(item, dict)]
    row = next(
        (item for item in rows if str(item.get("MARKET") or "").strip() == "三市"),
        None,
    )
    if row is None:
        row = next(
            (item for item in rows if str(item.get("MARKET") or "").strip() == "两市"),
            None,
        )
    if row is None:
        return None, ""
    try:
        value = float(row.get("FIN_BALANCE"))
    except (TypeError, ValueError):
        return None, ""
    if value <= 0:
        return None, ""
    trade_date = str(row.get("TRADE_DATE") or "")[:10]
    return value, trade_date


def _is_industry_rank_url(url: str) -> bool:
    """True for the 东财行业板块涨幅榜 clist request (fs=m:90+t:2, fid=f3)."""
    if "api/qt/clist/get" not in str(url or ""):
        return False
    try:
        query = parse_qs(urlparse(url).query)
    except Exception:
        return False
    fs = unquote((query.get("fs") or [""])[0]).replace(" ", "+")
    fid = (query.get("fid") or [""])[0]
    fields = (query.get("fields") or [""])[0]
    return (
        "m:90+t:2" in fs
        and fid == "f3"
        and "f14" in fields
        and "f3" in fields
    )


def _parse_industry_rank_items(items, fltt: str = "1") -> list[dict]:
    """Parse clist industry-board rows; ``fltt=1`` returns f3 in basis points."""
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("f14") or "").strip()
        if not name:
            continue
        try:
            raw_chg = float(item.get("f3"))
        except (TypeError, ValueError):
            raw_chg = 0.0
        chg = raw_chg / 100.0 if str(fltt) == "1" else raw_chg
        out.append({"name": name, "chg": round(chg, 2)})
    return out


async def _fetch_index_page(ctx, idx, code, name, extra):
    """并行抓取单个指数页（fetch_market_overview 的单元）。

    每个指数用独立 page；extra 仅由 idx==0 页写入（单写者，无需锁）。
    返回 (name, result_entry|None, errors:list)。
    """
    secid = f"1.{code}" if code.startswith(("0", "6")) else f"0.{code}"
    url = f"https://quote.eastmoney.com/zs{code}.html"
    captured = {"kline_list": [], "price": None}
    errors = []

    async def on_response(resp):
        url_match = resp.url
        try:
            import re, json
            body = await resp.text()
            body = re.sub(r'^\w+\(|\)[^)]*$', '', body)
            d = json.loads(body)

            # push2 实时行情
            if "api/qt/stock/get" in url_match and "kline" not in url_match and "ulist" not in url_match:
                data = d.get("data", {})
                if data:
                    captured["price"] = data.get("f43", 0) / 100 if data.get("f43") else None

            # K 线历史 — 用列表收集所有 kline 响应，取第一个有效结果
            # (东财指数页面可能同时请求多个 kline API，后到的会覆盖先到的)
            if "api/qt/stock/kline/get" in url_match and "smplmt" not in url_match:
                klines_raw = d.get("data", {}).get("klines", [])
                if klines_raw:
                    parsed = []
                    for k in klines_raw:
                        parts = k.split(",")
                        if len(parts) >= 6:
                            try:
                                entry = {
                                    "date": parts[0],
                                    "open": float(parts[1]),
                                    "close": float(parts[2]),
                                    "high": float(parts[3]),
                                    "low": float(parts[4]),
                                    "volume": float(parts[5]),
                                }
                                if len(parts) >= 7:
                                    entry["amount"] = float(parts[6])
                                if len(parts) >= 9:
                                    entry["pctChg"] = float(parts[8])
                                if len(parts) >= 11:
                                    entry["turnover"] = float(parts[10])
                                parsed.append(entry)
                            except (ValueError, IndexError):
                                pass
                    if len(parsed) >= 2:
                        captured["kline_list"].append(parsed)

            # 互联互通资金流向 (北向+南向，只在第一次加载时捕获)
            if idx == 0 and "api/qt/kamt/get" in url_match:
                data = d.get("data", {})
                # 北向净买入: hk2sh(沪股通) hk2sz(深股通) — 外资买A股净额(万元)
                # 注意: 2024-08-16 起交易所停止发布北向实时净买入，netBuyAmt
                #       恒为 0 或字段缺失；上游任何非零值都只是占位/旧快照。
                #       因此无条件标记不可用，禁止把净买入数值泄漏给 LLM。
                extra["north_net_sh"] = None
                extra["north_net_sz"] = None
                extra["north_unavailable"] = True
                # 北向成交额: hk2sh(沪) hk2sz(深) — 外资在A股总成交额(万元)
                hk_bs_sh_raw = data.get("hk2sh", {}).get("buySellAmt", 0)
                hk_bs_sz_raw = data.get("hk2sz", {}).get("buySellAmt", 0)
                extra["hk_bs_sh"] = round(hk_bs_sh_raw / 10000, 2) if hk_bs_sh_raw else None
                extra["hk_bs_sz"] = round(hk_bs_sz_raw / 10000, 2) if hk_bs_sz_raw else None
                # 南向净买入: sh2hk(沪港通) sz2hk(深港通) — 内资买港股净额(万元)
                sh_net = data.get("sh2hk", {}).get("netBuyAmt", 0)
                sz_net = data.get("sz2hk", {}).get("netBuyAmt", 0)
                extra["hk_net_sh"] = round(sh_net / 10000, 2) if sh_net else None
                extra["hk_net_sz"] = round(sz_net / 10000, 2) if sz_net else None
                # 南向成交额: sh2hk(沪) sz2hk(深) — 内资买港股总成交额(万元)
                ss_bs_sh = data.get("sh2hk", {}).get("buySellAmt", 0)
                ss_bs_sz = data.get("sz2hk", {}).get("buySellAmt", 0)
                extra["hk_bs_ss_sh"] = round(ss_bs_sh / 10000, 2) if ss_bs_sh else None
                extra["hk_bs_ss_sz"] = round(ss_bs_sz / 10000, 2) if ss_bs_sz else None

            # 行业板块排行 (只在第一次加载时捕获；东财 URL 中 fs 是 URL 编码的
            # m:90+t:2，不能直接 "t:2" in url。排除概念板块 t:3 和资金流 fid=f62。)
            if (
                idx == 0
                and not extra["top_sectors"]
                and _is_industry_rank_url(url_match)
            ):
                items = d.get("data", {}).get("diff", [])
                try:
                    fltt = (parse_qs(urlparse(url_match).query).get("fltt") or ["1"])[0]
                except Exception:
                    fltt = "1"
                top5 = _parse_industry_rank_items(items, fltt)
                if top5:
                    extra["top_sectors"] = top5[:5]

            # 融资融券 (只在第一次加载时捕获；必须取全市场“三市/两市”的
            # FIN_BALANCE=融资余额，不能用第一行京市的 MARGIN_BALANCE)
            if idx == 0 and "RPT_MARGIN" in url_match:
                items = d.get("result", {}).get("data", [])
                if items and extra["margin_balance"] is None:
                    balance, trade_date = _select_margin_fin_balance(items)
                    if balance is not None:
                        extra["margin_balance"] = balance
                        extra["margin_date"] = trade_date

        except Exception:
            pass

    page = await ctx.new_page()
    await page.set_viewport_size({"width": 1280, "height": 800})
    page.on("response", on_response)

    entry = None
    try:
        async with page.expect_response(
            lambda r, s=secid: f"secid={s}" in r.url and "kline" in r.url,
            timeout=15000
        ) as resp_info:
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
        # 信号等待: 已捕获到K线后留约 0.5s 让多套K线响应到齐
        await _wait_for_ready(
            page,
            lambda: bool(captured["kline_list"]),
            timeout=8.0,
            poll_ms=200,
        )

        # 东财指数页面可能返回多套 K 线（长期日K + 短期日K），
        # 取最后捕获的那个（通常是页面主图的日K，长度 60-120）
        klines = captured["kline_list"][-1] if captured["kline_list"] else []

        if klines and len(klines) >= 62:
            last = klines[-1]
            sixtieth = klines[-60]
            close_now = last["close"]
            close_prev = klines[-2]["close"]
            close_60d_ago = sixtieth["close"]

            pct_chg = round((close_now - close_prev) / close_prev * 100, 4)
            chg_60d = round((close_now - close_60d_ago) / close_60d_ago * 100, 4) if close_60d_ago else None
            entry = {
                "最新": close_now,
                "涨跌幅": pct_chg,
                "近60日涨跌幅": chg_60d,
            }

            # 所有指数: 均线 + 量价 + 近5日K线摘要
            if len(klines) >= 60:
                closes = [k["close"] for k in klines]
                vols = [k.get("volume", 0) for k in klines]
                turnovers = [k.get("turnover", 0) for k in klines if k.get("turnover")]
                ma5 = sum(closes[-5:]) / 5
                ma10 = sum(closes[-10:]) / 10
                ma20 = sum(closes[-20:]) / 20
                ma60 = sum(closes[-60:]) / 60
                vol_now = vols[-1]
                vol_ma5 = sum(vols[-5:]) / 5
                # 多空排列判断
                bull = ma5 > ma10 > ma20 > ma60
                bear = ma5 < ma10 < ma20 < ma60
                # 量价关系
                if close_now > ma5 and vol_now > vol_ma5 * 1.3:
                    vol_price = "放量上涨"
                elif close_now < ma5 and vol_now > vol_ma5 * 1.3:
                    vol_price = "放量下跌"
                elif close_now > ma5 and vol_now < vol_ma5 * 0.7:
                    vol_price = "缩量上涨"
                elif close_now < ma5 and vol_now < vol_ma5 * 0.7:
                    vol_price = "缩量下跌"
                else:
                    vol_price = "正常"
                entry["均线"] = {
                    "MA5": round(ma5, 2),
                    "MA10": round(ma10, 2),
                    "MA20": round(ma20, 2),
                    "MA60": round(ma60, 2),
                    "排列": "多头" if bull else ("空头" if bear else "震荡"),
                }
                entry["量价"] = vol_price
                entry["成交量"] = round(vol_now, 0)
                if turnovers:
                    entry["换手率"] = round(turnovers[-1], 2)
                # MACD (12,26,9)
                if len(closes) >= 35:
                    ema12 = closes[0]
                    for c in closes[1:]:
                        ema12 = c * 2 / 13 + ema12 * 11 / 13
                    ema26 = closes[0]
                    for c in closes[1:]:
                        ema26 = c * 2 / 27 + ema26 * 25 / 27
                    dif = ema12 - ema26
                    # DEA 是 DIF 的 9 日 EMA，简化用最近 9 日 DIF 序列
                    difs = []
                    ema12_r = closes[0]
                    ema26_r = closes[0]
                    for c in closes[1:]:
                        ema12_r = c * 2 / 13 + ema12_r * 11 / 13
                        ema26_r = c * 2 / 27 + ema26_r * 25 / 27
                        difs.append(ema12_r - ema26_r)
                    if len(difs) >= 9:
                        dea = difs[-9]
                        for d in difs[-8:]:
                            dea = d * 2 / 10 + dea * 8 / 10
                        macd = (dif - dea) * 2
                        entry["MACD"] = {
                            "DIF": round(dif, 2),
                            "DEA": round(dea, 2),
                            "MACD": round(macd, 2),
                        }
                # 近5日K线摘要
                recent_5 = klines[-5:]
                entry["近5日"] = [
                    {
                        "date": k.get("date", ""),
                        "open": k.get("open", 0),
                        "close": k["close"],
                        "high": k.get("high", 0),
                        "low": k.get("low", 0),
                        "pctChg": k.get("pctChg", 0),
                        "volume": k.get("volume", 0),
                        "amount": k.get("amount", 0),
                        "turnover": k.get("turnover", 0),
                    }
                    for k in recent_5
                ]
        else:
            errors.append(f"{code}: 无K线数据")

    except Exception as e:
        errors.append(f"{code}: {type(e).__name__}: {str(e)[:60]}")

    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass

    # 首次加载完成后，从 DOM 提取额外数据（仅 idx==0；页面此刻仍打开）
    if idx == 0:
        try:
            dom_data = await page.evaluate("""() => {
                const result = { total_amount: null, up_count: null, down_count: null };
                const text = document.body.innerText;
                const lines = text.split('\\n').map(l => l.trim()).filter(l => l);

                // 两市成交额: 上证 + 深证
                let counted = new Set();
                let total = 0;
                for (const l of lines) {
                    for (const mkt of ['上证', '深证']) {
                        if (l.includes(mkt) && !counted.has(mkt)) {
                            const m = l.match(/([\\d.]+)(万亿|亿)/);
                            if (m) {
                                const val = parseFloat(m[1]);
                                total += m[2] === '万亿' ? val * 10000 : val;
                                counted.add(mkt);
                            }
                        }
                    }
                }
                if (total > 0) result.total_amount = total;

                // 涨跌家数
                let totalUp = 0;
                let totalDown = 0;
                for (const l of lines) {
                    const m = l.match(/涨:(\\d+)\\s*平:(\\d+)\\s*跌:(\\d+)/);
                    if (m) {
                        totalUp += parseInt(m[1]);
                        totalDown += parseInt(m[3]);
                    }
                }
                if (totalUp > 0) result.up_count = totalUp;
                if (totalDown > 0) result.down_count = totalDown;

                return result;
            }""")
            if dom_data.get("total_amount"):
                extra["total_amount"] = dom_data["total_amount"]
            if dom_data.get("up_count") is not None:
                extra["up_count"] = dom_data["up_count"]
            if dom_data.get("down_count") is not None:
                extra["down_count"] = dom_data["down_count"]

        except Exception as e:
            import logging
            logging.getLogger("playwright_service").warning(
                "fetch_market_overview: DOM extra data extraction failed: %s", e
            )

    # 关闭页面，避免页面泄漏
    try:
        await page.close()
    except Exception:
        pass

    return name, entry, errors


@cached(ttl=600, cache_if=lambda r: not r.get("partial"))
def fetch_market_overview():
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()

                indices = [
                    ("000001", "上证指数"),
                    ("000300", "沪深300"),
                    ("399001", "深证成指"),
                    ("399006", "创业板指"),
                    ("000688", "科创50"),
                    ("000905", "中证500"),
                    ("399303", "国证2000"),
                ]
                results = {}
                errors = []
                extra = {"total_volume": None, "total_amount": None,
                         "up_count": None, "down_count": None,
                         "north_net_sh": None, "north_net_sz": None,
                         "north_unavailable": False,
                         "hk_net_sh": None, "hk_net_sz": None,
                         "hk_bs_sh": None, "hk_bs_sz": None,
                         "hk_bs_ss_sh": None, "hk_bs_ss_sz": None,
                         "top_sectors": [], "margin_balance": None,
                         "margin_date": ""}

                # 并行抓取 7 个指数页（各自独立 page），限制同时打开的页面数，
                # 避免 7 个页面争抢同一 Chrome context。extra 仅由 idx==0 页
                # 写入（单写者），errors 由各 task 返回后合并。
                sem = asyncio.Semaphore(3)

                async def _run_index(idx, code, name):
                    async with sem:
                        return await _fetch_index_page(ctx, idx, code, name, extra)

                tasks = [
                    asyncio.create_task(_run_index(idx, code, name))
                    for idx, (code, name) in enumerate(indices)
                ]
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                missing_indices = []
                for (code, name), outcome in zip(indices, outcomes):
                    if isinstance(outcome, Exception):
                        errors.append(
                            f"{code}: 并行抓取异常: {type(outcome).__name__}: {str(outcome)[:80]}"
                        )
                        missing_indices.append(f"{code}:{name}")
                        continue
                    _name, entry, page_errors = outcome
                    errors.extend(page_errors)
                    if entry is not None:
                        results[name] = entry
                    else:
                        missing_indices.append(f"{code}:{name}")

                # 并行创建页面后统一让 Chrome CDP 喘息一次，避免连续开关页面过快
                await asyncio.sleep(1.5)

                if not results:
                    return {"success": False, "error": "获取大盘数据失败", "details": errors}

                # 组装返回
                ret = {
                    "success": True,
                    "data": results,
                    "source": "东财行情",
                    "partial": bool(missing_indices),
                    "missing_indices": missing_indices,
                }

                # 添加额外数据
                extra_data = {}
                if extra.get("total_amount"):
                    extra_data["两市成交额(亿)"] = round(extra["total_amount"], 0)
                if extra.get("up_count") is not None and extra.get("down_count") is not None:
                    total = extra["up_count"] + extra["down_count"]
                    extra_data["上涨家数"] = extra["up_count"]
                    extra_data["下跌家数"] = extra["down_count"]
                    extra_data["涨跌比"] = f"{extra['up_count']/extra['down_count']:.2f}" if extra["down_count"] else "N/A"

                # 北向资金（外资通过港股通买A股，hk2sh=沪股通 hk2sz=深股通）
                if extra.get("north_unavailable"):
                    extra_data["北向资金净买入"] = "已停止发布（交易所2024年起停止公布北向实时净买入数据）"
                else:
                    north_parts = []
                    if extra.get("north_net_sh") is not None:
                        extra_data["北向资金(沪股通)净买入(亿)"] = extra["north_net_sh"]
                        north_parts.append(extra["north_net_sh"])
                    if extra.get("north_net_sz") is not None:
                        extra_data["北向资金(深股通)净买入(亿)"] = extra["north_net_sz"]
                        north_parts.append(extra["north_net_sz"])
                    if north_parts:
                        extra_data["北向资金净买入合计(亿)"] = round(sum(north_parts), 2)
                if extra.get("hk_bs_sh") is not None and extra.get("hk_bs_sz") is not None:
                    extra_data["北向资金成交额合计(亿)"] = round(extra["hk_bs_sh"] + extra["hk_bs_sz"], 0)

                # 南向资金（内资通过港股通买港股，sh2hk=沪港通 sz2hk=深港通）
                south_parts = []
                if extra.get("hk_net_sh") is not None:
                    extra_data["南向资金(沪港通)净买入(亿)"] = extra["hk_net_sh"]
                    south_parts.append(extra["hk_net_sh"])
                if extra.get("hk_net_sz") is not None:
                    extra_data["南向资金(深港通)净买入(亿)"] = extra["hk_net_sz"]
                    south_parts.append(extra["hk_net_sz"])
                if south_parts:
                    extra_data["南向资金净买入合计(亿)"] = round(sum(south_parts), 2)
                if extra.get("hk_bs_ss_sh") is not None:
                    extra_data["南向资金成交额合计(亿)"] = extra["hk_bs_ss_sh"] + (extra.get("hk_bs_ss_sz", 0) or 0)

                if extra.get("top_sectors"):
                    extra_data["领涨板块"] = [s["name"] for s in extra["top_sectors"][:3]]
                else:
                    extra_data["领涨板块"] = (
                        "未获取到行业板块排行（东财页面响应缺失，不编造领涨板块）"
                    )
                if extra.get("margin_balance") is not None:
                    extra_data["融资余额(亿)"] = round(extra["margin_balance"] / 1e8, 2)
                    if extra.get("margin_date"):
                        extra_data["融资余额日期"] = extra["margin_date"]
                else:
                    extra_data["融资余额"] = (
                        "未获取到全市场融资余额（东财数据缺失，不使用单市场或"
                        "融资融券余额替代）"
                    )

                if extra_data:
                    ret["extra"] = extra_data

                if errors:
                    ret["details"] = errors

                return ret

            finally:
                # 页面已在各 _fetch_index_page task 内关闭，无需在此处理
                pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 13. 个股增强K线（东财 push2his，含换手率/涨跌幅/成交量）──
@cached(ttl=600)
def fetch_stock_kline_full(code: str, days: int = 120, fqt: int = 0):
    """
    通过 playwright 访问东财个股/指数页面，获取含换手率的增强K线。
    K线格式: date, open, close, high, low, volume, amount, amplitude%, pctChg%, turnover%
    指数只认 _INDEX_CODES 白名单（如 000300 沪深300），指数页为 zs 前缀；
    000001 是平安银行（深市个股），不是上证指数。北交所 920xxx 走 bj/ 页面，
    4/8 开头的老北交所代码走 sz 页面，secid 均为 0.xxx。

    fqt: 重取历史K线时的复权方式（0=不复权, 1=前复权）。
        页面默认加载前复权(fqt=1)数据；天数超出页面窗口时需要按 fqt 重取。
        筹码分布(CYQ)官方口径为前复权，应传 fqt=1。
    """
    try:
        days = max(1, min(int(days), 10000))
    except (ValueError, TypeError):
        days = 120
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})

                # 指数/沪/深/北交所路由见 _kline_page_route：
                # - 000001 是平安银行（深市），不是上证指数；
                # - 920xxx 走 bj/ 页面，secid 仍为 0.xxx；
                # - 4/8 开头老北交所代码走 sz 页面，secid 0.xxx。
                prefix, market_id = _kline_page_route(code)
                url = f"https://quote.eastmoney.com/{prefix}{code}.html"

                # Eastmoney stock pages load K-line data for BOTH the requested
                # stock AND market indices (上证指数/深证成指/创业板指) for the
                # comparison chart.  Collect all push2his kline responses and
                # select the one matching the requested stock's secid, so index
                # data never overwrites stock data (issue: 收盘价与创业板指高度吻合).
                expected_secid = f"secid={market_id}.{code}"

                captured_list = []
                limit_prices = {}  # 涨停价/跌停价 from push2 stock/get
                async def on_resp(resp):
                    if "push2his.eastmoney.com/api/qt/stock/kline/get" in resp.url and "smplmt" not in resp.url:
                        try:
                            body = await resp.text()
                            import re, json
                            body = re.sub(r'^\w+\(|\)[^)]*$', '', body)
                            data = json.loads(body)
                            captured_list.append((resp.url, data))
                        except Exception:
                            pass
                    elif "push2.eastmoney.com/api/qt/stock/get" in resp.url:
                        # 捕获涨停价(f51)/跌停价(f52)/最新价(f43)/昨收(f60)
                        try:
                            body = await resp.text()
                            import re, json
                            body = re.sub(r'^\w+\(|\)[^)]*$', '', body)
                            data = json.loads(body)
                            d = data.get("data", {}) or {}
                            if d.get("f51") and d.get("f52") and str(d.get("f57","")) == code:
                                limit_prices["limit_up"] = d["f51"] / 100
                                limit_prices["limit_down"] = d["f52"] / 100
                                if d.get("f43"):
                                    limit_prices["price"] = d["f43"] / 100
                                if d.get("f60"):
                                    limit_prices["last_close"] = d["f60"] / 100
                        except Exception:
                            pass

                page.on("response", on_resp)
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                # 信号等待: 拦截到 push2his K线响应即就绪（顺带修复响应慢时误报"未获取到K线数据"）
                await _wait_for_ready(
                    page,
                    lambda: bool(captured_list),
                    timeout=12.0,
                    poll_ms=250,
                )

                if not captured_list:
                    return {"success": False, "error": "未获取到K线数据"}

                # Select the stock's K-line response, not the index comparison data.
                captured = None
                captured_url = None
                for resp_url, data in captured_list:
                    if expected_secid in resp_url:
                        captured = data
                        captured_url = resp_url
                        break
                if captured is None:
                    # Fallback: match by code field in the response payload.
                    for resp_url, data in captured_list:
                        resp_code = str(data.get("data", {}).get("code", ""))
                        if resp_code == code:
                            captured = data
                            captured_url = resp_url
                            break
                if captured is None:
                    # Last resort: use the first captured response.
                    captured, captured_url = captured_list[0]

                klines = captured.get("data", {}).get("klines", [])
                if not klines:
                    return {"success": False, "error": "K线数据为空"}

                # 页面默认只加载约120根日K（半屏窗口），且 chart 请求的是前复权(fqt=1)数据。
                # 若请求天数更多，则通过浏览器上下文 (page.request, Chrome 网络栈+身份)
                # 用相同 URL 重新请求 lmt=days、fqt=fqt(默认0不复权，筹码分布用1前复权)
                # 的完整历史。push2his 会封 python-requests 指纹，直接 requests.get 会被断连。
                # 仅当 URL 属于目标个股时才重取——兜底分支可能拿到指数对比图的 URL。
                if len(klines) < days and captured_url and expected_secid in captured_url:
                    try:
                        import re as _re, json as _json, urllib.parse as _up
                        _u = _up.urlsplit(captured_url)
                        _qs = _up.parse_qs(_u.query)
                        _qs["lmt"] = [str(days)]
                        _qs["fqt"] = [str(fqt)]
                        _long_url = _up.urlunsplit(
                            (_u.scheme, _u.netloc, _u.path, _up.urlencode(_qs, doseq=True), ""))
                        _resp = await page.request.get(_long_url, timeout=30000)
                        if _resp.ok:
                            _d = _json.loads(_re.sub(r'^\w+\(|\)[^)]*$', '', await _resp.text()))
                            _k2 = _d.get("data", {}).get("klines", []) or []
                            if len(_k2) > len(klines):
                                klines = _k2
                    except Exception:
                        pass

                # K线格式: date, open, close, high, low, volume, amount, amplitude, pctChg, ?, turnover
                # 老北交所/退市代码可能只有 10 列（turnover 在第 9 列），见 _parse_kline_record。
                records = []
                for k in klines:
                    record = _parse_kline_record(k)
                    if record is not None:
                        records.append(record)

                # 只保留需要的天数
                if len(records) > days:
                    records = records[-days:]

                if not records:
                    return {"success": False, "error": f"解析后K线为空"}

                # 计算日均换手率和统计
                turns = [r["turnover"] for r in records]
                avg_turn = round(sum(turns) / len(turns), 4) if turns else 0

                stock_name = captured.get("data", {}).get("name", "")
                resp_code = str(captured.get("data", {}).get("code", ""))
                result = {
                    "success": True,
                    "data": records,
                    "rows": len(records),
                    "days": days,
                    "avg_turnover": avg_turn,
                    "source": "东财行情",
                    "stock_name": stock_name,
                    "resp_code": resp_code,
                }
                if limit_prices:
                    result["limit_prices"] = limit_prices
                if resp_code and resp_code != code:
                    result["warning"] = f"响应代码({resp_code})与请求代码({code})不匹配，可能数据源返回了指数"
                if len(records) < days:
                    _prev = result.get("warning", "")
                    _msg = f"仅获取{len(records)}根K线(<请求{days}根)，历史窗口不足（次新股或重取失败）"
                    result["warning"] = f"{_prev}; {_msg}" if _prev else _msg
                return result

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_stock_homepage: 同花顺 F10 首页综合信息（PE/PB/市值/质押/分类）──
@cached(ttl=3600)
def fetch_stock_homepage(code: str):
    """
    通过 playwright 访问同花顺 F10 首页，提取:
    估值: PE(动态/静态), PB, 总市值
    股本: 总股本, 流通A股
    质押: 质押股份数量, 质押比例
    分类: 超大盘股/大盘股/中盘股/小盘股
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://basic.10jqka.com.cn/{code}/",
                    wait_until="domcontentloaded", timeout=15000
                )
                # 信号等待: 估值数据渲染完成
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(document.body && (document.body.innerText.includes('市盈率') || document.body.innerText.includes('总市值')))"
                    ),
                    timeout=12.0,
                )

                text = await page.evaluate("() => document.body.innerText")
                import re as re_h

                data = {"code": code}
                # 取股票名：页面标题通常含“华微电子(600360)”，正文未必有代码
                title_text = await page.title()
                for source in (title_text, text):
                    title_m = re_h.search(r'([^\s()（）]+)\s*[（(]\d{6}[）)]', source or "")
                    if title_m:
                        data["name"] = title_m.group(1).strip()
                        break

                # 优先从 table DOM 提取 label-value 对
                dom_pairs = await page.evaluate("""() => {
                    const pairs = {};
                    for (const table of document.querySelectorAll('table')) {
                        for (const tr of table.querySelectorAll('tr')) {
                            const cells = tr.querySelectorAll('td, th');
                            for (let i = 0; i < cells.length - 1; i++) {
                                const label = cells[i].textContent.trim();
                                const val = cells[i+1].textContent.trim();
                                if (label && val && val.length < 60 && !pairs[label]) pairs[label] = val;
                            }
                        }
                    }
                    return pairs;
                }""")

                def _get_dom_value(cn_label):
                    for k, v in dom_pairs.items():
                        if cn_label in k:
                            return v
                    return None

                # PE(动态), PE(静态), PB, 总市值
                pe_dyn_val = _get_dom_value('市盈率(动态)') or _get_dom_value('市盈率（动态）')
                # 页面嵌套布局下 DOM 提取可能命中整个估值卡片文本
                # （"每股收益：…查看明细>>"），必须先校验为纯数字/亏损，否则丢弃走正则回退
                if pe_dyn_val and not re_h.fullmatch(r'[\d.]+|亏损', pe_dyn_val.strip()):
                    pe_dyn_val = None
                if not pe_dyn_val:
                    m = re_h.search(r'市盈率[（(]动态[）)][：:]\s*([\d.]+|亏损)', text)
                    if m: pe_dyn_val = m.group(1)
                if pe_dyn_val: data["pe_dynamic"] = pe_dyn_val

                pe_sta_val = _get_dom_value('市盈率(静态)') or _get_dom_value('市盈率（静态）')
                if pe_sta_val and not re_h.fullmatch(r'[\d.]+|亏损', pe_sta_val.strip()):
                    pe_sta_val = None
                if not pe_sta_val:
                    m = re_h.search(r'市盈率[（(]静态[）)][：:]\s*([\d.]+)', text)
                    if m: pe_sta_val = m.group(1)
                if pe_sta_val:
                    try: data["pe_static"] = float(pe_sta_val)
                    except ValueError: pass

                pb_val = _get_dom_value('市净率')
                if pb_val and not re_h.fullmatch(r'[\d.]+', pb_val.strip()):
                    pb_val = None
                if not pb_val:
                    m = re_h.search(r'市净率[：:]\s*([\d.]+)', text)
                    if m: pb_val = m.group(1)
                if pb_val:
                    try: data["pb"] = float(pb_val)
                    except ValueError: pass

                mcap_val = _get_dom_value('总市值')
                if not mcap_val:
                    m = re_h.search(r'总市值[：:]\s*([\d.]+)亿', text)
                    if m: mcap_val = m.group(1)
                def _parse_yi(raw):
                    """Parse '9.60亿股' / '95亿' / '1.2万亿' into 亿 units."""
                    s = str(raw or "").replace(",", "").replace(" ", "").strip()
                    mult = 1.0
                    if "万亿" in s:
                        mult = 10000.0; s = s.replace("万亿", "")
                    elif "亿" in s:
                        s = s.replace("亿", "")
                    elif "万" in s:
                        mult = 0.0001; s = s.replace("万", "")
                    s = s.replace("股", "").replace("元", "")
                    m_num = re_h.search(r'[\d.]+', s)
                    if not m_num:
                        return None
                    try:
                        return float(m_num.group()) * mult
                    except ValueError:
                        return None

                if mcap_val:
                    parsed_mcap = _parse_yi(mcap_val)
                    if parsed_mcap is not None:
                        data["total_mcap_yi"] = parsed_mcap

                # 分类
                cls_val = _get_dom_value('分类')
                if not cls_val:
                    m = re_h.search(r'分类[：:]\s*(\S+)', text)
                    if m: cls_val = m.group(1)
                if cls_val: data["category"] = cls_val

                # 总股本：优先读 #stockzgb 隐藏值（单位：亿）。
                # 不能用 _get_dom_value('总股本')：会先命中“占总股本比”的单元格。
                ts_val = await page.evaluate(
                    "() => { const el = document.querySelector('#stockzgb'); "
                    "return el && el.value ? el.value : ''; }"
                )
                if not ts_val:
                    m = re_h.search(r'总股本[：:]\s*([\d.]+)\s*亿', text)
                    if m: ts_val = m.group(1) + "亿"
                if ts_val:
                    parsed_ts = _parse_yi(ts_val if "亿" in str(ts_val) else f"{ts_val}亿")
                    if parsed_ts is not None:
                        data["total_shares_yi"] = parsed_ts

                # 流通A股：正文正则优先，避免嵌套表格/单元格串行
                fss_val = None
                m = re_h.search(r'流通A股[：:]\s*([\d.]+)\s*(亿|万)?\s*股?', text)
                if m:
                    fss_val = m.group(1) + (m.group(2) or "亿")
                if not fss_val:
                    fss_val = _get_dom_value('流通A股')
                if fss_val:
                    parsed_fs = _parse_yi(fss_val)
                    if parsed_fs is not None:
                        data["float_shares_yi"] = parsed_fs

                # 质押：正文正则优先（页面为“总质押股份数量：1.07亿股”）
                m = re_h.search(
                    r'质押股份数量[：:]\s*([\d.]+)\s*(万亿|亿|万)?\s*股?', text
                )
                if m:
                    val = float(m.group(1))
                    unit = m.group(2) or ""
                    if unit == "万亿":
                        val *= 10000
                    elif unit == "万":
                        val /= 10000
                    elif not unit:
                        # 无单位时按股处理，转成亿股
                        val /= 1e8
                    data["pledge_shares"] = round(val, 4)

                m = re_h.search(r'质押股份占A股总股本比[：:]\s*([\d.]+)%', text)
                if m:
                    data["pledge_ratio"] = float(m.group(1))

                # 记录解析失败的关键字段
                missing_fields = [f for f in ["pe_dynamic", "pb", "total_mcap_yi", "pledge_ratio"]
                                  if f not in data]
                if missing_fields:
                    import logging
                    logging.getLogger("playwright_service").warning(
                        "fetch_stock_homepage: %s missing fields for %s: %s",
                        code, code, ", ".join(missing_fields)
                    )

                if not data.get("pe_dynamic") and not data.get("total_mcap_yi"):
                    return {"success": False, "error": f"首页未提取到有效数据"}

                return {"success": True, "data": data, "source": "同花顺F10"}

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_stock_equity_history: 股本历史变动（同花顺 equity.html）──
@cached(ttl=3600)
def fetch_stock_equity_history(code: str):
    """
    提取 equity.html 的:
    1. 多期股本结构时序 (A股总股本/流通A股/限售A股)
    2. A股历次股本变动（含变动原因/日期/数量）
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(f"https://basic.10jqka.com.cn/{code}/equity.html",
                                wait_until="domcontentloaded", timeout=15000)
                # 信号等待: 股本结构表渲染完成（至少 2 张表且有数据行）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => { const ts = document.querySelectorAll('table'); return ts.length >= 2 && !!ts[1].querySelectorAll('tr').length; }"
                    ),
                    timeout=12.0,
                )

                result = await page.evaluate("""() => {
                    const ts = document.querySelectorAll('table');
                    const out = { shareStructure: [], historicalChanges: [] };
                    if (ts.length >= 2) {
                        const hds = ts[1].querySelectorAll('th');
                        const dates = Array.from(hds).slice(1).map(d=>d.textContent.trim()).filter(Boolean);
                        for (const tr of ts[1].querySelectorAll('tr')) {
                            const cells = tr.querySelectorAll('td,th');
                            if (cells.length<2) continue;
                            const label = cells[0].textContent.trim();
                            for (let i=1; i<cells.length && i-1<dates.length; i++) {
                                const v = cells[i].textContent.trim();
                                if (v) out.shareStructure.push({date:dates[i-1], label, value:v});
                            }
                        }
                    }
                    for (const table of ts) {
                        if ((table.innerText||'').includes('变动日期') && (table.innerText||'').includes('变动原因')) {
                            for (const tr of table.querySelectorAll('tr')) {
                                const cells = tr.querySelectorAll('td,th');
                                if (cells.length>=5 && /^\\d{4}/.test(cells[0].textContent.trim())) {
                                    out.historicalChanges.push({
                                        date: cells[0].textContent.trim(),
                                        reason: cells[1].textContent.trim(),
                                        totalAfter: cells[2].textContent.trim(),
                                        floatAfter: cells[3].textContent.trim(),
                                        restrictedAfter: cells[4].textContent.trim(),
                                    });
                                }
                            }
                        }
                    }
                    return out;
                }""")
                if not result.get("shareStructure") and not result.get("historicalChanges"):
                    return {"success": False, "error": f"equity.html 无 {code} 数据"}
                return {"success": True, "data": result, "source": "同花顺F10"}
            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_stock_holder: 股东研究（同花顺 holder.html，通过 playwright）──
@cached(ttl=3600)
def fetch_stock_holder(code: str):
    """
    通过 playwright 访问同花顺 F10 holder 页面，提取:
    1. 股东人数多期时序 (10期，含股东人数/环比变化/行业平均/户均流通股/户均流通市值)
    2. 前十大流通股东 (多期，含持股数/增减/占比/质押比例/变动比例)
    3. 前十大股东 (按总股本，含持股数/增减/占比/质押比例/实控人性质)
    4. 退出前十大流通股东列表 (减持信号)
    5. 退出前十大股东列表
    6. 同业股东人数变化对比 (top10 增加/减少最多, 默认隐藏 tab 内嵌表, 数据已在 DOM)
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://basic.10jqka.com.cn/{code}/holder.html",
                    wait_until="domcontentloaded", timeout=15000
                )
                # 信号等待: 股东数据渲染完成（出现股东人数表）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(document.body && (document.body.innerText.includes('股东人数') || document.querySelectorAll('table').length >= 3))"
                    ),
                    timeout=12.0,
                )

                result = await page.evaluate("""() => {
                    const tables = document.querySelectorAll('table');
                    const out = {
                        shareHolderCount: [],
                        top10Holders: [],
                        top10Shareholders: [],
                        exitedFloatHolders: [],
                        exitedShareholders: [],
                        peerComparison: { topIncrease: [], topDecrease: [] }
                    };

                    // Helper: collect date labels from fdates/tdates links
                    // fdates -> 流通股东 period tabs, tdates -> 十大股东 period tabs
                    function collectDates(cls) {
                        const links = document.querySelectorAll('a.' + cls);
                        return Array.from(links).map(a => a.textContent.trim()).filter(Boolean);
                    }
                    const floatDates = collectDates('fdates');
                    const totalDates = collectDates('tdates');

                    // Helper: extract holder rows from a table by header-name mapping
                    // This avoids column-index fragility when optional columns (pledge) exist.
                    function extractHolders(table) {
                        const rows = table.rows;
                        if (rows.length < 2) return [];
                        // find header row: the row containing "机构或基金名称" or "股东名称"
                        let headerRowIdx = -1;
                        for (let i = 0; i < Math.min(rows.length, 3); i++) {
                            const txt = (rows[i].textContent || '').trim();
                            if (txt.includes('机构或基金名称') || txt.includes('股东名称')) {
                                headerRowIdx = i;
                                break;
                            }
                        }
                        if (headerRowIdx < 0) return [];

                        // build column index map from header cell text
                        const headerCells = Array.from(rows[headerRowIdx].querySelectorAll('td, th'));
                        const colMap = {};
                        headerCells.forEach((c, idx) => {
                            const t = (c.textContent || '').trim();
                            if (t.includes('名称')) colMap.name = idx;
                            else if (t.includes('持有数量') || t.includes('持股数')) colMap.shares = idx;
                            else if (t.includes('持股变化') || t.includes('增减')) colMap.change = idx;
                            else if (t.includes('占流通') || t.includes('占总股') || t.includes('占比')) colMap.ratio = idx;
                            else if (t.includes('质押') || t.includes('冻结')) colMap.pledgeRatio = idx;
                            else if (t.includes('变动比例')) colMap.changePct = idx;
                            else if (t.includes('股份类型') || t.includes('持股性质')) colMap.shareType = idx;
                        });

                        const holders = [];
                        for (let r = headerRowIdx + 1; r < rows.length; r++) {
                            const cells = Array.from(rows[r].querySelectorAll('td, th')).map(c => (c.textContent || '').trim());
                            if (cells.length < 3) continue;
                            const name = colMap.name !== undefined ? cells[colMap.name] : cells[0];
                            if (!name || name.includes('机构或基金名称') || name.includes('股东名称')
                                || name.includes('前十大') || name.includes('累计持有')
                                || name.includes('退出')) continue;
                            const holder = { name: name };
                            if (colMap.shares !== undefined) holder.shares = cells[colMap.shares] || '';
                            if (colMap.change !== undefined) holder.change = (cells[colMap.change] || '').slice(0, 40);
                            if (colMap.ratio !== undefined) holder.ratio = cells[colMap.ratio] || '';
                            if (colMap.pledgeRatio !== undefined) holder.pledgeRatio = cells[colMap.pledgeRatio] || '';
                            if (colMap.changePct !== undefined) holder.changePct = cells[colMap.changePct] || '';
                            if (colMap.shareType !== undefined) holder.shareType = cells[colMap.shareType] || '';
                            holders.push(holder);
                        }
                        return holders;
                    }

                    // Helper: classify a table by which h2 section it belongs to
                    const allH2 = document.querySelectorAll('h2');
                    const h2List = Array.from(allH2);
                    function sectionOf(table) {
                        let section = '';
                        for (const h of h2List) {
                            if (h.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING) {
                                section = h.textContent.trim();
                            } else {
                                break;
                            }
                        }
                        return section;
                    }

                    // 1. 股东人数时序: table[1]标签, table[2]日期, table[3]数据
                    if (tables.length >= 4) {
                        const labels = Array.from(tables[1].querySelectorAll('td, th')).map(td => td.textContent.trim());
                        const dates = Array.from(tables[2].querySelectorAll('td, th')).map(td => td.textContent.trim());
                        const dataRows = [];
                        for (const tr of tables[3].querySelectorAll('tr')) {
                            const cells = Array.from(tr.querySelectorAll('td, th')).map(td => td.textContent.trim());
                            dataRows.push(cells);
                        }
                        for (let i = 0; i < dates.length && i < 10; i++) {
                            const entry = { date: dates[i] };
                            for (let j = 0; j < labels.length && j < dataRows.length; j++) {
                                if (i < dataRows[j].length) {
                                    entry[labels[j].replace(/\\s+/g, '_')] = dataRows[j][i];
                                }
                            }
                            out.shareHolderCount.push(entry);
                        }
                    }

                    // 2 & 3. 十大流通股东 + 十大股东: classify by section, attach dates from fdates/tdates
                    let floatIdx = 0;
                    let totalIdx = 0;
                    for (let ti = 0; ti < tables.length; ti++) {
                        const table = tables[ti];
                        const section = sectionOf(table);
                        if (!section) continue;
                        if (section.includes('股东人数')) continue;
                        if (section.includes('同业')) continue;
                        if (table.rows.length < 3) continue;

                        const summary = (table.rows[0]?.textContent || '').trim().slice(0, 200);
                        const holders = extractHolders(table);
                        if (holders.length === 0) continue;

                        if (section.includes('流通')) {
                            const period = floatIdx < floatDates.length ? floatDates[floatIdx] : '';
                            floatIdx++;
                            out.top10Holders.push({ summary: summary, period: period, holders: holders });
                        } else if (section.includes('十大股东')) {
                            const period = totalIdx < totalDates.length ? totalDates[totalIdx] : '';
                            totalIdx++;
                            out.top10Shareholders.push({ summary: summary, period: period, holders: holders });
                        }
                    }

                    // 4 & 5. 退出前十大: tables whose text contains "退出前十大"
                    for (let ti = 0; ti < tables.length; ti++) {
                        const table = tables[ti];
                        const txt = (table.textContent || '').trim();
                        if (txt.includes('退出前十大流通股东')) {
                            const holders = extractHolders(table);
                            for (const h of holders) out.exitedFloatHolders.push(h);
                        } else if (txt.includes('退出前十大股东')) {
                            const holders = extractHolders(table);
                            for (const h of holders) out.exitedShareholders.push(h);
                        }
                    }

                    // 6. 同业股东人数变化对比: 表头含"股东人数"+"增减量"
                    // 标题格式: "同行业股东人数增减量前10名" / "同行业股东人数增减量后10名"
                    // (该区块在 chart_nav "股东人数增减排名" tab 下, 默认隐藏但数据已在 DOM,
                    //   h2 section 仍为"股东人数", 故按表头文本而非 section 匹配)
                    const tcode = (document.getElementById('stockCode')?.value || '').trim();
                    for (let ti = 0; ti < tables.length; ti++) {
                        const table = tables[ti];
                        const head = (table.rows[0]?.textContent || '').trim();
                        if (!head.includes('股东人数') || !head.includes('增减量')) continue;
                        const isDecrease = head.includes('后10名');
                        const rows = [];
                        for (const tr of table.querySelectorAll('tr')) {
                            const cells = Array.from(tr.querySelectorAll('td, th')).map(td => td.textContent.trim());
                            if (cells.length >= 3) rows.push(cells);
                        }
                        const target = isDecrease ? out.peerComparison.topDecrease : out.peerComparison.topIncrease;
                        for (const r of rows.slice(1)) {
                            // 跳过标题行/表头行(标题含"增减量", 表头含"股票简称"/"股东人数")
                            if (!r[0]) continue;
                            if (r[0].includes('增减量') || r[0].includes('股票简称') || r[0].includes('股东人数')) continue;
                            if (r[0] !== tcode) {
                                target.push({ name: r[0], count: r[1] || '', change: r[2] || '' });
                            }
                        }
                    }

                    return out;
                }""")

                if not result.get("shareHolderCount") and not result.get("top10Holders"):
                    return {"success": False, "error": f"holder.html 无 {code} 股东数据"}

                return {"success": True, "data": result, "source": "同花顺F10"}

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_stock_position: 主力持仓/机构持股（同花顺 position 页面）──
# marketid 复用 _infer_marketid（旧版 F10 #marketId 官方值提取: 17/33/18/34/151）。
# 实测 basicapi 接口不校验 marketid（只认 code），此处保持与分红接口同规则统一。

@cached(ttl=3600)
def fetch_stock_position(code: str):
    """
    通过 playwright 访问同花顺主力持仓页面，提取:
    1. 机构持股汇总（5期: 机构数量/累计持仓/持仓比例/变化）
    2. 机构持股明细（各机构名称/类型/持股数/增减/占比）
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})

                # 根据代码前缀决定 marketid（与分红接口同一套规则）
                marketid = _infer_marketid(code)
                url = (f"https://basic.10jqka.com.cn/astockpc/astockmain/index.html"
                       f"#/position?code={code}&marketid={marketid}&code_name=")

                await page.goto(url, wait_until="domcontentloaded", timeout=12000)
                # 信号等待: 机构持股汇总表出现且行数>=6（提取逻辑要求）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => { const t = document.querySelectorAll('table')[0]; return !!t && t.querySelectorAll('tr').length >= 6; }"
                    ),
                    timeout=8.0,
                )

                result = await page.evaluate("""() => {
                    const tables = document.querySelectorAll('table');
                    const out = { institutionSummary: [], institutionDetail: [], periods: [] };

                    // 1. 机构持股汇总 table[0]: 主力进出\报告期 + 5期数据
                    if (tables.length >= 1) {
                        const trs = tables[0].querySelectorAll('tr');
                        if (trs.length >= 6) {
                            // 表头: 报告期
                            const headers = trs[0].querySelectorAll('td, th');
                            const periods = Array.from(headers).slice(1).map(h => h.textContent.trim()).filter(Boolean);
                            out.periods = periods;
                            // 各行数据
                            const labels = ['机构数量(家)', '累计持有数量(股)', '累计市值(元)', '持仓比例', '较上期变化(股)'];
                            for (let i = 1; i < trs.length && i-1 < labels.length; i++) {
                                const cells = trs[i].querySelectorAll('td, th');
                                for (let j = 1; j < cells.length && j-1 < periods.length; j++) {
                                    out.institutionSummary.push({
                                        period: periods[j-1],
                                        label: labels[i-1],
                                        value: cells[j].textContent.trim()
                                    });
                                }
                            }
                        }
                    }

                    // 2. 机构持股明细 table[1]: 机构或基金名称/类型/持股/占比/增减
                    if (tables.length >= 2) {
                        for (const tr of tables[1].querySelectorAll('tr')) {
                            const cells = tr.querySelectorAll('td, th');
                            if (cells.length >= 6) {
                                const name = cells[0].textContent.trim();
                                if (!name || name.includes('机构或基金名称')) continue;
                                out.institutionDetail.push({
                                    name: name,
                                    type: cells[1].textContent.trim(),
                                    shares: cells[2].textContent.trim(),
                                    marketValue: cells[3].textContent.trim(),
                                    ratio: cells[4].textContent.trim(),
                                    change: cells[5].textContent.trim()
                                });
                            }
                        }
                    }

                    return out;
                }""")

                if not result.get("institutionSummary") and not result.get("institutionDetail"):
                    return {"success": False, "error": f"position 无 {code} 持仓数据"}
                periods = result.get("periods") or []
                result["institutionDetailPeriod"] = str(periods[0] or "") if periods else ""

                return {"success": True, "data": result, "source": "同花顺F10"}

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 14. 季频成长+现金流（同花顺 finance.html，通过 playwright）──
@cached(ttl=3600)
def _normalize_financial_changes(raw_changes) -> list[dict]:
    """Flatten 指标变动说明 tables while preserving each table's report period.

    New page extraction returns ``[{"period": "2026-06-30", "rows": [...]}, ...]``
    (the table's id is ``data_YYYY-MM-DD``).  Legacy list-of-rows input is still
    accepted, but its rows keep period="" so the renderer marks them unknown
    instead of mis-attributing them to the latest matrix period.
    """
    changes_data: list[dict] = []
    for change_table in raw_changes or []:
        if isinstance(change_table, dict):
            table_period = str(change_table.get("period") or "").strip()
            table_rows = change_table.get("rows") or []
        else:
            table_period = ""
            table_rows = change_table or []
        if not (
            len(table_period) == 10
            and table_period[4] == "-"
            and table_period[7] == "-"
            and table_period[:4].isdigit()
            and table_period[5:7].isdigit()
            and table_period[8:10].isdigit()
        ):
            table_period = ""
        for r in table_rows[1:]:  # skip header
            if len(r) >= 5:
                changes_data.append({
                    "subject": r[0],
                    "current": r[1],
                    "previous": r[2],
                    "change_pct": r[3],
                    "reason": str(r[4])[:150],
                    "period": table_period,
                })
    return changes_data


def fetch_financial_quarterly(code: str):
    """
    通过 playwright 访问同花顺 F10 finance 页面，提取:
    1. 财务指标矩阵 (29 个指标 × 最近 8 期，覆盖成长/每股/盈利/运营/偿债五大维度)
    2. 指标变动说明 (5 个子表：成长/盈利/负债/运营/现金流，含变动原因文字说明)
    3. 财务报告审计意见 (最近 4 年年报审计意见)
    4. 资产负债构成 (资产 6 行 + 负债 5 行)
    5. 三大报表全量科目明细 (资产负债表/利润表/现金流量表, 全量期数, 经 getFinanceEdit.php)
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://basic.10jqka.com.cn/{code}/finance.html",
                    wait_until="domcontentloaded", timeout=20000
                )
                # 信号等待: 财务指标矩阵表渲染完成（提取逻辑要求 tables>=5）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate("() => document.querySelectorAll('table').length >= 5"),
                    timeout=14.0,
                )

                # === 1. 财务指标矩阵 + 2. 指标变动说明 + 3. 审计意见 + 4. 资产负债构成 ===
                raw = await page.evaluate("""() => {
                    const tables = document.querySelectorAll('table');
                    const out = { matrix: null, changes: [], audit: [], assets: [], liabilities: [] };

                    // --- 1. 财务指标矩阵 ---
                    if (tables.length >= 5) {
                        const labels = Array.from(tables[1].querySelectorAll('td, th')).map(td => td.textContent.trim());
                        const dates = Array.from(tables[2].querySelectorAll('td, th')).map(td => td.textContent.trim());
                        const dataRows = [];
                        for (const tr of tables[4].querySelectorAll('tr')) {
                            const cells = Array.from(tr.querySelectorAll('td, th')).map(td => td.textContent.trim());
                            dataRows.push(cells);
                        }
                        out.matrix = { labels, dates, dataRows };
                    }

                    // --- 2. 指标变动说明: header 含"变动科目"+"变动原因"的表格 ---
                    // 每张表的 id 是 data_YYYY-MM-DD，对应一个独立报告期；必须保留
                    // 该期间，不能把多张表的行混在一起后统一当成最新期。
                    for (const t of tables) {
                        const headerText = (t.rows[0]?.textContent || '').trim();
                        if (headerText.includes('变动科目') && headerText.includes('变动原因')) {
                            const rows = [];
                            for (const tr of t.querySelectorAll('tr')) {
                                const cells = Array.from(tr.querySelectorAll('th, td')).map(c => c.textContent.trim());
                                if (cells.length >= 5) rows.push(cells);
                            }
                            if (rows.length > 1) {
                                const rawId = t.id || '';
                                const tablePeriod = rawId.startsWith('data_') ? rawId.slice(5) : '';
                                out.changes.push({ period: tablePeriod, rows: rows });
                            }
                        }
                    }

                    // --- 3. 审计意见: header 含"年份"+"审计意见" ---
                    for (const t of tables) {
                        const headerText = (t.rows[0]?.textContent || '').trim();
                        if (headerText.includes('年份') && headerText.includes('审计意见')) {
                            for (let ri = 1; ri < t.rows.length; ri++) {  // skip header row
                                const cells = Array.from(t.rows[ri].querySelectorAll('td, th')).map(c => c.textContent.trim());
                                if (cells.length >= 6 && cells[0] && cells[0] !== '年份') out.audit.push({
                                    year: cells[0], q1: cells[1], mid: cells[2],
                                    q3: cells[3], annual: cells[4], opinion: cells[5]
                                });
                            }
                            break;
                        }
                    }

                    // --- 4. 资产负债构成: header 含"科目"+"金额"，不含"变动" ---
                    for (const t of tables) {
                        const headerText = (t.rows[0]?.textContent || '').trim();
                        if (headerText.includes('科目') && headerText.includes('金额') && !headerText.includes('变动')) {
                            const rows = [];
                            for (let ri = 1; ri < t.rows.length; ri++) {  // skip header row
                                const cells = Array.from(t.rows[ri].querySelectorAll('td, th')).map(c => c.textContent.trim());
                                if (cells.length >= 2 && cells[0] && cells[0] !== '科目') rows.push({ name: cells[0], value: cells[1] });
                            }
                            // 区分资产表 vs 负债表：资产表含"流动资产"或"资产总计"
                            const allText = rows.map(r => r.name).join('');
                            if (allText.includes('资产总计') || allText.includes('流动资产')) {
                                out.assets = rows;
                            } else if (allText.includes('负债总计') || allText.includes('流动负债')) {
                                out.liabilities = rows;
                            }
                        }
                    }

                    return out;
                }""")

                if not raw or not raw.get("matrix"):
                    return {"success": False, "error": "未找到财务数据表格"}

                matrix = raw["matrix"]
                labels = matrix["labels"]
                dates = matrix["dates"]
                dataRows = matrix["dataRows"]

                # 找各指标的行索引
                def idx_of(keywords):
                    for i, lbl in enumerate(labels):
                        if any(k in lbl for k in keywords):
                            return i
                    return None

                # 全部 29 个指标的行索引映射
                indicator_map = {
                    # 成长能力 (7)
                    "NetProfit": ["净利润(元)"],
                    "YOYNI": ["净利润同比增长率"],
                    "CoreProfit": ["扣非净利润(元)"],
                    "YOYCoreProfit": ["扣非净利润同比增长率"],
                    "Revenue": ["营业总收入(元)"],
                    "YOYRevenue": ["营业总收入同比增长率"],
                    # 每股指标 (5)
                    "EPS": ["基本每股收益(元)"],
                    "BPS": ["每股净资产(元)"],
                    "CapitalReserve": ["每股资本公积金(元)"],
                    "RetainedEarning": ["每股未分配利润(元)"],
                    "CFPS": ["每股经营现金流(元)"],
                    # 盈利能力 (4)
                    "NetMargin": ["销售净利率"],
                    "GrossMargin": ["销售毛利率"],
                    "ROE": ["净资产收益率"],
                    "ROEDiluted": ["净资产收益率-摊薄"],
                    # 运营能力 (4)
                    "OperatingCycle": ["营业周期"],
                    "InventoryTurnover": ["存货周转率"],
                    "InventoryDays": ["存货周转天数"],
                    "ReceivableDays": ["应收账款周转天数"],
                    # 偿债能力 (5)
                    "CurrentRatio": ["流动比率"],
                    "QuickRatio": ["速动比率"],
                    "ConservativeQuickRatio": ["保守速动比率"],
                    "EquityRatio": ["产权比率"],
                    "DebtRatio": ["资产负债率"],
                }

                idx_map = {}
                for key, keywords in indicator_map.items():
                    idx = idx_of(keywords)
                    if idx is not None:
                        idx_map[key] = idx

                # 辅助: 解析数值字符串 ("53.95亿" -> 53.95, "48.74亿" -> 48.74)
                import re
                def parse_val(s):
                    if not s or s == "--" or s == "-":
                        return None
                    s = s.replace(",", "").replace(" ", "").replace("\u00a0", "")
                    neg = 1
                    if s.startswith("-"):
                        neg = -1
                        s = s[1:]
                    unit = 1
                    if "万亿" in s:
                        unit = 1e4  # convert to 亿
                        s = s.replace("万亿", "")
                    elif "亿" in s:
                        unit = 1
                        s = s.replace("亿", "")
                    elif "万" in s:
                        unit = 0.0001  # 万 -> 亿
                        s = s.replace("万", "")
                    m = re.search(r'[-]?[\d.]+', s)
                    if m:
                        try:
                            return round(neg * float(m.group()) * unit, 4)
                        except ValueError:
                            return None
                    return None

                # 取最近 8 期数据
                max_cols = min(len(dates), len(dataRows[0]) if dataRows else 0)
                num_periods = min(8, max_cols)
                results = []
                for col in range(0, num_periods):
                    ds = dates[col] if col < len(dates) else ""
                    # 提取季度标识
                    period = ""
                    if len(ds) >= 7:
                        ym = ds[:7]
                        try:
                            from datetime import datetime
                            dt = datetime.strptime(ym, "%Y-%m")
                            q = (dt.month - 1) // 3 + 1
                            period = f"{dt.year}Q{q}"
                        except ValueError:
                            period = ds[:7]

                    entry = {"period": period, "report_date": ds}

                    def row_val(idx, col):
                        if idx is not None and idx < len(dataRows) and col < len(dataRows[idx]):
                            return parse_val(dataRows[idx][col])
                        return None

                    # 抓全部 29 个指标
                    for key, idx in idx_map.items():
                        val = row_val(idx, col)
                        if val is not None:
                            entry[key] = round(val, 4) if abs(val) > 100 else round(val, 2)
                            # 百分比指标加 _label
                            if key in ("YOYNI", "YOYCoreProfit", "YOYRevenue", "ROE", "ROEDiluted",
                                       "NetMargin", "GrossMargin", "DebtRatio"):
                                entry[f"{key}_label"] = f"{val:+.2f}%" if key.startswith("YOY") else f"{val:.2f}%"

                    # 经营现金流/净利润比 (CFPS / EPS)
                    if entry.get("CFPS") and entry.get("EPS") and entry["EPS"] != 0:
                        entry["CFOToNP"] = round(entry["CFPS"] / entry["EPS"], 4)

                    results.append(entry)

                if not results:
                    return {"success": False, "error": f"finance.html 无 {code} 财务数据"}

                # 构建 summary（最新一期）
                latest = results[0]
                summary = {}
                for key, label in [
                    ("YOYNI_label", "净利润同比"),
                    ("YOYRevenue_label", "营收同比"),
                    ("YOYCoreProfit_label", "扣非净利润同比"),
                    ("ROE_label", "ROE"),
                    ("GrossMargin_label", "毛利率"),
                    ("NetMargin_label", "净利率"),
                    ("DebtRatio_label", "资产负债率"),
                    ("CFOToNP", "经营现金流/净利润"),
                ]:
                    if latest.get(key):
                        summary[label] = latest[key]
                if latest.get("EPS"):
                    summary["每股收益"] = latest["EPS"]

                # === 2. 指标变动说明 ===
                changes_data = _normalize_financial_changes(raw.get("changes", []))

                # === 3. 审计意见 ===
                audit_data = raw.get("audit", [])

                # === 4. 资产负债构成 ===
                assets_data = raw.get("assets", [])
                liabilities_data = raw.get("liabilities", [])

                # === 5. 三大报表全量科目明细（finance.html 页签点击 + Chrome 请求拦截）===
                statements = await _fetch_three_statements(page, code)

                return {
                    "success": True,
                    "data": results,
                    "rows": len(results),
                    "source": "同花顺F10",
                    "summary": summary,
                    "changes": changes_data,
                    "audit": audit_data,
                    "assets": assets_data,
                    "liabilities": liabilities_data,
                    "balance_sheet": statements.get("balanceSheet"),
                    "income_statement": statements.get("incomeState"),
                    "cash_flow": statements.get("cashFlow"),
                }

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ═══════════════════════════════════════════════════════════════
# 三大报表全量科目明细（finance.html 侧边栏 debt/benefit/cash 页签）
# 页面经 Chrome 真实请求 api/stock/finance/{code}_{debt|benefit|cash}.json，
# 响应 flashData 内含 title（科目+单位+层级）与 report（报告期+各科目多期数值）。
# 此处点击页签拦截该请求解析，数据全经 Chrome，不走 HTTP。
# ═══════════════════════════════════════════════════════════════

_REPORT_TYPE_TO_URL = {
    "balanceSheet": "debt",    # 资产负债表
    "incomeState": "benefit",  # 利润表
    "cashFlow": "cash",        # 现金流量表
}

# flashData 内数值字符串形如 "2620.96亿" / "-45.21万" / "1.3"（百分比等无后缀）
def _parse_statement_value(raw) -> float | None:
    """把带单位字符串转成亿为单位数值；无单位/纯数字原样返回。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("亿"):
            return float(s[:-1])
        if s.endswith("万"):
            return float(s[:-1]) / 1e4
        return float(s)
    except ValueError:
        return None


def _parse_statement_flash(response_text: str) -> dict | None:
    """解析 api/stock/finance/*.json 响应 → {periods, items, yoy}。

    响应为两层 JSON：外层 {"flashData": "<内层 JSON 字符串>", "fieldflashData": "..."}，
    内层含 title（科目+单位+层级）与 report（报告期+各科目多期数值）。
    """
    try:
        outer = json.loads(response_text)
        inner_str = outer.get("flashData") if isinstance(outer, dict) else response_text
        fd = json.loads(inner_str) if isinstance(inner_str, str) else inner_str
    except (ValueError, TypeError):
        return None
    title = fd.get("title") or []
    report = fd.get("report") or []
    if not title or not report:
        return None
    # report[0] = 报告期；report[i] = title[i] 科目的各期数值（同花顺单位为元/万/亿字符串）
    periods = [str(p) for p in report[0]]
    items: dict = {}
    yoy: dict = {}
    ry = fd.get("report_yoy") or fd.get("yoy")
    for i in range(1, min(len(report), len(title))):
        t = title[i]
        name = t[0] if isinstance(t, (list, tuple)) else str(t)
        if not name:
            continue
        raw_row = report[i]
        vals = []
        for v in raw_row:
            parsed = _parse_statement_value(v)
            vals.append(parsed if parsed is not None else v)
        items[name] = vals
        if ry and i < len(ry):
            yoy_row = ry[i]
            yoy[name] = [float(v) for v in yoy_row if isinstance(v, (int, float))]
    return {
        "periods": periods,
        "items": items,
        "yoy": yoy if yoy else None,
        "rows": len(items),
        "total_periods": len(periods),
    }


async def _fetch_three_statements(
    page,
    code: str,
    classes: tuple[str, ...] = ("balanceSheet", "incomeState", "cashFlow"),
) -> dict:
    """在已打开的 finance.html 上点击资产负债表/利润表/现金流量表页签，
    拦截 Chrome 对 api/stock/finance/{code}_{type}.json 的响应，解析全量科目明细。

    Returns:
        {"balanceSheet": {...}, "incomeState": {...}, "cashFlow": {...}}
        每个报表: {"periods": [报告期...], "items": {科目: [亿数值...]}, "yoy": {...} | None}
        任一步骤失败返回空 dict（不影响指标矩阵等主数据）。
    """
    import asyncio
    try:
        result = {}

        async def _capture_one(cls: str) -> None:
            url_key = _REPORT_TYPE_TO_URL[cls]
            captured: dict = {}

            def on_response(resp):
                if resp.url.endswith(f"/{code}_{url_key}.json"):
                    captured["resp"] = resp

            page.on("response", on_response)
            try:
                clicked = await page.evaluate("""(args) => {
                    const [name, url_key] = args;
                    for (const a of document.querySelectorAll('#cwzbDemo .sidenav a[data-name], #cwzbTable .sidenav a[data-name], .sidenav a[data-name]')) {
                        if ((a.getAttribute('data-name') || '') === url_key) {
                            a.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                            return true;
                        }
                    }
                    return false;
                }""", [cls, url_key])
                if not clicked:
                    logger.warning("statement tab %s not found on finance page", url_key)
                    result[cls] = None
                    return
                # 轮询等待响应到达（最多 ~20s），到达后再异步读文本
                for _ in range(80):
                    if "resp" in captured:
                        try:
                            text = await captured["resp"].text()
                        except Exception as e:
                            logger.warning("read %s json failed: %s", url_key, str(e)[:100])
                            result[cls] = None
                            return
                        parsed = _parse_statement_flash(text)
                        result[cls] = parsed if parsed else None
                        return
                    await asyncio.sleep(0.25)
                logger.warning("statement %s json not captured for %s", url_key, code)
                result[cls] = None
            finally:
                page.remove_listener("response", on_response)

        for cls in classes:
            if cls in _REPORT_TYPE_TO_URL:
                await _capture_one(cls)

        return result
    except Exception as e:
        logger.warning("fetch three statements failed for %s: %s", code, str(e)[:200])
        return {}


# ── fetch_f10_snapshot: 同花顺 F10 单页全量动态快照 ──
_F10_SNAPSHOT_PAGES = {
    "finance": "finance.html",
    "operate": "operate.html",
    "worth": "worth.html",
    "holder": "holder.html",
    "company": "company.html",
    "event": "event.html",
    "position": "position.html",
    "news": "news.html",
    "concept": "concept.html",
}


@cached(ttl=3600)
def fetch_f10_snapshot(code: str, page: str = "finance"):
    """Capture every tab/table/XHR on one 同花顺 F10 page.

    ``page`` selects the entry point only (finance/operate/worth/holder/company/
    event/position/news/concept); tab discovery inside each page stays dynamic
    and name-agnostic.  ``all`` is handled by the caller by fanning out one
    request per page, so the service never needs a tab whitelist.
    """
    page_name = str(page or "finance").strip().lower()
    slug = _F10_SNAPSHOT_PAGES.get(page_name)
    if slug is None:
        return {
            "success": False,
            "error": (
                f"未知 F10 页面: {page!r}；可选 "
                f"{sorted(_F10_SNAPSHOT_PAGES)}"
            ),
        }
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            pw_page = None
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                pw_page = await ctx.new_page()
                await pw_page.set_viewport_size({"width": 1600, "height": 1000})
                responses = []
                response_tasks = set()

                async def _capture_response(resp):
                    try:
                        if "10jqka.com.cn" not in resp.url:
                            return
                        if resp.request.resource_type not in ("xhr", "fetch"):
                            return
                        if len(responses) >= 120:
                            return
                        body = await resp.text()
                        if body:
                            responses.append({"url": resp.url, "body": body[:200_000]})
                    except Exception:
                        return

                def _on_response(resp):
                    task = asyncio.create_task(_capture_response(resp))
                    response_tasks.add(task)
                    task.add_done_callback(response_tasks.discard)

                pw_page.on("response", _on_response)
                await pw_page.goto(
                    f"https://basic.10jqka.com.cn/{code}/{slug}",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await _wait_for_ready(
                    pw_page,
                    lambda: pw_page.evaluate(
                        "() => document.querySelectorAll('table').length >= 1"
                        " || (document.body && document.body.innerText.length > 500)"
                    ),
                    timeout=15.0,
                )
                await pw_page.wait_for_timeout(800)

                tabs = []
                seen_tables = set()
                texts = []
                seen_texts = set()

                async def capture_tables(label, depth):
                    # Capture visible tables together with a *group* key.
                    # 同花顺 F10 的宽表使用冻结首列: 指标名、期间表头、数值
                    # 分别位于同一个 scroll container 下的不同 <table>。只抓
                    # 单张表会拿到没有指标名的数字，所以调用方按 group 合并。
                    tables = await pw_page.evaluate("""() => {
                        const visible = (el) => {
                            const style = getComputedStyle(el);
                            if (style.display === 'none' ||
                                style.visibility === 'hidden' ||
                                style.opacity === '0') return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 1 && r.height > 1;
                        };
                        const groupOf = (t) => {
                            // Use the broadest table container (2..8 tables) so
                            // frozen-label, header and value tables share one
                            // group even when nested in different sub-wrappers.
                            let n = t.parentElement, best = '';
                            for (let i = 0; i < 8 && n; i++) {
                                const count = n.querySelectorAll('table').length;
                                if (count >= 2 && count <= 8) {
                                    const cls = typeof n.className === 'string'
                                        ? n.className.trim() : '';
                                    const id = n.id ? '#' + n.id : '';
                                    best = n.tagName + id + (cls
                                        ? '.' + cls.split(/\\s+/).join('.') : '');
                                }
                                n = n.parentElement;
                            }
                            return best;
                        };
                        const captionOf = (t, rows) => {
                            if (!rows.length) return '';
                            const first = rows[0].join(' ');
                            if (!first) return '';
                            let n = t.parentElement;
                            for (let i = 0; i < 4 && n; i++) {
                                const text = (n.innerText || '')
                                    .trim().replace(/\\s+/g, ' ');
                                const idx = text.indexOf(first);
                                if (idx > 0) {
                                    const cap = text.slice(0, idx).trim();
                                    if (
                                        !cap ||
                                        cap.length > 60 ||
                                        (cap.match(/：/g) || []).length > 1
                                    ) {
                                        return '';
                                    }
                                    return cap;
                                }
                                n = n.parentElement;
                            }
                            return '';
                        };
                        const out = [];
                        for (const t of document.querySelectorAll('table')) {
                            if (!visible(t)) continue;
                            const rows = [];
                            for (const tr of t.querySelectorAll('tr')) {
                                const cells = [...tr.querySelectorAll('td,th')]
                                    .map(c => (c.innerText || '')
                                        .trim().replace(/\\s+/g, ' '));
                                if (cells.length) rows.push(cells);
                            }
                            const max_cols = rows.reduce(
                                (n, r) => Math.max(n, r.length), 0
                            );
                            // Layout/nested tables with hundreds of columns are
                            // flattened row matrices, not indicators.  Small
                            // parent tables (e.g. company profile) are kept.
                            if (t.querySelector('table') &&
                                (max_cols > 30 || rows.length > 80)) {
                                continue;
                            }
                            const cell_count = rows.reduce(
                                (n, r) => n + r.length, 0
                            );
                            if (cell_count < 2) continue;
                            out.push({
                                rows: rows,
                                group: groupOf(t),
                                caption: captionOf(t, rows),
                            });
                        }
                        return out;
                    }""")
                    for table in tables or []:
                        rows = table.get("rows") or []
                        group = str(table.get("group") or "")
                        caption = str(table.get("caption") or "")
                        # Keep identical rows per (tab, group, caption) so every
                        # tab's frozen-label/header/value group stays complete.
                        key = (
                            label,
                            group,
                            caption,
                            json.dumps(rows, ensure_ascii=False),
                        )
                        if key in seen_tables:
                            continue
                        seen_tables.add(key)
                        tabs.append({
                            "label": str(label or ""),
                            "depth": int(depth),
                            "group": group,
                            "caption": caption,
                            "rows": rows,
                        })

                async def table_signature():
                    return await pw_page.evaluate("""() => {
                        let h = 0;
                        for (const t of document.querySelectorAll('table')) {
                            const s = t.innerText || '';
                            for (let i = 0; i < s.length; i++) {
                                h = ((h << 5) - h + s.charCodeAt(i)) | 0;
                            }
                        }
                        return h;
                    }""")

                async def content_signature():
                    # Include body text so list/div-rendered pages (news, event)
                    # also register a change, not only <table> pages.
                    return await pw_page.evaluate("""() => {
                        let h = 0;
                        const text = (document.body && document.body.innerText) || '';
                        for (let i = 0; i < text.length; i++) {
                            h = ((h << 5) - h + text.charCodeAt(i)) | 0;
                        }
                        for (const t of document.querySelectorAll('table')) {
                            const s = t.innerText || '';
                            for (let i = 0; i < s.length; i++) {
                                h = ((h << 5) - h + s.charCodeAt(i)) | 0;
                            }
                        }
                        return h;
                    }""")

                async def capture_texts(label):
                    # Generic free-text capture: sections such as 经营评述、题材要点、
                    # 公司详细情况、违规处理 live in divs, not tables.  Keep
                    # leaf-ish blocks, drop navigation/disclaimer chrome, and
                    # attach the nearest short heading plus an explicit date when
                    # present.  Point-in-time filtering happens in the tool.
                    blocks = await pw_page.evaluate("""() => {
                        const out = [];
                        const visible = (el) => {
                            const style = getComputedStyle(el);
                            if (style.display === 'none' ||
                                style.visibility === 'hidden' ||
                                style.opacity === '0') return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 2 && r.height > 2;
                        };
                        const chrome = [
                            '免责声明', 'i问董秘', '最新动态', '同花顺F10',
                            '返回顶部', 'All Rights Reserved', '查看更多',
                            '展开>>', '谢谢您的支持', '上一页', '下一页'
                        ];
                        const blocks = [];
                        for (const el of document.querySelectorAll(
                            'div,p,dd,section,article,li'
                        )) {
                            if (el.closest('table')) continue;
                            if (el.closest('script,style,noscript')) continue;
                            // Section wrappers that contain tables mix table
                            // values into the prose; keep the inner paragraphs.
                            if (el.querySelector('table')) continue;
                            if (!visible(el)) continue;
                            const text = (el.innerText || '')
                                .trim().replace(/\\s+/g, ' ');
                            if (text.length < 40 || text.length > 1600) continue;
                            if (chrome.some(s => text.includes(s))) continue;
                            if (text.includes('{') && text.includes('display'))
                                continue;
                            // Leaf-ish only: avoid capturing a parent wrapper
                            // whose text is just the concatenation of children.
                            if ([...el.children].some(child => {
                                const childText = (child.innerText || '')
                                    .trim().replace(/\\s+/g, ' ');
                                return childText.length >= text.length * 0.7;
                            })) continue;
                            // Prefer the outer block: skip blocks whose text is
                            // already contained in an earlier captured block.
                            if (blocks.some(b =>
                                b.text.includes(text) || text.includes(b.text)
                            )) continue;
                            let caption = '';
                            let n = el;
                            for (let i = 0; i < 5 && n && !caption; i++) {
                                const heading = n.querySelector(
                                    ':scope > h1, :scope > h2, :scope > h3,'
                                    + ' :scope > h4, :scope > .title,'
                                    + ' :scope > .subtitle'
                                );
                                if (heading) {
                                    const t = (heading.innerText || '')
                                        .trim().replace(/\\s+/g, ' ');
                                    if (t && t.length <= 40) caption = t;
                                }
                                if (!caption) {
                                    let prev = n.previousElementSibling;
                                    while (prev) {
                                        const t = (prev.innerText || '')
                                            .trim().replace(/\\s+/g, ' ');
                                        if (t && t.length <= 30 &&
                                            !t.includes('{') &&
                                            !chrome.some(s => t.includes(s))) {
                                            caption = t;
                                            break;
                                        }
                                        prev = prev.previousElementSibling;
                                    }
                                }
                                n = n.parentElement;
                            }
                            const dateMatch = text.match(
                                /(20\\d{2})[-/](\\d{1,2})[-/](\\d{1,2})/
                            );
                            const date = dateMatch
                                ? dateMatch[1] + '-'
                                    + String(dateMatch[2]).padStart(2, '0') + '-'
                                    + String(dateMatch[3]).padStart(2, '0')
                                : '';
                            blocks.push({
                                caption: caption,
                                date: date,
                                text: text.slice(0, 1600),
                            });
                            if (blocks.length >= 40) break;
                        }
                        return blocks;
                    }""")
                    for block in blocks or []:
                        text = str(block.get("text") or "")
                        key = text[:160]
                        if key in seen_texts:
                            continue
                        seen_texts.add(key)
                        texts.append({
                            "label": str(label or ""),
                            "caption": str(block.get("caption") or ""),
                            "date": str(block.get("date") or ""),
                            "text": text,
                        })

                async def discover_candidates():
                    # Restrict discovery to the financial-table widget (the
                    # largest table's 6th ancestor), not the whole page: this
                    # keeps top navigation (which loads other F10 pages) out.
                    # Inside it, any visible short javascript/#/onclick anchor
                    # in a list is a tab candidate; date pager cells are
                    # skipped.  No tab names are hardcoded.
                    return await pw_page.evaluate("""() => {
                        const tables = [...document.querySelectorAll('table')];
                        if (!tables.length) return [];
                        let biggest = tables[0];
                        for (const t of tables) {
                            if (t.querySelectorAll('td,th').length >
                                biggest.querySelectorAll('td,th').length) {
                                biggest = t;
                            }
                        }
                        let root = biggest;
                        for (let i = 0; i < 6 && root.parentElement; i++) {
                            root = root.parentElement;
                        }
                        const out = [];
                        const seen = new Set();
                        const skip = ['登录', '注册', '开户', '下载', '客服',
                                      '反馈', 'APP', '返回顶部', '换肤'];
                        const isDate = (s) =>
                            /^\\d{4}([-/]\\d{1,2}([-/]\\d{1,2})?)?$/.test(s);
                        for (const el of root.querySelectorAll(
                            'a,button,[role="tab"],[onclick]'
                        )) {
                            if (el.closest('table')) continue;
                            // Top navigation / footer / section-jump chrome is
                            // not a table tab.  Exclude it by structural
                            // landmark (not by indicator/tab name).
                            if (el.closest(
                                'header,footer,.header,.nav,.topbar,'
                                + '#header,#footer'
                            )) continue;
                            const style = getComputedStyle(el);
                            if (style.display === 'none' ||
                                style.visibility === 'hidden') continue;
                            const rect = el.getBoundingClientRect();
                            if (rect.width < 2 || rect.height < 2) continue;
                            const text = (el.innerText || '')
                                .trim().replace(/\\s+/g, ' ');
                            if (!text || text.length > 24) continue;
                            if (isDate(text)) continue;
                            if (skip.some(s => text.includes(s))) continue;
                            const href = el.getAttribute('href') || '';
                            if (href.startsWith('http') || href.startsWith('/'))
                                continue;
                            // Pure hash anchors are same-page section jumps,
                            // not table tabs.
                            if (href === '#' || href === '###') continue;
                            const role = el.getAttribute('role') || '';
                            const onclick = el.getAttribute('onclick') || '';
                            const tab_like = role === 'tab' || onclick ||
                                href.startsWith('javascript') || href === '';
                            if (!tab_like) continue;
                            const list = el.closest(
                                'ul,ol,[role="tablist"],.tab,.tabs'
                            );
                            const in_list = !!list &&
                                list.querySelectorAll('li,[role="tab"]').length >= 2;
                            if (!in_list && role !== 'tab') continue;
                            const cls = typeof el.className === 'string'
                                ? el.className.trim() : '';
                            const li = el.closest('li');
                            const active = !!(
                                li && /(^|\\s)(current|active|selected)(\\s|$)/.test(
                                    typeof li.className === 'string'
                                        ? li.className : ''
                                )
                            ) || el.getAttribute('aria-selected') === 'true';
                            if (active) continue;
                            // Same visible text usually means the same logical
                            // tab rendered twice (desktop/mobile wrappers).
                            const key = text;
                            if (seen.has(key)) continue;
                            seen.add(key);
                            el.setAttribute('data-f10-probe', String(out.length));
                            out.push({
                                idx: out.length,
                                text: text,
                                tag: el.tagName,
                                key: key,
                            });
                            if (out.length >= 30) break;
                        }
                        return out;
                    }""")

                initial_label = await pw_page.evaluate("""() => {
                    const el = document.querySelector(
                        'li.current a, [role="tab"][aria-selected="true"], .tab.current a'
                    );
                    return el
                        ? (el.innerText || '').trim().replace(/\\s+/g, ' ')
                        : '默认';
                }""")
                await capture_tables(initial_label or "默认", 0)
                await capture_texts(initial_label or "默认")

                # 研报/公告型页面（如 worth 的研报评级）把目标价、评级写在
                # 自由文本摘要里，而不是表格列。抓取带日期的报告块，供查询层
                # 按实际报告日期做 point-in-time 过滤；没有该结构的页面返回 []。
                reports = await pw_page.evaluate("""() => {
                    const out = [];
                    const seen = new Set();
                    const nodes = [...document.querySelectorAll(
                        '#stockreport .profit-forecast-box dl,'
                        + ' .profit-forecast-box dl, dl.hover'
                    )];
                    for (const dl of nodes) {
                        const titleEl = dl.querySelector('.title');
                        const dateEl = dl.querySelector('.date');
                        const ratingEl = dl.querySelector('.subtitle');
                        const dd = dl.querySelector('dd');
                        const fullEl = dl.querySelector('.the_all .sub_cont');
                        const title = titleEl
                            ? (titleEl.innerText || '').trim() : '';
                        const date = dateEl
                            ? (dateEl.innerText || '').trim() : '';
                        const rating = ratingEl
                            ? (ratingEl.innerText || '')
                                .trim().replace(/\\s+/g, '') : '';
                        const abstract = dd
                            ? (dd.innerText || '')
                                .trim().replace(/\\s+/g, ' ') : '';
                        const full = fullEl
                            ? (fullEl.textContent || '')
                                .trim().replace(/\\s+/g, ' ') : '';
                        if (!title || !/^\\d{4}-\\d{2}-\\d{2}$/.test(date)) {
                            continue;
                        }
                        const text = (abstract + ' ' + full).trim();
                        const match = text.match(
                            /目标价[^0-9]{0,16}([0-9]+(?:\\.[0-9]+)?)\\s*元/
                        );
                        const key = title + '|' + date;
                        if (seen.has(key)) continue;
                        seen.add(key);
                        out.push({
                            title: title,
                            date: date,
                            rating: rating,
                            target_price: match ? Number(match[1]) : null,
                            target_price_raw: match ? match[0] : '',
                            abstract: abstract.slice(0, 1200),
                            full_text: full.slice(0, 4000),
                        });
                        if (out.length >= 20) break;
                    }
                    return out;
                }""")

                # 公告列表是带日期的记录（如 #pub_list dl），单独抓取，
                # 用于回答“最新公告日期”并做历史日期过滤。
                announcements = await pw_page.evaluate("""() => {
                    const out = [];
                    const seen = new Set();
                    for (const dl of document.querySelectorAll('#pub_list dl')) {
                        const dateEl = dl.querySelector('.date');
                        const titleEl = dl.querySelector('.title');
                        const date = dateEl
                            ? (dateEl.innerText || '').trim() : '';
                        const title = titleEl
                            ? (titleEl.innerText || '')
                                .trim().replace(/\\s+/g, ' ') : '';
                        if (!/^\\d{4}-\\d{2}-\\d{2}$/.test(date) || !title) {
                            continue;
                        }
                        const key = date + '|' + title;
                        if (seen.has(key)) continue;
                        seen.add(key);
                        const link = dl.querySelector('a');
                        out.push({
                            date: date,
                            title: title,
                            href: link ? link.href : '',
                        });
                        if (out.length >= 50) break;
                    }
                    return out;
                }""")
                visited = set()

                # Click one unseen candidate at a time, re-discovering after
                # every click because tabs may re-render or reveal sub-tabs.
                # A click only produces a snapshot label when the visible table
                # content actually changes, so navigation/theme clicks do not
                # create mislabelled copies of the same table.
                for _round in range(24):
                    candidates = await discover_candidates()
                    cand = next(
                        (c for c in candidates or []
                         if c.get("key") not in visited),
                        None,
                    )
                    if cand is None:
                        break
                    visited.add(cand.get("key"))
                    before_url = pw_page.url
                    before_sig = await content_signature()
                    before_table_sig = await table_signature()
                    try:
                        await pw_page.click(
                            f'[data-f10-probe="{cand["idx"]}"]',
                            timeout=2500,
                        )
                        changed = False
                        # XHR-rendered tabs may need a moment; networkidle returns
                        # immediately when the click was a no-op, which keeps the
                        # many non-tab candidates cheap.
                        try:
                            await pw_page.wait_for_load_state(
                                "networkidle", timeout=2000
                            )
                        except Exception:
                            pass
                        for _ in range(20):
                            await pw_page.wait_for_timeout(200)
                            if await content_signature() != before_sig:
                                changed = True
                                break
                        if pw_page.url != before_url:
                            # A top-level navigation, not a table tab.
                            await pw_page.go_back(
                                wait_until="domcontentloaded", timeout=15000
                            )
                            await pw_page.wait_for_timeout(1000)
                            continue
                        if not changed:
                            continue
                        # Only table-rendered changes need to settle.  List-only
                        # pages (news/event) capture immediately and their XHR is
                        # already in ``responses``.
                        if await table_signature() != before_table_sig:
                            last_sig = await table_signature()
                            stable = 0
                            for _ in range(16):
                                await pw_page.wait_for_timeout(250)
                                current_sig = await table_signature()
                                if current_sig == last_sig:
                                    stable += 1
                                    if stable >= 2:
                                        break
                                else:
                                    stable = 0
                                    last_sig = current_sig
                        await capture_tables(
                            cand.get("text") or "", cand.get("depth") or 1
                        )
                        await capture_texts(cand.get("text") or "")
                    except Exception:
                        continue

                if response_tasks:
                    await asyncio.gather(
                        *list(response_tasks), return_exceptions=True
                    )

                statements: dict = {}
                if page_name == "finance":
                    try:
                        statements = (
                            await _fetch_three_statements(
                                pw_page, code, classes=("balanceSheet",)
                            )
                            or {}
                        )
                    except Exception as stmt_exc:
                        logger.warning(
                            "finance snapshot statements failed for %s: %s",
                            code,
                            str(stmt_exc)[:200],
                        )

                return {
                    "success": True,
                    "code": code,
                    "page": page_name,
                    "url": pw_page.url,
                    "tabs": tabs,
                    "reports": reports,
                    "announcements": announcements,
                    "texts": texts,
                    "responses": responses,
                    "statements": statements,
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            except Exception as e:
                return {
                    "success": False,
                    "error": f"{type(e).__name__}: {str(e)[:300]}",
                }
            finally:
                if pw_page is not None:
                    await pw_page.close()

    return _run_async(_do_query)


# ── fetch_stock_industry_peers: 同行业对标（同花顺 field.html）──
@cached(ttl=3600)
def _select_industry_peer_table(tables, code: str, stock_name: str = ""):
    """Pick the target's industry peer table without relying on fixed titles.

    Signals used, in order: target code present in data rows, financial peer
    header schema, latest period, deepest industry path (三级 beats 二级),
    declared company count matching data-row count.  If the page changes its
    headings or table order these structural signals still select the same
    universe instead of falling back to the largest table.
    """
    import re as _re

    candidates = []
    for index, table in enumerate(tables or []):
        rows = table.get("rows") or []
        if len(rows) < 2:
            continue
        header_idx = None
        headers = []
        for i, row in enumerate(rows[:3]):
            joined = " ".join(str(cell or "") for cell in row)
            if (
                ("代码" in joined and ("简称" in joined or "名称" in joined))
                or any("每股收益" in str(cell) or "营业总收入" in str(cell) for cell in row)
            ):
                header_idx = i
                headers = [str(cell or "").strip() for cell in row]
                break
        if header_idx is None:
            continue
        code_idx = next((i for i, h in enumerate(headers) if "代码" in h), None)
        if code_idx is None:
            code_idx = 0
        name_idx = next(
            (i for i, h in enumerate(headers) if "简称" in h or "名称" in h), None
        )
        financial_headers = [
            h for h in headers
            if any(k in h for k in (
                "每股收益", "每股净资产", "每股现金流", "净利润", "营业总收入",
                "总资产", "净资产收益率", "股东权益", "销售毛利率", "总股本",
                "ROE", "毛利率",
            ))
        ]
        if len(financial_headers) < 2:
            continue
        data_rows = [row for row in rows[header_idx + 1:] if len(row) > code_idx]
        target_row = None
        for row in data_rows:
            row_code = str(row[code_idx] if code_idx < len(row) else "").strip()
            row_name = (
                str(row[name_idx]).strip()
                if name_idx is not None and name_idx < len(row)
                else ""
            )
            if row_code == str(code) or (stock_name and row_name == stock_name):
                target_row = row
                break
        if target_row is None:
            continue

        path = str(table.get("path") or "").strip()
        parts = [
            part.strip()
            for part in _re.split(r"\s*(?:--|—|–|->|＞|>|/)\s*", path)
            if part.strip()
        ]
        depth = len(parts)
        if depth == 0:
            # Heading wording may change; table ids such as hy3_table_1 are
            # only a weak fallback hint, never the primary selector.
            id_match = _re.search(r"hy(\d+)", str(table.get("table_id") or ""))
            if id_match:
                depth = int(id_match.group(1))
        coded_rows = [
            row for row in data_rows
            if _re.fullmatch(r"\d{6}", str(row[code_idx] if code_idx < len(row) else "").strip())
        ]
        if not coded_rows:
            coded_rows = data_rows
        if len(coded_rows) < 1:
            continue

        peers = []
        for row in coded_rows:
            row_code = str(row[code_idx] if code_idx < len(row) else "").strip()
            if row is target_row or row_code == str(code):
                continue
            peer = {"name": row_code}
            for i, header in enumerate(headers):
                if i == code_idx or not header or i >= len(row):
                    continue
                value = str(row[i] or "").strip()
                if value:
                    peer[header] = value
            peers.append(peer)

        target_rank = ""
        rank_col = next((i for i, h in enumerate(headers) if "排名" in h), None)
        if rank_col is not None and rank_col < len(target_row):
            raw_rank = str(target_row[rank_col] or "").strip()
            rank_match = _re.search(r"\d+", raw_rank)
            if rank_match:
                target_rank = f"第{rank_match.group()}名"
        if not target_rank:
            eps_col = next((i for i, h in enumerate(headers) if "每股收益" in h), None)
            if eps_col is not None:
                values = []
                for row in coded_rows:
                    try:
                        values.append((
                            float(str(row[eps_col]).replace(",", "")),
                            str(row[code_idx]).strip(),
                        ))
                    except (TypeError, ValueError, IndexError):
                        continue
                target_val = next(
                    (v for v, c in values if c == str(code)), None
                )
                if target_val is not None:
                    rank = 1 + sum(1 for v, c in values if c != str(code) and v > target_val)
                    target_rank = f"第{rank}名（按{headers[eps_col]}）"

        declared = table.get("declared_count")
        try:
            declared_int = int(declared) if declared is not None else None
        except (TypeError, ValueError):
            declared_int = None
        period = str(table.get("period") or "").strip()
        candidates.append({
            "index": index,
            "path": path,
            "depth": depth,
            "period": period,
            "declared_count": declared_int,
            "universe_count": len(coded_rows),
            "peers": peers,
            "companyRank": target_rank,
            "table_id": str(table.get("table_id") or ""),
        })

    if not candidates:
        return None
    with_period = [c for c in candidates if c["period"]]
    pool = with_period or candidates
    if with_period:
        latest = max(c["period"] for c in pool)
        pool = [c for c in pool if c["period"] == latest]
    max_depth = max(c["depth"] for c in pool)
    pool = [c for c in pool if c["depth"] == max_depth]
    pool.sort(
        key=lambda c: (
            1 if c["declared_count"] is not None
            and c["declared_count"] == c["universe_count"] else 0,
            -c["index"],
        ),
        reverse=True,
    )
    return pool[0]


def fetch_stock_industry_peers(code: str):
    """
    通过 playwright 访问同花顺 F10 field 页面，提取行业地位与同行业公司对比。
    表格选择使用结构/语义信号（目标代码、行业路径深度、报告期、表头），
    不依赖固定标题或 table 下标。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://basic.10jqka.com.cn/{code}/field.html",
                    wait_until="domcontentloaded", timeout=15000
                )
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(document.body && (document.body.innerText.includes('行业分类') || document.body.innerText.includes('同行业') || document.querySelectorAll('table').length >= 2))"
                    ),
                    timeout=12.0,
                )

                text = await page.evaluate("() => document.body.innerText")
                import re as re_f

                tables = await page.evaluate(r"""() => {
                    const norm = (s) => (s || '').trim().replace(/\s+/g, ' ');
                    const pathRe = /([\u4e00-\u9fffA-Za-z0-9ⅠⅡⅢⅣⅤIVX]+(?:\s*(?:--|—|–|->|＞|>|\/)\s*[\u4e00-\u9fffA-Za-z0-9ⅠⅡⅢⅣⅤIVX]+){1,5})\s*[（(]\s*共\s*(\d+)\s*家\s*[）)]/;
                    const visibleChain = (el) => {
                        let n = el;
                        while (n && n.nodeType === 1) {
                            const st = getComputedStyle(n);
                            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                            n = n.parentElement;
                        }
                        return true;
                    };
                    const precedingPath = (table) => {
                        let n = table;
                        for (let level = 0; level < 8 && n; level++) {
                            let prev = n.previousElementSibling;
                            let steps = 0;
                            while (prev && steps < 8) {
                                const txt = norm(prev.innerText || prev.textContent || '');
                                const m = txt.match(pathRe);
                                if (m) {
                                    return {path: norm(m[1]), declared: parseInt(m[2], 10), text: txt.slice(0, 240)};
                                }
                                prev = prev.previousElementSibling;
                                steps++;
                            }
                            n = n.parentElement;
                        }
                        return null;
                    };
                    const periodOf = (table) => {
                        let n = table.parentElement;
                        for (let level = 0; level < 5 && n; level++) {
                            const dates = [];
                            for (const el of n.querySelectorAll('*')) {
                                if (el.children.length) continue;
                                const t = norm(el.textContent || '');
                                if (/^20\d{2}[-/]\d{1,2}[-/]\d{1,2}$/.test(t) && !dates.includes(t)) dates.push(t);
                            }
                            if (dates.length) {
                                const ts = [...n.querySelectorAll('table')];
                                const pos = ts.indexOf(table);
                                if (pos >= 0 && pos < dates.length) return dates[pos];
                            }
                            n = n.parentElement;
                        }
                        return '';
                    };
                    const out = [];
                    for (const table of document.querySelectorAll('table')) {
                        const rows = [];
                        for (const tr of table.querySelectorAll('tr')) {
                            const cells = [...tr.querySelectorAll('td, th')]
                                .map(td => norm(td.innerText || td.textContent || ''));
                            if (cells.length >= 2) rows.push(cells);
                        }
                        if (rows.length < 2) continue;
                        const meta = precedingPath(table);
                        out.push({
                            rows: rows,
                            path: meta ? meta.path : '',
                            declared_count: meta ? meta.declared : null,
                            section_text: meta ? meta.text : '',
                            period: periodOf(table),
                            visible: visibleChain(table),
                            table_id: table.id || '',
                            table_class: typeof table.className === 'string' ? table.className : '',
                        });
                    }
                    return out;
                }""")

                selected = _select_industry_peer_table(tables, code)
                if selected is None:
                    return {
                        "success": False,
                        "error": f"field.html 未找到包含 {code} 的行业同行表（页面结构可能已变化）",
                    }

                industry = selected["path"]
                if not industry:
                    for line in [l.strip() for l in text.split("\n") if l.strip()]:
                        m = re_f.search(r'行业分类[：:]\s*(.+?)(?:（共\d+家）|$)', line)
                        if m:
                            industry = m.group(1).strip()
                            break

                out = {
                    "industry": industry or "N/A",
                    "peers": selected["peers"],
                    "companyRank": selected["companyRank"],
                    "industry_level": selected["depth"],
                    "peer_universe_count": selected["universe_count"],
                    "peer_count": len(selected["peers"]),
                    "period": selected["period"],
                    "table_id": selected["table_id"],
                }
                return {"success": True, "data": out, "source": "同花顺F10"}
            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 15. 个股概念归属（通过问财查询）──


@cached(ttl=3600)
def fetch_concept_blocks_wencai(code: str):
    """通过问财查询个股所属概念板块（适配 v2 API，不再依赖 mcp_query_table）。"""
    import asyncio
    try:
        from playwright.async_api import async_playwright

        async def _do_query():
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    # 复用 ctx.pages[0] 会在其导航中途触发 "Frame has been detached"；
                    # 每次请求开新页、用完关闭，避免与其它并发请求互相踩。
                    page = await ctx.new_page()
                    try:
                        await page.set_viewport_size({"width": 1280, "height": 800})

                        data = await _fetch_wencai_page(page, f"{code}概念板块")
                        comps = _extract_wencai_components(data)

                        concepts = []
                        industry = ""
                        stock_name = ""
                        stock_code = ""

                        for comp in comps:
                            cd = comp.get("data", {}) if isinstance(comp.get("data"), dict) else {}
                            datas = cd.get("datas", [])
                            if not datas:
                                continue
                            row = datas[0]

                            concept_val = row.get("所属概念", [])
                            if isinstance(concept_val, list):
                                concepts = [c.strip() for c in concept_val if c]
                            elif isinstance(concept_val, str):
                                concepts = [c.strip() for c in concept_val.split(",") if c.strip()]

                            ind_val = row.get("所属同花顺行业", [])
                            if isinstance(ind_val, list):
                                industry = " > ".join(ind_val)
                            elif isinstance(ind_val, str):
                                industry = ind_val

                            stock_name = row.get("股票简称", "")
                            stock_code = row.get("股票代码", code)

                        if not concepts and not industry:
                            return {"success": False, "error": "问财无返回概念数据"}

                        return {
                            "success": True,
                            "data": {
                                "code": str(stock_code).strip(),
                                "name": str(stock_name).strip(),
                                "concepts": concepts,
                                "industry": industry,
                            },
                            "source": "问财(iwencai)",
                        }
                    finally:
                        await page.close()
                finally:
                    pass  # CDP browser shared - don't close

        return _run_async(_do_query)
    except ImportError as e:
        return {"success": False, "error": f"依赖缺失: {e}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 15b. 个股概念板块明细（同花顺 F10 astockpc SPA #/concept）──
# 问财通道概念数据不稳定，切换为新版 F10 概念题材页（playwright 渲染提取）。
# marketid 复用 _infer_marketid 规则（与分红/主力持仓接口一致）。


@cached(ttl=3600)
def fetch_stock_concept(code: str, market: str = "", name: str = ""):
    """
    通过 playwright 访问同花顺新版 F10 概念题材页（astockpc SPA #/concept），提取:
    1. 相关概念明细: 概念名称/标签(走势最相关等)/龙头股列表/概念解析
    2. 上涨周期: 概念组合的上涨时间/区间涨幅/区间涨跌/主力资金/区间换手 + 驱动逻辑(AI解读)
    market 未提供时按代码前缀推断（60/68→17, 90→18, 00/30→33, 20→34, 8/4→151）。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    if not market:
        market = str(_infer_marketid(code))

    async def _do_query():
        from urllib.parse import quote

        name_q = quote(name or code)
        url = (
            "https://basic.10jqka.com.cn/astockpc/astockmain/index.html"
            f"#/concept?code={code}&marketid={market}&code_name={name_q}"
        )
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 900})
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                # 信号等待: 相关概念明细渲染完成
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!document.querySelector('#concept_related .detail-item')"
                    ),
                    timeout=10.0,
                )

                concepts = await page.evaluate(
                    """() => {
                        const items = document.querySelectorAll('#concept_related .detail-item');
                        const out = [];
                        for (const it of items) {
                            const name = (it.querySelector('.name-text')?.textContent || '').trim();
                            const tag = (it.querySelector('.tag')?.textContent || '').trim();
                            const stocks = Array.from(it.querySelectorAll('.leading-stocks .stock-name'))
                                .map(s => (s.textContent || '').trim()).filter(Boolean);
                            const analysis = (it.querySelector('.analysis-text')?.textContent || '').trim();
                            if (name) out.push({name, tag, leading_stocks: stocks, analysis});
                        }
                        return out;
                    }"""
                )

                # 上涨周期: 切换到该标签后提取概念组合周期数据
                rise_cycles = []
                await page.evaluate(
                    """() => {
                        const els = document.querySelectorAll('.sub-nav-item');
                        for (const el of els) {
                            if ((el.textContent || '').trim() === '上涨周期') { el.click(); return; }
                        }
                    }"""
                )
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!document.querySelector('#concept_cycle .data-details')"
                    ),
                    timeout=6.0,
                )
                rise_cycles = await page.evaluate(
                    """() => {
                        const out = [];
                        for (const d of document.querySelectorAll('#concept_cycle .data-details')) {
                            const tags = Array.from(d.querySelectorAll('.concept-tags .tag'))
                                .map(t => (t.textContent || '').trim()).filter(Boolean);
                            const metrics = {};
                            for (const item of d.querySelectorAll('.metric-item')) {
                                const label = (item.querySelector('.metric-label')?.textContent || '').trim();
                                const value = (item.querySelector('.metric-value')?.textContent || '').trim();
                                if (label && value) metrics[label] = value;
                            }
                            const interpretation = (d.querySelector('.ai-content')?.textContent || '').trim();
                            out.push({concepts: tags, metrics, interpretation});
                        }
                        return out;
                    }"""
                )

                if not concepts and not rise_cycles:
                    return {"success": False, "error": f"concept 页未提取到概念数据（{code}）"}
                return {
                    "success": True,
                    "data": {
                        "code": code,
                        "marketid": market,
                        "concepts": concepts,
                        "rise_cycles": rise_cycles,
                    },
                    "source": "同花顺F10(astockpc)",
                }
            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


def _to_number(value):
    """Parse 问财 numeric values that may be formatted strings.

    The latest row from 问财 is sometimes a raw float string such as
    ``"9.1699352004E8"`` while older rows are JSON numbers.  Normalize both
    to float so downstream formatting/units are consistent.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text in {"--", "-", "N/A", "—"}:
        return None
    if text.endswith("%"):
        text = text[:-1]
    try:
        return float(text)
    except (ValueError, TypeError):
        return None


# ── 16. 个股资金流时序+概念（通过 playwright 拉问财 barline3）──
@cached(ttl=600)
def fetch_fund_flow_wencai(code: str):
    """
    通过 playwright 查询问财，提取:
    1. barline3: 30日主力资金时间序列（替代东财 push2）
    2. barline3: dde散户数量变化趋势
    3. impressionLabel: 所属概念板块

    适配问财 v2 API (get-robot-data)，兼容旧版 stream-query SSE。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright

        async def _do_query():
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    # 复用 ctx.pages[0] 会在其导航中途触发 "Frame has been detached"；
                    # 每次请求开新页、用完关闭，避免与其它并发请求互相踩。
                    page = await ctx.new_page()
                    try:
                        await page.set_viewport_size({"width": 1280, "height": 800})

                        data = await _fetch_wencai_page(page, code)
                        comps = _extract_wencai_components(data)

                        fund_flow = []
                        dde_flow = []
                        dde_retail_quantity = []
                        concepts = []
                        stock_name = ""

                        for comp in comps:
                            st = comp.get("show_type", "")
                            comp_data = comp.get("data", {}) if isinstance(comp.get("data"), dict) else {}
                            raw_cols = comp_data.get("columns", [])
                            # columns 可能是 list[dict]（含 index_name）或 list[str]
                            cols = []
                            for c in raw_cols:
                                if isinstance(c, dict):
                                    cols.append(c.get("index_name", ""))
                                elif isinstance(c, str):
                                    cols.append(c)
                            datas = comp_data.get("datas", [])

                            if st == "barline3" and datas:
                                if "主力资金" in cols:
                                    for row in datas:
                                        # 成交额(元) != 成交量(手/股).  Never
                                        # fall back between them: mixing units in
                                        # one field silently corrupts volume.
                                        fund_flow.append({
                                            "date": row.get("时间", "") or row.get("时间周期", ""),
                                            "main_force_net": _to_number(row.get("主力资金")),
                                            "volume": _to_number(row.get("成交量")),
                                            "amount": _to_number(row.get("成交额")),
                                            "close": _to_number(row.get("收盘价")),
                                            "pct_chg": _to_number(row.get("涨跌幅")),
                                        })
                                elif "dde散单净流入" in cols:
                                    for row in datas:
                                        dde_flow.append({
                                            "date": row.get("时间", ""),
                                            "dde_retail_net": _to_number(row.get("dde散单净流入")),
                                            "close": _to_number(row.get("收盘价") or row.get("股价走势")),
                                            "pct_chg": _to_number(row.get("涨跌幅")),
                                        })
                                if "dde散户数量" in cols:
                                    for row in datas:
                                        dde_retail_quantity.append({
                                            "date": row.get("时间", ""),
                                            "dde_retail_qty": _to_number(row.get("dde散户数量")),
                                            # 问财 2026 版将收盘价放在“股价走势”列
                                            "close": _to_number(row.get("股价走势") or row.get("收盘价")),
                                            "pct_chg": _to_number(row.get("涨跌幅")),
                                        })

                            if st == "impressionLabel" and datas:
                                for row in datas:
                                    label = row.get("看点", "") or row.get("标签", "")
                                    cat = row.get("类型", "") or row.get("类别", "")
                                    if cat and label:
                                        concepts.append({"category": cat, "label": label})

                            if st == "kline2" and datas and not stock_name:
                                stock_name = datas[0].get("股票简称", "") or datas[0].get("股票名称", "")

                        result = {
                            "fund_flow": fund_flow,
                            "fund_flow_days": len(fund_flow),
                            "dde_flow": dde_flow,
                            "dde_retail_quantity": dde_retail_quantity,
                            "concepts": concepts,
                            "stock_name": stock_name,
                        }
                        return {"success": True, "data": result, "source": "问财(iwencai)"}
                    finally:
                        await page.close()
                finally:
                    pass  # CDP browser shared - don't close

        return _run_async(_do_query)
    except ImportError as e:
        return {"success": False, "error": f"依赖缺失: {e}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 17. 个股支撑位/压力位（通过 playwright 拉问财 kline2）──
@cached(ttl=600)
def fetch_stock_levels(code: str):
    """通过 playwright 查询问财 kline2 组件，获取支撑位/压力位"""
    import asyncio
    try:
        from playwright.async_api import async_playwright

        async def _do_query():
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    # 复用 ctx.pages[0] 会在其导航中途触发 "Frame has been detached"；
                    # 每次请求开新页、用完关闭，避免与其它并发请求互相踩。
                    page = await ctx.new_page()
                    try:
                        await page.set_viewport_size({"width": 1280, "height": 800})

                        data = await _fetch_wencai_page(page, code)
                        comps = _extract_wencai_components(data)

                        support = None
                        resistance = None
                        stock_name = ""

                        for comp in comps:
                            if comp.get("show_type") != "kline2":
                                continue
                            datas = comp.get("data", {}).get("datas", [])
                            if datas:
                                stock_name = datas[0].get("股票简称", "") or datas[0].get("股票名称", "")
                                support = datas[0].get("止盈止损(支撑位)")
                                resistance = datas[0].get("止盈止损(压力位)")
                                if isinstance(support, (int, float)):
                                    support = round(float(support), 2)
                                if isinstance(resistance, (int, float)):
                                    resistance = round(float(resistance), 2)

                        if support is None and resistance is None:
                            return {"success": False, "error": "问财未返回支撑位数据"}
                        return {
                            "success": True,
                            "data": {
                                "stock_name": stock_name,
                                "support": support,
                                "resistance": resistance,
                            },
                            "source": "问财(iwencai)",
                        }
                    finally:
                        await page.close()
                finally:
                    pass  # CDP browser shared - don't close

        return _run_async(_do_query)
    except ImportError as e:
        return {"success": False, "error": f"依赖缺失: {e}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 18. 问财通用查询（整合所有可用组件）──
@cached(ttl=600)
def fetch_wencai_all(code: str):
    """一次问财查询，返回所有可用数据组件

    适配问财 v2 API (get-robot-data)，兼容旧版 stream-query SSE。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright

        async def _do_query():
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    # 复用 ctx.pages[0] 会在其导航中途触发 "Frame has been detached"；
                    # 每次请求开新页、用完关闭，避免与其它并发请求互相踩。
                    page = await ctx.new_page()
                    try:
                        await page.set_viewport_size({"width": 1280, "height": 800})

                        data = await _fetch_wencai_page(page, code)
                        comps = _extract_wencai_components(data)

                        result = {"fund_flow": [], "dde_retail_quantity": [], "levels": {}, "concepts": [], "finance": [], "stock_name": ""}

                        for comp in comps:
                            st = comp.get("show_type", "")
                            comp_data = comp.get("data", {}) if isinstance(comp.get("data"), dict) else {}
                            raw_cols = comp_data.get("columns", [])
                            # columns 可能是 list[dict]（含 index_name）或 list[str]
                            cols = []
                            for c in raw_cols:
                                if isinstance(c, dict):
                                    cols.append(c.get("index_name", ""))
                                elif isinstance(c, str):
                                    cols.append(c)
                            datas = comp_data.get("datas", [])

                            if st == "barline3" and datas:
                                if "主力资金" in cols:
                                    for row in datas:
                                        result["fund_flow"].append({
                                            "date": row.get("时间", "") or row.get("时间周期", ""),
                                            "main_force_net": row.get("主力资金"),
                                        })
                                if "dde散户数量" in cols:
                                    for row in datas:
                                        result["dde_retail_quantity"].append({
                                            "date": row.get("时间", ""),
                                            "dde_retail_qty": row.get("dde散户数量"),
                                        })
                            elif st == "kline2" and datas:
                                r = datas[0]
                                result["levels"] = {
                                    "support": r.get("止盈止损(支撑位)"),
                                    "resistance": r.get("止盈止损(压力位)"),
                                }
                                if not result["stock_name"]:
                                    result["stock_name"] = r.get("股票简称", "") or r.get("股票名称", "")
                            elif st == "impressionLabel" and datas:
                                for row in datas:
                                    result["concepts"].append({
                                        "label": row.get("看点", "") or row.get("标签", ""),
                                        "category": row.get("类别", ""),
                                    })

                        return {"success": True, "data": result, "source": "问财(iwencai)"}
                    finally:
                        await page.close()
                finally:
                    pass  # CDP browser shared - don't close

        return _run_async(_do_query)
    except ImportError as e:
        return {"success": False, "error": f"依赖缺失: {e}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 19. EPS一致预期（通过 playwright 拉同花顺F10）──
@cached(ttl=3600)
def fetch_eps_forecast(code: str):
    """通过 playwright 访问同花顺F10 worth页面，提取完整数据。

    使用 table DOM API (document.querySelectorAll('table')) 提取结构化表格数据，
    避免 innerText 行级解析因空单元格换行导致的数据错位问题。
    """
    import asyncio
    import re
    try:
        from playwright.async_api import async_playwright

        async def _do_query():
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    page = await ctx.new_page()
                    await page.set_viewport_size({"width": 1280, "height": 800})
                    await page.goto(
                        f"https://basic.10jqka.com.cn/{code}/worth.html",
                        wait_until="domcontentloaded", timeout=20000
                    )
                    # 信号等待: 机构预测数据渲染完成
                    await _wait_for_ready(
                        page,
                        lambda: page.evaluate(
                            "() => !!(document.body && document.body.innerText.includes('预测') && document.querySelectorAll('table').length >= 1)"
                        ),
                        timeout=12.0,
                    )

                    # 单次 evaluate 提取所有结构化数据：
                    # - tables: 所有 <table> 的二维数组
                    # - summaryText: 机构覆盖摘要行
                    # - indicatorsText: 详细指标预测 section 原始文本
                    # - researchText: 研报评级 section 原始文本
                    # - pageTitle: 页面标题（含股票名称）
                    raw = await page.evaluate("""() => {
                        const result = {
                            tables: [],
                            summaryText: '',
                            indicatorsText: '',
                            researchText: '',
                            pageTitle: document.title || ''
                        };

                        // 提取所有 table 为二维数组
                        const tables = document.querySelectorAll('table');
                        for (const table of tables) {
                            const rows = [];
                            for (const tr of table.querySelectorAll('tr')) {
                                const cells = [];
                                for (const cell of tr.querySelectorAll('td, th')) {
                                    cells.push(cell.textContent.trim());
                                }
                                if (cells.length > 0) rows.push(cells);
                            }
                            if (rows.length > 0) result.tables.push(rows);
                        }

                        // 提取机构预测明细的调高/调低标记
                        // <s class="up"> = 调高, <s class="down"> = 调低, <s class=""> = 无变化
                        const forecastAdjustments = [];
                        for (const table of tables) {
                            const headerText = (table.rows[0]?.textContent || '').trim();
                            if (headerText.includes('机构名称') && headerText.includes('研究员')) {
                                for (let ri = 2; ri < table.rows.length; ri++) {
                                    const row = table.rows[ri];
                                    const cells = row.querySelectorAll('td, th');
                                    if (cells.length >= 8) {
                                        const adjustments = [];
                                        for (let ci = 2; ci < Math.min(8, cells.length); ci++) {
                                            const s = cells[ci].querySelector('s');
                                            if (s) {
                                                if (s.className.includes('up')) adjustments.push('调高');
                                                else if (s.className.includes('down')) adjustments.push('调低');
                                                else adjustments.push('不变');
                                            } else {
                                                adjustments.push('');
                                            }
                                        }
                                        forecastAdjustments.push({
                                            institution: cells[0]?.textContent?.trim() || '',
                                            adjustments: adjustments
                                        });
                                    }
                                }
                                break;
                            }
                        }
                        result.forecastAdjustments = forecastAdjustments;

                        // 从 body innerText 提取各 section
                        const bodyText = document.body.innerText;
                        const lines = bodyText.split('\\n');

                        // 摘要行: 包含 "家机构" 和 "预测" 和 "截至"
                        for (const line of lines) {
                            const t = line.trim();
                            if (t.includes('家机构') && t.includes('预测') && t.includes('截至')) {
                                result.summaryText = t;
                                break;
                            }
                        }

                        // 详细指标预测 section: 从 "详细指标预测" 到 "预测数据根据"
                        let inInd = false;
                        let indLines = [];
                        for (const line of lines) {
                            const t = line.trim();
                            if (t === '详细指标预测') { inInd = true; continue; }
                            if (inInd) {
                                if (t.includes('预测数据根据') || t === '研报评级') break;
                                indLines.push(t);
                            }
                        }
                        result.indicatorsText = indLines.join('\\n');

                        // 研报评级 section: 从 "研报评级" 到 "评级根据"
                        let inRes = false;
                        let resLines = [];
                        for (const line of lines) {
                            const t = line.trim();
                            if (t === '研报评级') { inRes = true; continue; }
                            if (inRes) {
                                if (t.includes('评级根据') || t.includes('免责声明')) break;
                                resLines.push(t);
                            }
                        }
                        result.researchText = resLines.join('\\n');

                        // 研报评级分布统计: 找含"买入"/"增持"/"中性"/"减持"/"卖出"且含数字的行
                        const ratingDist = [];
                        const ratingRegex = /(买入|增持|中性|减持|卖出)\\s*[（(](\\d+)[)）]/;
                        for (const line of lines) {
                            const t = line.trim();
                            const m = t.match(ratingRegex);
                            if (m) {
                                ratingDist.push({rating: m[1], count: parseInt(m[2])});
                            }
                        }
                        result.ratingDistribution = ratingDist;

                        // 评级时间范围: 找"6个月内"或类似
                        for (const line of lines) {
                            const t = line.trim();
                            if (t.includes('个月内') && t.length < 20) {
                                result.ratingPeriod = t;
                                break;
                            }
                        }

                        // 逐条研报评级: 从 div.profit-forecast-box 提取
                        // 格式: 评级(买入/增持) + 机构：标题 + 日期 + 摘要
                        const ratingDetails = [];
                        const ratingBoxes = document.querySelectorAll('.profit-forecast-box');
                        for (const box of ratingBoxes) {
                            const boxText = box.innerText.trim();
                            const boxLines = boxText.split('\\n').map(l => l.trim()).filter(l => l);
                            let currentRating = '';
                            let currentInstitution = '';
                            let currentTitle = '';
                            for (let li = 0; li < boxLines.length; li++) {
                                const t = boxLines[li];
                                // 评级行: "买      入" / "增      持" 等（含空格）
                                const cleanRating = t.replace(/\\s+/g, '');
                                if (cleanRating === '买入' || cleanRating === '增持' || cleanRating === '中性' || cleanRating === '减持' || cleanRating === '卖出') {
                                    if (currentRating && currentInstitution) {
                                        ratingDetails.push({rating: currentRating, institution: currentInstitution, title: currentTitle, date: ''});
                                    }
                                    currentRating = cleanRating;
                                    continue;
                                }
                                // 机构+标题行: 含"："
                                if (currentRating && t.includes('：') && !t.startsWith('摘要')) {
                                    const colonIdx = t.indexOf('：');
                                    currentInstitution = t.substring(0, colonIdx).trim();
                                    currentTitle = t.substring(colonIdx + 1).trim().slice(0, 100);
                                    // 下一行可能是日期
                                    if (li + 1 < boxLines.length && /^\\d{4}-\\d{2}-\\d{2}/.test(boxLines[li + 1])) {
                                        ratingDetails.push({rating: currentRating, institution: currentInstitution, title: currentTitle, date: boxLines[li + 1].substring(0, 10)});
                                        currentRating = '';
                                        currentInstitution = '';
                                        currentTitle = '';
                                    }
                                }
                            }
                            // 处理最后一条
                            if (currentRating && currentInstitution) {
                                ratingDetails.push({rating: currentRating, institution: currentInstitution, title: currentTitle, date: ''});
                            }
                        }
                        result.ratingDetails = ratingDetails;

                        // 各指标机构明细+评级 (hidden tables: 研究机构/研究员/预测值/评级)
                        const indicatorRatings = [];
                        for (let ti = 0; ti < tables.length; ti++) {
                            const table = tables[ti];
                            if (!table || table.length < 2) continue;
                            const header = (table[0] || []).join(' ');
                            if (header.includes('研究机构') && header.includes('评级')) {
                                for (let ri = 1; ri < table.length; ri++) {
                                    const row = table[ri];
                                    if (row.length >= 4) {
                                        indicatorRatings.push({
                                            institution: row[0],
                                            analyst: row[1],
                                            value: row[2],
                                            rating: row[3],
                                        });
                                    }
                                }
                                break; // 只取第一个（营收的机构明细）
                            }
                        }
                        result.indicatorRatings = indicatorRatings;

                        return result;
                    }""")

                    tables = raw.get("tables", [])
                    summary_text = raw.get("summaryText", "")
                    indicators_text = raw.get("indicatorsText", "")
                    research_text = raw.get("researchText", "")
                    page_title = raw.get("pageTitle", "")

                    # 股票名称: 从页面标题提取 "贵州茅台(600519)..." → "贵州茅台"
                    stock_name = ""
                    if page_title:
                        stock_name = page_title.split("(")[0].strip()

                    # --- 机构覆盖摘要 ---
                    institution_count = None
                    if summary_text:
                        m = re.search(r"(\d+)\s*家机构", summary_text)
                        if m:
                            institution_count = int(m.group(1))

                    # --- Table #0/#1: EPS/NP 年度汇总 ---
                    # 两张表表头相同("预测机构数")，按出现顺序区分:
                    # 第1张 = EPS 汇总, 第2张 = 净利润汇总（同花顺页面固定布局）
                    eps_summary = []
                    np_summary = []
                    summary_table_idx = 0
                    for table in tables:
                        if not table or len(table) < 2:
                            continue
                        header = " ".join(table[0])
                        if "预测机构数" not in header:
                            continue
                        target = eps_summary if summary_table_idx == 0 else np_summary
                        summary_table_idx += 1
                        for row in table[1:]:
                            if len(row) >= 5:
                                target.append({
                                    "year": row[0],
                                    "institution_count": row[1],
                                    "min": row[2],
                                    "avg": row[3],
                                    "max": row[4],
                                    "industry_avg": row[5] if len(row) > 5 else "",
                                })

                    # --- Table #2: 机构预测明细 ---
                    # 表头含 "机构名称" 和 "研究员"，跳过前2行表头(列名+子列名)
                    # 同时合并调高/调低标记（来自 forecastAdjustments）
                    forecast_adjustments = raw.get("forecastAdjustments", [])
                    adj_map = {a["institution"]: a["adjustments"] for a in forecast_adjustments}
                    institution_forecasts = []
                    for table in tables:
                        if not table or len(table) < 3:
                            continue
                        header = " ".join(table[0])
                        if "机构名称" not in header or "研究员" not in header:
                            continue
                        for row in table[2:]:
                            if len(row) >= 8:
                                inst = row[0]
                                adj = adj_map.get(inst, [])
                                entry = {
                                    "institution": inst,
                                    "analyst": row[1],
                                    "eps_2026E": row[2],
                                    "eps_2027E": row[3],
                                    "eps_2028E": row[4],
                                    "np_2026E": row[5],
                                    "np_2027E": row[6],
                                    "np_2028E": row[7],
                                    "report_date": row[8] if len(row) > 8 else "",
                                }
                                # 合并调高/调低标记（6个值：EPS×3 + NP×3）
                                if len(adj) >= 6:
                                    entry["eps_2026E_adj"] = adj[0]
                                    entry["eps_2027E_adj"] = adj[1]
                                    entry["eps_2028E_adj"] = adj[2]
                                    entry["np_2026E_adj"] = adj[3]
                                    entry["np_2027E_adj"] = adj[4]
                                    entry["np_2028E_adj"] = adj[5]
                                institution_forecasts.append(entry)
                        break

                    # --- 详细指标预测 (text multi-line merging) ---
                    # innerText 因 rowspan 将 2026E/2027E/2028E 值拆到独立行:
                    #   营业收入(元)\t1476.94亿\t1708.99亿\t1688.38亿
                    #   1802.78亿
                    #   1895.30亿
                    #   1983.19亿
                    # 解析策略: 名称行(含tab分隔的实际值) + 后续3个非空行(预测值)
                    indicators = []
                    ind_lines = [l.strip() for l in indicators_text.split("\n") if l.strip()]
                    i = 0
                    # 跳过表头行 "预测指标\t2023（实际值）..."
                    while i < len(ind_lines):
                        if "预测指标" in ind_lines[i] and "实际值" in ind_lines[i]:
                            i += 1
                            break
                        i += 1

                    while i < len(ind_lines):
                        l = ind_lines[i]
                        parts = l.split("\t") if "\t" in l else l.split()
                        # 名称行: 第一部分非数字(是指标名), 后续部分含数字
                        if (len(parts) >= 2 and parts[0]
                                and not parts[0][0].isdigit()
                                and any(re.search(r'\d', v) for v in parts[1:])):
                            name = parts[0]
                            actual_vals = [v for v in parts[1:] if v]
                            # 收集后续3个非空行作为预测值
                            predicted_vals = []
                            j = i + 1
                            while j < len(ind_lines) and len(predicted_vals) < 3:
                                val = ind_lines[j].strip()
                                if val:
                                    predicted_vals.append(val)
                                j += 1
                            entry = {"name": name}
                            for idx, v in enumerate(actual_vals[:3]):
                                entry[["2023", "2024", "2025"][idx]] = v
                            for idx, v in enumerate(predicted_vals[:3]):
                                entry[["2026E", "2027E", "2028E"][idx]] = v
                            indicators.append(entry)
                            i = j
                        else:
                            i += 1

                    # --- 研报摘要 ---
                    research_summaries = []
                    for l in research_text.split("\n"):
                        l = l.strip()
                        if l.startswith("摘要"):
                            research_summaries.append(l[:300])

                    # --- 评级分布统计 ---
                    rating_distribution = raw.get("ratingDistribution", [])
                    rating_period = raw.get("ratingPeriod", "")

                    # --- 逐条研报评级 ---
                    rating_details = raw.get("ratingDetails", [])

                    # --- 各指标机构明细+评级 ---
                    indicator_ratings = raw.get("indicatorRatings", [])

                    result = {
                        "code": code,
                        "stock_name": stock_name,
                        "institution_count": institution_count,
                        "summary_text": summary_text,
                        "eps_summary": eps_summary,
                        "np_summary": np_summary,
                        "institution_forecasts": institution_forecasts,
                        "indicators": indicators,
                        "research_summaries": research_summaries,
                        "rating_distribution": rating_distribution,
                        "rating_period": rating_period,
                        "rating_details": rating_details,
                        "indicator_ratings": indicator_ratings,
                    }

                    return {
                        "success": True,
                        "data": result,
                        "source": "同花顺F10",
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass

        return _run_async(_do_query)
    except ImportError as e:
        return {"success": False, "error": f"依赖缺失: {e}"}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_executive_changes: 高管持股变动（东方财富 gdggcg）──
@cached(ttl=3600)
def fetch_executive_changes(code: str):
    """
    通过 playwright 访问东方财富股东高管持股页面，提取:
    1. 高管持股变动明细（日期/变动人/变动方向/变动股数/成交均价/变动金额/变动原因/变动比例/变动后持股/职务等）
    默认页面显示最近 40 条变动记录
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://data.eastmoney.com/gdggcg/ggdetail/{code}.html",
                    wait_until="domcontentloaded", timeout=20000
                )
                # 信号等待: 高管变动表数据行数稳定后再提取（渐进渲染防半成品；
                # 行数极少的股票也会快速稳定，避免无谓等待）
                _EXEC_ROWS_JS = (
                    "() => { for (const t of document.querySelectorAll('table')) {"
                    " const h = (t.rows[0]?.textContent || '') + (t.rows[1]?.textContent || '');"
                    " if (h.includes('变动人')) return t.querySelectorAll('tr').length; } return 0; }"
                )

                async def _exec_rows_settled():
                    n = await page.evaluate(_EXEC_ROWS_JS)
                    if n < 2:
                        return False
                    await page.wait_for_timeout(400)
                    return (await page.evaluate(_EXEC_ROWS_JS)) == n

                await _wait_for_ready(page, _exec_rows_settled, timeout=12.0, confirm_rounds=1)

                result = await page.evaluate("""() => {
                    const tables = document.querySelectorAll('table');
                    let targetTable = null;
                    for (const t of tables) {
                        const headerText = (t.rows[0]?.textContent || '') + (t.rows[1]?.textContent || '');
                        if (t.rows.length >= 2 && headerText.includes('变动人')) {
                            targetTable = t;
                            break;
                        }
                    }
                    if (!targetTable) return { changes: [], totalCount: 0, noData: false };

                    // 检查是否"暂无数据"
                    const bodyText = targetTable.textContent || '';
                    if (bodyText.includes('暂无数据') || bodyText.includes('暂无记录')) {
                        return { changes: [], totalCount: 0, noData: true };
                    }

                    const headerCells = Array.from(targetTable.rows[0].querySelectorAll('th, td'));
                    const headers = headerCells.map(c => c.textContent.trim().replace(/\\s+/g, ''));

                    const changes = [];
                    for (let i = 1; i < targetTable.rows.length; i++) {
                        const cells = Array.from(targetTable.rows[i].querySelectorAll('td')).map(c => c.textContent.trim());
                        if (cells.length < 5) continue;
                        const entry = {};
                        for (let j = 0; j < headers.length && j < cells.length; j++) {
                            entry[headers[j]] = cells[j];
                        }
                        if (entry['日期'] || entry['变动人']) {
                            changes.push(entry);
                        }
                    }
                    return { changes: changes, totalCount: changes.length, noData: false };
                }""")

                changes = result.get("changes", [])
                no_data = result.get("noData", False)
                if not changes:
                    if no_data:
                        return {"success": True, "data": {"code": code, "changes": [], "totalCount": 0, "noData": True}, "source": "东方财富"}
                    return {"success": False, "error": f"gdggcg 页面无 {code} 高管持股变动数据"}

                return {
                    "success": True,
                    "data": {
                        "code": code,
                        "changes": changes,
                        "totalCount": result.get("totalCount", len(changes)),
                    },
                    "source": "东方财富",
                }

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_company_events: 公司大事（同花顺 F10 event.html）──
@cached(ttl=3600)
def fetch_company_events(code: str):
    """
    通过 playwright 访问同花顺 F10 event 页面，提取:
    1. 近期重要事件（日期+事件类型+描述，含财报披露/公告/融资融券/大宗交易/业绩披露/股东大会/分红/回购等）
    2. 高管持股变动（变动日期/变动人/与公司高管关系/变动数量/交易均价/剩余股数/股份变动途径）
    3. 股东持股变动（公告日期/变动股东/变动数量/交易均价/剩余股份总数/变动期间/变动途径）
    4. 担保明细（序号/担保金额/币种/担保期限/担保方/担保类型/被担保方）
    5. 违规处理（公告日期/处罚金额/处罚类型/处理人/处罚原因）
    6. 机构调研（按日期 tab 配对隐藏的 .sv_cont 问答正文 + 机构名单/家数）
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 800})
                await page.goto(
                    f"https://basic.10jqka.com.cn/{code}/event.html",
                    wait_until="domcontentloaded", timeout=20000
                )
                # 信号等待: 事件表格+章节标题渲染完成（section 分类依赖 h2）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => document.querySelectorAll('table').length >= 2 && document.querySelectorAll('h2').length >= 1"
                    ),
                    timeout=12.0,
                )

                result = await page.evaluate("""() => {
                    const tables = document.querySelectorAll('table');
                    const out = {
                        events: [],
                        executive_changes: [],
                        shareholder_changes: [],
                        guarantees: [],
                        violations: [],
                        research_visits: []
                    };

                    // Helper: extract rows from table as array of cell-text arrays
                    function extractRows(table) {
                        const rows = [];
                        for (const tr of table.querySelectorAll('tr')) {
                            const cells = Array.from(tr.querySelectorAll('td, th')).map(c => c.textContent.trim());
                            if (cells.length > 0) rows.push(cells);
                        }
                        return rows;
                    }

                    // Classify tables by their section heading
                    const allH2 = document.querySelectorAll('h2');
                    const h2List = Array.from(allH2);
                    function sectionOf(table) {
                        let section = '';
                        for (const h of h2List) {
                            if (h.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING) {
                                section = h.textContent.trim();
                            } else {
                                break;
                            }
                        }
                        return section;
                    }

                    for (let i = 0; i < tables.length; i++) {
                        const table = tables[i];
                        const section = sectionOf(table);
                        const rows = extractRows(table);
                        if (rows.length < 1) continue;

                        // 1. 近期重要事件: section含"近期重要事件"且2列(日期+描述)，无表头行
                        // 注意: 页面可能将"今天"和"历史"拆成多个 table
                        if (section.includes('近期重要事件') && rows[0].length === 2) {
                            for (let r = 0; r < rows.length; r++) {
                                if (rows[r].length >= 2) {
                                    out.events.push({
                                        date: rows[r][0],
                                        description: rows[r][1].replace(/\\n/g, ' ').replace(/\\s+/g, ' ').trim().slice(0, 200)
                                    });
                                }
                            }
                        }

                        // 2. 高管持股变动: header含"变动日期"+"变动人"
                        else if (section.includes('高管持股变动') || (rows[0].join('').includes('变动日期') && rows[0].join('').includes('变动人') && rows[0].join('').includes('高管关系'))) {
                            const headers = rows[0];
                            for (let r = 1; r < rows.length; r++) {
                                if (rows[r].length >= 6) {
                                    out.executive_changes.push({
                                        date: rows[r][0],
                                        person: rows[r][1],
                                        relationship: rows[r][2],
                                        change: rows[r][3].replace(/\\s+/g, ' ').trim(),
                                        price: rows[r][4],
                                        remaining: rows[r][5],
                                        method: rows[r][6] || ''
                                    });
                                }
                            }
                        }

                        // 3. 股东持股变动: header含"变动股东"
                        else if (section.includes('股东持股变动') || rows[0].join('').includes('变动股东')) {
                            const headers = rows[0];
                            for (let r = 1; r < rows.length; r++) {
                                if (rows[r].length >= 5) {
                                    out.shareholder_changes.push({
                                        announcement_date: rows[r][0],
                                        shareholder: rows[r][1] || '',
                                        change: (rows[r][2] || '').replace(/\\s+/g, ' ').trim(),
                                        price: rows[r][3] || '',
                                        remaining: rows[r][4] || '',
                                        period: rows[r][5] || '',
                                        method: rows[r][6] || ''
                                    });
                                }
                            }
                        }

                        // 4. 担保明细: header含"担保金额"
                        else if (section.includes('担保明细') || rows[0].join('').includes('担保金额')) {
                            const cells0 = rows[0];
                            const cells1 = rows.length > 1 ? rows[1] : [];
                            const allCells = [...cells0, ...cells1];
                            const guarantee = {};
                            for (let c = 0; c < allCells.length; c++) {
                                const t = allCells[c];
                                if (t.includes('序') && t.includes('号')) guarantee.seq = t;
                                else if (t.includes('担保金额')) guarantee.amount = t;
                                else if (t.includes('币种')) guarantee.currency = t;
                                else if (t.includes('担保期限')) guarantee.period = t;
                                else if (t.includes('担') && t.includes('保') && t.includes('方')) guarantee.guarantor = t;
                                else if (t.includes('担保类型')) guarantee.type = t;
                                else if (t.includes('被担保方')) guarantee.guaranteed = t;
                            }
                            if (Object.keys(guarantee).length > 0) out.guarantees.push(guarantee);
                        }

                        // 5. 违规处理: header含"处罚"，数据跨多行
                        else if (section.includes('违规处理') || rows[0].join('').includes('处罚')) {
                            const violation = {};
                            for (let r = 0; r < rows.length; r++) {
                                for (let c = 0; c < rows[r].length; c++) {
                                    const t = rows[r][c];
                                    if (t.includes('公告日期')) violation.date = t;
                                    else if (t.includes('处罚金额')) violation.fine = t;
                                    else if (t.includes('处罚类型')) violation.type = t;
                                    else if (t.includes('处理人')) violation.handler = t;
                                    else if (t.includes('处罚对象')) violation.target = t;
                                    else if (t.includes('违规行为')) violation.reason = t;
                                    else if (t.includes('处罚说明')) violation.description = t.replace(/\\n/g, ' ').replace(/\\s+/g, ' ').trim().slice(0, 200);
                                }
                            }
                            if (Object.keys(violation).length > 0) out.violations.push(violation);
                        }

                    }

                    // 6. 机构调研：按日期 tab 配对 m_tab_content 面板。
                    //    每个面板 = 机构名单表 + 隐藏的 .sv_cont 问答正文；
                    //    隐藏面板是 display:none，必须用 textContent，不能用 innerText。
                    let surveyRoot = document.querySelector('#survey');
                    if (!surveyRoot) {
                        for (const h of document.querySelectorAll('h2')) {
                            if ((h.textContent || '').includes('机构调研')) {
                                surveyRoot = h.closest('.m_box') || h.parentElement;
                                break;
                            }
                        }
                    }
                    if (surveyRoot) {
                        const clean = (s) => (s || '').replace(/\\u3000/g, ' ')
                            .replace(/\\r/g, '')
                            .split('\\n')
                            .map(x => x.replace(/[ \\t]+/g, ' ').trim())
                            .filter(Boolean)
                            .join('\\n');
                        let dateNodes = surveyRoot.querySelectorAll('.m_tab a.tdates');
                        if (!dateNodes.length) dateNodes = surveyRoot.querySelectorAll('.m_tab a');
                        const dates = Array.from(dateNodes)
                            .map(a => (a.textContent || '').trim())
                            .filter(Boolean);
                        const panels = Array.from(surveyRoot.querySelectorAll('.m_tab_content'));
                        const visits = [];
                        panels.forEach((panel, idx) => {
                            const table = panel.querySelector('table');
                            const categories = [];
                            if (table) {
                                for (const tr of table.querySelectorAll('tbody tr')) {
                                    const cells = Array.from(tr.querySelectorAll('td'));
                                    if (cells.length < 2) continue;
                                    const category = (cells[0].textContent || '').trim();
                                    const names = Array.from(cells[1].querySelectorAll('a'))
                                        .map(a => (a.textContent || '').trim())
                                        .filter(t => t && t !== '查看更多' && t !== '收起更多');
                                    const instText = names.length
                                        ? names.join('、')
                                        : clean(cells[1].textContent)
                                            .replace(/查看更多|收起更多/g, '').trim();
                                    if (category && instText) {
                                        categories.push({ category, institutions: instText });
                                    }
                                }
                            }
                            const caption = table && table.querySelector('caption')
                                ? clean(table.querySelector('caption').textContent)
                                : '';
                            const countMatch = caption.match(/共有\\s*(\\d+)\\s*家/);
                            const institutionCount = countMatch
                                ? parseInt(countMatch[1], 10)
                                : null;
                            const sv = panel.querySelector('.sv_cont');
                            let content = '';
                            if (sv) {
                                const items = Array.from(
                                    sv.querySelectorAll('.cont-container li, .J_pageritem')
                                ).map(li => clean(li.textContent)).filter(Boolean);
                                content = items.length
                                    ? items.join('\\n')
                                    : clean(sv.textContent);
                            }
                            const date = dates[idx] || '';
                            if (date || categories.length || content) {
                                visits.push({
                                    date,
                                    institution_count: institutionCount,
                                    categories,
                                    institutions: categories
                                        .map(c => `${c.category}: ${c.institutions}`)
                                        .join('；'),
                                    content,
                                });
                            }
                        });
                        if (visits.length) out.research_visits = visits;
                    }

                    return out;
                }""")

                # 检查是否有数据
                total = (len(result.get("events", [])) + len(result.get("executive_changes", [])) +
                         len(result.get("shareholder_changes", [])) + len(result.get("guarantees", [])) +
                         len(result.get("violations", [])) + len(result.get("research_visits", [])))
                if total == 0:
                    return {"success": False, "error": f"event.html 无 {code} 数据"}

                return {
                    "success": True,
                    "data": {
                        "code": code,
                        **result,
                    },
                    "source": "同花顺F10",
                }

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_stock_dividend: 分红融资（同花顺 F10 astockpc SPA #/bonus）──
# 新版页面为 JS 渲染，真实数据来自 basicapi REST 接口。通过 playwright 打开
# SPA 页面并拦截 basicapi 响应（直连同接口亦可，此处以渲染方式保证稳定性）。


def _infer_marketid(code: str) -> int:
    """按 6 位代码前缀推断同花顺 marketid（新版 astockpc F10 URL 参数）。

    实测验证: 60/68(沪A+科创)→17, 90(沪B)→18, 00/30(深A)→33,
    20(深B)→34, 8/4(北交所)→151
    """
    c = str(code).zfill(6)
    if c.startswith(("60", "68")):
        return 17
    if c.startswith("90"):
        return 18
    if c.startswith(("00", "30")):
        return 33
    if c.startswith("20"):
        return 34
    if c.startswith(("8", "4")):
        return 151
    return 17


@cached(ttl=3600)
def fetch_stock_dividend(code: str, market: str = "", name: str = ""):
    """
    通过 playwright 访问同花顺新版 F10 分红融资页（astockpc SPA #/bonus），
    拦截 basicapi REST 响应提取:
    1. programme           分红方案历史（报告期/董事会/股东大会预案/实施公告/
                           股权登记日/除权除息日/方案/分红总额/进度/股利支付率/分配对象）
    2. label               分红诊断（送转潜力/派现概率等标签）
    3. share_info          股票基础信息（ths_code/上市日期）
    4. additional          增发概况+明细
    5. allotment           配股概况+明细
    6. org_allocated_detail 增发机构获配明细
    7. dividend_ratio      近三年分红比率
    market 未提供时按代码前缀推断（60/68→17, 90→18, 00/30→33, 20→34, 8/4→151）。
    """
    import asyncio
    import json
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    if not market:
        market = str(_infer_marketid(code))

    async def _do_query():
        from urllib.parse import quote

        name_q = quote(name or code)
        url = (
            "https://basic.10jqka.com.cn/astockpc/astockmain/index.html"
            f"#/bonus?code={code}&marketid={market}&code_name={name_q}"
        )
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 900})

                captured = {}
                api_prefix = "https://basic.10jqka.com.cn/basicapi"

                async def on_response(resp):
                    u = resp.url
                    key = None
                    if "dividend_ratio" in u:
                        key = "dividend_ratio"
                    elif u.startswith(api_prefix):
                        if "/finance/dividends/v1/programme" in u:
                            key = "programme"
                        elif "/finance/dividends/v1/label" in u:
                            key = "label"
                        elif "/component/share/v1/share_info" in u:
                            key = "share_info"
                        elif "/finance/financing/v1/additional" in u:
                            key = "additional"
                        elif "/finance/financing/v1/allotment" in u:
                            key = "allotment"
                        elif "/finance/financing/v1/org_allocated_detail" in u:
                            key = "org_allocated_detail"
                    if key and key not in captured:
                        try:
                            body = await resp.text()
                            try:
                                captured[key] = json.loads(body)
                            except Exception:
                                captured[key] = {"_raw": body[:2000]}
                        except Exception:
                            pass

                page.on("response", on_response)
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                # 信号等待: 分红模块渲染完成
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(document.body && document.body.innerText.includes('分红'))"
                    ),
                    timeout=15.0,
                )
                await asyncio.sleep(2)  # 等全部 basicapi 响应到齐

                if not captured.get("programme"):
                    text = ""
                    try:
                        text = await page.evaluate("() => document.body.innerText")
                    except Exception:
                        pass
                    return {
                        "success": False,
                        "error": "未拦截到分红数据接口响应",
                        "page_preview": text[:300],
                    }

                data = {"code": code, "marketid": market}
                data.update(captured)
                return {"success": True, "data": data, "source": "同花顺F10(astockpc)"}
            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_stock_news_f10: 新闻公告（同花顺 F10 news.html）──
# 新闻列表走 basicapi/notice/news 接口（页面内拦截），研报列表为页面渲染表格。

@cached(ttl=3600)
def fetch_stock_news_f10(code: str, limit: int = 15):
    """
    通过 playwright 访问同花顺 F10 news 页面（news.html），提取:
    1. 新闻列表（拦截 basicapi/notice/news: 标题/来源/作者/日期/链接）
    2. 研报列表（页面表格: 评级/研报标题/机构/报告日期）
    """
    import asyncio
    import json
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 900})
                url = f"https://basic.10jqka.com.cn/{code}/news.html"
                captured = {"news": None}

                async def on_response(resp):
                    u = resp.url
                    if "basicapi/notice/news" in u and captured["news"] is None:
                        try:
                            captured["news"] = json.loads(await resp.text())
                        except Exception:
                            pass

                page.on("response", on_response)
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                # 信号等待: 公告/研报板块渲染完成
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(document.body && (document.body.innerText.includes('公告列表') "
                        "|| document.body.innerText.includes('研报列表')))"
                    ),
                    timeout=15.0,
                )
                await asyncio.sleep(2)  # 等新闻接口响应到齐

                # 研报表: 表头含"评级"（评级/研报标题/机构/报告日期）
                research = await page.evaluate(
                    """() => {
                        const out = [];
                        for (const t of document.querySelectorAll('table')) {
                            const head = (t.innerText || '').slice(0, 40);
                            if (!head.includes('评级')) continue;
                            const rows = t.querySelectorAll('tr');
                            for (let i = 1; i < rows.length && out.length < 20; i++) {
                                const cells = Array.from(rows[i].querySelectorAll('td, th'))
                                    .map(c => (c.textContent || '').trim());
                                if (cells.length >= 4) {
                                    out.push({rating: cells[0], report: cells[1],
                                              institution: cells[2], date: cells[3]});
                                }
                            }
                        }
                        return out;
                    }"""
                )

                if captured["news"] is None:
                    return {"success": False, "error": "未拦截到新闻接口响应"}

                nd = captured["news"].get("data", {})
                news_items = []
                for it in (nd.get("data") or [])[:limit]:
                    news_items.append({
                        "seq": it.get("seq"),
                        "title": it.get("title"),
                        "date": it.get("date"),
                        "source": it.get("source"),
                        "author": it.get("author"),
                        "url": it.get("pc_url") or it.get("mobile_url") or it.get("client_url"),
                    })
                return {
                    "success": True,
                    "data": {
                        "code": code,
                        "total": nd.get("total"),
                        "news": news_items,
                        "research_reports": research,
                    },
                    "source": "同花顺F10",
                }
            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── fetch_industry_hotmap: 大盘星图行业热力 (东财 stockhotmap) ──
# 全市场个股 → 三级行业归属聚合。数据源: quote.eastmoney.com/stockhotmap 页面的
# getmcode/getquotebasedata/getquotedata 三个 API（绕过 push2 风控），其中约 5%
# 个股行经过 AES 加密，需在页面内用 CryptoJS 解密（密钥 = Datas 头 + mcode 尾段）。
# 注意: 全量聚合数据(重)与 ticker 定位(轻)解耦——数据本体按 (level, top_n) 缓存,
# ticker 不参与缓存键, 避免不同 analyst 传不同 ticker 导致重复爬取同一份大盘星图。

def _hotmap_locate_ticker(
    ticker: str,
    stock_bk: dict,
    bk_list: dict,
    industries: list,
    level: str,
) -> dict | None:
    """在已聚合的 industries 上定位目标股票所属行业(纯计算, 不爬取)。"""
    tcode = str(ticker).strip()
    if not (tcode.isdigit() and len(tcode) == 6):
        return None
    market = "1" if tcode.startswith(("6", "9")) else "0"
    tidx = stock_bk.get((market, tcode))
    if tidx is None:
        for m in ("0", "1"):
            if (m, tcode) in stock_bk:
                tidx = stock_bk[(m, tcode)]
                break
    if tidx is None or tidx >= len(bk_list[level]):
        return None
    tname = bk_list[level][tidx][0]
    ind = next((i for i in industries if i["name"] == tname), None)
    rank = industries.index(ind) + 1 if ind is not None else None
    return {
        "code": tcode,
        "industry": tname,
        "industry_code": (
            bk_list[level][tidx][2] if len(bk_list[level][tidx]) > 2 else ""
        ),
        "rank": rank,
        "total": len(industries),
        "count": ind["count"] if ind else None,
        "up": ind["up"] if ind else None,
        "down": ind["down"] if ind else None,
        "chg": ind["chg"] if ind else None,
        "zljzb": ind["zljzb"] if ind else None,
        "turnover": ind["turnover"] if ind else None,
    }


@cached(ttl=600)
def _fetch_industry_hotmap_core(level: str = "bk2", top_n: int = 20):
    """大盘星图行业热力全量聚合数据(按 level/top_n 缓存, 不含 ticker)。

    与 fetch_industry_hotmap 解耦: ticker 定位是纯计算, 不参与缓存键,
    同一份全量数据可服务任意目标股票, 避免跨 analyst 重复爬取。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.set_viewport_size({"width": 1280, "height": 900})
                await page.goto(
                    "https://quote.eastmoney.com/stockhotmap/",
                    wait_until="domcontentloaded", timeout=20000,
                )
                # 信号等待: SPA 加载完成（内部 fetch 解密依赖 CryptoJS 库）
                await _wait_for_ready(
                    page,
                    lambda: page.evaluate(
                        "() => !!(window.CryptoJS && document.body && document.body.innerText.length)"
                    ),
                    timeout=8.0,
                    poll_ms=200,
                )

                payload = await page.evaluate("""async () => {
                    const mcodeResp = await fetch('api/getmcode', {method:'POST'});
                    const {mcode} = await mcodeResp.json();
                    const baseResp = await fetch('api/getquotebasedata');
                    const base = await baseResp.json();
                    const quoteResp = await fetch('api/getquotedata?' +
                        new URLSearchParams({quotedata_hash: base.hash || ''}));
                    const datas = quoteResp.headers.get('Datas') || '';
                    const quote = await quoteResp.json();
                    const encRows = quote.data.filter(r => r.indexOf('|') < 0);
                    const key = datas + mcode.split('|').slice(1).join('|');
                    const decrypted = encRows.map(e => {
                        try { return CryptoJS.AES.decrypt(e, key).toString(CryptoJS.enc.Utf8); }
                        catch (err) { return null; }
                    });
                    return { base, quote, decrypted };
                }""")

                base = payload.get("base", {})
                quote = payload.get("quote", {})
                decrypted = payload.get("decrypted", [])
                if not base or not quote:
                    return {"success": False, "error": "大盘星图数据为空"}

                def _parse(row):
                    o = row.split("|")
                    if len(o) < 17:
                        return None
                    try:
                        zdf = float(o[3]) / 100.0 if o[3] not in ("-", "") else None
                        ltsz = float(o[13]) if o[13] not in ("-", "") else None
                        hsl = float(o[11]) / 100.0 if o[11] not in ("-", "") else None
                        zljzb = float(o[16]) / 100.0 if o[16] not in ("-", "") else None
                    except (ValueError, TypeError):
                        return None
                    return {"market": o[0], "code": o[1], "zdf": zdf,
                            "ltsz": ltsz, "hsl": hsl, "zljzb": zljzb}

                # merge plaintext + decrypted rows by market|code
                merged = {}
                for row in quote.get("data", []):
                    r = _parse(row)
                    if r:
                        merged[(r["market"], r["code"])] = r
                for drow in decrypted:
                    if drow:
                        r = _parse(drow)
                        if r:
                            merged[(r["market"], r["code"])] = r

                # baseinfo: bk1_idx|bk2_idx|bk3_idx|name|market|code|labels
                bk_idx = {"bk1": 0, "bk2": 1, "bk3": 2}[level]
                bk_list = {k: [x.split("|") for x in base.get(k, [])]
                           for k in ("bk1", "bk2", "bk3")}
                stock_bk = {}
                for row in base.get("baseinfo", []):
                    p = row.split("|")
                    if len(p) >= 7:
                        stock_bk[(p[4], p[5])] = int(p[bk_idx])

                from collections import defaultdict
                agg = defaultdict(lambda: {"n": 0, "up": 0, "down": 0,
                                           "chg_w": 0.0, "ltsz": 0.0,
                                           "zljzb_sum": 0.0, "zljzb_n": 0,
                                           "hsl_sum": 0.0, "hsl_n": 0,
                                           "leader": None, "leader_zdf": -999.0,
                                           "lagger": None, "lagger_zdf": 999.0})
                for (mkt, code), r in merged.items():
                    idx = stock_bk.get((mkt, code))
                    if idx is None:
                        continue
                    g = agg[idx]
                    g["n"] += 1
                    if r["zdf"] is not None:
                        if r["zdf"] > 0:
                            g["up"] += 1
                        elif r["zdf"] < 0:
                            g["down"] += 1
                        if r["ltsz"]:
                            g["chg_w"] += r["zdf"] * r["ltsz"]
                            g["ltsz"] += r["ltsz"]
                        if r["zdf"] > g["leader_zdf"]:
                            g["leader_zdf"] = r["zdf"]
                            g["leader"] = f"{r['code']} {r['zdf']:+.2f}%"
                        if r["zdf"] < g["lagger_zdf"]:
                            g["lagger_zdf"] = r["zdf"]
                            g["lagger"] = f"{r['code']} {r['zdf']:+.2f}%"
                    if r["zljzb"] is not None:
                        g["zljzb_sum"] += r["zljzb"]
                        g["zljzb_n"] += 1
                    if r["hsl"] is not None:
                        g["hsl_sum"] += r["hsl"]
                        g["hsl_n"] += 1

                industries = []
                for idx, g in agg.items():
                    if idx >= len(bk_list[level]):
                        continue
                    name = bk_list[level][idx][0]
                    industries.append({
                        "name": name,
                        "code": bk_list[level][idx][2] if len(bk_list[level][idx]) > 2 else "",
                        "count": g["n"],
                        "up": g["up"],
                        "down": g["down"],
                        "chg": round(g["chg_w"] / g["ltsz"], 2) if g["ltsz"] else None,
                        "zljzb": round(g["zljzb_sum"] / g["zljzb_n"], 2) if g["zljzb_n"] else None,
                        "turnover": round(g["hsl_sum"] / g["hsl_n"], 2) if g["hsl_n"] else None,
                        "leader": g["leader"],
                        "lagger": g["lagger"],
                    })
                industries.sort(key=lambda x: -(x["chg"] if x["chg"] is not None else -999))

                ret = {
                    "success": True,
                    "level": level,
                    "top_n": top_n,
                    "total_industries": len(industries),
                    "quotetime": quote.get("quotetime"),
                    "source": "东财大盘星图",
                }
                ret["top"] = industries[:top_n]
                ret["bottom"] = industries[-top_n:] if len(industries) > top_n * 2 else []
                # 供外层 ticker 定位复用（不参与返回给调用方）
                ret["_industries"] = industries
                ret["_stock_bk"] = stock_bk
                ret["_bk_list"] = bk_list
                return ret

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


def fetch_industry_hotmap(level: str = "bk2", top_n: int = 20, ticker: str = ""):
    """获取大盘星图行业热力数据（全市场个股按三级行业聚合）。

    level: bk1(一级行业) / bk2(二级行业) / bk3(三级行业)
    top_n: 返回涨跌幅加权前 top_n 与后 top_n 个行业（默认 20）
    ticker: 可选目标股票 6 位代码，返回其所属行业定位（行业名/排名/聚合数据）。
            仅参与结果组装, 不参与缓存键, 同一份全量数据可服务不同 ticker。

    Returns per-industry: 行业名/代码、个股数、上涨/下跌家数、
    流通市值加权涨跌幅(近似)、主力净占比均值、换手率均值、领涨/领跌股。
    """
    if level not in ("bk1", "bk2", "bk3"):
        level = "bk2"
    try:
        top_n = max(1, min(int(top_n), 100))
    except (ValueError, TypeError):
        top_n = 20

    ret = _fetch_industry_hotmap_core(level, top_n)
    if not ret.get("success"):
        return ret

    # 目标股票行业定位: 纯计算复用 core 的全量数据, 不触发重新爬取。
    # 注意: 缓存对象不可修改(多调用方共享), 先浅拷贝再组装 target。
    import copy
    ret = copy.copy(ret)
    industries = ret.pop("_industries", None)
    stock_bk = ret.pop("_stock_bk", None)
    bk_list = ret.pop("_bk_list", None)
    if ticker and industries is not None and stock_bk is not None and bk_list is not None:
        target_info = _hotmap_locate_ticker(ticker, stock_bk, bk_list, industries, level)
        if target_info:
            ret["target"] = target_info
    return ret


@cached(ttl=600)
def fetch_industry_board(top_n: int = 20):
    """获取东财官方行业板块排名（Playwright 爬取 gridlist#industry_board_2 页面）。

    数据源: https://quote.eastmoney.com/center/gridlist.html#industry_board_2
    页面按涨跌幅降序渲染全部行业板块（约128个），每页20行，底部 qtpager 翻页。
    字段: 排名/板块名/最新价/涨跌额/涨跌幅/总市值/换手率/上涨家数/下跌家数/领涨股。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    try:
        top_n = max(1, min(int(top_n), 100))
    except (ValueError, TypeError):
        top_n = 20

    PER_PAGE = 20

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    await page.set_viewport_size({"width": 1400, "height": 900})
                except Exception:
                    pass
                try:
                    await page.goto(
                        "https://quote.eastmoney.com/center/gridlist.html#industry_board_2",
                        wait_until="domcontentloaded", timeout=20000,
                    )
                except Exception:
                    pass
                try:
                    await page.wait_for_selector(".quotetable tbody tr", timeout=15000)
                except Exception as e:
                    return {"success": False, "error": f"行业板块表格未渲染: {e}"}

                # 表格快照: 行数|首行rank|首行名称|末行rank|末行名称
                SNAPSHOT_JS = """() => {
                    const trs = document.querySelectorAll('.quotetable tbody tr');
                    if (!trs.length) return '';
                    const c = (tds) => tds.length
                        ? tds[0].textContent.trim() + '|' + tds[1].textContent.trim()
                        : '';
                    return trs.length + '|' + c(trs[0].querySelectorAll('td'))
                                    + '|' + c(trs[trs.length - 1].querySelectorAll('td'));
                }"""

                async def _wait_page_settled(expected_rank, timeout=12.0):
                    """等待表格渲染稳定: 首行rank匹配, 且间隔350ms两次快照完全一致。

                    SPA 翻页时 rank 列先按 pageIndex 刷新、行内容后渲染,
                    只查首行 rank 会读到"旧内容+新排名"的脏数据, 必须等快照稳定。
                    """
                    import time as _t
                    deadline = _t.time() + timeout
                    while _t.time() < deadline:
                        sig = await page.evaluate(SNAPSHOT_JS)
                        if sig and sig.split("|")[1] == str(expected_rank):
                            await page.wait_for_timeout(350)
                            sig2 = await page.evaluate(SNAPSHOT_JS)
                            if sig2 == sig:
                                return True
                        else:
                            await page.wait_for_timeout(350)
                    return False

                total_pages = await page.evaluate("""() => {
                    const links = Array.from(document.querySelectorAll('.qtpager a'));
                    const nums = links.map(a => parseInt(a.textContent)).filter(n => !isNaN(n));
                    return nums.length ? Math.max(...nums) : 1;
                }""")

                items = []
                seen_names = set()
                MAX_READ_TRIES = 3

                async def _goto_page(pn: int, *, reload_page: bool) -> None:
                    if reload_page:
                        try:
                            await page.reload(
                                wait_until="domcontentloaded", timeout=20000
                            )
                            await page.wait_for_selector(
                                ".quotetable tbody tr", timeout=15000
                            )
                        except Exception:
                            pass
                    if pn <= 1:
                        return
                    try:
                        await page.click(f'.qtpager a:text-is("{pn}")', timeout=3000)
                    except Exception:
                        try:
                            await page.fill(
                                '.qtpager .gotoform input[type="text"]', str(pn)
                            )
                            await page.click('.qtpager .gotoform input[type="submit"]')
                        except Exception:
                            pass

                for pn in range(1, total_pages + 1):
                    rows = []
                    ok = False
                    for _try in range(MAX_READ_TRIES):
                        if pn > 1:
                            # A failed/partially-rendered page cannot be fixed by
                            # re-reading the same DOM; retry navigation and on
                            # later tries reload the SPA before jumping to pn.
                            await _goto_page(pn, reload_page=_try > 0)
                        if not await _wait_page_settled((pn - 1) * PER_PAGE + 1):
                            if _try == MAX_READ_TRIES - 1:
                                return {"success": False, "error": f"翻页到第{pn}页后表格未稳定"}
                            continue
                        rows = await page.evaluate("""() => {
                            const num = (td) => {
                                const t = td ? td.textContent.trim() : '';
                                const m = t.match(/-?[0-9.]+/);
                                return m ? parseFloat(m[0]) : null;
                            };
                            return Array.from(document.querySelectorAll('.quotetable tbody tr')).map(tr => {
                                const tds = Array.from(tr.querySelectorAll('td'));
                                const nameA = tds[1] ? tds[1].querySelector('a') : null;
                                const name = nameA ? nameA.textContent.trim()
                                                    : (tds[1] ? tds[1].textContent.trim() : '');
                                const href = nameA ? (nameA.getAttribute('href') || '') : '';
                                const m = href.match(/BK\\d+/);
                                return {
                                    rank: num(tds[0]),
                                    code: m ? m[0] : '',
                                    name: name,
                                    price: num(tds[3]),
                                    change: num(tds[4]),
                                    chg: num(tds[5]),
                                    mktcap: tds[6] ? tds[6].textContent.trim() : '',
                                    turnover: num(tds[7]),
                                    up: num(tds[8]),
                                    down: num(tds[9]),
                                    leader_name: tds[10] ? tds[10].textContent.trim() : '',
                                    leader_chg: num(tds[11]),
                                };
                            });
                        }""")
                        names = [
                            str(r.get("name", "")).strip()
                            for r in rows
                            if str(r.get("name", "")).strip()
                        ]
                        dup_names = [
                            n
                            for n in names
                            if n in seen_names or names.count(n) > 1
                        ]
                        if rows and len(names) == len(rows) and not dup_names:
                            ok = True
                            break
                        # 翻页竞态脏数据(旧行内容+新rank列/重复页)，重试导航后重读
                        await page.wait_for_timeout(1500)
                    if not ok:
                        return {"success": False, "error": f"第{pn}页数据校验失败(重复板块名称)"}
                    seen_names.update(r.get("name", "") for r in rows)
                    items.extend(rows)

                if not items:
                    return {"success": False, "error": "行业板块表格无数据行"}

                # 兜底去重: 防止极端情况下读到重渲染残留
                seen = set()
                dedup = []
                for it in items:
                    if it["rank"] in seen:
                        continue
                    seen.add(it["rank"])
                    dedup.append(it)
                items = dedup
                items.sort(key=lambda x: x["rank"] if x["rank"] is not None else 99999)
                return {
                    "success": True,
                    "total_industries": len(items),
                    "top_n": top_n,
                    "source": "东财行业板块页面 gridlist#industry_board_2 (Playwright)",
                    "top": items[:top_n],
                    "bottom": items[-top_n:] if len(items) > top_n * 2 else [],
                }

            finally:
                try:
                    await page.close()
                except Exception:
                    pass

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


@cached(ttl=180, hard=900)
def fetch_global_news_cls(limit: int = 20):
    """财联社电报全球快讯（Playwright 爬取）。

    数据源: https://www.cls.cn/telegraph
    财联社电报页会请求带 sign 签名的 api/cache 接口（直接 HTTP 已 404），
    通过拦截页面响应获取 roll_data。
    字段: title/brief/content/ctime(unix秒)/level(A/B/C重要度)。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    try:
        limit = max(1, min(int(limit), 50))
    except (ValueError, TypeError):
        limit = 20

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    try:
                        await page.set_viewport_size({"width": 1400, "height": 900})
                    except Exception:
                        pass
                    captured = []

                    async def _on_resp(resp):
                        if "api/cache" in resp.url and "telegraph" in resp.url:
                            try:
                                body = await resp.text()
                                data = json.loads(body)
                                roll = (data.get("data") or {}).get("roll_data") or []
                                if roll:
                                    captured.append(roll)
                            except Exception:
                                pass

                    page.on("response", lambda r: asyncio.create_task(_on_resp(r)))
                    try:
                        await page.goto(
                            "https://www.cls.cn/telegraph",
                            wait_until="domcontentloaded", timeout=20000,
                        )
                    except Exception:
                        pass
                    # 等待拦截到数据（最长 15s）
                    deadline = time.time() + 15
                    while not captured and time.time() < deadline:
                        await page.wait_for_timeout(500)

                    if not captured:
                        return {"success": False, "error": "未捕获到财联社电报数据 (api/cache 未返回)"}

                    roll = captured[0]
                    items = []
                    for it in roll:
                        title = (it.get("title") or "").strip() or (it.get("brief") or "").strip()
                        if not title:
                            continue
                        ctime = it.get("ctime", "")
                        pub_time = ""
                        if ctime:
                            try:
                                pub_time = datetime.fromtimestamp(int(ctime)).strftime("%Y-%m-%d %H:%M")
                            except (ValueError, TypeError, OSError):
                                pub_time = str(ctime)
                        items.append({
                            "title": title,
                            "content": (it.get("content") or "").strip() or (it.get("brief") or "").strip(),
                            "time": pub_time,
                            "ctime": ctime,
                            "level": it.get("level", ""),
                            "source": "CLS Wire",
                        })
                    if not items:
                        return {"success": False, "error": "财联社电报无数据条目"}
                    return {
                        "success": True,
                        "data": items[:limit],
                        "total": len(roll),
                        "limit": limit,
                        "source": "财联社电报 cls.cn/telegraph (Playwright)",
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


@cached(ttl=180, hard=900)
def fetch_global_news_em(limit: int = 20):
    """东方财富 7x24 全球快讯（Playwright 爬取）。

    数据源: https://kuaixun.eastmoney.com/
    页面请求 np-weblist.eastmoney.com/comm/web/getFastNewsList（JSONP 格式），
    通过拦截页面响应剥壳解析 fastNewsList。
    字段: title/summary/showTime。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    try:
        limit = max(1, min(int(limit), 50))
    except (ValueError, TypeError):
        limit = 20

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    try:
                        await page.set_viewport_size({"width": 1400, "height": 900})
                    except Exception:
                        pass
                    captured = []

                    async def _on_resp(resp):
                        if "getFastNewsList" in resp.url:
                            try:
                                body = await resp.text()
                                # JSONP 剥壳: jQueryxxx({...})
                                if body.startswith("jQuery"):
                                    body = body[body.index("(") + 1: body.rindex(")")]
                                data = json.loads(body)
                                items = (data.get("data") or {}).get("fastNewsList") or []
                                if items:
                                    captured.append(items)
                            except Exception:
                                pass

                    page.on("response", lambda r: asyncio.create_task(_on_resp(r)))
                    try:
                        await page.goto(
                            "https://kuaixun.eastmoney.com/",
                            wait_until="domcontentloaded", timeout=20000,
                        )
                    except Exception:
                        pass
                    # 等待拦截到数据（最长 15s）
                    deadline = time.time() + 15
                    while not captured and time.time() < deadline:
                        await page.wait_for_timeout(500)

                    if not captured:
                        return {"success": False, "error": "未捕获到东财7x24快讯数据 (getFastNewsList 未返回)"}

                    items = []
                    for it in captured[0]:
                        title = (it.get("title") or "").strip()
                        if not title:
                            continue
                        items.append({
                            "title": title,
                            "content": (it.get("summary") or "").strip(),
                            "time": it.get("showTime", ""),
                            "source": "Eastmoney Global",
                        })
                    if not items:
                        return {"success": False, "error": "东财7x24快讯无数据条目"}
                    return {
                        "success": True,
                        "data": items[:limit],
                        "total": len(captured[0]),
                        "limit": limit,
                        "source": "东财7x24 kuaixun.eastmoney.com (Playwright)",
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


@cached(ttl=180, hard=900)
def fetch_stock_news_em(limit: int = 20):
    """东财股票频道新闻汇总（Playwright 爬取 DOM）。

    数据源: https://stock.eastmoney.com/
    按区块提取重点栏目新闻（股市聚焦[焦点/题材/个股/市场/主力]/大盘分析/板块聚焦/
    行业研究/热门股追踪/主力动态/股市直播/港股聚焦/亚太市场/美股聚焦/欧洲市场等），
    每条: 标题(a.title 完整标题)/URL/发布时间(如有)/所属区块。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    try:
        limit = max(1, min(int(limit), 120))
    except (ValueError, TypeError):
        limit = 20

    EXTRACT_JS = """() => {
        const out = [];
        const seen = new Set();
        document.querySelectorAll('div.card_title, div.card_header').forEach(titleEl => {
            const sec = (titleEl.textContent || '').replace(/更多\\s*$/, '').trim();
            if (!sec) return;
            let node = titleEl.parentElement;
            if (!node) return;
            if (!/card/i.test(node.className)) {
                for (let d = 0; d < 3; d++) {
                    if (!node.parentElement) break;
                    node = node.parentElement;
                    if (/card/i.test(node.className)) break;
                }
            }
            if (!/card/i.test(node.className)) return;
            node.querySelectorAll('a[href*="finance.eastmoney.com/a/"]').forEach(a => {
                const href = (a.href || '').split('#')[0];
                if (!href || seen.has(href)) return;
                const title = (a.title || a.textContent || '').trim().replace(/\\s+/g, ' ');
                if (title.length < 6) return;
                seen.add(href);
                let sub = '';
                const li = a.closest('li');
                if (li && /list-title/.test(li.className)) {
                    const tag = li.querySelector('span, strong');
                    if (tag) sub = (tag.textContent || '').trim();
                }
                let time = '';
                const parent = a.parentElement;
                if (parent) {
                    const sp = parent.querySelector('span.pull-right');
                    if (sp) time = sp.textContent.trim();
                }
                out.push({title: title, url: href, time: time, section: sub ? sec + '-' + sub : sec});
            });
        });
        // 行业研报表 (日期/板块名/相关链接/涨跌幅/行业研报标题)
        document.querySelectorAll('table').forEach(t => {
            const head = (t.innerText || '').slice(0, 60);
            if (!(head.includes('涨跌幅') && head.includes('行业研报'))) return;
            t.querySelectorAll('tbody tr').forEach(tr => {
                const tds = tr.querySelectorAll('td');
                if (tds.length < 5) return;
                const date = (tds[0].textContent || '').trim();
                const nameA = tds[1].querySelector('a');
                const name = nameA ? nameA.textContent.trim() : (tds[1].textContent || '').trim();
                const chg = (tds[3].textContent || '').trim();
                const reportA = tds[4].querySelector('a');
                const rtitle = reportA ? (reportA.textContent || '').trim() : (tds[4].textContent || '').trim();
                const rurl = reportA ? reportA.href : '';
                if (!name || !rtitle) return;
                const key = date + name + rtitle;
                if (seen.has(key)) return;
                seen.add(key);
                out.push({
                    title: [date, name, chg, rtitle].filter(Boolean).join(' ') + ' ',
                    url: rurl,
                    time: date,
                    section: '行业研报表'
                });
            });
        });
        return out;
    }"""

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    try:
                        await page.set_viewport_size({"width": 1400, "height": 900})
                    except Exception:
                        pass
                    try:
                        await page.goto(
                            "https://stock.eastmoney.com/",
                            wait_until="domcontentloaded", timeout=20000,
                        )
                    except Exception:
                        pass
                    try:
                        await page.wait_for_selector("div.card_title", timeout=15000)
                    except Exception as e:
                        return {"success": False, "error": f"东财股票频道区块未渲染: {e}"}
                    items = await page.evaluate(EXTRACT_JS)
                    if not items:
                        return {"success": False, "error": "东财股票频道无新闻条目"}
                    return {
                        "success": True,
                        "data": items[:limit],
                        "total": len(items),
                        "limit": limit,
                        "source": "东财股票频道 stock.eastmoney.com (Playwright)",
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── API 路由表 ──
# ── 18. Bing 搜索 (国内直连) ──

_BING_FRESHNESS_FILTER = {
    "day": 'ex1:"ez5_1704"',
    "week": 'ex1:"ez5_1703"',
    "month": 'ex1:"ez5_1702"',
}

@cached(ttl=180, hard=900)
def fetch_search_bing(q: str, count: int = 20, freshness: str = ""):
    """Bing 网页搜索（www.bing.com 国内直连, 自动落到 cn.bing.com）。

    返回每条: 标题/URL/摘要/来源域名/发布时间(如有)。
    freshness: "" | "day" | "week" | "month" → Bing filters 时间过滤。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    try:
        count = max(1, min(int(count), 20))
    except (ValueError, TypeError):
        count = 20

    filters = _BING_FRESHNESS_FILTER.get(str(freshness).strip().lower(), "")

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    await page.set_viewport_size({"width": 1280, "height": 900})
                    from urllib.parse import quote

                    async def _extract():
                        results = await page.evaluate("""() => {
                            const out = [];
                            document.querySelectorAll('li.b_algo').forEach(li => {
                                const a = li.querySelector('h2 a');
                                if (!a) return;
                                const cap = li.querySelector('.b_caption p, .b_caption');
                                const cite = li.querySelector('cite');
                                const t = li.querySelector('time');
                                const snippet = cap ? cap.textContent.trim() : '';
                                let dom = '';
                                if (cite) {
                                    dom = cite.textContent.trim()
                                        .replace(/^https?:\\/\\//, '').replace(/^www\\./, '');
                                } else {
                                    try {
                                        const u = new URL(a.href);
                                        dom = u.hostname.replace(/^www\\./, '');
                                    } catch (e) {}
                                }
                                out.push({
                                    title: a.textContent.trim(),
                                    url: a.href,
                                    snippet: snippet.slice(0, 400),
                                    source_domain: dom,
                                    publish_time: t ? t.textContent.trim() : '',
                                });
                            });
                            return out;
                        }""")
                        return results

                    # Bing cn 每页最多 10 条, count>10 时翻页 (first=11) 取第二页
                    pages_to_fetch = 2 if count > 10 else 1
                    all_results = []
                    for pn in range(pages_to_fetch):
                        if pn == 0:
                            url = (
                                "https://www.bing.com/search?q=" + quote(q)
                                + f"&setlang=zh-hans&cc=cn&count=10"
                            )
                        else:
                            url = (
                                "https://www.bing.com/search?q=" + quote(q)
                                + f"&setlang=zh-hans&cc=cn&first={pn * 10 + 1}"
                            )
                        if filters:
                            url += "&filters=" + quote(filters)
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                        except Exception:
                            pass
                        try:
                            await page.wait_for_selector("li.b_algo", timeout=12000)
                        except Exception:
                            pass
                        # 信号等待: 结果条数稳定后再提取（懒加载渐进渲染）
                        async def _bing_results_settled():
                            n = await page.evaluate("() => document.querySelectorAll('li.b_algo').length")
                            if n == 0:
                                return False
                            await page.wait_for_timeout(400)
                            return (await page.evaluate("() => document.querySelectorAll('li.b_algo').length")) == n
                        await _wait_for_ready(page, _bing_results_settled, timeout=6.0, confirm_rounds=1)
                        page_results = await _extract()
                        seen = {r["url"] for r in all_results}
                        for r in page_results:
                            if r["url"] not in seen:
                                all_results.append(r)
                    all_results = all_results[:count]
                    if not all_results:
                        return {"success": False, "error": "Bing 无搜索结果或页面结构变化"}
                    return {
                        "success": True, "query": q,
                        "count": len(all_results), "results": all_results,
                        "source": "Bing (cn)",
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 19. 夸克 AI 搜索 (ai.quark.cn, 结构化 AI 总结 + 资讯列表) ──
# 纯 URL 直访: https://ai.quark.cn/s/x?from=kkframenew_resultsearch&by=submit&q={查询词}
# pageid 随意(页面自动重定向生成), 关键参数是 q。AI 回答异步生成约 5-10s。
# 结果页: .results 为 AI 总结区(直接给答案), .result-EzdYH 为资讯卡片。

_QUARK_ITEM_SEL = '[class*="result-EzdYH"], [class*="result-"]'
# AI 总结容器: .sgs-container (流式生成, 可能很短或不存在——不是每个查询都触发 AI 总结)
# 资讯列表: .results (预渲染, t≈1s 即出现, 稳定)
_QUARK_SUMMARY_SEL = '.sgs-container'
_QUARK_RESULTS_SEL = '.results'

@cached(ttl=600)
def fetch_search_quark(q: str, count: int = 10):
    """夸克 AI 网页搜索（ai.quark.cn 国内直连）。

    返回: AI 结构化总结(ai_summary) + 资讯条目列表(标题/URL/摘要/来源/日期)。
    """
    import asyncio
    import re
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    try:
        count = max(1, min(int(count), 20))
    except (ValueError, TypeError):
        count = 10

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    await page.set_viewport_size({"width": 1280, "height": 900})
                    from urllib.parse import quote
                    url = (
                        "https://ai.quark.cn/s/x?from=kkframenew_resultsearch"
                        f"&by=submit&q={quote(q)}"
                    )
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    # AI 回答异步生成: 轮询等待 .sgs-container (AI 总结) 出现并稳定。
                    # 注意: 不是每个查询都触发 AI 总结——资讯列表(.results)预渲染稳定,
                    # AI 总结(.sgs-container)流式生成, 且生成前容器内是"以上内容由AI生成"
                    # 的模板占位文本(~41字符)。因此:
                    #   - 长度 <=100 或含模板关键词 → 视为"未开始生成", 不计入稳定判定
                    #   - 真实内容(>100字符) 连续两次采样长度相同 → 生成完成
                    #   - 15s 上限兜底; 超时后 sgs 仍为模板/空 → ai_summary 置空(降级)
                    summary = ""
                    deadline = time.time() + 15
                    last_len = -1
                    stable_count = 0
                    _QUARK_TEMPLATE_MARK = "以上内容由AI生成"
                    while time.time() < deadline:
                        try:
                            await page.wait_for_selector(
                                _QUARK_SUMMARY_SEL, state="attached", timeout=4000
                            )
                            await page.wait_for_timeout(600)
                            summary = await page.evaluate(
                                """() => {
                                    const el = document.querySelector('.sgs-container');
                                    return el ? el.innerText.trim() : '';
                                }"""
                            )
                            cur_len = len(summary)
                            # 模板占位: 未开始生成, 重置稳定计数继续等
                            if cur_len <= 100 or _QUARK_TEMPLATE_MARK in summary[:200]:
                                stable_count = 0
                                last_len = cur_len
                                await page.wait_for_timeout(1500)
                                continue
                            if cur_len == last_len:
                                stable_count += 1
                                if stable_count >= 2:
                                    break  # 真实内容连续 2 次相同 = 生成完成
                            else:
                                stable_count = 0
                            last_len = cur_len
                            # 足够长直接收(避免长回答浪费轮询)
                            if cur_len >= 3000:
                                break
                        except Exception:
                            pass
                        await page.wait_for_timeout(1500)

                    # 模板/占位文本不入库
                    if len(summary) <= 100 or _QUARK_TEMPLATE_MARK in summary[:200]:
                        summary = ""

                    # 资讯条目: 从 .results 内的 result 卡片提取
                    items = await page.evaluate(
                        """(maxItems) => {
                        const out = [];
                        // 资讯卡片: article 下的链接组; 用 article a[href^=http] 提取标题/链接,
                        // 再用卡片文本解析来源与日期
                        const cards = document.querySelectorAll('article [class*="result-"]');
                        const seen = new Set();
                        for (const card of cards) {
                            const a = card.querySelector('a[href^="http"]');
                            if (!a) continue;
                            const title = (a.textContent || '').trim();
                            if (title.length < 5 || seen.has(title)) continue;
                            seen.add(title);
                            const href = a.href;
                            const txt = (card.textContent || '').trim();
                            // 来源: 匹配常见媒体名
                            const srcM = txt.match(/(新浪财经|新浪|有驾|百家号|今日头条|网易|腾讯|东方财富|证券时报|每经网|财联社|雪球|同花顺|搜狐|凤凰|澎湃|界面|第一财经|21财经|中国证券报|上海证券报|证券日报|华夏时报|经济观察报)/);
                            const dateM = txt.match(/(20\\d{2})[-/年.](\\d{1,2})[-/月.](\\d{1,2})/);
                            out.push({
                                title: title.slice(0, 120),
                                url: href,
                                snippet: txt.replace(/window\\._q_wl_sc_\\d+ = Date\\.now\\(\\)/g, '').slice(0, 300),
                                source_domain: srcM ? srcM[1] : '',
                                publish_time: dateM ? `${dateM[1]}-${dateM[2].padStart(2,'0')}-${dateM[3].padStart(2,'0')}` : '',
                            });
                            if (out.length >= maxItems) break;
                        }
                        return out;
                    }""",
                        count,
                    )
                    # 降级判定: summary 与 items 双空才算失败; 任一有值即返回部分结果
                    if not summary and not items:
                        return {"success": False, "error": "夸克未返回结果(可能被风控或查询异常)"}
                    return {
                        "success": True,
                        "query": q,
                        "count": len(items),
                        "results": items,
                        "ai_summary": summary[:4000],
                        "partial": len(summary) <= 100,
                        "source": "夸克 AI",
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── 20. 文章正文抓取 (站点专用选择器 + 通用启发式兜底) ──

_ARTICLE_SELECTORS = {
    "eastmoney.com":     (".txtinfos", ".article-content", ".ContentBody", "#ContentBody"),
    "cls.cn":            (".article-content", ".rich_media_content", "#content"),
    "stcn.com":          (".article-content", "#content"),
    "sina.com.cn":       (".article", "#artibody", "#article"),
    "10jqka.com.cn":     (".news-content.article-content", ".news-content-parsed", ".main-content", "#content", ".atc-content"),
    "mp.weixin.qq.com":  (".rich_media_content", "#js_content"),
}

# 正文截断: 尽量在句子边界(。！？；\n)处截断, 避免切断在句中
_SENTENCE_BOUNDARIES = ("。", "！", "？", "；", "\n")


def _truncate_at_sentence(text: str, limit: int) -> str:
    """在 limit 内找最后一个句子边界标点截断; 找不到则硬截断。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # 边界不能太靠前(低于 limit 的一半则视为无有效边界)
    floor = limit // 2
    for sep in _SENTENCE_BOUNDARIES:
        idx = cut.rfind(sep)
        if idx >= floor:
            return cut[: idx + 1].rstrip()
    return cut.rstrip()

@cached(ttl=300)
def _extract_with_trafilatura(html: str) -> str:
    """trafilatura 正文提取（无 LLM，纯算法，适配任意站点结构）。

    作为站点专用选择器的兜底：选择器未命中/提取过短时调用。
    返回提取到的正文（可能为空）。
    """
    try:
        import trafilatura
    except ImportError:
        return ""
    try:
        return (trafilatura.extract(
            html,
            include_comments=False,
            include_tables=True,
            favor_precision=True,  # 兜底场景宁缺毋滥: 剔除导航/推荐/页脚噪音
        ) or "").strip()
    except Exception:
        return ""


def fetch_article(url: str, max_chars: int = 3000):
    """抓取网页正文: 标题/发布时间/正文(按域名选择器优先, 通用启发式兜底)。

    安全: 仅允许 http(s) URL; 超时/无正文时返回 error, 由调用方回退 SERP 摘要。
    """
    import asyncio
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"success": False, "error": "playwright 未安装"}

    if not url.lower().startswith(("http://", "https://")):
        return {"success": False, "error": "仅支持 http/https URL"}
    try:
        max_chars = max(500, min(int(max_chars), 20000))
    except (ValueError, TypeError):
        max_chars = 3000

    from urllib.parse import urlparse
    host = urlparse(url).netloc.lower()
    preferred = []
    for dom, sels in _ARTICLE_SELECTORS.items():
        if dom in host:
            preferred = list(sels)
            break

    async def _do_query():
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(_WENCAI_CDP)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await ctx.new_page()
                try:
                    await page.set_viewport_size({"width": 1280, "height": 900})
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    except Exception as e:
                        return {"success": False, "error": f"页面打开失败: {str(e)[:120]}"}

                    # 智能等待: 优先等待正文容器出现(动态/懒加载页面), 超时则继续走启发式兜底
                    wait_sel = (preferred[0] if preferred else "article")
                    try:
                        await page.wait_for_selector(
                            wait_sel, state="attached", timeout=5000
                        )
                    except Exception:
                        pass

                    # 信号等待: 正文文本量稳定后再提取（懒加载渐进渲染, 最长 4s 兜底）
                    async def _article_text_settled():
                        n = await page.evaluate("() => (document.body ? document.body.innerText.length : 0)")
                        if n < 100:
                            return False
                        await page.wait_for_timeout(400)
                        return (await page.evaluate("() => (document.body ? document.body.innerText.length : 0)")) == n
                    await _wait_for_ready(page, _article_text_settled, timeout=4.0, confirm_rounds=1)

                    # 正文提取: trafilatura 主路径（结构自适应，无 LLM 依赖，
                    # 无需为每个外站维护选择器；JS 选择器仅作最后保险）
                    try:
                        html = await page.content()
                    except Exception:
                        html = ""
                    text = _extract_with_trafilatura(html)

                    # 标题/时间: meta 标签确定性提取（meta 日期在 content 属性）
                    meta = await page.evaluate(
                        """() => {
                        const pick = (q) => {
                            const el = document.querySelector(q);
                            if (!el) return '';
                            const tag = (el.tagName || '').toLowerCase();
                            const value = tag === 'meta'
                                ? (el.getAttribute('content') || el.textContent || '')
                                : (el.textContent || '');
                            return value.trim();
                        };
                        return {
                            title: pick('meta[property="og:title"]')
                                || pick('meta[name="title"]') || document.title || '',
                            time: pick('meta[property="article:published_time"]')
                                || pick('meta[name="publishdate"]')
                                || pick('meta[name="pubdate"]')
                                || pick('meta[name="firstpublishedtime"]')
                                || pick('meta[name="lastmodifiedtime"]')
                                || pick('time')
                        };
                    }"""
                    )
                    title = (meta.get("title") or "").strip()
                    pub_time = (meta.get("time") or "").strip()

                    # trafilatura 未提取到 → 回退 JS 选择器提取（原逻辑作保险）
                    if len(text) < 100:
                        data = await page.evaluate(
                            """(preferred) => {
                            const pick = (q) => {
                                const el = document.querySelector(q);
                                if (!el) return '';
                                const tag = (el.tagName || '').toLowerCase();
                                const value = tag === 'meta'
                                    ? (el.getAttribute('content') || el.textContent || '')
                                    : (el.textContent || '');
                                return value.trim();
                            };
                            const title = pick('meta[property="og:title"]')
                                || pick('meta[name="title"]') || document.title || '';
                            const time = pick('meta[property="article:published_time"]')
                                || pick('meta[name="publishdate"]')
                                || pick('meta[name="pubdate"]')
                                || pick('meta[name="firstpublishedtime"]')
                                || pick('meta[name="lastmodifiedtime"]')
                                || pick('time');
                            const sels = [
                                ...(preferred || []),
                                'article', 'main', '[role="main"]',
                                '.article-content', '.article', '.content', '.post-content',
                                '#artibody', '.rich_media_content', '#js_content', '.ContentBody',
                            ].filter((v, i, a) => a.indexOf(v) === i);
                            let best = null, bestLen = 0;
                            for (const s of sels) {
                                const els = document.querySelectorAll(s);
                                for (const el of els) {
                                    const t = (el.innerText || '').trim();
                                    if (t.length > bestLen) { best = t; bestLen = t.length; }
                                }
                            }
                            // 兜底: 取 body 文本, 去掉脚本/样式
                            if (!best || bestLen < 100) {
                                const b = document.body.cloneNode(true);
                                b.querySelectorAll('script, style, noscript, iframe, nav, header, footer, aside').forEach(n => n.remove());
                                best = (b.innerText || '').trim();
                            }
                            return { title, time, text: best };
                        }""",
                            preferred,
                        )
                        fallback_text = (data.get("text") or "").strip()
                        if len(fallback_text) > len(text):
                            text = fallback_text
                        if not title:
                            title = (data.get("title") or "").strip()
                        if not pub_time:
                            pub_time = (data.get("time") or "").strip()

                    if not text:
                        return {"success": False, "error": "未提取到正文（可能需要登录/反爬）"}
                    text = "\n".join(
                        line.strip() for line in text.split("\n") if line.strip()
                    )
                    truncated = len(text) > max_chars
                    if truncated:
                        text = _truncate_at_sentence(text, max_chars)
                    return {
                        "success": True,
                        "url": url,
                        "title": title,
                        "publish_time": pub_time,
                        "text": text,
                        "truncated": truncated,
                        "source_domain": host,
                    }
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            except Exception as e:
                return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    try:
        return _run_async(_do_query)
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


# ═══════════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════════

ROUTES = {
    "/api/fund-flow":            ("个股资金流+概念(问财)",   fetch_fund_flow_wencai, ["code"]),
    "/api/stock-basic":          ("股本结构(同花顺F10)",     fetch_stock_basic, ["code"]),
    "/api/stock-homepage":       ("首页综合(同花顺F10)",    fetch_stock_homepage, ["code"]),
    "/api/stock-holder":         ("股东研究(同花顺F10)",    fetch_stock_holder, ["code"]),
    "/api/stock-equity-history": ("股本历史(同花顺F10)",    fetch_stock_equity_history, ["code"]),
    "/api/stock-industry-peers": ("同行业对标(同花顺)",      fetch_stock_industry_peers, ["code"]),
    "/api/market-overview":      ("大盘概览(东财行情)",     fetch_market_overview, []),
    "/api/stock-position":       ("主力持仓(同花顺F10)",    fetch_stock_position, ["code"]),
    "/api/stock-kline-full":     ("个股增强K线(东财)",      fetch_stock_kline_full, ["code"]),
    "/api/financial-quarterly":  ("财务指标(同花顺F10)",    fetch_financial_quarterly, ["code"]),
    "/api/f10-snapshot":         ("F10单页全量快照(同花顺)",  fetch_f10_snapshot, ["code"]),
    "/api/concept-blocks":       ("个股概念归属(问财)",      fetch_concept_blocks_wencai, ["code"]),
    "/api/stock-concept":        ("概念板块明细(同花顺F10)", fetch_stock_concept, ["code"]),
    "/api/stock-levels":         ("支撑位/压力位(问财)",     fetch_stock_levels, ["code"]),
    "/api/wencai-all":           ("问财全数据(问财)",        fetch_wencai_all, ["code"]),
    "/api/eps-forecast":         ("EPS一致预期(同花顺F10)",  fetch_eps_forecast, ["code"]),
    "/api/executive-changes":    ("高管持股变动(东方财富)",  fetch_executive_changes, ["code"]),
    "/api/company-events":      ("公司大事(同花顺F10)",    fetch_company_events, ["code"]),
    "/api/stock-dividend":      ("分红融资(同花顺F10)",    fetch_stock_dividend, ["code"]),
    "/api/stock-news-f10":      ("新闻公告(同花顺F10)",    fetch_stock_news_f10, ["code"]),
    "/api/industry-hotmap":      ("大盘星图行业热力(东财)",  fetch_industry_hotmap, ["level", "top_n"]),
    "/api/industry-board":       ("行业板块排名(东财页面爬取)", fetch_industry_board, ["top_n"]),
    "/api/global-news-cls":      ("全球快讯(财联社电报爬取)",  fetch_global_news_cls, ["limit"]),
    "/api/global-news-em":       ("全球快讯(东财7x24爬取)",   fetch_global_news_em, ["limit"]),
    "/api/stock-news-em":        ("股市聚焦新闻(东财股票频道)", fetch_stock_news_em, ["limit"]),
    "/api/search-bing":          ("Bing 搜索(国内直连)",      fetch_search_bing, ["q"]),
    "/api/search-quark":         ("夸克 AI 搜索(国内直连)",   fetch_search_quark, ["q"]),
    "/api/fetch-article":        ("文章正文抓取(选择器+启发式)", fetch_article, ["url"]),
}


# ═══════════════════════════════════════════════════════════════
# HTTP Server
# ═══════════════════════════════════════════════════════════════

class DataHandler(BaseHTTPRequestHandler):
    """HTTP 请求处理器"""

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status, message):
        self._send_json({"success": False, "error": message}, status)

    def _handle_request(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        params = {k: v[0] if v else "" for k, v in parse_qs(parsed.query).items()}

        # ── 健康检查 ──
        if path == "/api/health":
            self._send_json({
                "success": True,
                "service": "playwright-data-service",
                "cache_keys": len(_cache),
                "uptime": round(time.time() - _start_time, 1),
                "pools": _pool_stats(),
                "queue_timeout_s": QUEUE_TIMEOUT,
            })
            return

        # ── 路由列表 ──
        if path == "/api/routes":
            routes_info = []
            for p, (name, _, req_params) in ROUTES.items():
                routes_info.append({"path": p, "name": name, "params": req_params})
            self._send_json({"success": True, "routes": routes_info})
            return

        # ── 执行路由 ──
        route = ROUTES.get(path)
        if route is None:
            self._send_error(404, f"未知路径: {path}。访问 /api/routes 查看可用路径。")
            return

        name, func, required_params = route

        for p in required_params:
            if p not in params:
                self._send_error(400, f"缺少必需参数: {p}")
                return

        if "code" in params:
            err = _validate_code(params["code"])
            if err:
                self._send_error(400, err)
                return

        request_id = str(self.headers.get("X-Request-Id") or "").strip()
        raw_timeout_ms = self.headers.get("X-Client-Timeout-Ms")
        client_timeout_ms = None
        if raw_timeout_ms:
            try:
                client_timeout_ms = float(raw_timeout_ms)
            except (TypeError, ValueError):
                client_timeout_ms = None
        request_ctx = _begin_request_context(path, client_timeout_ms)
        started_at = time.monotonic()
        result = None
        try:
            import inspect
            sig = inspect.signature(func)
            func_params = sig.parameters
            if required_params:
                args = [params[p] for p in required_params]
                # Pass optional query params that the function accepts (e.g. start, end, days)
                kwargs = {}
                for k, v in params.items():
                    if k not in required_params and k in func_params:
                        ann = func_params[k].annotation
                        if ann == int:
                            try:
                                v = int(v)
                            except (ValueError, TypeError):
                                pass
                        elif ann == float:
                            try:
                                v = float(v)
                            except (ValueError, TypeError):
                                pass
                        kwargs[k] = v
                # 缓存快速路径 + SWR/single-flight:
                # fresh → 直返(无锁); stale → 返回旧数据+后台刷新(零等待);
                # miss → single-flight 合并并发冷调用(分池等待 leader)。
                result = _serve_cached(func, args, kwargs)
            else:
                result = _serve_cached(func, (), {})
            try:
                self._send_json(result)
            except Exception:
                pass  # 客户端已断开连接，忽略发送失败
        except Exception as e:
            result = {"success": False, "error": f"{type(e).__name__}: {str(e)[:300]}",
                      "error_code": "error", "retryable": False}
            try:
                self._send_json(result, 500)
            except Exception:
                pass  # 客户端已断开连接，忽略发送失败
        finally:
            elapsed = time.monotonic() - started_at
            ok = isinstance(result, dict) and bool(result.get("success"))
            if not ok:
                err_code = result.get("error_code") if isinstance(result, dict) else ""
                logger.warning(
                    "route=%s pool=%s request_id=%s elapsed=%.2fs ok=%s error_code=%s error=%s",
                    path,
                    request_ctx.get("pool", ""),
                    request_id or "-",
                    elapsed,
                    ok,
                    err_code or "-",
                    str((result or {}).get("error", ""))[:200] if isinstance(result, dict) else "",
                )
            _clear_request_context()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_GET(self):
        self._request_time = time.time()
        self._handle_request()

    def log_message(self, format, *args):
        elapsed = ""
        if hasattr(self, '_request_time'):
            elapsed = f" [{time.time() - self._request_time:.2f}s]"
        request_id = ""
        try:
            header_id = self.headers.get("X-Request-Id") if getattr(self, "headers", None) else None
            if header_id:
                request_id = f" req={str(header_id)[:24]}"
        except Exception:
            request_id = ""
        msg = f"{self.client_address[0]} - {args[0]} {args[1]}{elapsed}{request_id}"
        print(f"[{time.strftime('%H:%M:%S')}] {msg}")
        logger.info("%s", msg)

_start_time = time.time()


def main():
    parser = argparse.ArgumentParser(description="Playwright 数据服务")
    parser.add_argument("--port", type=int, default=PORT, help=f"监听端口 (默认 {PORT})")
    parser.add_argument("--host", type=str, default=HOST, help=f"监听地址 (默认 {HOST})")
    args = parser.parse_args()

    log_path = _setup_file_logging()

    def _log_and_print(msg: str, level=logging.INFO):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}")
        logger.log(level, "%s", msg)

    # 检查 Chrome CDP 可达性
    import urllib.request, json
    cdp_ok = False
    try:
        resp = urllib.request.urlopen(f"{_WENCAI_CDP}/json/version", timeout=3)
        info = json.loads(resp.read().decode())
        chrome_ver = info.get("Browser", "unknown")
        _log_and_print(f"Chrome CDP: 已连接 ({_WENCAI_CDP}) 版本={chrome_ver[:60]}")
        cdp_ok = True
    except Exception as e:
        _log_and_print(f"⚠ Chrome CDP: 未连接 ({_WENCAI_CDP}) - {e}", logging.WARNING)
        _log_and_print("  依赖 Chrome 的接口(行情/财务/支撑位等)将在首次调用时返回错误", logging.WARNING)

    server = ThreadingHTTPServer((args.host, args.port), DataHandler)
    _log_and_print(f"服务启动: http://{args.host}:{args.port}")
    _log_and_print(f"健康检查: http://{args.host}:{args.port}/api/health")
    _log_and_print(f"路由列表: http://{args.host}:{args.port}/api/routes")
    _log_and_print(f"缓存 TTL: {CACHE_TTL}s")
    _log_and_print(
        "页面池: "
        + ", ".join(f"{name}={size}" for name, size in POOL_SIZES.items())
        + f" | queue_timeout={QUEUE_TIMEOUT:.1f}s"
    )
    _log_and_print(f"日志文件: {log_path}")
    if not cdp_ok:
        _log_and_print("⚠ Chrome CDP 不可用，部分功能受限", logging.WARNING)
    _log_and_print("按 Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{time.strftime('%H:%M:%S')}] 正在停止...")
        server.shutdown()
        print(f"[{time.strftime('%H:%M:%S')}] 已停止")


if __name__ == "__main__":
    main()
