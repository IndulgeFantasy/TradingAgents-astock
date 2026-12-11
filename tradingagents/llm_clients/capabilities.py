"""Declarative capabilities for OpenAI-compatible model adapters.

Different OpenAI-compatible providers do not expose an identical API.  In
particular, some reasoning models accept a ``tools`` array but reject the
``tool_choice`` value emitted by LangChain's structured-output binding.  Keep
those quirks in a small, immutable table so the client adapter does not grow
model-name conditionals every time a provider adds a model variant.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional


StructuredMethod = Literal[
    "function_calling",
    "json_mode",
    "json_schema",
    "none",
]


@dataclass(frozen=True)
class ModelCapabilities:
    """API features relevant to structured agent output."""

    supports_tool_choice: bool
    supports_json_mode: bool
    supports_json_schema: bool
    preferred_structured_method: StructuredMethod
    requires_reasoning_content_roundtrip: bool = False
    supports_reasoning_split: bool = False
    default_max_tokens: Optional[int] = None
    # Provider-neutral metadata.  Context windows live in registry.py so there
    # is one place to correct a number; these flags describe behaviour.
    supports_streaming: bool = True
    supports_reasoning: bool = False
    supports_replay: bool = False
    supports_parallel_tool_calls: bool = True
    supports_structured_output: bool = True


# DeepSeek V4 thinking 系的默认输出预算（reasoning + content 共用）。
#
# 8192 是“各家 Anthropic 兼容端点普遍支持的档位”（anthropic_client.py
# _THIRD_PARTY_DEFAULT_MAX_TOKENS = 8192，缘起 #91 “报告写到一半结束”）。
# 但 V4 的 reasoning + 完整报告在 8192 下仍会截断，日志里已出现
# finish_reason=length；现在默认放宽到 32768（V4.1 的模型上限是 384k 输出，
# opencode-go 已启用流式，可缓解约 3 分钟 idle timeout，#1204）。仍仅作用于
# **经明确识别的 V4 模型**，不是所有 provider 的全局上限；其他模型继续用
# 各自 capability/provider 默认，避免把 32k 强加给只支持 8k 的模型。
_DEEPSEEK_V4_DEFAULT_MAX_TOKENS = 32768

_DEEPSEEK_THINKING = ModelCapabilities(
    supports_tool_choice=False,
    supports_json_mode=True,
    supports_json_schema=False,
    preferred_structured_method="function_calling",
    requires_reasoning_content_roundtrip=True,
    default_max_tokens=_DEEPSEEK_V4_DEFAULT_MAX_TOKENS,
    supports_reasoning=True,
    supports_replay=True,
)

_DEEPSEEK_CHAT = ModelCapabilities(
    supports_tool_choice=True,
    supports_json_mode=True,
    supports_json_schema=False,
    preferred_structured_method="function_calling",
)

_MINIMAX_THINKING = ModelCapabilities(
    supports_tool_choice=True,
    supports_json_mode=False,
    supports_json_schema=False,
    preferred_structured_method="function_calling",
    supports_reasoning_split=True,
    supports_reasoning=True,
)

_DEFAULT = ModelCapabilities(
    supports_tool_choice=True,
    supports_json_mode=True,
    supports_json_schema=True,
    preferred_structured_method="function_calling",
)


_BY_ID: dict[str, ModelCapabilities] = {
    "deepseek-chat": _DEEPSEEK_CHAT,
    "deepseek-reasoner": _DEEPSEEK_THINKING,
    "deepseek-v4-flash": _DEEPSEEK_THINKING,
    "deepseek-v4.1-flash": _DEEPSEEK_THINKING,
    "deepseek-v4-pro": _DEEPSEEK_THINKING,
    "MiniMax-M2": _MINIMAX_THINKING,
    "MiniMax-M2.1": _MINIMAX_THINKING,
    "MiniMax-M2.1-highspeed": _MINIMAX_THINKING,
    "MiniMax-M2.5": _MINIMAX_THINKING,
    "MiniMax-M2.5-highspeed": _MINIMAX_THINKING,
    "MiniMax-M2.7": _MINIMAX_THINKING,
    "MiniMax-M2.7-highspeed": _MINIMAX_THINKING,
}

_BY_PATTERN: list[tuple[re.Pattern[str], ModelCapabilities]] = [
    # 只匹配已实测的 V4 家族。`^deepseek-v\d` 会连 deepseek-v3* 和未来所有版本一起
    # 吃掉，把「不接受 tool_choice」这个**只在 V4/reasoner 上验证过**的结论强加给
    # 未验证的型号——结构化输出会从强制 schema 工具调用降级为可选调用，反而更容易
    # 退回自由文本。与下方 MiniMax 同一把尺子：新家族实测过再加。
    (re.compile(r"^deepseek-v4(?:$|[.-])"), _DEEPSEEK_THINKING),
    (re.compile(r"^deepseek-reasoner"), _DEEPSEEK_THINKING),
    # 网关类 provider（如 CommandCode）用带厂商前缀的模型 ID（deepseek/...），
    # 匹配到同一套 V4 行为：thinking 往返 + 不接受 tool_choice。
    (re.compile(r"^deepseek/"), _DEEPSEEK_THINKING),
    # ``reasoning_split`` is an M2.x capability; do not assume it for a
    # future MiniMax family (for example M3) until that API is verified.
    (re.compile(r"^MiniMax-M2(?:$|[.-])"), _MINIMAX_THINKING),
]


def get_capabilities(model_name: str) -> ModelCapabilities:
    """Resolve exact model IDs first, then forward-compatible patterns."""
    if model_name in _BY_ID:
        return _BY_ID[model_name]
    for pattern, capabilities in _BY_PATTERN:
        if pattern.match(model_name):
            return capabilities
    return _DEFAULT
