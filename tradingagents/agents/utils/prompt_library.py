"""Markdown prompts and skill overlays for analyst roles.

Built-in analyst prompt text now lives in ``tradingagents/prompts/analysts``.
Python keeps the dynamic parts (tool lists, dates, state) and injects values
such as ``{{current_date}}`` / ``{{lookback}}`` at render time.  Separate skill
checklists add role-specific research methods; a missing skill file is not an
error and simply means no overlay.

Skill search order (first wins):
1. ``~/.tradingagents/skills/<role>/SKILL.md``
2. ``~/.tradingagents/skills/<role>.md``
3. ``tradingagents/skills/<role>/SKILL.md``
4. ``tradingagents/skills/<role>.md``

Prompt search order (first wins):
1. ``~/.tradingagents/prompts/analysts/<role>.md``
2. ``tradingagents/prompts/analysts/<role>.md``
3. the optional Python ``default`` for soft-fallback callers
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


def _load_from(
    paths: tuple[Path, ...],
    role: str,
    values: dict[str, Any] | None,
    default: str | None,
) -> str:
    for path in paths:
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
    if default is not None:
        return default
    searched = ", ".join(str(path) for path in paths)
    raise FileNotFoundError(
        f"prompt_library: no prompt for role {role!r}; searched: {searched}. "
        "Reinstall the package or set TRADINGAGENTS_PROMPTS_DIR."
    )


def load_prompt(
    role: str,
    *,
    default: str | None = None,
    values: dict[str, Any] | None = None,
) -> str:
    """Return the Markdown prompt for ``role``, else ``default``.

    Built-in analyst prompts now live in ``tradingagents/prompts/analysts``;
    ``default`` exists for callers that want a soft fallback.  When ``default``
    is ``None`` (the analyst nodes) a missing prompt raises ``FileNotFoundError``
    instead of silently running with an empty system message.
    """
    return _load_from(
        (
            _PROMPT_USER_DIR / f"{role}.md",
            _PROMPT_BUILTIN_DIR / f"{role}.md",
        ),
        role,
        values,
        default,
    )


def load_builtin_prompt(
    role: str,
    *,
    values: dict[str, Any] | None = None,
) -> str:
    """Return the packaged prompt for ``role``, ignoring user overrides."""
    return _load_from((_PROMPT_BUILTIN_DIR / f"{role}.md",), role, values, None)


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
