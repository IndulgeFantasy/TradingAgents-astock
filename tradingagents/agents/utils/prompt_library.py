"""Markdown prompt / skill overlays for analyst roles.

The existing analyst prompts remain the source of truth for dynamic fields
(tools, dates, state).  This module adds a small, user-overridable Markdown
layer for role-specific checklists and research methods.  A missing file is
not an error: the analyst simply runs without an overlay.

Skill search order (first wins):
1. ``~/.tradingagents/skills/<role>/SKILL.md``
2. ``~/.tradingagents/skills/<role>.md``
3. ``tradingagents/skills/<role>/SKILL.md``
4. ``tradingagents/skills/<role>.md``

Full prompt override order (first wins):
1. ``~/.tradingagents/prompts/analysts/<role>.md``
2. ``tradingagents/prompts/analysts/<role>.md``
3. the Python prompt passed as ``default``
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BUILTIN_DIR = Path(__file__).resolve().parents[2] / "skills"
_USER_DIR = Path(
    os.environ.get(
        "TRADINGAGENTS_SKILLS_DIR",
        str(Path.home() / ".tradingagents" / "skills"),
    )
).expanduser()
_PROMPT_BUILTIN_DIR = Path(__file__).resolve().parents[2] / "prompts" / "analysts"
_PROMPT_USER_DIR = (
    Path(
        os.environ.get(
            "TRADINGAGENTS_PROMPTS_DIR",
            str(Path.home() / ".tradingagents" / "prompts"),
        )
    ).expanduser()
    / "analysts"
)
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_CACHE: dict[tuple[str, float], str] = {}


def _candidates(role: str) -> list[Path]:
    role = str(role).strip()
    return [
        _USER_DIR / role / "SKILL.md",
        _USER_DIR / f"{role}.md",
        _BUILTIN_DIR / role / "SKILL.md",
        _BUILTIN_DIR / f"{role}.md",
    ]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("prompt_library: cannot read %s: %s", path, exc)
        return ""


def _strip_frontmatter(text: str) -> str:
    """Drop a simple ``---`` frontmatter block; keep the Markdown body."""
    if not text.startswith("---"):
        return text.strip()
    lines = text.splitlines()
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return "\n".join(lines[index + 1:]).strip()
    return text.strip()


def _render(text: str, values: dict[str, Any] | None) -> str:
    values = values or {}

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return str(values[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(replace, text)


def load_skill(role: str, *, values: dict[str, Any] | None = None) -> str:
    """Return the Markdown overlay for ``role``, or an empty string."""
    for path in _candidates(role):
        if not path.exists():
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        key = (str(path), mtime)
        if key not in _CACHE:
            _CACHE[key] = _strip_frontmatter(_read(path))
        text = _CACHE[key]
        return _render(text, values).strip()
    return ""


def load_prompt(
    role: str,
    *,
    default: str = "",
    values: dict[str, Any] | None = None,
) -> str:
    """Return a full Markdown prompt override for ``role``, else ``default``.

    This is the escape hatch for replacing a built-in analyst prompt without
    editing Python.  Built-in prompts remain the fallback so an installation
    without ``tradingagents/prompts/analysts`` behaves exactly as before.
    """
    for path in (
        _PROMPT_USER_DIR / f"{role}.md",
        _PROMPT_BUILTIN_DIR / f"{role}.md",
    ):
        if not path.exists():
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        key = (str(path), mtime)
        if key not in _CACHE:
            _CACHE[key] = _strip_frontmatter(_read(path))
        text = _render(_CACHE[key], values).strip()
        if text:
            return text
    return default


def list_skills() -> dict[str, Path]:
    """List role -> source path for the visible built-in/user skills."""
    found: dict[str, Path] = {}
    for root in (_USER_DIR, _BUILTIN_DIR):
        if not root.exists():
            continue
        for path in sorted(root.glob("*.md")):
            found.setdefault(path.stem, path)
        for path in sorted(root.glob("*/SKILL.md")):
            found.setdefault(path.parent.name, path)
    return found
