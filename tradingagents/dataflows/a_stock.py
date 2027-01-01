"""A-stock (China mainland) data vendor for TradingAgents.

Zero third-party data dependency (no akshare). All sources are direct HTTP APIs
or mootdx TCP.

Data sources:
- mootdx (TCP 7709): OHLCV K-lines, financial snapshots, F10 text
- Tencent Finance (HTTP GBK): PE/PB/market cap/turnover
- 东方财富 push2 / datacenter-web (direct HTTP): stock info, dragon-tiger, lockup
- 新浪财经 (direct HTTP): K-line fallback, financial statements
- 同花顺 (direct HTTP): consensus EPS, hot stocks, northbound capital flow
- 财联社 (direct HTTP): global news wire
"""

from __future__ import annotations

from typing import Annotated
from datetime import date, datetime, timedelta, timezone
from dateutil.relativedelta import relativedelta
import contextlib
import io
import json as _json
import os
import logging
import math
import random
import re as _re
import socket
import threading
import time
import uuid
import urllib.request

import pandas as pd
import numpy as np

from tradingagents.contracts.limits import (
    EM_MIN_INTERVAL_SECONDS,
    MOOTDX_RETRY_AFTER_SECONDS,
)
from tradingagents.compute.cyq import _compute_cyq, _CYQ_KLINE_COUNT
import requests as _requests

from .f10_cache import cached_f10
from .data_quality import EMPTY_RESULT_SUFFIX
from .news_time import as_of_notice, filter_news_as_of, filter_news_window
from .utils import safe_ticker_component

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers: ticker format & market detection
# ---------------------------------------------------------------------------

def _get_prefix(code: str) -> str:
    """6-digit A-stock code -> market prefix for Tencent API.

    The 92 prefix must be checked before the leading-9 rule: the Beijing Stock
    Exchange started issuing 920xxx codes for new listings in October 2024, and
    a bare ``startswith("9")`` routes them to Shanghai, where the Tencent quote
    endpoint returns an empty payload (issue #85).  Only 900xxx (Shanghai B
    shares) legitimately belongs to ``sh``.
    """
    if code.startswith("92"):
        return "bj"
    if code.startswith(("6", "9")):
        return "sh"
    elif code.startswith("8"):
        return "bj"
    return "sz"


def _reject_non_a_share(original: str, code: str) -> None:
    """港股/美股代码走到 A 股数据层时当场报错，而不是拿去查 A 股（#43）。

    A 股代码恒为 6 位数字。港股是 4~5 位（`00700`）或带 `.HK` 后缀，美股是字母。
    这些代码此前会被**原样放行**，然后拿去问 mootdx / 腾讯 / 东财——而这些源对
    不存在的代码往往不报错，只返回空值或僵尸报价（北交所 920 号段就踩过，见
    `_normalize_ticker` 上游的 `_get_prefix`）。于是模型会拿着一份看起来正常、
    实际属于别的市场或根本不存在的数据写完整篇报告，报告里完全看不出来。
    """
    if code.isdigit() and len(code) == 6:
        return
    upper = original.strip().upper()
    if upper.endswith(".HK") or (code.isdigit() and len(code) in (4, 5)):
        raise ValueError(
            f"'{original}' 是港股代码。本数据层只支持 A 股（6 位数字代码，"
            f"如 600519 / 000001）。港股数据请用姊妹项目 global-stock-data，"
            f"多 Agent 港股分析仍在 roadmap（issue #43）。"
        )
    if code and not code.isdigit():
        raise ValueError(
            f"'{original}' 不是 A 股代码。本数据层只支持 A 股 6 位数字代码"
            f"（如 600519）；美股/港股请用姊妹项目 global-stock-data。"
        )
    raise ValueError(
        f"'{original}' 不是有效的 A 股代码：A 股代码恒为 6 位数字（如 600519），"
        f"这里解析出的是 '{code}'。"
    )


