"""WxPusher HTTP client and environment configuration.

Configuration is read from environment variables / ``.env`` only; the app token
is never written to session archives, queue state, plans, or logs.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping

import requests

logger = logging.getLogger(__name__)

DEFAULT_WXPUSHER_ENDPOINT = "https://wxpusher.zjiecode.com/api/send/message"
_VALID_CONTENT_TYPES = {1, 2, 3}
_VALID_PUSH_EVENTS = {"success", "error", "cancelled"}


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n"}:
        return False
    return default


def _split_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    return [
        item.strip()
        for item in re.split(r"[\s,;，；]+", str(raw))
        if item.strip()
    ]


def _parse_content_type(raw: Any) -> int:
    text = str(raw or "").strip().lower()
    if text in {"markdown", "md", "3"}:
        return 3
    if text in {"html", "2"}:
        return 2
    if text in {"text", "plain", "1"}:
        return 1
    try:
        value = int(text)
        if value in _VALID_CONTENT_TYPES:
            return value
    except (TypeError, ValueError):
        pass
    return 3


def _parse_push_on(raw: Any) -> frozenset[str]:
    values = {item.lower() for item in _split_list(raw)}
    if not values:
        return frozenset({"success"})
    if "all" in values:
        return frozenset(_VALID_PUSH_EVENTS)
    selected = values & _VALID_PUSH_EVENTS
    return frozenset(selected or {"success"})


@dataclass(frozen=True)
class WxPusherConfig:
    enabled: bool
    app_token: str
    uids: tuple[str, ...]
    topic_ids: tuple[int, ...]
    content_type: int = 3
    timeout: float = 8.0
    push_on: frozenset[str] = frozenset({"success"})
    batch_summary: bool = True
    public_url: str = ""
    endpoint: str = DEFAULT_WXPUSHER_ENDPOINT
    retries: int = 0

    @property
    def configured(self) -> bool:
        return bool(
            self.enabled
            and self.app_token
            and (self.uids or self.topic_ids)
        )

    def status_dict(self) -> dict[str, Any]:
        """Safe status (never includes app_token or raw UIDs)."""
        return {
            "configured": self.configured,
            "enabled": self.enabled,
            "has_app_token": bool(self.app_token),
            "uid_count": len(self.uids),
            "topic_id_count": len(self.topic_ids),
            "content_type": self.content_type,
            "timeout": self.timeout,
            "push_on": sorted(self.push_on),
            "batch_summary": self.batch_summary,
            "public_url": self.public_url,
            "endpoint": self.endpoint,
            "retries": self.retries,
        }

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WxPusherConfig":
        source = os.environ if env is None else env
        token = str(source.get("WXPUSHER_APP_TOKEN") or "").strip()
        uids = tuple(dict.fromkeys(_split_list(source.get("WXPUSHER_UIDS"))))
        topic_ids: list[int] = []
        for raw in _split_list(source.get("WXPUSHER_TOPIC_IDS")):
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > 0 and value not in topic_ids:
                topic_ids.append(value)
        has_targets = bool(uids or topic_ids)
        enabled_raw = source.get("WXPUSHER_ENABLED")
        if enabled_raw is None or str(enabled_raw).strip() == "":
            enabled = bool(token and has_targets)
        else:
            enabled = _parse_bool(enabled_raw, False)
        try:
            timeout = float(source.get("WXPUSHER_TIMEOUT") or 8.0)
        except (TypeError, ValueError):
            timeout = 8.0
        timeout = max(0.5, min(timeout, 60.0))
        try:
            retries = max(0, min(2, int(source.get("WXPUSHER_RETRIES") or 0)))
        except (TypeError, ValueError):
            retries = 0
        endpoint = str(
            source.get("WXPUSHER_API_URL") or DEFAULT_WXPUSHER_ENDPOINT
        ).strip()
        return cls(
            enabled=enabled,
            app_token=token,
            uids=uids,
            topic_ids=tuple(topic_ids),
            content_type=_parse_content_type(source.get("WXPUSHER_CONTENT_TYPE")),
            timeout=timeout,
            push_on=_parse_push_on(source.get("WXPUSHER_PUSH_ON")),
            batch_summary=_parse_bool(
                source.get("WXPUSHER_BATCH_SUMMARY"), True
            ),
            public_url=str(source.get("WXPUSHER_PUBLIC_URL") or "").strip(),
            endpoint=endpoint or DEFAULT_WXPUSHER_ENDPOINT,
            retries=retries,
        )


def load_config(env: Mapping[str, str] | None = None) -> WxPusherConfig:
    return WxPusherConfig.from_env(env)


class WxPusherClient:
    def __init__(self, config: WxPusherConfig | None = None):
        self.config = config or load_config()

    @property
    def configured(self) -> bool:
        return self.config.configured

    def send(self, content: str, summary: str = "", url: str = "") -> bool:
        cfg = self.config
        if not cfg.configured:
            return False
        text = str(content or "").strip()
        if not text:
            return False
        payload: dict[str, Any] = {
            "appToken": cfg.app_token,
            "content": text,
            "summary": str(summary or "")[:100],
            "contentType": cfg.content_type,
        }
        if cfg.uids:
            payload["uids"] = list(cfg.uids)
        if cfg.topic_ids:
            payload["topicIds"] = list(cfg.topic_ids)
        if url:
            payload["url"] = url
        attempts = 1 + max(0, int(cfg.retries))
        for attempt in range(attempts):
            try:
                response = requests.post(
                    cfg.endpoint,
                    json=payload,
                    timeout=cfg.timeout,
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    logger.warning("WxPusher 返回格式异常")
                    return False
                if data.get("success") is True or data.get("code") == 1000:
                    logger.info(
                        "WxPusher 推送成功: summary=%s", str(summary or "")[:80]
                    )
                    return True
                logger.warning(
                    "WxPusher 推送失败: code=%s msg=%s",
                    data.get("code"),
                    str(data.get("msg") or "")[:200],
                )
                return False
            except Exception as exc:
                logger.warning(
                    "WxPusher 推送异常(%d/%d): %s: %s",
                    attempt + 1,
                    attempts,
                    type(exc).__name__,
                    str(exc)[:200],
                )
                if attempt < attempts - 1:
                    time.sleep(0.5 * (attempt + 1))
        return False


def config_status(config: WxPusherConfig | None = None) -> dict[str, Any]:
    return (config or load_config()).status_dict()


def send_test_message(config: WxPusherConfig | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    if not cfg.configured:
        return {
            "sent": False,
            "configured": False,
            "error": "WxPusher 未配置完整：需要 WXPUSHER_APP_TOKEN 以及 WXPUSHER_UIDS 或 WXPUSHER_TOPIC_IDS",
        }
    client = WxPusherClient(cfg)
    ok = client.send(
        "## TradingAgents 推送测试\n\nWxPusher 推送通道连接正常。",
        "TradingAgents 推送测试",
    )
    return {
        "sent": bool(ok),
        "configured": True,
        "error": "" if ok else "WxPusher 请求失败，请查看日志",
    }


__all__ = [
    "DEFAULT_WXPUSHER_ENDPOINT",
    "WxPusherClient",
    "WxPusherConfig",
    "config_status",
    "load_config",
    "send_test_message",
]
