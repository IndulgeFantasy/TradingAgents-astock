"""Markdown prompts and skill overlays for analyst roles.

Built-in analyst prompt text now lives in ``tradingagents/prompts/analysts``.
Python keeps the dynamic parts (tool lists, dates, state) and injects values
such as ``{{current_date}}`` / ``{{lookback}}`` at render time.  Separate skill
checklists add role-specific research methods; a missing skill file is not an
error and simply means no overlay.

Skill search order (first wins):
1. ``$TRADINGAGENTS_SKILLS_DIR/<role>/SKILL.md`` (default ``~/.tradingagents/skills``)
2. ``$TRADINGAGENTS_SKILLS_DIR/<role>.md``
3. ``tradingagents/skills/<role>/SKILL.md``
4. ``tradingagents/skills/<role>.md``

Prompt search order (first wins):
1. ``$TRADINGAGENTS_PROMPTS_DIR/analysts/<role>.md`` (default ``~/.tradingagents/prompts``)
2. ``tradingagents/prompts/analysts/<role>.md``
3. the optional Python ``default`` for soft-fallback callers

Both defaults follow ``TRADINGAGENTS_HOME``; see ``tradingagents/config/paths.py``.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from tradingagents.config.paths import resolve_paths
from tradingagents.tool_catalog import ANALYST_TOOL_NAMES, REGISTERED_TOOL_NAMES

logger = logging.getLogger(__name__)

_PATHS = resolve_paths()
_BUILTIN_DIR = Path(__file__).resolve().parents[2] / "skills"
_USER_DIR = _PATHS.skills
_PROMPT_BUILTIN_DIR = Path(__file__).resolve().parents[2] / "prompts" / "analysts"
_PROMPT_USER_DIR = _PATHS.prompts / "analysts"
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_CACHE: dict[tuple[str, float], str] = {}
_VALIDATED: set[tuple[str, float]] = set()
_LIST_KEYS = {"allowed-tools", "allowed_tools", "placeholders", "tools"}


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


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Parse a simple ``---`` frontmatter block into key/value pairs.

    Supports inline lists (``allowed-tools: [a, b]``) and comma lists for the
    known list keys.  It is deliberately not a YAML parser: prompts and skills
    only need flat metadata.
    """
    if not text.startswith("---"):
        return {}
    lines = text.splitlines()
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        return {}

    data: dict[str, Any] = {}
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition(":")
        if not sep:
            continue
        key = key.strip()
        value = value.strip().strip("'\"")
        if value.startswith("[") and value.endswith("]"):
            items = [item.strip().strip("'\"") for item in value[1:-1].split(",")]
            data[key] = [item for item in items if item]
        elif key in _LIST_KEYS and value:
            data[key] = [item.strip() for item in value.split(",") if item.strip()]
        else:
            data[key] = value
    return data


def validate_skill_tools(role: str, text: str) -> list[str]:
    """Problems with a skill's declared ``allowed-tools``, if it declares any.

    Unknown tools and tools outside the role's registry are reported.  A
    declared subset is valid: a checklist may need only part of the toolset.
    """
    meta = parse_frontmatter(text)
    declared = meta.get("allowed-tools") or meta.get("allowed_tools") or []
    if not declared:
        return []

    known = set(REGISTERED_TOOL_NAMES)
    role_tools = list(ANALYST_TOOL_NAMES.get(role, ()))
    role_set = set(role_tools)

    problems = []
    unknown = [tool for tool in declared if tool not in known]
    if unknown:
        problems.append(f"unknown tools: {', '.join(unknown)}")
    outside = [tool for tool in declared if tool in known and tool not in role_set]
    if outside:
        problems.append(f"not in role {role!r}: {', '.join(outside)}")
    return problems


def _validate_frontmatter(
    role: str, text: str, path: Path, key: tuple[str, float]
) -> None:
    if key in _VALIDATED:
        return
    _VALIDATED.add(key)
    for problem in validate_skill_tools(role, text):
        logger.warning("prompt_library: %s: %s", path, problem)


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
            raw = _read(path)
            _validate_frontmatter(role, raw, path, key)
            _CACHE[key] = _strip_frontmatter(raw)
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
            raw = _read(path)
            _validate_frontmatter(role, raw, path, key)
            _CACHE[key] = _strip_frontmatter(raw)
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