def _normalize_ticker(symbol: str) -> str:
    """Strip exchange prefix/suffix, return pure 6-digit code.

    Handles: '688017', 'SH688017', '688017.SH', 'sh688017'

    非 A 股代码（港股 `00700` / `0700.HK`、美股 `AAPL`）会直接报错，不再原样
    放行去查 A 股数据源（#43）。
    """
    s = symbol.strip().upper()
    # Remove .SH / .SZ / .BJ suffix
    for suffix in (".SH", ".SZ", ".BJ"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    # Remove SH / SZ / BJ prefix
    for prefix in ("SH", "SZ", "BJ"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    code = safe_ticker_component(s)
    _reject_non_a_share(symbol, code)
    return code


# ---------------------------------------------------------------------------
# Stock name <-> code mapping (cached)
# ---------------------------------------------------------------------------

_name_to_code: dict[str, str] | None = None
_code_to_name: dict[str, str] | None = None


def _build_name_code_map() -> tuple[dict[str, str], dict[str, str]]:
    """Build name→code and code→name maps via mootdx (both SH & SZ markets)."""
    global _name_to_code, _code_to_name
    if _name_to_code is not None:
        return _name_to_code, _code_to_name

    n2c: dict[str, str] = {}
    c2n: dict[str, str] = {}

    try:
        for market in (0, 1):  # 0=SZ, 1=SH
            stocks = _mootdx_call("stocks", market=market)
            if stocks is None or stocks.empty:
                continue
            for _, row in stocks.iterrows():
                code = str(row["code"]).strip()
                name = str(row["name"]).strip()
                if not _re.match(r"^[036]\d{5}$", code):
                    continue
                clean_name = name.replace(" ", "").replace("　", "")
                n2c[clean_name] = code
                c2n[code] = clean_name
    except Exception as e:
        # 网络抖动/通达信不可达时给出明确提示，而非冒泡成风马牛不相及的报错（#46/#66）
        raise ValueError(
            "无法通过 mootdx 解析股票名称（通达信服务暂时不可达）：%s。"
            "请稍后重试，或直接输入 6 位股票代码。" % e
        ) from e

    _name_to_code = n2c
    _code_to_name = c2n
    logger.info("Built stock name-code map: %d entries", len(n2c))
    return _name_to_code, _code_to_name


def resolve_ticker(user_input: str) -> str:
    """Resolve user input (code or Chinese name) to a 6-digit A-stock code.

    Accepts: '600379', 'SH600379', '600379.SH', '宝光股份'
    Returns: '600379'
    Raises: ValueError if not resolvable.
    """
    s = user_input.strip()
    if not s:
        raise ValueError("输入不能为空")

    has_chinese = any("一" <= ch <= "鿿" for ch in s)

    if not has_chinese:
        return _normalize_ticker(s)

    clean = s.replace(" ", "").replace("　", "")
    n2c, _ = _build_name_code_map()

    if clean in n2c:
        return n2c[clean]

    matches = {name: code for name, code in n2c.items() if clean in name}
    if len(matches) == 1:
        return next(iter(matches.values()))
    if len(matches) > 1:
        examples = ", ".join(f"{n}({c})" for n, c in list(matches.items())[:5])
        raise ValueError(f"'{s}' 匹配到多只股票: {examples}，请输入完整名称或代码")

    # LLM 有时会把行业/概念名（如 '游戏'、'白酒'）当 ticker 传进来（#76）。
    # 报错必须写明原因和正确用法，让模型能在下一次工具调用中自我纠正。
    raise ValueError(
        f"找不到股票 '{s}'。ticker 参数只接受 6 位股票代码（如 '600519'）"
        f"或完整股票名称（如 '贵州茅台'）；行业/概念/板块名（如 '游戏'）不是"
        f"有效的股票标识。请改用目标个股的 6 位股票代码重试。"
    )


# ---------------------------------------------------------------------------
# 未来函数防护（point-in-time）
# ---------------------------------------------------------------------------


# A 股市场时区。判"今天"必须按市场所在地算，不能用主机本地时区——
# 主机在 UTC+9 以东（如新西兰 UTC+13）时，当地已过零点而上海还在前一天，
# 当天的分析会被判成"复盘历史"：实时资金流被略去、快照工具打出莫须有的未来函数
# 警告。反过来主机在西半球也会把已经过去的交易日当成"今天"。
_MARKET_TZ = timezone(timedelta(hours=8))


def _market_today() -> "date":
    """A 股市场当前日期（Asia/Shanghai），与主机时区无关。"""
    return datetime.now(_MARKET_TZ).date()


def _is_historical(curr_date) -> bool:
    """分析日期是否早于市场当天。早于 = 这次是在复盘历史，不能拿实时数据当事实。"""
    if not curr_date:
        return False
    try:
        return (
            datetime.strptime(str(curr_date)[:10], "%Y-%m-%d").date()
            < _market_today()
        )
    except ValueError:
        return False


def _snapshot_notice(curr_date: str, what: str) -> str:
    """实时快照被用在历史日期上时，在正文顶部明说。

    有些数据源只提供"此刻"的值（腾讯实时行情、同花顺当前一致预期），拿不到
    某个历史日的原值。既然补不上，就必须**说出来**——否则模型会把今天的估值
    当成分析日当天的事实写进报告，而这种污染在报告里完全看不出来。
    """
    return (
        f"⚠️ 未来函数警告：以下{what}是**此刻的实时快照**，不是 {curr_date} 当天的值。"
        f"本数据源不提供历史时点数据。在复盘历史日期时，**不得**把这些数字当作"
        f"{curr_date} 当天已知的事实，也不要据此推断当时的判断。\n"
    )


# ---------------------------------------------------------------------------
# mootdx client (singleton)
# ---------------------------------------------------------------------------

_mootdx_client = None

# 实测可用的通达信备选服务器（按延迟排序，2026-06 验证）。用于规避 mootdx
# 0.11.x 全新安装时 BESTIP.HQ 为空串导致的 `ValueError: not enough values to unpack`。
_TDX_SERVERS = [
    ("119.97.185.59", 7709), ("124.70.133.119", 7709), ("116.205.183.150", 7709),
    ("123.60.73.44", 7709), ("116.205.163.254", 7709), ("121.36.225.169", 7709),
    ("123.60.70.228", 7709), ("124.71.9.153", 7709), ("110.41.147.114", 7709),
    ("124.71.187.122", 7709),
]


# 探测用的探针股票：主板老票，任何通达信服务器都应能返回它的日线。
_TDX_CANARY_SYMBOL = "600519"

# 全部服务器都验不过之后，隔多久才允许再探一轮（秒）。没有这个负缓存，
# 每一次取数都会把整张服务器表重探一遍（10 台 × TCP 超时），把"取不到数"
# 放大成"每个请求卡几十秒"。
#
# 该结论还会**跨进程持久化**（见 `_mootdx_state_path`）：单进程内的变量挡不住
# "每个新进程都要重探一遍整表"，而那正是每次分析的固定开场等待。
# 已经确认自己网络封了 TCP 7709 的用户可以调大它，例如
# `TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=3600`，把整表探测挪到一小时一次；
# 设成 0 就是不记这个结论，每次都重探。
_MOOTDX_RETRY_AFTER_DEFAULT_S = 300.0


def _read_mootdx_retry_after_s() -> float:
    """读环境变量；留空或写错时用默认值，别让一个加速开关把整个模块的导入弄崩。"""
    raw = os.environ.get("TRADINGAGENTS_MOOTDX_RETRY_AFTER_S", "").strip()
    if not raw:
        return _MOOTDX_RETRY_AFTER_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    logger.warning(
        "TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=%r 不是有效的秒数，按默认 %.0f 秒处理",
        raw, _MOOTDX_RETRY_AFTER_DEFAULT_S,
    )
    return _MOOTDX_RETRY_AFTER_DEFAULT_S


_MOOTDX_RETRY_AFTER_S = _read_mootdx_retry_after_s()
_mootdx_unavailable_until = 0.0

# 命中上一个进程留下的"整表不可用"结论时，先试这么几台精选服务器再决定信不信它。
_TDX_RECHECK_SERVERS = 3

# 失败得比这快的服务器（秒）才值得再试一次：断线是立刻报错的；等到超时才失败的
# 再试只会再等一遍超时。
_TDX_FAST_FAIL_S = 2.0

# ⚠️ 曾经加过「连续 N 台协议失败就停手」的提前退出，已移除：三台远端拒绝**证明不了**
# 本地网络封了协议，而列表里靠后的服务器完全可能是好的。提前收手会让那台可用服务器
# 永远试不到，还顺手记下 5 分钟负缓存。省下的十几秒不值得换这个风险——真正的耗时
# 大头是 bestip 全表测速，那个已经单独规避了。


def _candidate_tdx_servers() -> list[tuple[str, int]]:
    """待试的通达信服务器：先用实测精选的 `_TDX_SERVERS`，再补 mootdx 自带的完整主机表。

    只试精选的那 10 台是不够的——它们要是恰好都不可用，而 mootdx 自带表里还有活着的
    主机，就会被判成"全网不可达"并记 5 分钟负缓存。这里把两张表合起来去重后逐台验证，
    覆盖面等同 `bestip`，但不做它那套要跑几分钟的全表测速。
    """
    servers = list(_TDX_SERVERS)
    seen = set(servers)
    try:
        from mootdx.consts import HQ_HOSTS
        for entry in HQ_HOSTS:
            # 形如 ("深圳双线主站1", "110.41.147.114", 7709)
            host = (entry[1], entry[2]) if len(entry) >= 3 else None
            if host and host not in seen:
                seen.add(host)
                servers.append(host)
    except Exception as e:  # mootdx 版本变动导致取不到就只用精选表，不影响主流程
        logger.debug("读取 mootdx HQ_HOSTS 失败，仅使用内置精选表：%s", e)
    return servers


def _reachable_tdx_servers(servers, timeout: float = 2.0):
    """并发做 TCP 预筛，返回可连的那些（保持原顺序）。

    只是把"等超时"这件事并行化，不改变优先级：返回顺序仍是候选表顺序，所以实测
    精选的服务器依旧排在前面、依旧第一个被真实验证。
    """
    from concurrent.futures import ThreadPoolExecutor

    if not servers:
        return []
    with ThreadPoolExecutor(max_workers=min(16, len(servers))) as pool:
        flags = list(pool.map(lambda s: _probe_tdx(s[0], s[1], timeout), servers))
    return [srv for srv, ok in zip(servers, flags) if ok]


def _probe_tdx(ip: str, port: int, timeout: float = 2.0) -> bool:
    """TCP 握手探测通达信服务器端口是否开着。

    ⚠️ 只是**廉价预筛**，通过不代表能取到数：实测存在大量"TCP 三次握手成功、
    通达信协议握手立刻被 RST"的服务器。选服务器必须再走 `_tdx_client_works()`
    做一次真实取数验证（#90）。
    """
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tdx_client_works(client) -> bool:
    """真实拉一根 K 线来验证这个 client 确实能取数。"""
    try:
        df = client.bars(symbol=_TDX_CANARY_SYMBOL, category=4, offset=1)
        return df is not None and not df.empty
    except Exception:
        return False


def _mootdx_state_path() -> str:
    """跨进程负缓存文件的位置（与 northbound_daily.csv 同目录）。"""
    from .config import get_config

    config = get_config()
    cache_dir = config.get(
        "data_cache_dir", os.path.expanduser("~/.tradingagents/cache")
    )
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "mootdx_unavailable.json")


def _load_mootdx_unavailable_until() -> float:
    """读取跨进程的 mootdx 负缓存；文件缺失、损坏或已过期一律当作"没有缓存"。

    有效期同时受**当前**的 `_MOOTDX_RETRY_AFTER_S` 约束：把它调小（或设 0）之后，
    按旧设置写下的长结论要立刻跟着失效，否则改了设置也没有用。
    """
    now = time.time()
    try:
        with open(_mootdx_state_path(), "r", encoding="utf-8") as f:
            data = _json.load(f)
        checked_at = float(data["checked_at"])
        until = min(float(data["unavailable_until"]), checked_at + _MOOTDX_RETRY_AFTER_S)
    except FileNotFoundError:
        return 0.0
    except Exception as e:  # 坏文件不该拦住取数，按"没有缓存"处理
        logger.debug("读取 mootdx 负缓存失败（按无缓存处理）：%s", e)
        return 0.0
    # checked_at 在将来说明系统时间被往回调过，这条记录的有效期已经算不准了
    return until if checked_at <= now < until else 0.0


def _save_mootdx_unavailable_until(until: float) -> None:
    """"整张服务器表都验不过"的结论落盘，供后续进程复用。"""
    try:
        with open(_mootdx_state_path(), "w", encoding="utf-8") as f:
            _json.dump({"unavailable_until": until, "checked_at": time.time()}, f)
    except Exception as e:  # 落盘失败只影响加速，不能影响主流程
        logger.debug("写入 mootdx 负缓存失败（忽略）：%s", e)


def _clear_mootdx_unavailable_state() -> None:
    """选出可用服务器后清掉落盘的负缓存。

    否则一份尚未过期的旧结论会压住一个已经恢复的网络——那正是"缓存比探测更糟"的情形。
    """
    try:
        os.remove(_mootdx_state_path())
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.debug("清除 mootdx 负缓存失败（忽略）：%s", e)


def reset_mootdx_client() -> None:
    """丢弃缓存的 client，让下一次调用重新选服务器。

    单例一旦钉在一台"当时能用、后来挂了"的服务器上，之后每次取数都失败降级且
    永远不会重选。数据调用发现 mootdx 出错时调它，下一次就能换一台（#90）。
    """
    global _mootdx_client, _mootdx_unavailable_until
    _mootdx_client = None
    _mootdx_unavailable_until = 0.0


@contextlib.contextmanager
def _preserve_mootdx_bestip():
    """探测期间保护 mootdx 的持久化服务器配置，退出时按需还原。

    `StdQuotes.__init__` 里有 `config.set('BESTIP', {'HQ': self.server})`——**每建一次
    带 server 的 client 都会写进 mootdx 的配置文件**。逐台探测 38 个候选就等于把用户
    原本配好的服务器一路覆写，最后留下的是最后一台**失败的**服务器，还会连累同一台
    机器上其它用 mootdx 的程序。

    🔴 必须先 `setup()` 再快照：新进程里 `config.get("BESTIP")` 返回的是模块默认空值，
    用户持久化的值要等 `BaseQuotes.__init__` 调 `setup()` 才读进来。快照到空值的话，
    "还原"反而会把真实配置抹成空——比不还原更糟。
    实测（mootdx 0.11.7）：setup 前 `{'HQ': ''}`，setup 后 `{'HQ': ['218.6.x.x', 7709]}`。

    用法：`with _preserve_mootdx_bestip() as keep:` —— 选出可用服务器时调 `keep()`
    表示"这次的覆写是我们想要的，别还原"；不调就在退出时还原。

    ⚠️ **做成上下文管理器而不是手动调还原函数**：此前是在两处分别调 `_restore_bestip()`，
    再加一条提前返回就会漏掉一处，而漏掉的后果是静默留下一台死服务器。
    """
    saved = None
    try:
        from mootdx import config as _cfg
        _cfg.setup()
        saved = _cfg.get("BESTIP")
        if isinstance(saved, dict):
            saved = dict(saved)
    except Exception as e:  # 版本差异导致取不到就跳过保护，别影响主流程
        logger.debug("读取 mootdx BESTIP 失败，本次探测不做保护：%s", e)

    keep = {"flag": False}
    try:
        yield lambda: keep.__setitem__("flag", True)
    finally:
        if saved is not None and not keep["flag"]:
            try:
                from mootdx import config as _cfg2
                _cfg2.set("BESTIP", saved)
            except Exception as e:
                logger.debug("恢复 mootdx BESTIP 失败：%s", e)


def _mootdx_disabled() -> bool:
    """Evaluation/backtest escape hatch: fail fast instead of probing 14 servers."""
    return os.environ.get("TRADINGAGENTS_DISABLE_MOOTDX", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
def _enable_tdx_auto_retry(client) -> None:
    """探测通过、准备缓存复用之前，把 tdxpy 的断线重连重试打开。

    探测用的 client 是 `auto_retry=False` 建的，而它会被整个进程一直复用。长连接闲置后
    被服务器掐断很常见，tdxpy 的重试会重连再取一次；关着的话这次取数直接落空。
    `_mootdx_call` 兜不住这种情况：`raise_exception=False` 时 tdxpy 失败返回 None、不抛异常，
    走不到 `reset_mootdx_client`，之后每次都落在同一条断掉的连接上。

    tdxpy 每次请求时才读 `auto_retry`，直接改属性即可，不用重建连接。
    """
    api = getattr(client, "client", None)
    if api is not None:
        api.auto_retry = True


def _open_verified_tdx_client(server):
    """建一条连接并真实取一次数，取得到才返回 client，否则返回 None。

    server 为 None 时用 mootdx 配置文件里已有的服务器。

    「TCP 通但通达信协议不通」有两种表现：factory 建连时握手就被拒，或者建出来了
    但取不到数，两种在这里都算失败。
    """
    from mootdx.quotes import Quotes

    label = "%s:%s" % server if server else "用户已有配置"
    kwargs = {"server": server} if server else {}
    try:
        # auto_retry=False：mootdx 的 StdQuotes 默认 auto_retry=True，重试退避是
        # 0.1/0.5/1/2s。对一台"端口通、但协议被 stub"的服务器，这 3.6s 只是在反复
        # 确认同一个**确定性**失败——实测逐台验证因此从 ~0.1s 变成 ~4.2s，
        # 14 台可达服务器就是 59s（整轮 63s），而分析每次冷启动都要付一遍。
        # 只在探测阶段关掉；选中之后由 `_enable_tdx_auto_retry` 打开，正式取数仍要靠它。
        candidate = Quotes.factory(market="std", auto_retry=False, **kwargs)
    except Exception as e:
        logger.debug("mootdx %s 握手失败（%s）", label, type(e).__name__)
        return None
    if _tdx_client_works(candidate):
        logger.info("mootdx server selected: %s", label)
        return candidate
    logger.debug("mootdx %s 建连成功但取不到数", label)
    return None


def _first_working_tdx_client(servers):
    """按顺序返回第一台真能取数的 client，都不行返回 None。

    跑两轮，第二轮只补试第一轮里很快就失败的：探测时关了 tdxpy 的断线重连，一台好
    服务器正巧在那一次请求上断线也会落选；它若是唯一可用的，就会误判成"整表不可用"
    并落盘。每台多花约 0.1s，比每台都开着重试的 4.2s 便宜得多。
    """
    failed_fast = []
    for servers_to_try, is_first_pass in ((servers, True), (failed_fast, False)):
        for server in servers_to_try:
            started = time.monotonic()
            client = _open_verified_tdx_client(server)
            if client is not None:
                return client
            if is_first_pass and time.monotonic() - started < _TDX_FAST_FAIL_S:
                failed_fast.append(server)
    return None


def _select_tdx_client(servers):
    """TCP 预筛后逐台验证，返回 (client 或 None, TCP 可连的台数)。"""
    # 探测会覆写 mootdx 的持久化配置——包在这里，只有真选出可用服务器时才 keep()，
    # 其余每条退出路径（含异常）都自动还原。
    with _preserve_mootdx_bestip() as keep_bestip:
        # TCP 预筛并发跑：38 台里多数是"连都连不上"，串行每台要等满超时（实测整轮
        # 73.7s，首次调用像卡死）。预筛纯粹是等 IO，并发不改变选取语义——下面仍按
        # 原顺序、逐台做真实取数验证，精选表依旧优先。
        reachable = _reachable_tdx_servers(servers)
        client = _first_working_tdx_client(reachable)
        if client is not None:
            keep_bestip()   # 这次的覆写正是我们想要的，别还原
    return client, len(reachable)


def _adopt_mootdx_client(client):
    """把验证过的 client 设为本进程复用的单例。"""
    global _mootdx_client
    _clear_mootdx_unavailable_state()
    _enable_tdx_auto_retry(client)
    _mootdx_client = client
    return client


def _get_mootdx_client():
    """Lazy-init 健壮版 mootdx Quotes client（TCP 连接，可复用）。

    选服务器的顺序：内置服务器表（TCP 预筛 + 真实取数验证）→
    裸 factory（老用户 config 里已有 IP）。每一级都必须真正取到数据才会被采用，
    避免把 client 钉死在一台"端口开着但协议不通"的服务器上（#90）。
    全部失败时抛 RuntimeError，并在 `_MOOTDX_RETRY_AFTER_S` 内直接快速失败，
    不再逐台重探——这个"整表都不可用"的结论同时**落盘**，所以后续新进程也不必
    重付一遍探测开销（见 `_mootdx_state_path`）。
    """
    global _mootdx_unavailable_until
    if _mootdx_client is not None:
        return _mootdx_client

    if _mootdx_disabled():
        raise RuntimeError(
            "mootdx disabled by TRADINGAGENTS_DISABLE_MOOTDX; "
            "falling back to the Sina/Tencent sources"
        )

    now = time.time()
    if now < _mootdx_unavailable_until:
        raise RuntimeError(
            "mootdx 通达信服务器暂不可用（%.0f 秒内不再重试）。"
            "已尝试全部内置服务器：端口能连上的也没能完成通达信协议取数。"
            "请检查网络环境（代理/防火墙/公司网络常拦 TCP 7709），"
            "或改用 6 位股票代码直接查询。" % (_mootdx_unavailable_until - now)
        )

    # 跨进程负缓存。没有它，每个新进程的**首次**取数都要把整张服务器表重探一遍
    # （实测 38 台候选 / 14 台可达 / 59s 用于逐台真实取数），而那正是每次分析的
    # 固定开场等待——单进程变量只能让同一进程里的后续调用省下这笔钱。
    # 但换个网络再启动是很平常的事，旧结论这时是错的，所以先拿几台精选的试一下：
    # 仍不通才采信它，能取到数就直接用。
    persisted_until = _load_mootdx_unavailable_until()
    if now < persisted_until:
        client, _ = _select_tdx_client(_TDX_SERVERS[:_TDX_RECHECK_SERVERS])
        if client is not None:
            return _adopt_mootdx_client(client)
        _mootdx_unavailable_until = persisted_until
        raise RuntimeError(
            "mootdx 通达信服务器暂不可用（%.0f 秒内不再重试；结论来自上一个进程，"
            "刚抽查 %d 台仍不通，已跳过整表探测）。请检查网络环境（代理/防火墙/"
            "公司网络常拦 TCP 7709），或改用 6 位股票代码直接查询。想立刻整表重探，"
            "设 TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=0 再运行。"
            % (persisted_until - now, _TDX_RECHECK_SERVERS)
        )

    client, tcp_ok_but_dead = _select_tdx_client(_candidate_tdx_servers())
    if client is None:
        # 走到这里说明逐台探测都没成——BESTIP 已经还原成用户原本的配置，
        # 裸 factory 读的正是它，这个兜底才有意义。
        # ⚠️ 刻意**不用** `bestip=True`：它会把整张主机表做一遍测速，实测要几分钟。
        # `_candidate_tdx_servers()` 已经把 mootdx 自带的完整主机表逐台验证过了，
        # 覆盖面不比 bestip 差，而且每台都是"真取到数才算通过"。
        client = _first_working_tdx_client([None])
    if client is not None:
        return _adopt_mootdx_client(client)

    _mootdx_unavailable_until = time.time() + _MOOTDX_RETRY_AFTER_S
    _save_mootdx_unavailable_until(_mootdx_unavailable_until)
    if tcp_ok_but_dead:
        # 说清楚是"协议被拒"而不是"连不上"——这两者的排查方向完全不同。
        cause = (
            "%d 台服务器端口能连上，但通达信协议握手/取数被拒。"
            "这通常是协议层被拦（代理、防火墙、公司网络对 TCP 7709 的策略），"
            "换服务器解决不了。" % tcp_ok_but_dead
        )
    else:
        cause = "内置服务器表里没有一台的 TCP 7709 能连上，请检查网络连通性。"
    raise RuntimeError(
        "mootdx 通达信服务器不可用：%s"
        "可改用 6 位股票代码直接查询。%s"
        % (
            cause,
            "%.0f 秒内将直接快速失败、不再逐台重探。" % _MOOTDX_RETRY_AFTER_S
            if _MOOTDX_RETRY_AFTER_S else "",
        )
    )


def _mootdx_call(method: str, **kwargs):
    """调用 mootdx 的某个方法，失败就弃用当前服务器。

    选中的服务器随时可能挂掉；不弃用的话单例会一直指着它，之后每次取数都失败降级
    且永不重选（#90 的「反复降级」）。取 client 本身失败时不清缓存——那条路径已经
    在 `_get_mootdx_client` 里做了负缓存，清掉等于取消快速失败。
    """
    client = _get_mootdx_client()
    try:
        return getattr(client, method)(**kwargs)
    except Exception:
        reset_mootdx_client()
        raise


# ---------------------------------------------------------------------------
# Tencent Finance API
# ---------------------------------------------------------------------------

_QUOTE_CACHE: dict[tuple[str, ...], tuple[float, dict[str, dict]]] = {}
_QUOTE_LOCK = threading.RLock()
_QUOTE_TTL = float(os.environ.get("TRADINGAGENTS_QUOTE_TTL", "30"))


def _clear_quote_cache() -> None:
    with _QUOTE_LOCK:
        _QUOTE_CACHE.clear()


def _tencent_quote(codes: list[str]) -> dict[str, dict]:
    """Batch real-time quotes from Tencent, with a short in-process TTL.

    Several tools in one run ask for the same code (fundamentals, valuation,
    forecast).  A 30-second cache removes those duplicate HTTP requests without
    letting a quote cross into another analysis day.
    """
    normalized = tuple(
        sorted({str(code).strip().upper() for code in codes if str(code).strip()})
    )
    if not normalized:
        return {}
    if _QUOTE_TTL > 0:
        with _QUOTE_LOCK:
            entry = _QUOTE_CACHE.get(normalized)
            if entry is not None and time.monotonic() - entry[0] < _QUOTE_TTL:
                return _json.loads(_json.dumps(entry[1]))  # cheap deep copy

    result = _tencent_quote_raw(list(normalized))
    if result and _QUOTE_TTL > 0:
        with _QUOTE_LOCK:
            _QUOTE_CACHE[normalized] = (time.monotonic(), result)
    return _json.loads(_json.dumps(result))


def _tencent_quote_raw(codes: list[str], timeout: float = 10) -> dict[str, dict]:
    """Uncached Tencent quote fetch; callers normally use _tencent_quote()."""
    prefixed = [f"{_get_prefix(c)}{c}" for c in codes]
    url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0")
    resp = urllib.request.urlopen(req, timeout=timeout)
    raw = resp.read().decode("gbk", errors="replace")

    result = {}
    for line in raw.strip().split(";"):
        if not line.strip() or "=" not in line or '"' not in line:
            continue
        key = line.split("=")[0].split("_")[-1]
        vals = line.split('"')[1].split("~")
        if len(vals) < 53:
            continue
        code = key[2:]  # strip sh/sz/bj prefix
        result[code] = {
            "name": vals[1],
            "price": float(vals[3]) if vals[3] else 0,
            "last_close": float(vals[4]) if vals[4] else 0,
            "open": float(vals[5]) if vals[5] else 0,
            "change_pct": float(vals[32]) if vals[32] else 0,
            "high": float(vals[33]) if vals[33] else 0,
            "low": float(vals[34]) if vals[34] else 0,
            "turnover_pct": float(vals[38]) if vals[38] else 0,
            "pe_ttm": float(vals[39]) if vals[39] else 0,
            "mcap_yi": float(vals[45]) if vals[45] else 0,
            "float_mcap_yi": float(vals[44]) if vals[44] else 0,
            "pb": float(vals[46]) if vals[46] else 0,
            "limit_up": float(vals[47]) if vals[47] else 0,
            "limit_down": float(vals[48]) if vals[48] else 0,
            "pe_dynamic": float(vals[52]) if vals[52] else 0,
            "pe_static": float(vals[53]) if vals[53] else 0,
        }
    return result


def lookup_stock_name(code: str, timeout: float = 1.5) -> str:
    """Best-effort stock short name for notifications/titles.

    Prefers an already-populated in-process name map or the 30s quote cache
    (no network); only falls back to one short Tencent quote request.  Never
    raises and never blocks a notification for long.
    """
    try:
        code = _normalize_ticker(code)
    except Exception:
        return ""
    try:
        if _code_to_name and _code_to_name.get(code):
            return str(_code_to_name[code]).strip()
    except Exception:
        pass
    try:
        if _QUOTE_TTL > 0:
            with _QUOTE_LOCK:
                entry = _QUOTE_CACHE.get((code,))
                if entry is not None and time.monotonic() - entry[0] < _QUOTE_TTL:
                    item = (entry[1] or {}).get(code) or {}
                    name = str(item.get("name") or "").strip()
                    if name and name != code:
                        return name
    except Exception:
        pass
    try:
        quote = (_tencent_quote_raw([code], timeout=timeout) or {}).get(code) or {}
        name = str(quote.get("name") or "").strip()
        return name if name and name != code else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Eastmoney Datacenter unified helper (龙虎榜/解禁 etc.)
# ---------------------------------------------------------------------------

_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


# ---------------------------------------------------------------------------
# 东财防封：全局节流 + 会话复用 (Eastmoney anti-ban: throttle + Keep-Alive)
# ---------------------------------------------------------------------------
# 东财系 HTTP 接口（push2 / push2his / datacenter-web / search-api / np-weblist）
# 有风控：每秒 >5 次 / 单 IP 并发 ≥10 / 1 分钟 ≥200 次 / 5 分钟 ≥300 次 → 临时封 IP。
# 多 Agent 投研跑批量分析时会高频请求东财，是被封的头号元凶。所有 eastmoney.com
# 请求一律走 _em_get()：串行限流（最小间隔 + 随机抖动）+ 复用 Keep-Alive 会话 + 默认 UA。
# 注意：仅东财接口走此入口；mootdx(TCP) / 腾讯 / 新浪 / 同花顺 / 财联社 / 百度 等
# 不限流（实测不封 IP 或风控极弱）。批量任务可调大 EM_MIN_INTERVAL 进一步降速。
_EM_SESSION = _requests.Session()
_EM_SESSION.headers.update({"User-Agent": _UA})
# 两次东财请求最小间隔(秒)；批量多 Agent 场景可设环境变量 EM_MIN_INTERVAL=1.5~2 降速。
_EM_MIN_INTERVAL = float(
    os.environ.get("EM_MIN_INTERVAL", str(EM_MIN_INTERVAL_SECONDS))
)
_em_last_call = [0.0]  # 模块级上次东财请求时间戳
_em_lock = threading.Lock()  # 保护 _em_last_call 的串行限流


def _em_get(url, params=None, headers=None, timeout=15, **kwargs):
    """东财统一请求入口：自动节流 + 复用 session + 默认 UA。

    所有 eastmoney.com 接口都应通过它请求，避免多 Agent 高频拉数据被封 IP。
    串行限流：与上次东财请求间隔 < EM_MIN_INTERVAL 时 sleep 补足 + 0.1~0.5s 随机抖动。
    传入的 headers 会覆盖 session 默认 UA（用于保留各端点自己的 Referer/Origin）。
    """
    with _em_lock:
        wait = _EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
        if wait > 0:
            time.sleep(wait + random.uniform(0.1, 0.5))
        _em_last_call[0] = time.time()
    try:
        return _EM_SESSION.get(
            url, params=params, headers=headers, timeout=timeout, **kwargs
        )
    finally:
        with _em_lock:
            _em_last_call[0] = time.time()


def _eastmoney_datacenter(
    report_name: str,
    columns: str = "ALL",
    filter_str: str = "",
    page_size: int = 50,
    sort_columns: str = "",
    sort_types: str = "-1",
    strict: bool = False,
) -> list[dict]:
    """东财数据中心统一查询 — 龙虎榜/解禁/高管与股东增减持 共用.

    默认出错和没数据都返回 ``[]``。``strict=True`` 时把两者分开：确实没数据
    （code 9201）仍是 ``[]``，接口报错则抛异常 —— 东财报错时 HTTP 也是 200。
    """
    params = {
        "reportName": report_name,
        "columns": columns,
        "filter": filter_str,
        "pageNumber": "1",
        "pageSize": str(page_size),
        "sortColumns": sort_columns,
        "sortTypes": sort_types,
        "source": "WEB",
        "client": "WEB",
    }
    r = _em_get(_DATACENTER_URL, params=params, timeout=15)
    if strict:
        r.raise_for_status()
    d = r.json()
    if d.get("result") and d["result"].get("data"):
        return d["result"]["data"]
    if strict and not d.get("success") and d.get("code") != 9201:
        raise RuntimeError(f"东财 {report_name} 返回错误：{d.get('code')} {d.get('message')}")
    return []


# ---------------------------------------------------------------------------
# 同花顺 EPS forecast helper (direct HTTP, no akshare)
# ---------------------------------------------------------------------------


def _has_forecast_year_rows(df) -> bool:
    if df is None or df.empty or df.shape[1] < 1:
        return False
    return any(
        _re.match(r"^\s*\d{4}", str(value))
        for value in df.iloc[:, 0].tolist()
    )


def _ths_eps_forecast(code: str) -> pd.DataFrame:
    """Fetch consensus EPS forecast from 同花顺 (direct HTTP).

    Returns DataFrame with columns roughly: 年度, 预测机构数, 最小值, 均值, 最大值.
    The page also contains a rating-distribution table; only return a table
    whose first column actually has forecast years (e.g. 2026), otherwise the
    rating labels would be mis-rendered as "FY公司评级: EPS=0".
    """
    url = f"https://basic.10jqka.com.cn/new/{code}/worth.html"
    headers = {
        "User-Agent": _UA,
        "Referer": "https://basic.10jqka.com.cn/",
    }
    r = _requests.get(url, headers=headers, timeout=15)
    r.encoding = "gbk"
    dfs = pd.read_html(io.StringIO(r.text))
    # Prefer a table with EPS/均值 columns and year-like first column
    for df in dfs:
        cols = [str(c) for c in df.columns]
        has_eps_col = any("每股收益" in c or "均值" in c for c in cols)
        if has_eps_col and _has_forecast_year_rows(df):
            return df
    # Fallback: any table with a year-like first column
    for df in dfs:
        if _has_forecast_year_rows(df):
            return df
    return pd.DataFrame()


def _eps_forecast_playwright(code: str):
    """Fetch consensus EPS forecast via playwright_service (同花顺F10 CDP).

    Returns (eps_by_year, display_lines) where a successful response with no
    analyst coverage returns ({}, [...]) so callers can distinguish "no
    coverage" from a transport failure (None, None).
    """
    try:
        from playwright_service.client import PlaywrightClient
        client = PlaywrightClient()
        result = client.eps_forecast(code)
    except Exception as e:
        logger.warning("playwright eps_forecast transport failed for %s: %s", code, str(e)[:200])
        return None, None

    if not result or not result.get("success"):
        return None, None

    data = result.get("data", {}) or {}
    eps_summary = data.get("eps_summary", []) or []
    eps_by_year = {}
    display_lines = ["\n--- Consensus EPS Forecast (同花顺F10 playwright) ---"]
    ic = data.get("institution_count")
    if ic:
        display_lines.append(f"覆盖机构数: {ic} 家")

    for r in eps_summary:
        raw_year = str(r.get("year", "")).strip()
        year_match = _re.match(r"^(\d{4})", raw_year)
        if not year_match:
            continue
        year = year_match.group(1)
        avg_val = r.get("avg")
        min_val = r.get("min", "N/A")
        max_val = r.get("max", "N/A")
        count_val = r.get("institution_count", 0)
        try:
            mean_eps = float(avg_val)
        except (ValueError, TypeError):
            continue
        try:
            count = int(count_val)
        except (ValueError, TypeError):
            count = 0
        display_lines.append(
            f"FY{year}: EPS={mean_eps} (range {min_val}~{max_val}, {count} analysts)"
        )
        if count < 3:
            display_lines.append("  Warning: low coverage (<3 analysts)")
        eps_by_year[year] = mean_eps

    if not eps_by_year:
        display_lines.append("  无有效机构一致预期覆盖数据（eps_summary 为空或无有效年度）")
        return {}, display_lines
    return eps_by_year, display_lines


# ---------------------------------------------------------------------------
# Sina K-line fallback helper (direct HTTP, no akshare)
# ---------------------------------------------------------------------------


def _sina_kline_fallback(
    code: str,
    start_date: str = None,
    end_date: str = None,
    *,
    prefix: str | None = None,
    datalen: int = 800,
    timeout: float = 15,
) -> pd.DataFrame:
    """Fetch daily K-line from Sina HTTP API as mootdx fallback.

    Returns DataFrame with columns: Date, Open, High, Low, Close, Volume.
    ``prefix`` lets callers fetch an index such as CSI 300 (sh000300); the
    default derives it from the code.
    """
    prefix = prefix or ("sh" if code.startswith("6") else "sz")
    url = (
        "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "CN_MarketData.getKLineData"
    )
    params = {
        "symbol": f"{prefix}{code}",
        "scale": "240",  # daily
        "ma": "no",
        "datalen": str(max(50, int(datalen))),
    }
    r = _requests.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    data = _json.loads(r.text)

    if not data:
        return pd.DataFrame()

    rows = []
    for item in data:
        rows.append({
            "Date": item["day"],
            "Open": float(item["open"]),
            "High": float(item["high"]),
            "Low": float(item["low"]),
            "Close": float(item["close"]),
            "Volume": int(item["volume"]),
        })

    df = pd.DataFrame(rows)
    df["Date"] = pd.to_datetime(df["Date"])

    if start_date:
        df = df[df["Date"] >= pd.to_datetime(start_date)]
    if end_date:
        df = df[df["Date"] <= pd.to_datetime(end_date)]

    return df


_TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"


def _tencent_qfq_kline(
    code: str,
    start_date: str = None,
    end_date: str = None,
    *,
    prefix: str | None = None,
    datalen: int = 800,
    timeout: float = 20,
) -> pd.DataFrame:
    """Fetch forward-adjusted (qfq) daily K-lines from Tencent.

    Sina's ``getKLineData`` endpoint serves *unadjusted* prices: on 2023-08-22
    600519 closes at 1788.00 there while the qfq close is 1634.56.  Using that
    series for returns fabricates a drop on every ex-dividend date, so any
    adjusted-window calculation must use a source that actually serves qfq.

    Tencent caps one response at 640 rows; walk backwards until ``datalen`` is
    covered.  Volume is in 手 (100 shares) for stocks; callers that only use
    Close (returns/evaluation) are unaffected.
    """
    if code == "000300":
        prefix = "sh"
    prefix = prefix or ("sh" if code.startswith("6") else "sz")
    symbol = f"{prefix}{code}"
    target = max(50, int(datalen))
    rows: list[list] = []
    cursor = end_date
    seen_oldest = ""
    for _ in range(4):
        param = (
            f"{symbol},day,1990-01-01,{cursor},640,qfq"
            if cursor
            else f"{symbol},day,,,640,qfq"
        )
        response = _requests.get(
            _TENCENT_KLINE_URL,
            params={"param": param},
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
        payload = response.json()
        data = (payload.get("data") or {}).get(symbol) or {}
        batch = data.get("qfqday") or data.get("day") or []
        if not batch:
            break
        rows = list(batch) + rows
        if len(rows) >= target:
            break
        oldest = str(batch[0][0])[:10]
        if oldest == seen_oldest:
            break
        seen_oldest = oldest
        try:
            cursor = (
                datetime.strptime(oldest, "%Y-%m-%d").date() - timedelta(days=1)
            ).isoformat()
        except ValueError:
            break

    if not rows:
        return pd.DataFrame()

    records = []
    for item in rows:
        if len(item) < 6:
            continue
        try:
            records.append(
                {
                    "Date": str(item[0])[:10],
                    "Open": float(item[1]),
                    "Close": float(item[2]),
                    "High": float(item[3]),
                    "Low": float(item[4]),
                    "Volume": float(item[5] or 0),
                }
            )
        except (TypeError, ValueError):
            continue

    df = pd.DataFrame(records)
    if df.empty:
        return df
    df = df.drop_duplicates(subset=["Date"], keep="last")
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.sort_values("Date").reset_index(drop=True)

    if start_date:
        df = df[df["Date"] >= pd.to_datetime(start_date)]
    if end_date:
        df = df[df["Date"] <= pd.to_datetime(end_date)]
    return df.reset_index(drop=True)


def _tencent_raw_kline(
    code: str,
    *,
    datalen: int = 800,
    end_date: str | None = None,
) -> pd.DataFrame:
    """Fetch **unadjusted** (bfq) daily K-lines from Tencent.

    Valuation ratios (PE/PB) need the actual traded price; qfq prices are
    dividend-adjusted and would understate historical multiples.  This is a
    fallback for when the playwright raw K-line call fails.
    """
    if code == "000300":
        prefix = "sh"
    else:
        prefix = "sh" if code.startswith("6") else "sz"
    symbol = f"{prefix}{code}"
    target = max(50, int(datalen))
    rows: list[list] = []
    cursor = end_date
    seen_oldest = ""
    for _ in range(4):
        param = (
            f"{symbol},day,1990-01-01,{cursor},640,bfq"
            if cursor
            else f"{symbol},day,,,640,bfq"
        )
        response = _requests.get(
            _TENCENT_KLINE_URL,
            params={"param": param},
            timeout=20,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
        payload = response.json()
        data = (payload.get("data") or {}).get(symbol) or {}
        batch = data.get("day") or []
        if not batch:
            break
        rows = list(batch) + rows
        if len(rows) >= target:
            break
        oldest = str(batch[0][0])[:10]
        if oldest == seen_oldest:
            break
        seen_oldest = oldest
        try:
            cursor = (
                datetime.strptime(oldest, "%Y-%m-%d").date() - timedelta(days=1)
            ).isoformat()
        except ValueError:
            break

    records = []
    for item in rows:
        if len(item) < 6:
            continue
        try:
            records.append(
                {
                    "Date": str(item[0])[:10],
                    "Open": float(item[1]),
                    "Close": float(item[2]),
                    "High": float(item[3]),
                    "Low": float(item[4]),
                    "Volume": float(item[5] or 0),
                }
            )
        except (TypeError, ValueError):
            continue
    frame = pd.DataFrame(records)
    if frame.empty:
        return frame
    frame = frame.drop_duplicates(subset=["Date"], keep="last")
    frame["Date"] = pd.to_datetime(frame["Date"])
    return frame.sort_values("Date").reset_index(drop=True)


def _last_ohlcv_date(df: pd.DataFrame) -> pd.Timestamp | None:
    """Return the latest OHLCV Date in a normalized dataframe."""
    if df is None or df.empty or "Date" not in df.columns:
        return None
    dates = pd.to_datetime(df["Date"], errors="coerce")
    if dates.dropna().empty:
        return None
    return dates.max().normalize()


def _normalize_ohlcv_dates(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize OHLCV Date values to daily granularity."""
    if df is None or df.empty or "Date" not in df.columns:
        return df
    df = df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.normalize()
    return df.dropna(subset=["Date"])


def _needs_sina_supplement(df: pd.DataFrame, target_date: str | None) -> bool:
    """True when mootdx/cache data is older than the requested cutoff date."""
    if not target_date:
        return False
    last_date = _last_ohlcv_date(df)
    if last_date is None:
        return True
    target = pd.to_datetime(target_date).normalize()
    return last_date < target


def _merge_ohlcv(primary: pd.DataFrame, supplement: pd.DataFrame) -> pd.DataFrame:
    """Merge OHLCV frames, preferring supplement rows on duplicate dates."""
    frames = [frame for frame in (primary, supplement) if frame is not None and not frame.empty]
    if not frames:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    combined = pd.concat(frames, ignore_index=True)
    combined = _normalize_ohlcv_dates(combined)
    combined = combined.drop_duplicates(subset=["Date"], keep="last")
    combined = combined.sort_values("Date").reset_index(drop=True)
    return combined


def _supplement_stale_ohlcv_with_sina(
    code: str,
    df: pd.DataFrame,
    target_date: str | None,
    start_date: str | None = None,
) -> tuple[pd.DataFrame, bool]:
    """Use Sina daily K-line to fill dates missing from mootdx/cache data."""
    if not _needs_sina_supplement(df, target_date):
        return df, False
    try:
        sina_df = _sina_kline_fallback(code, start_date, target_date)
    except Exception as e:
        logger.warning("sina K-line supplement failed for %s: %s", code, e)
        return df, False
    if sina_df.empty:
        return df, False
    merged = _merge_ohlcv(df, sina_df)
    return merged, _last_ohlcv_date(merged) != _last_ohlcv_date(df)


# ---------------------------------------------------------------------------
# OHLCV loading with cache (mootdx -> CSV)
# ---------------------------------------------------------------------------

def _load_ohlcv_astock(symbol: str, curr_date: str) -> pd.DataFrame:
    """Fetch OHLCV via mootdx, cache to CSV, filter by curr_date.

    Mirrors stockstats_utils.load_ohlcv but uses mootdx instead of yfinance.
    Returns DataFrame with columns: Date, Open, High, Low, Close, Volume
    """
    from .config import get_data_cache_dir

    code = _normalize_ticker(symbol)
    cache_dir = str(get_data_cache_dir())
    os.makedirs(cache_dir, exist_ok=True)

    cache_file = os.path.join(cache_dir, f"{code}-astock-daily.csv")

    if os.path.exists(cache_file):
        mtime = datetime.fromtimestamp(os.path.getmtime(cache_file))
        if mtime.date() == datetime.now().date():
            data = pd.read_csv(cache_file, on_bad_lines="skip", encoding="utf-8")
            data = _normalize_ohlcv_dates(data)
            data, supplemented = _supplement_stale_ohlcv_with_sina(
                code, data, curr_date, start_date=None
            )
            if supplemented:
                data.to_csv(cache_file, index=False, encoding="utf-8")
            cutoff = pd.to_datetime(curr_date)
            return data[data["Date"] <= cutoff]

    # Fetch from mootdx — 800 daily bars (~3 years of trading days)
    try:
        df = _mootdx_call("bars", symbol=code, category=4, offset=800)

        if df is None or df.empty:
            raise ValueError(f"No OHLCV data from mootdx for {code}")

        # mootdx returns index named 'datetime' AND a column named 'datetime'
        # (plus year/month/day/hour/minute/volume). Drop duplicates before reset.
        df = df.drop(columns=["datetime", "year", "month", "day", "hour", "minute"], errors="ignore")
        df = df.reset_index()  # moves index 'datetime' → column 'datetime'
        rename_map = {
            "datetime": "Date",
            "open": "Open",
            "close": "Close",
            "high": "High",
            "low": "Low",
            "volume": "Volume",
        }
        df = df.rename(columns=rename_map)
        df = df[["Date", "Open", "High", "Low", "Close", "Volume"]]
        df = _normalize_ohlcv_dates(df)
    except Exception as e:
        logger.debug("mootdx OHLCV failed for %s: %s, trying sina HTTP fallback", code, str(e)[:100])
        # Fallback: Sina direct HTTP API
        try:
            df = _sina_kline_fallback(code)
            if df.empty:
                raise ValueError(f"No OHLCV data from sina for {code}")
        except Exception:
            raise ValueError(f"No OHLCV data from mootdx/sina for {code}")

    df, _ = _supplement_stale_ohlcv_with_sina(code, df, curr_date, start_date=None)

    # Cache to disk
    df.to_csv(cache_file, index=False, encoding="utf-8")

    # Filter by curr_date to prevent look-ahead bias
    cutoff = pd.to_datetime(curr_date)
    return df[df["Date"] <= cutoff]


# ===========================================================================
# 9 Vendor Methods (matching interface.py VENDOR_METHODS signatures)
# ===========================================================================


# ---- 1. get_stock_data ----


def get_stock_data(
    symbol: Annotated[str, "A-stock code (e.g. 688017, SH688017)"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """Get OHLCV stock price data via mootdx."""
    code = _normalize_ticker(symbol)

    data_source = "mootdx (TCP)"
    try:
        df = _mootdx_call("bars", symbol=code, category=4, offset=800)

        if df is None or df.empty:
            raise ValueError(f"No data from mootdx for {code}")

        # Drop duplicate datetime column + extra columns before reset_index
        df = df.drop(
            columns=["datetime", "year", "month", "day", "hour", "minute"],
            errors="ignore",
        )
        df = df.reset_index()  # index 'datetime' → column 'datetime'
        df = df.rename(
            columns={
                "datetime": "Date",
                "open": "Open",
                "close": "Close",
                "high": "High",
                "low": "Low",
                "volume": "Volume",
                "amount": "Amount",
            }
        )
        df = _normalize_ohlcv_dates(df)

    except Exception as e:
        logger.warning("mootdx K-line failed for %s: %s, trying sina HTTP fallback", code, e)
        # Fallback: Sina direct HTTP API
        try:
            df = _sina_kline_fallback(code, start_date, end_date)
            if df.empty:
                return "K线数据获取失败：mootdx和新浪备用源均不可用，请检查网络连接"
            data_source = "sina HTTP (fallback)"
        except Exception:
            return "K线数据获取失败：mootdx和新浪备用源均不可用，请检查网络连接"

    df, supplemented = _supplement_stale_ohlcv_with_sina(code, df, end_date, start_date)
    if supplemented:
        data_source = f"{data_source} + sina HTTP supplement"

    # Filter by date range
    start_dt = pd.to_datetime(start_date)
    end_dt = pd.to_datetime(end_date)
    df = df[(df["Date"] >= start_dt) & (df["Date"] <= end_dt)]

    if df.empty:
        return (
            f"No data found for A-stock '{code}' "
            f"between {start_date} and {end_date}"
        )

    for col in ["Open", "High", "Low", "Close"]:
        if col in df.columns:
            df[col] = df[col].round(2)

    df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
    csv_out = df[["Date", "Open", "High", "Low", "Close", "Volume"]].to_csv(
        index=False
    )

    header = f"# Stock data for {code} (A-stock) from {start_date} to {end_date}\n"
    header += f"# Total records: {len(df)}\n"
    header += f"# Data source: {data_source}\n"
    header += (
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
    )

    return header + csv_out


# ---- 2. get_indicators ----

# Supported technical indicators with descriptions
_INDICATOR_DESCRIPTIONS = {
    "close_50_sma": "50 SMA: Medium-term trend indicator.",
    "close_200_sma": "200 SMA: Long-term trend benchmark.",
    "close_10_ema": "10 EMA: Responsive short-term average.",
    "macd": "MACD: Momentum via EMA differences.",
    "macds": "MACD Signal: EMA smoothing of MACD line.",
    "macdh": "MACD Histogram: Gap between MACD and signal.",
    "rsi": "RSI: Momentum overbought/oversold indicator (70/30 thresholds).",
    "boll": "Bollinger Middle: 20 SMA basis for Bollinger Bands.",
    "boll_ub": "Bollinger Upper Band: 2 std devs above middle.",
    "boll_lb": "Bollinger Lower Band: 2 std devs below middle.",
    "atr": "ATR: Average True Range volatility measure.",
    "vwma": "VWMA: Volume-weighted moving average.",
    "mfi": "MFI: Money Flow Index (volume + price momentum).",
}


def get_indicators(
    symbol: Annotated[str, "A-stock code"],
    indicator: Annotated[
        str, "technical indicator (e.g. rsi, macd, close_50_sma)"
    ],
    curr_date: Annotated[str, "Current trading date, YYYY-mm-dd"],
    look_back_days: Annotated[int, "how many days to look back"],
) -> str:
    """Get technical indicators using stockstats on the shared qfq K-line series."""
    from stockstats import wrap

    from .qfq_daily import get_qfq_daily

    code = _normalize_ticker(symbol)

    if indicator not in _INDICATOR_DESCRIPTIONS:
        raise ValueError(
            f"Indicator {indicator} not supported. "
            f"Choose from: {list(_INDICATOR_DESCRIPTIONS.keys())}"
        )

    try:
        series = get_qfq_daily(code, curr_date, min_bars=300)
        if series is None:
            return (
                f"[技术指标] {code}: K线源不可用"
                "（playwright/腾讯 qfq 均失败）；未返回未复权兜底数据。"
            )
        data = series.to_dataframe()
        if data.empty:
            return f"[技术指标] {code}: K线源没有 {curr_date} 及之前的日K。"
        df = wrap(data)
        df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
        last_available = str(df["Date"].max())

        # Trigger stockstats calculation
        df[indicator]

        # Build date -> value lookup
        ind_dict = {}
        for _, row in df.iterrows():
            d = row["Date"]
            v = row[indicator]
            ind_dict[d] = "N/A" if pd.isna(v) else str(round(float(v), 4))

        # Generate output for look_back window
        curr_dt = datetime.strptime(str(curr_date)[:10], "%Y-%m-%d")
        before = curr_dt - relativedelta(days=max(1, int(look_back_days)))

        lines = []
        dt = curr_dt
        while dt >= before:
            ds = dt.strftime("%Y-%m-%d")
            if ds in ind_dict:
                val = ind_dict[ds]
            elif ds > last_available:
                val = f"N/A: 数据源尚无 {ds} 日K（最新 {last_available}）"
            else:
                val = "N/A: 非交易日或数据源缺该日"
            lines.append(f"{ds}: {val}")
            dt -= relativedelta(days=1)

        result = (
            f"## {indicator} values for {code} "
            f"from {before.strftime('%Y-%m-%d')} to {curr_date}:\n\n"
            f"# 数据源: {series.source} | 前复权 | 最后数据日 {last_available}\n\n"
            + "\n".join(lines)
            + "\n\n"
            + _INDICATOR_DESCRIPTIONS.get(indicator, "")
        )
        return result

    except Exception as e:
        return f"Error calculating {indicator} for {code}: {str(e)}"


# ---- 3. get_fundamentals ----


def get_fundamentals(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "current date"] = None,
) -> str:
    """Get company fundamentals from Tencent + mootdx + Eastmoney + 同花顺.

    复盘历史日期时这些数据源只有此刻快照，改为调用 historical_valuation
    单一引擎，按分析日当时已知的收盘价、股本和已公布财报重算估值。
    """
    code = _normalize_ticker(ticker)

    if _is_historical(curr_date):
        from tradingagents.dataflows.historical_valuation import (
            historical_fundamentals_text,
        )

        return historical_fundamentals_text(code, str(curr_date))

    try:
        lines = []

        # --- Tencent: real-time valuation ---
        try:
            tq = _tencent_quote([code])
            if code in tq:
                q = tq[code]
                lines.append("\n=== 当前估值（实时，基于已披露财报） ===")
                lines.extend(
                    [
                        f"Name: {q['name']}",
                        f"Price: {q['price']}",
                        f"PE (TTM): {q['pe_ttm']}",
                        f"PE (Dynamic): {q['pe_dynamic']}",
                        f"PE (Static): {q['pe_static']}",
                        f"PB: {q['pb']}",
                        f"Market Cap (100M CNY): {q['mcap_yi']}",
                        f"Float Market Cap (100M CNY): {q['float_mcap_yi']}",
                        f"Turnover Rate: {q['turnover_pct']}%",
                        f"Change: {q['change_pct']}%",
                        f"Limit Up: {q['limit_up']}",
                        f"Limit Down: {q['limit_down']}",
                    ]
                )
                # 涨跌停状态判断（涨停价已四舍五入到分，不能用涨幅==10%判断）
                try:
                    _price = float(q['price'])
                    _lu = float(q['limit_up'])
                    _ld = float(q['limit_down'])
                    if _price > 0 and _lu > 0 and abs(_price - _lu) < 0.001:
                        lines.append(f"⚠️ 已涨停 (price={_price} == limit_up={_lu})")
                    elif _price > 0 and _ld > 0 and abs(_price - _ld) < 0.001:
                        lines.append(f"⚠️ 已跌停 (price={_price} == limit_down={_ld})")
                except (ValueError, TypeError):
                    pass
        except Exception as e:
            logger.warning("Tencent quote failed for %s: %s", code, e)

        # --- mootdx: financial snapshot (quarterly) ---
        try:
            fin = _mootdx_call("finance", symbol=code)
            if fin is not None and not (
                isinstance(fin, pd.DataFrame) and fin.empty
            ):
                row = fin.iloc[0] if isinstance(fin, pd.DataFrame) else fin
                field_map = {
                    "eps": "EPS (Quarterly)",
                    "bvps": "Book Value Per Share",
                    "roe": "ROE (%)",
                    "profit": "Net Profit",
                    "income": "Revenue",
                    "liutongguben": "Float Shares",
                    "zongguben": "Total Shares",
                }
                idx = row.index if hasattr(row, "index") else []
                for field, label in field_map.items():
                    if field in idx:
                        val = row[field]
                        if val is not None and str(val) != "nan":
                            lines.append(f"{label}: {val}")
        except Exception as e:
            logger.warning("mootdx finance failed for %s: %s", code, e)

        # --- Eastmoney push2: basic stock info (direct HTTP) ---
        try:
            market_code = 1 if code.startswith("6") else 0
            _info_url = "https://push2.eastmoney.com/api/qt/stock/get"
            _info_params = {
                "fltt": "2",
                "invt": "2",
                "fields": "f57,f58,f84,f85,f127,f116,f117,f189,f43",
                "secid": f"{market_code}.{code}",
            }
            r = _em_get(_info_url, params=_info_params, timeout=10)
            d = r.json().get("data", {})
            if d:
                if d.get("f127"):
                    lines.append(f"行业: {d['f127']}")
                if d.get("f84"):
                    lines.append(f"总股本: {d['f84']}")
                if d.get("f85"):
                    lines.append(f"流通股本: {d['f85']}")
                if d.get("f116"):
                    lines.append(f"总市值: {d['f116']}")
                if d.get("f117"):
                    lines.append(f"流通市值: {d['f117']}")
                if d.get("f189"):
                    lines.append(f"上市日期: {d['f189']}")
        except Exception as e:
            logger.warning("eastmoney push2 stock info failed for %s: %s", code, str(e)[:200])

        # --- 同花顺 consensus EPS forecast (playwright preferred, direct HTTP fallback) ---
        try:
            eps_by_year, eps_lines = _eps_forecast_playwright(code)
            if eps_by_year is None:
                # Fallback: direct HTTP (lightweight, often blocked by anti-crawl)
                forecast_df = _ths_eps_forecast(code)
                eps_by_year = {}
                eps_lines = ["\n--- Consensus EPS Forecast (同花顺) ---"]
                if forecast_df is not None and not forecast_df.empty:
                    for _, row in forecast_df.iterrows():
                        raw_year = str(row.iloc[0]) if len(row) > 0 else ""
                        year_match = _re.match(r"^\s*(\d{4})", raw_year)
                        if not year_match:
                            # Skip rating-distribution rows (公司评级/买入...)
                            continue
                        year = year_match.group(1)
                        mean_eps_val = row.iloc[3] if len(row) > 3 else 0
                        count_val = row.iloc[1] if len(row) > 1 else 0
                        min_eps_val = row.iloc[2] if len(row) > 2 else "N/A"
                        max_eps_val = row.iloc[4] if len(row) > 4 else "N/A"
                        try:
                            mean_eps = float(mean_eps_val)
                        except (ValueError, TypeError):
                            continue
                        try:
                            count = int(count_val)
                        except (ValueError, TypeError):
                            count = 0
                        eps_lines.append(
                            f"FY{year}: EPS={mean_eps} "
                            f"(range {min_eps_val}~{max_eps_val}, {count} analysts)"
                        )
                        if count < 3:
                            eps_lines.append("  Warning: low coverage (<3 analysts)")
                        eps_by_year[year] = mean_eps
                if not eps_by_year:
                    eps_lines.append("  无有效机构一致预期覆盖数据")

            if eps_by_year:
                lines.append("\n=== 预期估值（前瞻，基于机构一致预测EPS） ===")
                lines.extend(eps_lines)

                # Forward PE / PEG / PE digestion
                try:
                    tq = _tencent_quote([code])
                    if code in tq:
                        price = tq[code]["price"]
                        years_sorted = sorted(eps_by_year.keys())
                        if years_sorted and eps_by_year.get(years_sorted[0], 0) > 0:
                            eps_cur = eps_by_year[years_sorted[0]]
                            fwd_pe = price / eps_cur
                            lines.append(
                                f"Forward PE (FY{years_sorted[0]}): "
                                f"{fwd_pe:.1f}x (price={price}, EPS={eps_cur})"
                            )
                            if (
                                len(years_sorted) >= 2
                                and eps_by_year.get(years_sorted[1], 0) > 0
                            ):
                                eps_next = eps_by_year[years_sorted[1]]
                                cagr = eps_next / eps_cur - 1
                                if cagr > 0:
                                    peg = fwd_pe / (cagr * 100)
                                    lines.append(
                                        f"PEG: {peg:.2f} "
                                        f"(EPS CAGR={cagr * 100:.0f}%)"
                                    )
                                    if fwd_pe > 30:
                                        digest = math.log(fwd_pe / 30) / math.log(
                                            1 + cagr
                                        )
                                        lines.append(
                                            f"PE Digestion to 30x: {digest:.1f} years"
                                        )
                                    else:
                                        lines.append("PE already below 30x target")
                                else:
                                    lines.append(
                                        f"EPS declining ({cagr * 100:.0f}%), "
                                        f"PEG not applicable"
                                    )
                except Exception as e:
                    logger.warning("Forward PE calc failed for %s: %s", code, e)
        except Exception as e:
            logger.warning("Consensus EPS forecast failed for %s: %s", code, str(e)[:200])

        if not lines:
            return f"No fundamentals data found for A-stock '{code}'"

        header = f"# Company Fundamentals for {code} (A-stock)\n"
        header += (
            f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        )

        return header + "\n".join(lines)

    except Exception as e:
        return f"Error retrieving fundamentals for {code}: {str(e)}"


# ---- 4. get_balance_sheet / get_cashflow / get_income_statement ----
#
# 三张财报表以新浪直连为主：v0.5.21 的新解析认 result.data.report_list
# （按报告期嵌套的新结构），并按公告日 / 入库时间做 point-in-time 过滤，
# 回看历史日期时不会提前看到尚未公布的财报。
# 新浪失败或返回空表时，回退到同花顺 F10 playwright 全量明细
# （/api/financial-quarterly，finance.html 自定义指标面板 + getFinanceEdit.php）。
# playwright 兜底没有公告日，只能按报告期 + 法定披露截止日保守截断。


def _sina_stock_code(code: str) -> str:
    """Pure 6-digit code → sina format (sh688017 / sz000001 / bj832000)."""
    return f"{_get_prefix(code)}{code}"


# 新浪每期报表附带的公告日 / 入库时间，只在内部判断是否已公布，不返回
_SINA_PUBLISHED = "_公告日"
_SINA_UPDATED = "_入库时间"
# 新浪给全市场做批量入库的那一天，之前的各期共用这一天的一个入库时间（见下面的筛选）
_SINA_BATCH_IMPORT_DAY = pd.Timestamp("2020-03-13")

# 定期报告法定披露截止：一季报、三季报在报告期结束后 1 个月内，半年报 2 个月内，年报 4 个月内
_REPORT_DEADLINE_MONTHS = {3: 1, 6: 2, 9: 1, 12: 4}


def _report_deadline(report_date: pd.Series) -> pd.Series:
    """报告期 → 法定披露截止日（报告期都是月末，按月末顺延）；非标准报告期保守按 4 个月。"""
    deadline = report_date + pd.offsets.MonthEnd(4)
    for month, lag in _REPORT_DEADLINE_MONTHS.items():
        hit = report_date.dt.month == month
        deadline[hit] = report_date[hit] + pd.offsets.MonthEnd(lag)
    return deadline


def _sina_report_num(curr_date: str = None) -> int:
    """要取的期数：接口按最新在前返回，20 期只覆盖最近 5 年，回看越早要取得越多，否则过滤后是空表。"""
    if not curr_date:
        return 20
    try:
        days_back = (pd.Timestamp.now() - pd.to_datetime(curr_date)).days
    except (ValueError, TypeError):
        return 20
    return min(120, 20 + max(0, days_back) // 91)


def _get_financial_report_sina(
    code: str, report_type: str, freq: str, curr_date: str = None,
    *, by_field: bool = False, limit: int | None = 8,
) -> pd.DataFrame:
    """Shared helper: fetch financial report via Sina direct HTTP API.

    report_type: '资产负债表' | '利润表' | '现金流量表'
    by_field: 列名用新浪的字段代码（如 PARENETP），不用中文科目名。各模板（一般企业 /
        银行 / 保险 / 券商）同一科目的中文名不同、代码稳定，程序取数用这个；没有代码的
        标题行跳过，重复的代码留第一个。只对 report_list 形状生效。
    limit: 最多返回几期（最新在前）；None 表示筛选后的全部。
    """
    _report_type_map = {
        "资产负债表": "fzb",
        "利润表": "lrb",
        "现金流量表": "llb",
    }
    source_type = _report_type_map.get(report_type, "lrb")

    prefix = "sh" if code.startswith("6") else "sz"
    paper_code = f"{prefix}{code}"
    url = "https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022"
    params = {
        "paperCode": paper_code,
        "source": source_type,
        "type": "0",
        "page": "1",
        "num": str(_sina_report_num(curr_date)),
    }
    r = _requests.get(url, params=params, headers={"User-Agent": _UA}, timeout=15)
    d = r.json()

    result = d.get("result", {}).get("data", {})
    items = result.get(source_type, [])

    # 这个接口的财报在 data.report_list{报告期: {publish_date, update_time, ...,
    # data: [{item_title, item_value}]}} 里；v0.2.5 起的解析只认 data.<fzb|lrb|llb>
    # 行列表，三张财报表因此一直静默返回空表（"No balance sheet data found"，#116）。
    # 行列表的写法保留兼容。
    if not isinstance(items, list) or not items:
        report_list = result.get("report_list")
        rows = []
        if isinstance(report_list, dict):
            for report_date, payload in report_list.items():
                if not isinstance(payload, dict):
                    continue
                row = {"报告日": report_date}
                parent = None
                for item in payload.get("data") or []:
                    if by_field:
                        field = item.get("item_field") if isinstance(item, dict) else None
                        if field and field not in row:
                            row[field] = item.get("item_value")
                        continue
                    if not isinstance(item, dict) or not item.get("item_title"):
                        continue
                    title = item["item_title"]
                    # 同名科目不能互相覆盖：利润表里营业总收入下、财务费用下各有一个「利息收入」
                    if item.get("item_display") != "缩进":
                        parent = title
                    elif title in row and parent:
                        title = f"{parent}-{title}"
                    if title in row:
                        title = f"{title}（{item.get('item_field') or len(row)}）"
                    row[title] = item.get("item_value")
                if len(row) > 1:
                    # 这两列只用于下面按分析日判断是否已公布，返回前去掉
                    row[_SINA_PUBLISHED] = payload.get("publish_date")
                    row[_SINA_UPDATED] = payload.get("update_time")
                    rows.append(row)
        elif isinstance(report_list, list):
            rows = [x for x in report_list if isinstance(x, dict)]
        items = rows

    if not items:
        return pd.DataFrame()

    df = pd.DataFrame(items)

    # Filter by curr_date：报告期在分析日之前还不够，财报还得在分析日之前已经公布。
    # 例：分析日 07-15 时 06-30 的半年报要到 8 月才公布，只按报告期筛会提前看到它。
    # 新浪每期给两个日期，都不会早于这期数字公布的时间，但都可能被后来的报表改写：
    # publish_date 是最近一次刊出这期数字的报表日期（次年同期报表把它当对比数再刊出
    # 时会改写），update_time 是入库 / 最近改数的时间（多数是公布前一晚）。所以：
    # - 公告日早于分析日，或入库时间早于分析日当天 → 已公布（公告日当天收盘后才发的也有，
    #   所以要严格早于）；
    # - 两个日期都晚于报告期一年以上（或都没有，如行列表）→ 原始公布日已被改写丢失，只能
    #   假定按时披露，过了法定截止日才算已公布。逾期披露的公司两个日期都还在一年内，
    #   不走这条，否则截止日一过就提前看到它还没发的财报。
    # - 新浪 2020-03-13 给全市场做过一次批量入库，之前的各期共用这一个入库时间（茅台利润表
    #   76 期）。它能证明这些期那时已公布，但不是原始入库时间，判断原始日期是否丢失时不算数，
    #   否则 2019 年前三季的报表要到 2020-03-14 才放行。只认这一天、且 3 期及以上共用：
    #   正常情况下共用同一入库时间的最多两期（年报和一季报同一天发、重述对比数）；别的日期
    #   多期共用可能是逾期公司一次补发几期，按截止日放行会提前露出，宁可等入库时间。
    # - 公告日不晚于报告期的（上市前的数据有写成报告期当天的）不可信，当作没有。
    if curr_date:
        if "报告日" not in df.columns:
            logger.warning(
                "新浪财报 %s %s 没有报告日列，无法判断分析日 %s 时是否已公布，按无数据处理",
                code, report_type, curr_date,
            )
            return pd.DataFrame()
        cutoff = pd.to_datetime(curr_date)
        report = pd.to_datetime(df["报告日"], errors="coerce")
        df["报告日"] = report
        nat = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
        published = (
            pd.to_datetime(df[_SINA_PUBLISHED], errors="coerce", format="%Y%m%d")
            if _SINA_PUBLISHED in df.columns else nat
        )
        updated = (
            pd.to_datetime(pd.to_numeric(df[_SINA_UPDATED], errors="coerce"), unit="s", utc=True)
            .dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
            if _SINA_UPDATED in df.columns else nat
        )
        published = published.where(published > report)
        batch = (updated.dt.normalize() == _SINA_BATCH_IMPORT_DAY) & (
            updated.map(updated.value_counts()) >= 3
        )
        year_later = report + pd.DateOffset(years=1)
        original_lost = (published.isna() | (published >= year_later)) & (
            updated.isna() | (updated >= year_later) | batch
        )
        available = (
            (published < cutoff)
            | (updated < cutoff)
            | (original_lost & (_report_deadline(report) < cutoff))
        )
        df = df[available]

    # 最新的报告期在前（不依赖接口返回的顺序），下面只取前 8 期
    if "报告日" in df.columns:
        order = pd.to_datetime(df["报告日"], errors="coerce").sort_values(
            ascending=False, na_position="last"
        )
        df = df.loc[order.index]

    # Filter by frequency (annual = month 12 reports only)
    if freq.lower() == "annual" and "报告日" in df.columns:
        months = pd.to_datetime(df["报告日"], errors="coerce").dt.month
        df = df[months == 12]

    # 两个日期列只用于上面的筛选；较早报告期的日期是后来改写的，放进表里会误导分析师
    df = df.drop(columns=[_SINA_PUBLISHED, _SINA_UPDATED], errors="ignore")
    return df.head(limit) if limit is not None else df


def _statement_time_line(result: dict) -> str:
    """三表渲染的数据时间行。服务端 SWR stale 命中时标注真实抓取时刻,
    防止 LLM 把缓存旧数据当最新数据。"""
    if result.get("stale") and result.get("fetched_at"):
        return (
            f"# ⚠️ 数据时间: {result['fetched_at']} "
            f"(缓存旧数据, 后台刷新中)"
        )
    return f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"


def _filter_statement_periods(
    st: dict, freq: str, curr_date: str | None,
) -> dict:
    """Conservatively truncate playwright statement periods.

    The F10 payload has report periods but no publication dates.  For a
    historical run we therefore keep only periods whose statutory disclosure
    deadline is strictly before the analysis date; this deliberately drops a
    report published just before the analysis date when its deadline is later.
    Sina is the primary source and does the precise publication-date filtering;
    this is only the fallback.
    """
    periods = list(st.get("periods") or [])
    items = st.get("items") or {}
    if not periods:
        return st
    parsed = pd.to_datetime(pd.Series(periods), errors="coerce")
    keep = list(range(len(periods)))
    if freq.lower() == "annual":
        keep = [
            i for i in keep
            if pd.notna(parsed.iloc[i]) and parsed.iloc[i].month == 12
        ]
    if curr_date:
        cutoff = pd.to_datetime(curr_date)
        deadline = _report_deadline(parsed)
        keep = [
            i for i in keep
            if pd.notna(deadline.iloc[i]) and deadline.iloc[i] < cutoff
        ]
    if len(keep) == len(periods):
        return st
    filtered = dict(st)
    filtered["periods"] = [periods[i] for i in keep]
    filtered["items"] = {
        name: (
            [vals[i] for i in keep]
            if isinstance(vals, list) and len(vals) == len(periods)
            else vals
        )
        for name, vals in items.items()
    }
    return filtered


def _fetch_statement_playwright(
    code: str,
    key: str,
    label: str,
    freq: str = "quarterly",
    curr_date: str | None = None,
) -> str:
    """三大报表全量明细（同花顺F10 playwright，单位亿元，报告期由新到旧）。"""
    try:
        from playwright_service.client import PlaywrightClient

        result = PlaywrightClient().financial_quarterly(code)
        if not result.get("success"):
            return (
                f"No {label} data found for A-stock '{code}': "
                f"{result.get('error', '')}"
            )
        st = result.get(key)
        if not st:
            return f"No {label} data found for A-stock '{code}'"
        st = _filter_statement_periods(st, freq, curr_date)
        periods = st.get("periods") or []
        items = st.get("items") or {}
        if not items or not periods:
            return (
                f"No {label} data found for A-stock '{code}' "
                f"on or before {curr_date}" if curr_date
                else f"No {label} data found for A-stock '{code}'"
            )
        lines = [
            f"# {label} for {code} (A-stock)",
            "# Data source: 同花顺F10 (playwright fallback)",
            _statement_time_line(result),
            f"# 单位: 亿元 | {len(items)} 科目 × {len(periods)} 期 (报告期由新到旧)",
            "",
        ]
        if curr_date:
            lines.insert(
                3,
                f"# point-in-time: 仅保留法定披露截止日早于 {curr_date} 的报告期"
                "（playwright 无公告日，保守截断）",
            )
        lines.append("报告期: " + ", ".join(str(p) for p in periods))
        for name, vals in items.items():
            if isinstance(vals, list) and vals:
                lines.append(
                    f"{name}: " + ", ".join(
                        "--" if v is False or v is None else str(v) for v in vals
                    )
                )
            else:
                lines.append(f"{name}: {vals}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error retrieving {label} for {code}: {str(e)}"


def _format_sina_statement(
    df: pd.DataFrame, code: str, label: str, freq: str,
) -> str:
    header = (
        f"# {label} for {code} (A-stock, {freq})\n"
        "# Data source: sina direct HTTP (point-in-time filtered)\n"
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
    )
    return header + df.to_csv(index=False)


def get_balance_sheet(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    """Get balance sheet: Sina point-in-time first, playwright fallback."""
    code = _normalize_ticker(ticker)
    try:
        df = _get_financial_report_sina(code, "资产负债表", freq, curr_date)
        if df is not None and not df.empty:
            return _format_sina_statement(df, code, "Balance Sheet", freq)
    except Exception as e:
        logger.warning("Sina balance sheet failed for %s: %s", code, str(e)[:200])
    return _fetch_statement_playwright(
        code, "balance_sheet", "balance sheet", freq, curr_date,
    )


# ---- 5. get_cashflow ----


def get_cashflow(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    """Get cash flow: Sina point-in-time first, playwright fallback."""
    code = _normalize_ticker(ticker)
    try:
        df = _get_financial_report_sina(code, "现金流量表", freq, curr_date)
        if df is not None and not df.empty:
            return _format_sina_statement(df, code, "Cash Flow", freq)
    except Exception as e:
        logger.warning("Sina cash flow failed for %s: %s", code, str(e)[:200])
    return _fetch_statement_playwright(
        code, "cash_flow", "cash flow", freq, curr_date,
    )


# ---- 6. get_income_statement ----


def get_income_statement(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    """Get income statement: Sina point-in-time first, playwright fallback."""
    code = _normalize_ticker(ticker)
    try:
        df = _get_financial_report_sina(code, "利润表", freq, curr_date)
        if df is not None and not df.empty:
            return _format_sina_statement(df, code, "Income Statement", freq)
    except Exception as e:
        logger.warning("Sina income statement failed for %s: %s", code, str(e)[:200])
    return _fetch_statement_playwright(
        code, "income_statement", "income statement", freq, curr_date,
    )


# ---- 7. get_news ----


def _fetch_news_eastmoney(code: str, page_size: int = 20) -> list[dict]:
    """Direct East Money search API for individual stock news."""
    url = "https://search-api-web.eastmoney.com/search/jsonp"
    inner_param = {
        "uid": "",
        "keyword": code,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                "searchScope": "default",
                "sort": "default",
                "pageIndex": 1,
                "pageSize": page_size,
                "preTag": "",
                "postTag": "",
            }
        },
    }
    params = {
        "cb": "callback",
        "param": _json.dumps(inner_param, ensure_ascii=False),
        "_": "1",
    }
    headers = {
        "Referer": "https://so.eastmoney.com/",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
    }

    resp = _em_get(url, params=params, headers=headers, timeout=15)
    resp.raise_for_status()
    text = resp.text
    text = text[text.index("(") + 1 : text.rindex(")")]
    data = _json.loads(text)

    articles: list[dict] = []
    for item in data.get("result", {}).get("cmsArticleWebOld", []):
        articles.append({
            "title": item.get("title", ""),
            "content": item.get("content", ""),
            "time": item.get("date", ""),
            "source": item.get("mediaName", "东方财富"),
            "url": item.get("url", ""),
        })
    return articles


def _fetch_news_sina(code: str, page_size: int = 20) -> list[dict]:
    """Sina Finance stock news API (backup source)."""
    prefix = _get_prefix(code)
    url = (
        f"https://vip.stock.finance.sina.com.cn/corp/view/"
        f"vCB_AllNewsStock.php?symbol={prefix}{code}&Page=1"
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Referer": "https://finance.sina.com.cn/",
    }

    resp = _requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    resp.encoding = "gb2312"
    html = resp.text

    articles: list[dict] = []
    rows = _re.findall(
        r"(\d{4}-\d{2}-\d{2})\s*(?:&nbsp;)*(\d{2}:\d{2})\s*(?:&nbsp;)*"
        r"<a[^>]+href='([^']+)'[^>]*>([^<]+)</a>",
        html,
    )
    for date_str, time_str, link, title in rows[:page_size]:
        articles.append({
            "title": title.strip(),
            "content": "",
            "time": f"{date_str} {time_str}",
            "source": "新浪财经",
            "url": link,
        })
    return articles


def get_news(
    ticker: Annotated[str, "A-stock code"],
    start_date: Annotated[str, "Start date yyyy-mm-dd"],
    end_date: Annotated[str, "End date yyyy-mm-dd"],
) -> str:
    """Get stock-specific news via East Money direct API (Sina as fallback)."""
    code = _normalize_ticker(ticker)

    articles: list[dict] = []
    source_label = ""
    fetch_errors = 0

    try:
        articles = _fetch_news_eastmoney(code)
        source_label = "东方财富"
    except Exception as e:
        fetch_errors += 1
        logger.warning("East Money news fetch failed for %s: %s", code, e)

    if not articles:
        try:
            articles = _fetch_news_sina(code)
            source_label = "新浪财经"
        except Exception as e:
            fetch_errors += 1
            logger.warning("Sina news fetch failed for %s: %s", code, e)

    if not articles:
        if fetch_errors == 2:
            return f"Error fetching news for A-stock '{code}': all sources failed"
        return f"No news found for A-stock '{code}'{EMPTY_RESULT_SUFFIX}"

    # Use the shared parser: source dates can be "MM-DD HH:MM" without a year.
    # The old strptime("%Y-%m-%d") failed on those and silently kept the item,
    # which leaks future news into historical runs.
    articles, dropped = filter_news_window(
        articles,
        start_date=start_date,
        end_date=end_date,
        keys=("time",),
    )

    news_str = ""
    count = 0
    for art in articles:
        title = art["title"]
        content = art.get("content", "")
        source = art.get("source", source_label)
        link = art.get("url", "")

        news_str += f"### {title} (source: {source})\n"
        if content:
            snippet = content[:300] + "..." if len(content) > 300 else content
            news_str += f"{snippet}\n"
        if link and link != "nan":
            news_str += f"Link: {link}\n"
        news_str += "\n"
        count += 1

    if count == 0:
        omitted = f"（已略去 {dropped} 条不在窗口内或无发布日期的条目）" if dropped else ""
        return (
            f"No news found for A-stock '{code}' "
            f"between {start_date} and {end_date}{omitted}{EMPTY_RESULT_SUFFIX}"
        )

    notice = (
        as_of_notice(dropped, start_date, end_date)
        if str(end_date)[:10] < date.today().isoformat()
        else ""
    )
    return (
        f"## {code} (A-stock) News, from {start_date} to {end_date}:\n"
        + f"# 共 {count} 条（工具返回条数；报告中的个股新闻条数必须引用此数字，"
        "不得自行估算或改写）\n"
        + notice
        + "\n"
        + news_str
    )


# ---- 8. get_global_news ----


def get_global_news(
    curr_date: Annotated[str, "Current date yyyy-mm-dd"],
    look_back_days: Annotated[int, "Days to look back"] = 7,
    limit: Annotated[int, "Max articles"] = 20,
) -> str:
    """Get China/global financial news via CLS telegraph (playwright_service) + Eastmoney 7x24 fallback."""
    start_dt = datetime.strptime(curr_date, "%Y-%m-%d") - relativedelta(
        days=look_back_days
    )
    start_date = start_dt.strftime("%Y-%m-%d")

    all_news: list[dict] = []
    reachable = False

    # Source 1: CLS wire (财联社电报) — playwright_service 爬取
    # (原 cls.cn/nodeapi/telegraphList 直连已 404 失效，改由 playwright 拦截页面 api/cache 响应)
    try:
        from playwright_service.client import PlaywrightClient
        result = PlaywrightClient().global_news_cls(limit)
        if result and result.get("success"):
            reachable = True
            for item in result.get("data", []) or []:
                all_news.append({
                    "title": item.get("title", ""),
                    "content": item.get("content", ""),
                    "time": item.get("time", ""),
                    "source": "CLS Wire",
                })
        else:
            logger.warning("CLS news via playwright failed: %s",
                           (result or {}).get("error", "unknown"))
    except Exception as e:
        logger.warning("CLS news playwright transport failed: %s", str(e)[:200])

    # Source 2: Eastmoney 7x24 (东财快讯) — playwright_service 爬取
    try:
        from playwright_service.client import PlaywrightClient
        result = PlaywrightClient().global_news_em(limit)
        if result and result.get("success"):
            reachable = True
            for item in result.get("data", []) or []:
                all_news.append({
                    "title": item.get("title", ""),
                    "content": item.get("content", ""),
                    "time": item.get("time", ""),
                    "source": "Eastmoney Global",
                })
        else:
            logger.warning("Eastmoney global news via playwright failed: %s",
                           (result or {}).get("error", "unknown"))
    except Exception as e:
        logger.warning("Eastmoney global news playwright transport failed: %s", str(e)[:200])

    # Source 3: Eastmoney 7x24 (direct HTTP) — 最后兜底 (playwright 不可用时)
    if not any(n["source"] == "Eastmoney Global" for n in all_news):
        try:
            em_url = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
            em_params = {
                "client": "web",
                "biz": "web_724",
                "fastColumn": "102",
                "sortEnd": "",
                "pageSize": str(limit),
                "req_trace": str(uuid.uuid4()),
            }
            em_headers = {"User-Agent": _UA, "Referer": "https://kuaixun.eastmoney.com/"}
            r_em = _em_get(em_url, params=em_params, headers=em_headers, timeout=10)
            d_em = r_em.json()
            if isinstance(d_em, dict):
                reachable = True
            for item in d_em.get("data", {}).get("fastNewsList", []):
                title = item.get("title", "")
                summary = item.get("summary", "")[:200]
                pub_time = item.get("showTime", "")
                all_news.append({
                    "title": title,
                    "content": summary,
                    "time": pub_time,
                    "source": "Eastmoney Global",
                })
        except Exception as e:
            logger.warning("Eastmoney global news HTTP fallback failed: %s", e)

    if not all_news:
        if not reachable:
            return f"Error fetching global news for {curr_date}: all sources failed"
        return f"No global news found for {curr_date}{EMPTY_RESULT_SUFFIX}"

    kept_news, dropped = filter_news_as_of(
        all_news,
        curr_date=curr_date,
        look_back_days=look_back_days,
        keys=("time",),
    )
    if not kept_news:
        return (
            f"No global news found for {curr_date} between {start_date} and {curr_date} "
            f"(all {dropped} items were outside the as-of window or had no usable date; "
            "omitted for historical analysis)"
            f"{EMPTY_RESULT_SUFFIX}"
        )

    # Deduplicate by title
    seen: set[str] = set()
    unique: list[dict] = []
    for n in kept_news:
        if n["title"] not in seen:
            seen.add(n["title"])
            unique.append(n)

    # Interleave sources so one source cannot fill up the entire limit
    cls_items = [n for n in unique if n["source"] == "CLS Wire"]
    em_items = [n for n in unique if n["source"] != "CLS Wire"]
    interleaved: list[dict] = []
    i = j = 0
    while len(interleaved) < limit and (i < len(cls_items) or j < len(em_items)):
        if i < len(cls_items):
            interleaved.append(cls_items[i])
            i += 1
        if len(interleaved) >= limit:
            break
        if j < len(em_items):
            interleaved.append(em_items[j])
            j += 1

    news_str = ""
    for n in interleaved:
        news_str += f"### {n['title']} (source: {n['source']})\n"
        if n.get("content"):
            snippet = (
                n["content"][:300] + "..."
                if len(n["content"]) > 300
                else n["content"]
            )
            news_str += f"{snippet}\n"
        news_str += "\n"

    notice = as_of_notice(dropped, start_date, curr_date)
    return (
        f"## China & Global Market News, from {start_date} to {curr_date}:\n"
        + f"# 共 {len(interleaved)} 条（工具返回条数；报告中的宏观新闻条数必须引用此数字，"
        "不得自行估算或改写）\n"
        + notice
        + "\n"
        + news_str
    )


# ---- 9. get_company_events ----

_RESEARCH_MAX_ITEMS = 6
_RESEARCH_CONTENT_CHARS = 2500
_RESEARCH_INSTITUTIONS_CHARS = 400
_ORG_SURVEY_COLUMNS = (
    "SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,RECEIVE_START_DATE,"
    "RECEIVE_TIME_EXPLAIN,RECEIVE_OBJECT,RECEIVE_PLACE,RECEIVE_WAY_EXPLAIN,"
    "INVESTIGATORS,RECEPTIONIST,CONTENT,URL,FILE_EXTENSION,IS_SOURCE"
)


def _valid_date_text(value) -> bool:
    text = str(value or "")[:10]
    return bool(_re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))


def _clean_research_content(value) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw in text.split("\n"):
        line = _re.sub(r"[ \t\u3000]+", " ", raw).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _fetch_institution_research_em(code: str, curr_date: str = None):
    """Fetch 机构调研 records + Q&A from Eastmoney RPT_ORG_SURVEY.

    Returns a list of normalized visits on success (possibly empty), or None
    when the request fails.  Filtering is always point-in-time by NOTICE_DATE
    (公告日期), never by the later-visible 调研日期 alone.
    """
    cutoff = str(curr_date or "")[:10]
    filter_parts = [f'(SECURITY_CODE="{code}")(IS_SOURCE="1")']
    if _valid_date_text(cutoff):
        filter_parts.append(f"(NOTICE_DATE<='{cutoff} 23:59:59')")
    try:
        rows = _eastmoney_datacenter(
            "RPT_ORG_SURVEY",
            columns=_ORG_SURVEY_COLUMNS,
            filter_str="".join(filter_parts),
            page_size=50,
            sort_columns="NOTICE_DATE,RECEIVE_START_DATE",
            sort_types="-1,-1",
        )
    except Exception as e:
        logger.warning(
            "Eastmoney institution research failed for %s: %s", code, str(e)[:200]
        )
        return None

    groups = {}
    for row in rows or []:
        notice_date = str(row.get("NOTICE_DATE") or "")[:10]
        receive_date = str(row.get("RECEIVE_START_DATE") or "")[:10]
        if _valid_date_text(cutoff):
            if not _valid_date_text(notice_date) or notice_date > cutoff:
                continue
        content = _clean_research_content(row.get("CONTENT"))
        key = (
            notice_date,
            receive_date,
            str(row.get("URL") or "").strip(),
            content[:160],
        )
        group = groups.get(key)
        if group is None:
            group = {
                "notice_date": notice_date,
                "receive_date": receive_date,
                "receive_time": str(row.get("RECEIVE_TIME_EXPLAIN") or "").strip(),
                "receive_way": str(row.get("RECEIVE_WAY_EXPLAIN") or "").strip(),
                "receive_place": str(row.get("RECEIVE_PLACE") or "").strip(),
                "receptionist": str(row.get("RECEPTIONIST") or "").strip(),
                "institution_names": [],
                "content": content,
                "url": str(row.get("URL") or "").strip(),
                "file_extension": str(row.get("FILE_EXTENSION") or "").strip(),
            }
            groups[key] = group
        obj = str(row.get("RECEIVE_OBJECT") or "").strip()
        if obj and obj not in group["institution_names"]:
            group["institution_names"].append(obj)

    visits = []
    for group in groups.values():
        names = group.pop("institution_names")
        visits.append(
            {
                **group,
                "date": group["notice_date"],
                "institution_count": len(names),
                "institutions": "、".join(names),
            }
        )
    visits.sort(
        key=lambda item: (item.get("notice_date", ""), item.get("receive_date", "")),
        reverse=True,
    )
    return visits


def _render_research_visits(lines: list[str], research: list[dict], source: str, note: str):
    lines.append(f"\n## 机构调研 ({len(research)} 组，来源: {source})")
    if source.startswith("东方财富"):
        lines.append("  （按公告日期 NOTICE_DATE 截断；问答正文来自公告原文 CONTENT 字段）")
    if note:
        lines.append(f"  （{note}）")
    shown = research[:_RESEARCH_MAX_ITEMS]
    for idx, r in enumerate(shown, 1):
        is_legacy = (
            "category" in r
            and not r.get("content")
            and not r.get("date")
            and not r.get("notice_date")
            and not r.get("receive_date")
        )
        if is_legacy:
            lines.append(
                f"  [{idx}] {r.get('category', '')}: {str(r.get('institutions', ''))[:200]}"
            )
            continue
        header_parts = [f"[{idx}]"]
        notice = str(r.get("notice_date") or "")[:10]
        receive = str(r.get("receive_date") or "")[:10]
        if not notice and not receive:
            # 同花顺 event.html 的日期 tab 是调研日期，没有公告日期
            legacy_date = str(r.get("date") or "")[:10]
            if legacy_date:
                receive = legacy_date
        if notice:
            header_parts.append(f"公告日 {notice}")
        if receive:
            header_parts.append(f"调研日 {receive}")
        if r.get("receive_time"):
            header_parts.append(f"时间 {r['receive_time']}")
        if r.get("receive_way"):
            header_parts.append(f"方式 {r['receive_way']}")
        lines.append("  " + " | ".join(header_parts))
        meta = []
        if r.get("receptionist"):
            meta.append(f"接待: {str(r['receptionist'])[:150]}")
        if r.get("receive_place"):
            meta.append(f"地点: {str(r['receive_place'])[:150]}")
        if meta:
            lines.append("    " + " | ".join(meta))
        institutions = r.get("institutions") or ""
        if isinstance(institutions, list):
            institutions = "、".join(str(item) for item in institutions)
        institutions = str(institutions)
        count = r.get("institution_count")
        if institutions:
            if len(institutions) > _RESEARCH_INSTITUTIONS_CHARS:
                suffix = f"...（共{count}家）" if count else "..."
                institutions = institutions[:_RESEARCH_INSTITUTIONS_CHARS] + suffix
            elif count and not institutions.endswith("）"):
                institutions = f"{institutions}（共{count}家）"
            lines.append(f"    参与机构: {institutions}")
        content = _clean_research_content(r.get("content"))
        if content:
            full_len = len(content)
            if full_len > _RESEARCH_CONTENT_CHARS:
                content = (
                    content[:_RESEARCH_CONTENT_CHARS].rstrip()
                    + f"\n...（正文截断，原文共 {full_len} 字）"
                )
            lines.append("    调研内容:")
            for content_line in content.split("\n"):
                lines.append(f"      {content_line}")
        else:
            lines.append("    调研内容: （公告原文未披露问答正文）")
    if len(research) > len(shown):
        lines.append(f"  ... (共 {len(research)} 组，仅显示最近 {len(shown)} 组)")


def _render_company_events(
    code: str,
    curr_date: str,
    data: dict,
    research: list[dict],
    research_source: str,
    research_note: str = "",
    snapshot_ok: bool = True,
):
    events = data.get("events", []) or []
    exec_changes = data.get("executive_changes", []) or []
    shareholder_changes = data.get("shareholder_changes", []) or []
    guarantees = data.get("guarantees", []) or []
    violations = data.get("violations", []) or []

    historical = _is_historical(curr_date)
    cutoff = str(curr_date or "")[:10]

    def _le(value) -> bool:
        text = str(value or "")[:10]
        return (
            len(text) == 10
            and text[4] == "-"
            and text[7] == "-"
            and text <= cutoff
        )

    if historical:
        events = [e for e in events if _le(e.get("date"))]
        exec_changes = [c for c in exec_changes if _le(c.get("date"))]
        shareholder_changes = [
            c for c in shareholder_changes if _le(c.get("announcement_date"))
        ]
        violations = [v for v in violations if _le(v.get("date"))]
        # No as-of date in the payload: current snapshots, omitted.
        guarantees = []

    asof_notice = ""
    if historical:
        asof_notice = (
            f"# 历史分析：公司大事仅保留 {cutoff} 及之前的记录；"
            "担保等无日期快照已略去；机构调研按公告日期截断。\n"
        )
    if (
        not events
        and not exec_changes
        and not shareholder_changes
        and not guarantees
        and not violations
        and not research
    ):
        if historical:
            return (
                f"# 公司大事: {code}\n"
                f"{asof_notice}\n"
                "（分析日及之前没有可确认的公司大事记录；当前快照已略去。）"
            )
        return None

    sources = []
    if snapshot_ok:
        sources.append("同花顺F10 (event.html)")
    if research_source.startswith("东方财富"):
        sources.append("东方财富 RPT_ORG_SURVEY")
    elif research_source.startswith("同花顺") and not snapshot_ok:
        sources.append("同花顺F10 event.html（备用）")
    if not sources:
        sources.append("同花顺F10 (event.html)")
    lines = [
        f"# 公司大事: {code}",
        f"# 数据源: {' + '.join(sources)}",
        f"# 获取时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if asof_notice:
        lines.append(asof_notice)
    lines.append("")

    # 1. 近期重要事件
    if events:
        lines.append(f"## 近期重要事件 ({len(events)} 条)")
        lines.append(f"  {'日期':<12} {'事件描述'}")
        lines.append("  " + "-" * 100)
        for e in events[:20]:
            lines.append(
                f"  {e.get('date','')[:10]:<12} {e.get('description','')[:100]}"
            )
        if len(events) > 20:
            lines.append(f"  ... (共 {len(events)} 条，仅显示前 20 条)")

    # 2. 高管持股变动
    if exec_changes:
        lines.append(f"\n## 高管持股变动 ({len(exec_changes)} 条)")
        lines.append(f"  {'变动日期':<12} {'变动人':<10} {'与高管关系':<16} {'变动数量':<16} {'均价':<8} {'剩余股数':<12} {'变动途径'}")
        lines.append("  " + "-" * 100)
        for c in exec_changes[:30]:
            lines.append(
                f"  {c.get('date','')[:10]:<12} {c.get('person','')[:8]:<10} "
                f"{c.get('relationship','')[:14]:<16} {c.get('change','')[:14]:<16} "
                f"{c.get('price',''):<8} {c.get('remaining','')[:10]:<12} {c.get('method','')}"
            )
        if len(exec_changes) > 30:
            lines.append(f"  ... (共 {len(exec_changes)} 条，仅显示前 30 条)")

    # 3. 股东持股变动
    if shareholder_changes:
        lines.append(f"\n## 股东持股变动 ({len(shareholder_changes)} 条)")
        lines.append(f"  {'公告日期':<12} {'变动股东':<20} {'变动数量':<16} {'均价':<8} {'剩余股份':<12} {'变动期间':<22} {'途径'}")
        lines.append("  " + "-" * 110)
        for c in shareholder_changes[:15]:
            lines.append(
                f"  {c.get('announcement_date','')[:10]:<12} {c.get('shareholder','')[:18]:<20} "
                f"{c.get('change','')[:14]:<16} {c.get('price',''):<8} {c.get('remaining','')[:10]:<12} "
                f"{c.get('period','')[:20]:<22} {c.get('method','')}"
            )
        if len(shareholder_changes) > 15:
            lines.append(f"  ... (共 {len(shareholder_changes)} 条，仅显示前 15 条)")

    # 4. 担保明细
    if guarantees:
        lines.append(f"\n## 担保明细 ({len(guarantees)} 条)")
        for g in guarantees[:10]:
            parts = []
            if g.get("amount"): parts.append(g["amount"])
            if g.get("period"): parts.append(g["period"])
            if g.get("guarantor"): parts.append(g["guarantor"])
            if g.get("type"): parts.append(g["type"])
            if g.get("guaranteed"): parts.append(f"被担保: {g['guaranteed']}")
            lines.append(f"  {' | '.join(parts)}")

    # 5. 违规处理
    if violations:
        lines.append(f"\n## 违规处理 ({len(violations)} 条)")
        for v in violations:
            parts = []
            if v.get("date"): parts.append(v["date"])
            if v.get("fine"): parts.append(v["fine"])
            if v.get("type"): parts.append(v["type"])
            if v.get("handler"): parts.append(v["handler"])
            if v.get("target"): parts.append(v["target"])
            if v.get("reason"): parts.append(v["reason"])
            if v.get("description"): parts.append(v["description"])
            lines.append(f"  {' | '.join(parts)}")

    # 6. 机构调研（优先东财含问答正文；同花顺 event.html 仅作备用）
    if research:
        _render_research_visits(lines, research, research_source, research_note)
    elif research_note:
        lines.append(f"\n## 机构调研\n  （{research_note}）")

    return "\n".join(lines)


def get_company_events(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "analysis date yyyy-mm-dd"],
) -> str:
    """Get company events (重要事件+高管变动+股东变动+担保+违规+机构调研问答)."""
    code = _normalize_ticker(ticker)
    try:
        datetime.strptime(str(curr_date)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return f"[公司大事] curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"

    data = {}
    snapshot_ok = False
    snapshot_error = ""
    try:
        from playwright_service.client import PlaywrightClient
        client = PlaywrightClient()
        result = cached_f10(
            "company_events", code, lambda: client.company_events(code)
        )
        if result and result.get("success"):
            data = result.get("data", {}) or {}
            snapshot_ok = True
        elif result:
            snapshot_error = str(result.get("error") or "")
            if snapshot_error:
                logger.warning(
                    "company_events unavailable for %s: %s",
                    code,
                    snapshot_error[:200],
                )
    except Exception as e:
        snapshot_error = f"{type(e).__name__}: {str(e)[:200]}"
        logger.warning(
            "playwright company_events transport failed for %s: %s",
            code,
            str(e)[:200],
        )

    historical = _is_historical(curr_date)
    em_research = _fetch_institution_research_em(code, curr_date or "")
    research = []
    research_source = ""
    research_note = ""
    if em_research:
        research = em_research
        research_source = "东方财富 RPT_ORG_SURVEY（含问答原文）"
    else:
        if em_research is None:
            research_note = "东方财富机构调研接口不可用，已回退同花顺 F10 机构调研"
        else:
            research_note = "东方财富机构调研接口无记录，已回退同花顺 F10 机构调研"
        ths_research = data.get("research_visits", []) or []
        if historical:
            # 同花顺 event.html 仅给调研日期、没有公告日期；历史分析回退时
            # 一律略去，避免用调研日期冒充公告日期造成前视。
            ths_research = []
            if research_note:
                research_note = (
                    "东方财富机构调研接口不可用或无记录；"
                    "同花顺调研缺少公告日期，历史分析已略去机构调研"
                )
        research = ths_research
        if research:
            research_source = "同花顺F10 event.html（备用）"

    if not snapshot_ok and snapshot_error:
        msg = f"同花顺F10公司大事不可用（{snapshot_error}）"
        research_note = f"{msg}；{research_note}" if research_note else msg

    if not snapshot_ok and not research:
        if snapshot_error:
            return f"[公司大事] {code}: {snapshot_error}"
        return (
            f"[公司大事] {code}: playwright_service 不可用，无法获取公司大事数据。"
            "请确保 playwright_service 已启动。"
        )

    rendered = _render_company_events(
        code,
        curr_date,
        data,
        research,
        research_source,
        research_note,
        snapshot_ok=snapshot_ok,
    )
    if rendered is None:
        return f"[公司大事] {code}: 暂无公司大事数据"
    return rendered


# ---- 10. get_profit_forecast ----


def get_profit_forecast(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "current date — 用于判断是否在复盘历史"] = None,
) -> str:
    """Get consensus EPS forecasts with forward valuation (同花顺 direct HTTP)."""
    code = _normalize_ticker(ticker)

    if _is_historical(curr_date):
        return (
            f"# Consensus EPS Forecast for {code} (A-stock)\n"
            f"# 分析日期: {curr_date}（复盘历史）\n\n"
            "历史分析已略去机构一致预期和前向估值（前向 PE、PEG）：同花顺只提供当前的一致预期，"
            f"没有历史版本，前向估值用的也是此刻的股价，都不能作为 {curr_date} 当天的事实。"
        )

    try:
        df = _ths_eps_forecast(code)

        if df is None or df.empty:
            return f"No analyst coverage found for A-stock '{code}'"

        lines = [
            f"# Consensus EPS Forecast for {code} (A-stock)",
            f"# Source: 同花顺 analyst consensus (direct HTTP)",
            f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]
        eps_by_year = {}
        for _, row in df.iterrows():
            raw_year = str(row.iloc[0]) if len(row) > 0 else ""
            year_match = _re.match(r"^\s*(\d{4})", raw_year)
            if not year_match:
                continue
            year = year_match.group(1)
            count_val = row.iloc[1] if len(row) > 1 else 0
            mean_eps_val = row.iloc[3] if len(row) > 3 else 0
            min_eps_val = row.iloc[2] if len(row) > 2 else "N/A"
            max_eps_val = row.iloc[4] if len(row) > 4 else "N/A"
            try:
                count = int(count_val)
            except (ValueError, TypeError):
                count = 0
            try:
                mean_eps = float(mean_eps_val)
            except (ValueError, TypeError):
                continue
            lines.append(
                f"FY{year}: EPS={mean_eps} (range {min_eps_val}~{max_eps_val}), "
                f"analysts={count}"
            )
            if count < 3:
                lines.append("  Warning: low coverage (<3 analysts)")
            eps_by_year[year] = mean_eps
        if not eps_by_year:
            return f"No analyst coverage found for A-stock '{code}'"

        # Forward valuation
        try:
            tq = _tencent_quote([code])
            if code in tq:
                price = tq[code]["price"]
                pe_ttm = tq[code]["pe_ttm"]
                lines.append(f"\nCurrent: price={price}, PE(TTM)={pe_ttm}")

                years_sorted = sorted(eps_by_year.keys())
                if years_sorted and eps_by_year.get(years_sorted[0], 0) > 0:
                    eps_cur = eps_by_year[years_sorted[0]]
                    fwd_pe = price / eps_cur
                    lines.append(
                        f"Forward PE (FY{years_sorted[0]}): {fwd_pe:.1f}x"
                    )
                    if (
                        len(years_sorted) >= 2
                        and eps_by_year.get(years_sorted[1], 0) > 0
                    ):
                        eps_next = eps_by_year[years_sorted[1]]
                        cagr = eps_next / eps_cur - 1
                        if cagr > 0:
                            peg = fwd_pe / (cagr * 100)
                            lines.append(
                                f"PEG: {peg:.2f} (CAGR={cagr * 100:.0f}%)"
                            )
                            if fwd_pe > 30:
                                digest = math.log(fwd_pe / 30) / math.log(
                                    1 + cagr
                                )
                                lines.append(
                                    f"PE Digestion to 30x: {digest:.1f} years"
                                )
                        else:
                            lines.append(
                                f"EPS declining ({cagr * 100:.0f}%), "
                                f"PEG not applicable"
                            )
        except Exception as e:
            logger.warning("Forward PE calc failed for %s: %s", code, e)

        return "\n".join(lines)

    except Exception as e:
        return f"Error retrieving profit forecast for {code}: {str(e)}"


# ---- 11. get_hot_stocks ----


def get_hot_stocks(
    curr_date: Annotated[str, "Date YYYY-MM-DD, empty string for today"] = "",
) -> str:
    """Get strong stocks with topic attribution from 同花顺 editorial team.

    Returns stocks that hit limit-up with human-curated reason tags
    explaining WHY they surged (e.g. '算力租赁+AI政务').
    """
    import requests

    if not curr_date or curr_date.strip() == "":
        curr_date = datetime.now().strftime("%Y-%m-%d")

    try:
        url = (
            f"http://zx.10jqka.com.cn/event/api/getharden/"
            f"date/{curr_date}/orderby/date/orderway/desc/charset/GBK/"
        )
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "Chrome/117.0.0.0 Safari/537.36"
            )
        }
        r = requests.get(url, headers=headers, timeout=10)
        data = r.json()

        if data.get("errocode", 0) != 0:
            return f"同花顺 API error: {data.get('errormsg', 'unknown')}"

        rows = data.get("data") or []
        if not rows:
            return (
                f"No hot stocks data for {curr_date} "
                f"(may be non-trading day or data not yet available)"
            )

        lines = [
            f"# Hot Stocks with Topic Attribution ({curr_date})",
            f"# Source: 同花顺 editorial (human-curated reason tags)",
            f"# Total: {len(rows)} stocks",
            "",
        ]

        from collections import Counter

        all_tags: list[str] = []

        for row in rows:
            code = row.get("code", "")
            name = row.get("name", "")
            reason = row.get("reason", "")
            zhangfu = row.get("zhangfu")
            huanshou = row.get("huanshou")
            chengjiaoe = row.get("chengjiaoe")
            dde = row.get("ddejingliang")

            # The 2026 API only returns id/name/code/reason/date/market.
            # Do not render placeholders like "+% 换手%" for missing fields.
            metrics_parts = []
            if zhangfu not in (None, ""):
                metrics_parts.append(f"+{zhangfu}%")
            if huanshou not in (None, ""):
                metrics_parts.append(f"换手{huanshou}%")
            if chengjiaoe not in (None, ""):
                metrics_parts.append(f"成交额{chengjiaoe}")
            if dde not in (None, ""):
                metrics_parts.append(f"大单净量{dde}")
            if metrics_parts:
                lines.append(f"{code} {name}: {' '.join(metrics_parts)} | {reason}")
            else:
                lines.append(f"{code} {name} | {reason}")

            if reason:
                tags = [t.strip() for t in str(reason).split("+") if t.strip()]
                all_tags.extend(tags)

        if all_tags:
            cnt = Counter(all_tags)
            lines.append(f"\n## Theme Frequency (top 15)")
            for tag, n in cnt.most_common(15):
                lines.append(f"  {tag}: {n} stocks")

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching hot stocks for {curr_date}: {str(e)}"


# ---- 12. get_northbound_flow ----


def _northbound_cache_path() -> str:
    """Path to local CSV cache for northbound daily close snapshots."""
    from .config import get_data_cache_dir

    cache_dir = str(get_data_cache_dir())
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "northbound_daily.csv")


def _save_northbound_snapshot(date_str: str, hgt: float, sgt: float) -> None:
    """Append today's northbound close to local CSV cache (dedup by date)."""
    import csv

    path = _northbound_cache_path()
    existing: dict[str, tuple[str, str]] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if len(row) >= 3:
                    existing[row[0]] = (row[1], row[2])
    existing[date_str] = (f"{hgt:.2f}", f"{sgt:.2f}")
    sorted_dates = sorted(existing.keys())
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "hgt", "sgt"])
        for d in sorted_dates:
            writer.writerow([d, existing[d][0], existing[d][1]])


def _load_northbound_history(n: int = 20, curr_date=None) -> list[tuple[str, float, float]]:
    """Load last N cached northbound closes on or before curr_date."""
    import csv

    path = _northbound_cache_path()
    if not os.path.exists(path):
        return []
    rows: list[tuple[str, float, float]] = []
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if len(row) >= 3:
                if curr_date and row[0] > str(curr_date)[:10]:
                    continue
                try:
                    rows.append((row[0], float(row[1]), float(row[2])))
                except ValueError:
                    continue
    return rows[-n:]


# 交易所自 2024-08-16 起停止发布北向实时净买入，同花顺 hsgtApi 自 2026-07
# 起仅返回同一份静态占位快照（收盘值整月不变，如 SGT=379.75/HGT=-9.28）。
# 置 True 时跳过实时抓取、只声明数据不可用，不再写缓存；数据源恢复后置 False 即可。
NORTHBOUND_REALTIME_DISABLED = True


def _dedupe_placeholder_rows(
    rows: list[tuple[str, float, float]],
) -> list[tuple[str, float, float]]:
    """剔除连续多日 HGT/SGT 收盘值完全一致的占位行（保留每组首次出现的行）。"""
    cleaned: list[tuple[str, float, float]] = []
    for date, h, s in rows:
        if cleaned and cleaned[-1][1] == h and cleaned[-1][2] == s:
            continue
        cleaned.append((date, h, s))
    return cleaned


def get_northbound_flow(
    curr_date: Annotated[str, "Date YYYY-MM-DD"],
    include_history: Annotated[
        bool, "Include historical daily data (last 20 trading days)"
    ] = False,
) -> str:
    """Get northbound capital flow (沪深股通) from 同花顺 hsgtApi.

    Realtime: minute-level cumulative net buying for HGT(沪股通) + SGT(深股通).
    History: self-cached daily close snapshots (upstream APIs stopped updating
    northbound history since 2024-08).
    NOTE: 实时净买入已于 2026-08 起暂停抓取（上游仅返回占位快照）。
    """
    if NORTHBOUND_REALTIME_DISABLED:
        historical = _is_historical(curr_date)
        if historical:
            lines = [
                f"# Northbound Capital Flow ({curr_date})",
                "# Source: 同花顺 hsgtApi (沪深股通) + local cache",
                "",
                "历史分析已略去实时北向资金：上游仅提供当前快照，不能作为分析日当天的事实。",
            ]
        else:
            lines = [
                f"# Northbound Capital Flow ({curr_date})",
                "# Source: 同花顺 hsgtApi (沪深股通) + local cache",
                "",
                "北向资金净买入已停止发布：交易所自 2024-08-16 起停止公布北向实时净买入，"
                "上游接口仅返回疑似缓存占位快照，实时抓取已暂停，净买入数据不可用。",
                "可参考：南向资金净买入（本工具历史数据）与北向资金成交额合计（get_market_context）。",
            ]
        if include_history:
            history = _dedupe_placeholder_rows(
                _load_northbound_history(20, curr_date=curr_date)
            )
            if history:
                lines.append("\n## Historical Daily Close (local cache, 亿元)")
                lines.append("Date       | HGT(沪股通) | SGT(深股通) | Total")
                for date, h, s in history:
                    lines.append(f"  {date}: HGT={h:.2f} SGT={s:.2f} Total={h + s:.2f}")
                avg_total = sum(h + s for _, h, s in history) / len(history)
                lines.append(
                    f"\n{len(history)}-day avg net flow: {avg_total:.2f}亿"
                )
            else:
                lines.append(
                    "\n## Historical Daily: No cached data on or before the analysis date. "
                    "History accumulates automatically with each call."
                )
        return "\n".join(lines)

    import requests

    hsgt_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "Chrome/117.0.0.0 Safari/537.36"
        ),
        "Host": "data.hexin.cn",
        "Referer": "https://data.hexin.cn/",
    }

    lines = [
        f"# Northbound Capital Flow ({curr_date})",
        "# Source: 同花顺 hsgtApi (沪深股通) + local cache",
        "",
    ]

    hgt_close = 0.0
    sgt_close = 0.0
    got_realtime = False

    try:
        if _is_historical(curr_date):
            lines.append(
                "历史分析已略去实时北向资金：上游仅提供当前快照，不能作为分析日当天的事实。"
            )
        else:
            url_rt = "https://data.hexin.cn/market/hsgtApi/method/dayChart/"
            r = requests.get(url_rt, headers=hsgt_headers, timeout=10)
            d = r.json()

            times = d.get("time", [])
            hgt = d.get("hgt", [])
            sgt = d.get("sgt", [])

            if times:
                lines.append("## Realtime (cumulative net buying, 亿元)")
                n = len(times)
                start_idx = max(0, n - 10)
                for i in range(start_idx, n):
                    t = times[i]
                    h = hgt[i] if i < len(hgt) else "N/A"
                    s = sgt[i] if i < len(sgt) else "N/A"
                    lines.append(f"  {t}: HGT={h} SGT={s}")

                hgt_close = float(hgt[-1]) if hgt else 0
                sgt_close = float(sgt[-1]) if sgt else 0
                total = hgt_close + sgt_close
                lines.append(
                    f"\nClose: HGT(沪股通)={hgt_close:.2f}亿 "
                    f"SGT(深股通)={sgt_close:.2f}亿 "
                    f"Total={total:.2f}亿"
                )
                if total > 0:
                    lines.append("Signal: Net northbound INFLOW (bullish)")
                elif total < 0:
                    lines.append("Signal: Net northbound OUTFLOW (bearish)")
                got_realtime = True
            else:
                lines.append("No realtime data (non-trading hours or holiday)")

            if got_realtime:
                today_str = datetime.now().strftime("%Y-%m-%d")
                _save_northbound_snapshot(today_str, hgt_close, sgt_close)

        if include_history:
            history = _load_northbound_history(20, curr_date=curr_date)
            if history:
                lines.append("\n## Historical Daily Close (local cache, 亿元)")
                lines.append("Date       | HGT(沪股通) | SGT(深股通) | Total")
                for date, h, s in history:
                    lines.append(f"  {date}: HGT={h:.2f} SGT={s:.2f} Total={h + s:.2f}")
                avg_total = sum(h + s for _, h, s in history) / len(history)
                lines.append(
                    f"\n{len(history)}-day avg net flow: {avg_total:.2f}亿"
                )
                if got_realtime:
                    today_total = hgt_close + sgt_close
                    diff = today_total - avg_total
                    lines.append(
                        f"Today vs avg: {'+' if diff >= 0 else ''}{diff:.2f}亿 "
                        f"({'above' if diff >= 0 else 'below'} average)"
                    )
            else:
                lines.append(
                    "\n## Historical Daily: No cached data on or before the analysis date. "
                    "History accumulates automatically with each call."
                )

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching northbound flow: {str(e)}"


# ---------------------------------------------------------------------------
# Baidu PAE (百度股市通) helpers
# ---------------------------------------------------------------------------

_BAIDU_PAE_HEADERS = {
    "Host": "finance.pae.baidu.com",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) "
        "Gecko/20100101 Firefox/110.0"
    ),
    "Accept": "application/vnd.finance-web.v1+json",
    "Origin": "https://gushitong.baidu.com",
    "Referer": "https://gushitong.baidu.com/",
}


