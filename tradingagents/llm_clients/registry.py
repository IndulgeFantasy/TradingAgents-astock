"""One registry for provider names, endpoints, credentials and adapter kind."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal, Optional

ProviderKind = Literal[
    "openai_compatible",
    "anthropic",
    "google",
    "azure",
    "claude_agent_sdk",
]


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    kind: ProviderKind
    env_key: Optional[str] = None
    default_base_url: Optional[str] = None
    # A conservative, documented window.  None means "ask the provider or use
    # the caller's fallback"; do not invent a number for an unknown model.
    default_context_window: Optional[int] = None


PROVIDER_SPECS: dict[str, ProviderSpec] = {
    "openai": ProviderSpec("openai", "openai_compatible", "OPENAI_API_KEY"),
    "anthropic": ProviderSpec("anthropic", "anthropic", "ANTHROPIC_API_KEY"),
    "google": ProviderSpec("google", "google", "GOOGLE_API_KEY"),
    "azure": ProviderSpec("azure", "azure", "AZURE_OPENAI_API_KEY"),
    "claude_agent_sdk": ProviderSpec("claude_agent_sdk", "claude_agent_sdk"),
    "xai": ProviderSpec(
        "xai", "openai_compatible", "XAI_API_KEY", "https://api.x.ai/v1"
    ),
    "deepseek": ProviderSpec(
        "deepseek", "openai_compatible", "DEEPSEEK_API_KEY", "https://api.deepseek.com"
    ),
    "qwen": ProviderSpec(
        "qwen",
        "openai_compatible",
        "DASHSCOPE_API_KEY",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    ),
    "glm": ProviderSpec(
        "glm",
        "openai_compatible",
        "ZHIPU_API_KEY",
        "https://open.bigmodel.cn/api/paas/v4/",
    ),
    "openrouter": ProviderSpec(
        "openrouter",
        "openai_compatible",
        "OPENROUTER_API_KEY",
        "https://openrouter.ai/api/v1",
    ),
    "minimax": ProviderSpec(
        "minimax", "openai_compatible", "MINIMAX_API_KEY", "https://api.minimax.chat/v1"
    ),
    "volcengine": ProviderSpec(
        "volcengine",
        "openai_compatible",
        "VOLCENGINE_API_KEY",
        "https://ark.cn-beijing.volces.com/api/coding/v3",
    ),
    "opencodego": ProviderSpec(
        "opencodego",
        "openai_compatible",
        "OPENCODEGO_API_KEY",
        "https://opencode.ai/zen/go/v1",
    ),
    "commandcode": ProviderSpec(
        "commandcode",
        "openai_compatible",
        "COMMANDCODE_API_KEY",
        "https://api.commandcode.ai/provider/v1",
    ),
    "ollama": ProviderSpec(
        "ollama", "openai_compatible", None, "http://localhost:11434/v1"
    ),
    "openai_compatible": ProviderSpec("openai_compatible", "openai_compatible"),
}

OPENAI_COMPATIBLE_PROVIDERS: tuple[str, ...] = tuple(
    name for name, spec in PROVIDER_SPECS.items() if spec.kind == "openai_compatible"
)
PROVIDER_NAMES: tuple[str, ...] = tuple(PROVIDER_SPECS)


# Only values stated by the shared model catalog (a label such as "1M
# context") or otherwise unambiguous.  Unknown models stay None.
_MODEL_CONTEXT_WINDOWS: dict[tuple[str, str], int] = {
    ("openai", "gpt-5.4"): 1_000_000,
    ("openai", "gpt-4.1"): 1_000_000,
    ("xai", "grok-4-1-fast-non-reasoning"): 2_000_000,
    ("xai", "grok-4-1-fast-reasoning"): 2_000_000,
    ("xai", "grok-4-fast-non-reasoning"): 2_000_000,
    ("xai", "grok-4-fast-reasoning"): 2_000_000,
    ("volcengine", "glm-5.2"): 1_000_000,
    ("volcengine", "deepseek-v4-flash"): 1_000_000,
    ("volcengine", "deepseek-v4-pro"): 1_000_000,
    ("volcengine", "doubao-seed-2.0-lite"): 256_000,
    ("volcengine", "doubao-seed-2.0-pro"): 256_000,
    ("opencodego", "minimax-m3"): 512_000,
    ("opencodego", "deepseek-v4-flash"): 128_000,
    ("opencodego", "deepseek-v4.1-flash"): 128_000,
    ("opencodego", "deepseek-v4-pro"): 128_000,
    ("commandcode", "deepseek/deepseek-v4-flash"): 128_000,
    ("anthropic", "claude-sonnet-4-6"): 200_000,
    ("anthropic", "claude-opus-4-6"): 200_000,
    ("deepseek", "deepseek-v4-flash"): 128_000,
    ("deepseek", "deepseek-v4.1-flash"): 128_000,
    ("deepseek", "deepseek-v4-pro"): 128_000,
    ("deepseek", "deepseek-reasoner"): 128_000,
}


def get_provider_spec(provider: str) -> ProviderSpec:
    name = str(provider).strip().lower()
    try:
        return PROVIDER_SPECS[name]
    except KeyError as exc:
        raise ValueError(f"Unsupported LLM provider: {provider}") from exc


def context_window_for_model(
    provider: str,
    model: str,
    *,
    fallback: Optional[int] = None,
) -> Optional[int]:
    """Resolve a context window without pretending an unknown model has one."""
    override = os.environ.get("TRADINGAGENTS_CONTEXT_WINDOW", "").strip()
    if override:
        try:
            value = int(override)
        except ValueError:
            value = 0
        if value > 0:
            return value
    name = str(provider).strip().lower()
    model_name = str(model).strip()
    exact = _MODEL_CONTEXT_WINDOWS.get((name, model_name))
    if exact is not None:
        return exact
    spec = PROVIDER_SPECS.get(name)
    if spec and spec.default_context_window:
        return spec.default_context_window
    return fallback


def model_context_window(model: str) -> Optional[int]:
    """Return the smallest documented window for a model ID across providers.

    Used by callback handlers that only receive the model name (and not the
    provider), so implausible usage can still be rejected.
    """
    name = str(model or "").strip().lower()
    if not name:
        return None
    values = {
        value
        for (_, documented_model), value in _MODEL_CONTEXT_WINDOWS.items()
        if documented_model.lower() == name
    }
    return min(values) if values else None
