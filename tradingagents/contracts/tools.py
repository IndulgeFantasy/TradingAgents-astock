"""Structured tool results and their provenance.

A tool may return plain text (the historical contract) or a :class:`ToolResult`
carried as LangChain's ``content_and_artifact``.  The text stays what the model
reads; the artifact is what evidence, compute and audit code can trust without
re-parsing prose.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Provenance:
    """Where a result came from and what a reader must know about it."""

    source: str = ""
    as_of: str = ""
    revision: str | None = None
    fallback: str = ""
    after: tuple[str, ...] = ()
    subject: str = ""
    notes: tuple[str, ...] = ()
    source_level: str = ""
    source_status: str = ""


@dataclass(frozen=True)
class ToolResult:
    """A tool's text plus the structured facts behind it."""

    text: str
    provenance: Provenance = field(default_factory=Provenance)
    payload: Any = None


__all__ = ["Provenance", "ToolResult"]