# ---- 13. get_concept_blocks ----


def get_concept_blocks(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
) -> str:
    """Get concept/sector/region blocks that a stock belongs to (百度股市通).

    Returns industry classification (申万), concept themes, and region.
    Each block includes current day's change percentage.
    """
    import requests

    code = _normalize_ticker(ticker)

    try:
        url = "https://finance.pae.baidu.com/api/getrelatedblock"
        params = {
            "stock": f'[{{"code":"{code}","market":"ab","type":"stock"}}]',
            "finClientType": "pc",
        }
        r = requests.get(url, params=params, headers=_BAIDU_PAE_HEADERS, timeout=10)
        d = r.json()

        if str(d.get("ResultCode", -1)) != "0":
            return (
                f"Baidu PAE error: ResultCode={d.get('ResultCode')} "
                f"{d.get('ResultMsg', '')}"
            )

        result = d.get("Result", {})
        # 百度风控会回 HTTP 403 + {"ResultCode": 0(整数), "Result": {"code": 403,
        # "isCaptchaEnabled": true, "msg": "hit risk"}}。外层 ResultCode 是**整数** 0，
        # 上面那句 str() 比较放它过关，于是被风控当成"该股没有概念板块"——一个错的事实
        # 喂给模型。这里必须单独识别，把失败如实报出来。
        if isinstance(result, dict) and result.get("code") == 403:
            return (
                f"Baidu PAE 风控拦截（hit risk），{code} 的概念板块本次取不到。"
                "该接口会对 python-requests 的 TLS 指纹做风控（同一时刻 curl 正常），"
                "需 curl_cffi 浏览器指纹伪装才能稳定取数。"
            )
        categories = result.get(code, [])
        if not categories:
            return f"No concept/block data for {code}"

        lines = [
            f"# Concept & Sector Blocks for {code} (A-stock)",
            f"# Source: 百度股市通 (Baidu PAE)",
            f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]

        concept_names: list[str] = []

        for cat in categories:
            cat_name = cat.get("name", "")
            items = cat.get("list", [])
            if not items:
                continue
            lines.append(f"## {cat_name}")
            for item in items:
                name = item.get("name", "")
                ratio = item.get("ratio", "")
                desc = item.get("describe", "")
                suffix = f" ({desc})" if desc else ""
                lines.append(f"  {name}{suffix}: {ratio}")
                if cat_name == "概念":
                    concept_names.append(name)

        if concept_names:
            lines.append(f"\nConcept tags: {' / '.join(concept_names)}")

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching concept blocks for {code}: {str(e)}"


