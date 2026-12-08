"""Reasoning and provider-replay metadata.

Reasoning is provider-specific: DeepSeek returns ``reasoning_content`` that
must be echoed back, Anthropic returns signed thinking blocks, Gemini returns
thought parts.  This module keeps the *text* and an opaque copy of those
blocks for diagnostics and replay-scope checks; it does not rewrite outgoing
provider payloads (each adapter remains responsible for that).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

_REASONING_TYPES = {"reasoning", "thinking", "thought", "reasoning_content"}


def _block_text(block: dict[str, Any]) -> str:
    for key in ("text", "reasoning", "content", "thinking"):
        value = block.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _reasoning_blocks(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type", "")).lower()
        if kind in _REASONING_TYPES or block.get("signature") or block.get("thought_signature"):
            blocks.append(dict(block))
    return blocks


def capture_reasoning(response: Any) -> Any:
    """Preserve reasoning blocks before ``normalize_content`` flattens content."""
    blocks = _reasoning_blocks(getattr(response, "content", None))
    if not blocks:
        return response
    text = "\n".join(filter(None, (_block_text(block) for block in blocks)))
    additional = getattr(response, "additional_kwargs", None)
    if isinstance(additional, dict) and text and not additional.get("reasoning_content"):
        additional["reasoning_content"] = text
    metadata = getattr(response, "response_metadata", None)
    if isinstance(metadata, dict):
        metadata.setdefault("_provider_replay", blocks)
    return response


def reasoning_text(message: Any) -> str:
    additional = getattr(message, "additional_kwargs", None) or {}
    if isinstance(additional, dict):
        value = additional.get("reasoning_content")
        if isinstance(value, str) and value.strip():
            return value
    metadata = getattr(message, "response_metadata", None) or {}
    blocks = metadata.get("_provider_replay") if isinstance(metadata, dict) else None
    if isinstance(blocks, list):
        text = "\n".join(
            filter(None, (_block_text(block) for block in blocks if isinstance(block, dict)))
        )
        if text:
            return text
    return "\n".join(
        filter(None, (_block_text(block) for block in _reasoning_blocks(getattr(message, "content", None))))
    )


def replay_blocks(message: Any) -> tuple[dict[str, Any], ...]:
    metadata = getattr(message, "response_metadata", None) or {}
    blocks = metadata.get("_provider_replay") if isinstance(metadata, dict) else None
    if isinstance(blocks, list):
        return tuple(block for block in blocks if isinstance(block, dict))
    return tuple(_reasoning_blocks(getattr(message, "content", None)))


def replay_scope(provider: str, base_url: str | None, model: str) -> str:
    """Provider/endpoint/model identity; replay data must not cross it."""
    endpoint = (base_url or "").strip().rstrip("/")
    return f"{str(provider).strip().lower()}|{endpoint}|{str(model).strip()}"


def annotate_replay(message: Any, scope: str) -> Any:
    metadata = getattr(message, "response_metadata", None)
    if isinstance(metadata, dict):
        metadata.setdefault("_replay_scope", scope)
    return message


def replay_compatible(message: Any, scope: str) -> bool:
    metadata = getattr(message, "response_metadata", None) or {}
    stored = metadata.get("_replay_scope") if isinstance(metadata, dict) else None
    return stored is None or stored == scope