# ---- 14. get_fund_flow ----


def get_fund_flow(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Date YYYY-MM-DD"],
    include_history: Annotated[
        bool, "Include historical daily fund flow (last 20 days)"
    ] = True,
) -> str:
    """Get individual stock fund flow from 东财 push2.

    Realtime: minute-level main/large/medium/small/super order net inflow.
    History: daily net inflow for 20 trading days (push2his).

    V0.2.7: replaced 百度 PAE (fundflow/fundsortlist, offline since 2026-05)
    with 东财 push2 fund flow API.
    """
    code = _normalize_ticker(ticker)
    secid = f"1.{code}" if code.startswith("6") else f"0.{code}"
    lines = [
        f"# Fund Flow for {code} (A-stock)",
        f"# Source: 东财 push2 (Eastmoney)",
        f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]

    historical = _is_historical(curr_date)
    if historical:
        # 分钟级资金流只有"今天"的，复盘历史日期时整段都是未来数据，直接不取。
        lines.append(
            f"（分析日期 {curr_date} 早于今天，已略去实时分钟资金流——"
            f"那是今天的盘中数据，不是 {curr_date} 当天的。）\n"
        )

    try:
        # Realtime minute-level fund flow
        url_rt = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
        params_rt = {
            "secid": secid, "klt": 1,
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
        }
        klines = []
        if not historical:
            r = _em_get(url_rt, params=params_rt, timeout=10)
            d = r.json()
            klines = d.get("data", {}).get("klines", [])

        if klines:
            lines.append(
                "## Realtime Minute Flow "
                "(主力/小单/中单/大单/超大单 净流入, 元)"
            )
            for line in klines[-10:]:
                parts = line.split(",")
                if len(parts) >= 6:
                    lines.append(
                        f"  {parts[0]}: "
                        f"主力={float(parts[1])/1e4:.0f}万 "
                        f"大单={float(parts[4])/1e4:.0f}万 "
                        f"超大单={float(parts[5])/1e4:.0f}万"
                    )

            last_parts = klines[-1].split(",")
            if len(last_parts) >= 2:
                main_net = float(last_parts[1])
                lines.append(
                    f"\nClose: 主力净流入={main_net/1e4:.0f}万元"
                )
                if main_net > 0:
                    lines.append(
                        "Signal: Net main force INFLOW (bullish)"
                    )
                elif main_net < 0:
                    lines.append(
                        "Signal: Net main force OUTFLOW (bearish)"
                    )
        else:
            lines.append(
                "No realtime fund flow (non-trading hours or holiday)"
            )

        # Historical daily fund flow (push2his)
        if include_history:
            url_hist = (
                "https://push2his.eastmoney.com"
                "/api/qt/stock/fflow/daykline/get"
            )
            # 接口返回的是"从今天回溯 lmt 个交易日"，没有 end_date 参数。复盘一个
            # 较早的日期时，若仍只要 20 天，过滤后会**一行不剩**——把"数据不对"
            # 变成"没有数据"，比不过滤更糟。按分析日与今天的间隔把窗口放大到能
            # 覆盖到那一段（上限 500，够回溯约两年）。
            hist_limit = 20
            if historical:
                gap_days = (_market_today() - datetime.strptime(
                    str(curr_date)[:10], "%Y-%m-%d").date()).days
                # 日历日 → 交易日约 ×0.7，再多留 20 天余量
                hist_limit = min(500, 20 + int(gap_days * 0.7) + 20)
            params_hist = {
                "secid": secid, "lmt": hist_limit, "klt": 101,
                "fields1": "f1,f2,f3,f7",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
            }
            rh = _em_get(url_hist, params=params_hist, timeout=10)
            dh = rh.json()
            hist_klines = dh.get("data", {}).get("klines", [])

            # 逐行按分析日截断：接口返回的是"从今天回溯 20 个交易日"，
            # 在历史日期上直接打印等于把未来的资金流喂给模型（未来函数）。
            if historical:
                cutoff = str(curr_date)[:10]
                hist_klines = [
                    k for k in hist_klines if k.split(",")[0][:10] <= cutoff
                ]
                # 窗口是为了"够回溯到分析日"才放大的，过滤完要裁回承诺的 20 个交易日。
                # 不裁的话，复盘 90 天前会返回约 40 行——既改变了请求的趋势窗口，
                # 又把每次情绪工具的返回体撑大一倍。
                hist_klines = hist_klines[-20:]

            if historical and not hist_klines:
                # 说清楚是"这个日期取不到"，而不是让正文里凭空少一段
                lines.append(
                    f"\n## Historical Daily Fund Flow\n"
                    f"（{str(curr_date)[:10]} 及之前的资金流未能取到：该接口只提供"
                    f"从今天回溯的窗口，分析日过早时可能已超出可回溯范围。）"
                )
            elif hist_klines:
                lines.append(
                    f"\n## Historical Daily Fund Flow "
                    f"(last {len(hist_klines)} trading days"
                    + (f", 截至 {str(curr_date)[:10]}" if historical else "")
                    + ")"
                )
                lines.append(
                    "Date | 主力净流入(万) | 大单(万) "
                    "| 中单(万) | 小单(万) | 超大单(万)"
                )
                for line in hist_klines:
                    parts = line.split(",")
                    if len(parts) >= 6:
                        lines.append(
                            f"  {parts[0]} "
                            f"| main={float(parts[1])/1e4:.0f} "
                            f"| large={float(parts[4])/1e4:.0f} "
                            f"| mid={float(parts[3])/1e4:.0f} "
                            f"| small={float(parts[2])/1e4:.0f} "
                            f"| super={float(parts[5])/1e4:.0f}"
                        )

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching fund flow for {code}: {str(e)}"


# ---------------------------------------------------------------------------
# 15. Dragon Tiger Board (龙虎榜)
# ---------------------------------------------------------------------------

def get_dragon_tiger_board(
    ticker: str,
    trade_date: str,
    look_back_days: int = 30,
) -> str:
    """Get dragon-tiger board (龙虎榜) appearances and seat details.

    Args:
        ticker: 6-digit A-share code, e.g. '000858'
        trade_date: YYYY-MM-DD
        look_back_days: how many days back to search (default 30)

    Returns:
        Formatted text with LHB appearances, top buyer/seller seats,
        and institutional activity.
    """
    code = _normalize_ticker(ticker)
    end_dt = datetime.strptime(trade_date, "%Y-%m-%d")
    start_dt = end_dt - pd.Timedelta(days=look_back_days)
    start_date_str = start_dt.strftime("%Y-%m-%d")
    lines = [f"# 龙虎榜数据 | {code} | {trade_date} (近{look_back_days}日)"]

    # 1. 上榜记录 — eastmoney datacenter direct HTTP
    try:
        data = _eastmoney_datacenter(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            filter_str=(
                f"(TRADE_DATE>='{start_date_str}')"
                f"(TRADE_DATE<='{trade_date}')"
                f"(SECURITY_CODE=\"{code}\")"
            ),
            page_size=50,
            sort_columns="TRADE_DATE",
            sort_types="-1",
        )
        if not data:
            lines.append(f"\n近{look_back_days}日未上龙虎榜。")
        else:
            lines.append(f"\n## 上榜记录 ({len(data)} 次)")
            lines.append("日期 | 原因 | 净买入(万) | 换手率")
            for row in data:
                net_buy = round((row.get("BILLBOARD_NET_AMT") or 0) / 10000, 1)
                turnover = round(float(row.get("TURNOVERRATE") or 0), 2)
                lines.append(
                    f"  {str(row.get('TRADE_DATE', ''))[:10]} "
                    f"| {row.get('EXPLANATION', '')} "
                    f"| {net_buy:.0f} "
                    f"| {turnover:.2f}%"
                )
    except Exception as e:
        lines.append(f"龙虎榜列表查询失败: {e}")

    # 2. 最近上榜的买卖席位 — eastmoney datacenter direct HTTP
    try:
        if data:
            latest_date = str(data[0].get("TRADE_DATE", ""))[:10]
            lines.append(f"\n## 最近上榜席位明细 ({latest_date})")

            # 买入席位
            buy_data = _eastmoney_datacenter(
                "RPT_BILLBOARD_DAILYDETAILSBUY",
                filter_str=f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")",
                page_size=10,
                sort_columns="BUY",
                sort_types="-1",
            )
            if buy_data:
                lines.append("\n### 买入席位 TOP5")
                lines.append("营业部 | 买入(万) | 卖出(万) | 净额(万)")
                for row in buy_data[:5]:
                    buy_amt = round((row.get("BUY") or 0) / 10000, 1)
                    sell_amt = round((row.get("SELL") or 0) / 10000, 1)
                    net = round((row.get("NET") or 0) / 10000, 1)
                    lines.append(
                        f"  {row.get('OPERATEDEPT_NAME', '')} "
                        f"| {buy_amt:.0f} | {sell_amt:.0f} | {net:.0f}"
                    )

            # 卖出席位
            sell_data = _eastmoney_datacenter(
                "RPT_BILLBOARD_DAILYDETAILSSELL",
                filter_str=f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")",
                page_size=10,
                sort_columns="SELL",
                sort_types="-1",
            )
            if sell_data:
                lines.append("\n### 卖出席位 TOP5")
                lines.append("营业部 | 买入(万) | 卖出(万) | 净额(万)")
                for row in sell_data[:5]:
                    buy_amt = round((row.get("BUY") or 0) / 10000, 1)
                    sell_amt = round((row.get("SELL") or 0) / 10000, 1)
                    net = round((row.get("NET") or 0) / 10000, 1)
                    lines.append(
                        f"  {row.get('OPERATEDEPT_NAME', '')} "
                        f"| {buy_amt:.0f} | {sell_amt:.0f} | {net:.0f}"
                    )
    except Exception:
        pass

    # 3. 机构动向 — 从买卖席位明细筛选机构专用席位 (OPERATEDEPT_CODE="0")
    try:
        inst_buy = 0.0
        inst_sell = 0.0
        for detail, side in [(buy_data, "buy"), (sell_data, "sell")]:
            for row in (detail or []):
                if str(row.get("OPERATEDEPT_CODE", "")) == "0":
                    if side == "buy":
                        inst_buy += (row.get("BUY") or 0)
                    else:
                        inst_sell += (row.get("SELL") or 0)
        if inst_buy > 0 or inst_sell > 0:
            lines.append("\n## 机构动向")
            lines.append(
                f"  机构买入 {inst_buy/1e4:.0f} 万 "
                f"| 卖出 {inst_sell/1e4:.0f} 万 "
                f"| 净额 {(inst_buy - inst_sell)/1e4:.0f} 万"
            )
    except Exception:
        pass

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 16. Lockup Expiry Calendar (限售解禁日历)
# ---------------------------------------------------------------------------

def get_lockup_expiry(
    ticker: str,
    trade_date: str,
    forward_days: int = 90,
) -> str:
    """Get lockup expiry schedule for a stock.

    Args:
        ticker: 6-digit A-share code
        trade_date: YYYY-MM-DD
        forward_days: how many days forward to check (default 90)

    Returns:
        Formatted text with historical unlock records and upcoming
        expiry calendar with impact metrics.
    """
    code = _normalize_ticker(ticker)
    lines = [f"# 限售解禁日历 | {code} | {trade_date}"]

    # 1. 历史解禁记录 — eastmoney datacenter direct HTTP
    try:
        history_data = _eastmoney_datacenter(
            "RPT_LIFT_STAGE",
            filter_str=f"(SECURITY_CODE=\"{code}\")",
            page_size=15,
            sort_columns="FREE_DATE",
            sort_types="-1",
        )
        def _lockup_type(row):
            return row.get("FREE_SHARES_TYPE") or row.get("LIMITED_STOCK_TYPE") or ""

        def _lockup_shares(row):
            raw = (
                row.get("CURRENT_FREE_SHARES")
                if row.get("CURRENT_FREE_SHARES") is not None
                else row.get("ABLE_FREE_SHARES")
            )
            if raw is None:
                raw = row.get("FREE_SHARES_NUM")
            try:
                return f"{float(raw):,.2f}万股" if raw not in (None, "") else ""
            except (ValueError, TypeError):
                return str(raw or "")

        def _lockup_ratio(row):
            raw = row.get("FREE_RATIO")
            if raw is None:
                raw = row.get("TOTALSHARES_RATIO")
            try:
                value = float(raw)
            except (ValueError, TypeError):
                return str(raw or "")
            # Eastmoney returns ratios as fractions (0.0054 -> 0.54%)
            return f"{value * 100:.2f}%" if abs(value) <= 1 else f"{value:.2f}%"

        if history_data:
            lines.append(f"\n## 个股解禁记录 (共 {len(history_data)} 批)")
            lines.append("解禁时间 | 类型 | 解禁数量 | 占比")
            for row in history_data:
                lines.append(
                    f"  {str(row.get('FREE_DATE', ''))[:10]} "
                    f"| {_lockup_type(row)} "
                    f"| {_lockup_shares(row)} "
                    f"| {_lockup_ratio(row)}"
                )
        else:
            lines.append("\n无历史解禁记录。")
    except Exception as e:
        lines.append(f"个股解禁查询失败: {e}")

    # 2. 未来待解禁 — eastmoney datacenter direct HTTP
    try:
        end_dt = datetime.strptime(trade_date, "%Y-%m-%d") + pd.Timedelta(
            days=forward_days
        )
        end_str = end_dt.strftime("%Y-%m-%d")
        upcoming_data = _eastmoney_datacenter(
            "RPT_LIFT_STAGE",
            filter_str=(
                f"(SECURITY_CODE=\"{code}\")"
                f"(FREE_DATE>='{trade_date}')"
                f"(FREE_DATE<='{end_str}')"
            ),
            page_size=20,
            sort_columns="FREE_DATE",
            sort_types="1",
        )
        if upcoming_data:
            lines.append(f"\n## 未来 {forward_days} 天待解禁")
            for row in upcoming_data:
                lines.append(
                    f"  {str(row.get('FREE_DATE', ''))[:10]} "
                    f"| {_lockup_type(row)} "
                    f"| 数量 {_lockup_shares(row)} "
                    f"| 占比 {_lockup_ratio(row)}"
                )
        else:
            lines.append(f"\n未来 {forward_days} 天无待解禁。")
    except Exception as e:
        lines.append(f"解禁日历查询失败: {e}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 17. Industry Comparison (行业横向对比)
# ---------------------------------------------------------------------------

def get_industry_comparison(
    ticker: str,
    trade_date: str,
    top_n: int = 20,
) -> str:
    """Get industry sector performance comparison.

    Args:
        ticker: 6-digit A-share code
        trade_date: YYYY-MM-DD (reference date shown in report header)
        top_n: number of top/bottom industries to show (default 20)

    Returns:
        Formatted markdown: industry board ranking (top gainers / bottom losers)
        with rank, latest index, change amount, change %, total market cap,
        turnover, up/down stock counts and leading stock, scraped from the
        Eastmoney gridlist#industry_board_2 page via playwright_service.
    """
    code = _normalize_ticker(ticker)
    if _is_historical(trade_date):
        return (
            _snapshot_notice(trade_date, "行业横向对比")
            + "\n（当前行业板块排名、涨跌幅、市值、换手率与涨跌家数快照已略去；"
            "历史分析请使用已截断的财报和当日行业新闻。）"
        )
    lines = [f"# 行业横向对比 | {code} | {trade_date}"]

    # 东财行业板块页面爬取 (playwright_service, 直连 HTTP 被封)
    try:
        from playwright_service.client import PlaywrightClient
        client = PlaywrightClient()
        result = client.industry_board(top_n)
        if not result.get("success"):
            lines.append(f"行业对比查询失败: {result.get('error', '')}")
        else:
            top = result.get("top", [])
            bottom = result.get("bottom", [])
            total = result.get("total_industries", 0)
            if top or bottom:
                lines.append(
                    f"\n## 全行业表现 (东财 {total} 个行业, 官方板块指数口径, 按涨跌幅降序)"
                )
                lines.append("排名 | 行业 | 最新价 | 涨跌额 | 涨跌幅 | 总市值 | 换手率 | 上涨 | 下跌 | 领涨股")

                def _fmt(v, plus=False, suffix=""):
                    if v is None:
                        return "--"
                    try:
                        f = f"{float(v):+.2f}" if plus else f"{float(v):.2f}"
                    except (ValueError, TypeError):
                        return "--"
                    return f + suffix

                def _render_section(title, items):
                    lines.append(title)
                    for item in items:
                        leader = item.get("leader_name", "")
                        lchg = item.get("leader_chg")
                        if lchg is not None:
                            leader += f" {lchg:+.2f}%"
                        lines.append(
                            f"  {item.get('rank') or '?'} {item.get('name', '')} "
                            f"| {_fmt(item.get('price'))} "
                            f"| {_fmt(item.get('change'), plus=True)} "
                            f"| {_fmt(item.get('chg'), plus=True, suffix='%')} "
                            f"| {item.get('mktcap', '')} "
                            f"| {_fmt(item.get('turnover'), suffix='%')} "
                            f"| {item.get('up', 0)} | {item.get('down', 0)} "
                            f"| {leader}"
                        )

                _render_section("### 涨幅居前:", top)
                _render_section("### 跌幅居前:", bottom)
            else:
                lines.append("行业数据获取为空。")
    except Exception as e:
        lines.append(f"行业对比查询失败: {e}")

    return "\n".join(lines)


def get_astock_chip_distribution(
    ticker: str,
    curr_date: str = None,
) -> str:
    """Get chip distribution (筹码分布) for an A-stock.

    通达信口径（经 fengwo 通达信DLL + 东财官方 15 只股票交叉验证）:
    ~350 根前复权(fqt=1)日K + 自归一三角分布(峰值 (H+L)/2) + 衰减系数 1.0。
    平均误差 vs 官方: 获利 1.35pt / 90% 0.42pt / 70% 0.61pt / 成本 2.45%。

    curr_date: 分析日期 yyyy-mm-dd。历史复盘时只使用该日及之前的前复权K线，
    不把分析日之后的筹码分布喂给模型。
    """
    code = _normalize_ticker(ticker)
    lines = [f"# 筹码分布 | {code}"]
    if curr_date:
        try:
            datetime.strptime(str(curr_date)[:10], "%Y-%m-%d")
        except (ValueError, TypeError):
            return f"[筹码分布] {code}: curr_date 格式错误: {curr_date!r}，应为 yyyy-mm-dd"
        lines.append(f"# 分析日: {str(curr_date)[:10]} | 仅使用该日及之前的前复权K线")

    try:
        # 数据源: playwright_service 浏览器通道（规避东财 push2his 直连风控；
        # 服务端通过浏览器上下文重取 lmt=350、fqt=1 前复权历史——官方口径）。
        # records 含 date/open/close/high/low/volume/turnover，与 _compute_cyq 所需字段一致。
        # 350根需要 页面加载(≤15s)+浏览器重取(≤30s)，共享单例客户端默认30s超时会间歇性
        # TimeoutError，这里用独立长超时客户端。
        from playwright_service.client import PlaywrightClient
        client = PlaywrightClient(timeout=90)
        fetch_count = _CYQ_KLINE_COUNT
        if curr_date:
            try:
                cutoff = datetime.strptime(str(curr_date)[:10], "%Y-%m-%d").date()
                gap = (datetime.now().date() - cutoff).days
                if gap > 0:
                    fetch_count = max(
                        _CYQ_KLINE_COUNT,
                        min(5000, _CYQ_KLINE_COUNT + int(gap * 0.75) + 30),
                    )
            except (ValueError, TypeError):
                pass
        res = client.stock_kline_full(code, fetch_count, fqt=1)
        if not res.get("success"):
            return f"[筹码分布] {code}: {res.get('error', '')}"
        klines = res.get("data", []) or []
        if curr_date:
            cutoff_str = str(curr_date)[:10]
            klines = [
                k for k in klines
                if str(k.get("date", ""))[:10] <= cutoff_str
            ][-_CYQ_KLINE_COUNT:]
        if len(klines) < 10:
            return (
                f"[筹码分布] {code}: 分析日 {str(curr_date)[:10] if curr_date else ''}"
                f" 及之前 K线数据不足({len(klines)}根)"
            )

        cyq = _compute_cyq(klines)
        if not cyq:
            return f"[筹码分布] {code}: 筹码计算失败"

        current_price = cyq["current_price"]
        profit_ratio = cyq["profit_ratio"]
        avg_cost = cyq["avg_cost"]
        c90 = cyq["concentration_90"]
        c70 = cyq["concentration_70"]

        lines.append(f"# 数据源: 东财行情(playwright, {len(klines)}根, 前复权) + 通达信CYQ算法")
        lines.append("")

        # Chip health assessment
        if profit_ratio >= 0.9:
            health = "警惕（获利盘极高，抛压风险大）"
        elif c90 < 0.15 and 0.3 <= profit_ratio < 0.9:
            health = "健康（筹码集中且获利比例适中）"
        elif c90 >= 0.30:
            health = "警惕（筹码分散，主力控盘弱）"
        else:
            health = "一般"

        lines.append(f"当前价: {current_price}")
        lines.append(f"获利比例: {profit_ratio:.1%}")
        lines.append(f"平均成本: {avg_cost}")
        lines.append(f"90%成本区间: {cyq['cost_90_low']} ~ {cyq['cost_90_high']}")
        lines.append(f"90%集中度: {c90:.2%} {'(集中)' if c90 < 0.15 else '(分散)' if c90 > 0.30 else '(适中)'}")
        lines.append(f"70%成本区间: {cyq['cost_70_low']} ~ {cyq['cost_70_high']}")
        lines.append(f"70%集中度: {c70:.2%}")
        lines.append(f"筹码健康度: {health}")
        lines.append("")

        # Position relative to cost
        if current_price > avg_cost * 1.1:
            lines.append(f"当前价高于平均成本 {(current_price/avg_cost-1)*100:.1f}%，获利盘较多")
        elif current_price < avg_cost * 0.9:
            lines.append(f"当前价低于平均成本 {(1-current_price/avg_cost)*100:.1f}%，套牢盘较多")
        else:
            lines.append("当前价接近平均成本，筹码在成本附近")

        return "\n".join(lines)
    except Exception as e:
        return f"[筹码分布] {code}: 获取异常: {type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# 19. Limit Up Pool / Consecutive Boards (涨停池/连板梯队)
# ---------------------------------------------------------------------------

def get_astock_limit_up_pool(
    curr_date: str = "",
    n: int = 20,
) -> str:
    """Get limit-up pool with consecutive board ladder (涨停池/连板梯队).

    Direct HTTP to Eastmoney push2ex getTopicZTPool.

    Args:
        curr_date: YYYY-MM-DD format, empty for today
        n: number of top stocks to return (sorted by consecutive boards desc)
    Returns:
        Formatted text with limit-up pool and board ladder analysis
    """
    if not curr_date:
        curr_date = datetime.now().strftime("%Y-%m-%d")
    date_compact = curr_date.replace("-", "")

    lines = [f"# 涨停池/连板梯队 | {curr_date}"]

    try:
        url = "https://push2ex.eastmoney.com/getTopicZTPool"
        params = {
            "ut": "7eea3edcaed734bea9cbfc24409ed989",
            "dpt": "wz.ztzt",
            "Pageindex": "0",
            "pagesize": "10000",
            "sort": "fbt:asc",
            "date": date_compact,
        }

        def _fetch_pool() -> list[dict]:
            r = _em_get(url, params=params, timeout=15)
            return (r.json().get("data") or {}).get("pool") or []

        def _pool_quality(items: list[dict]) -> tuple[int, int]:
            seen: set[tuple[object, str]] = set()
            duplicates = 0
            for item in items:
                key = (
                    item.get("m"),
                    str(item.get("c") or item.get("code") or "").strip(),
                )
                if key in seen:
                    duplicates += 1
                else:
                    seen.add(key)
            return len(seen), duplicates

        pool: list[dict] = []
        best_pool: list[dict] = []
        best_unique = -1
        best_duplicates = 0
        integrity_partial = False
        max_attempts = 3  # initial request + up to 2 retries
        attempts = 0
        while attempts < max_attempts:
            attempts += 1
            try:
                candidate = _fetch_pool()
            except Exception as exc:
                if attempts == 1:
                    raise
                logger.warning(
                    "涨停池接口第 %d 次重试失败: %s: %s",
                    attempts,
                    type(exc).__name__,
                    exc,
                )
                continue
            unique_count, duplicate_count = _pool_quality(candidate)
            if unique_count > best_unique or (
                unique_count == best_unique
                and duplicate_count < best_duplicates
            ):
                best_pool = candidate
                best_unique = unique_count
                best_duplicates = duplicate_count
            if duplicate_count == 0:
                pool = candidate
                integrity_partial = False
                break
            # The historical push2ex endpoint occasionally returns a
            # corrupted page with duplicate codes and missing entries.
            # Retry up to two times and keep the most complete response.
            logger.warning(
                "涨停池接口返回重复页（第 %d/%d 次请求，唯一 %d 条，重复 %d 条）",
                attempts,
                max_attempts,
                unique_count,
                duplicate_count,
            )
            pool = best_pool
        else:
            pool = best_pool
            integrity_partial = best_duplicates > 0

        if not pool:
            lines.append("当日无涨停股或数据未更新")
            return "\n".join(lines)

        # Parse and sort by consecutive boards desc, first limit time asc.
        # Push2ex can keep a suspended/delisted row with zdp=-100, fbt=0 and
        # fund=0 in the historical pool (e.g. 603360 on 2026-12-22).  Such a
        # row is not a real limit-up and would corrupt the count/ladder and
        # trigger a bogus missing "封板资金" task, so drop it.  Also dedupe by
        # market+code because the endpoint can repeat rows.
        stocks = []
        skipped = 0
        seen_codes: set[tuple[object, str]] = set()
        for item in pool:
            # Eastmoney returns short keys (c/n/p/hybk); keep long-key
            # fallbacks for older captures and tests.
            code = str(item.get("c") or item.get("code", "") or "").strip()
            try:
                change_value = float(item.get("zdp") or 0)
            except (TypeError, ValueError):
                change_value = 0.0
            try:
                first_time = int(item.get("fbt") or 0)
            except (TypeError, ValueError):
                first_time = 0
            key = (item.get("m"), code)
            if not code or key in seen_codes or change_value <= 0 or first_time <= 0:
                skipped += 1
                continue
            seen_codes.add(key)
            stocks.append({
                "code": code,
                "name": item.get("n") or item.get("name", ""),
                "price": round(
                    float(item.get("p") or item.get("price") or 0) / 1000, 2
                ),
                "change_pct": item.get("zdp", 0),
                "amount": item.get("amount", 0),
                "turnover": item.get("hs", 0),
                "consecutive_boards": item.get("lbc", 0),
                "first_limit_time": str(first_time).zfill(6),
                "last_limit_time": str(item.get("lbt", "")).zfill(6),
                "seal_amount": item.get("fund", 0) or 0,
                "break_count": item.get("zbc", 0) or 0,
                "industry": item.get("hybk") or item.get("hy", ""),
            })

        if not stocks:
            lines.append("当日无涨停股或数据未更新")
            return "\n".join(lines)

        stocks.sort(key=lambda x: (-x["consecutive_boards"], x["first_limit_time"]))
        top = stocks[:n]

        lines.append(f"# 数据源: 东财push2ex | 共 {len(stocks)} 只涨停")
        if skipped:
            lines.append(f"# 已剔除 {skipped} 条停牌/异常/重复记录")
        if integrity_partial:
            lines.append("# source_status: partial")
            lines.append(
                f"# 数据完整性警告: 涨停池接口连续返回重复/缺行异常页"
                f"（已尝试 {attempts} 次，去重后 {len(stocks)} 只，结果可能不完整）"
            )
        lines.append("")

        # Board ladder summary
        board_counts = {}
        for s in stocks:
            bc = s["consecutive_boards"]
            board_counts[bc] = board_counts.get(bc, 0) + 1
        ladder_parts = []
        for bc in sorted(board_counts.keys(), reverse=True):
            suffix = "板" if bc == 1 else "连板"
            ladder_parts.append(f"{bc}{suffix}({board_counts[bc]}只)")
        lines.append(f"连板梯队: {' > '.join(ladder_parts)}")
        lines.append("")

        # Top stocks table
        lines.append(f"{'代码':<8} {'名称':<8} {'连板':>4} {'涨幅':>8} {'现价':>8} {'封板资金':>12} {'炸板':>4} {'行业':<8} {'首封时间':<8}")
        lines.append("-" * 80)
        for s in top:
            seal_str = f"{s['seal_amount']/1e8:.2f}亿" if s["seal_amount"] > 0 else "N/A"
            fbt = s["first_limit_time"]
            fbt_str = f"{fbt[:2]}:{fbt[2:4]}:{fbt[4:]}" if len(fbt) >= 6 else fbt
            lines.append(
                f"{s['code']:<8} {s['name']:<8} {s['consecutive_boards']:>4} "
                f"{s['change_pct']:>+7.1f}% {s['price']:>8.2f} {seal_str:>12} "
                f"{s['break_count']:>4} {s['industry']:<8} {fbt_str:<8}"
            )

        return "\n".join(lines)
    except Exception as e:
        return f"[涨停池] 获取异常: {type(e).__name__}: {e}"
