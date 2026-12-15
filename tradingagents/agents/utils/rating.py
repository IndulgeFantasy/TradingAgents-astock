"""Shared 5-tier rating vocabulary and a deterministic heuristic parser.

The same five-tier scale (Buy, Overweight, Hold, Underweight, Sell) is used by:
- The Research Manager (investment plan recommendation)
- The Portfolio Manager (final position decision)
- The signal processor (rating extracted for downstream consumers)
- The memory log (rating tag stored alongside each decision entry)

Centralising it here avoids drift between those call sites.

Chinese output: when ``output_language`` is Chinese and a weak model or an
OpenAI-compatible relay falls back from structured output to free-text (see
:func:`tradingagents.agents.utils.structured.invoke_structured_or_freetext`),
the final decision arrives as Chinese prose with **no** English ``Rating:``
header — just a line like ``最终评级：卖出``. The parser therefore also
recognises the Chinese 5-tier vocabulary; without it, every such run silently
defaulted to Hold regardless of the model's actual call (issues #78 / #80).
"""

from __future__ import annotations

import re
from typing import Tuple


# Canonical, ordered 5-tier scale (most bullish to most bearish).
RATINGS_5_TIER: Tuple[str, ...] = (
    "Buy", "Overweight", "Hold", "Underweight", "Sell",
)

# Relative view is deliberately 3-tier: avoid false precision between
# "slightly outperform" and "strongly outperform".
RELATIVE_RATINGS: Tuple[str, ...] = (
    "Outperform", "Neutral", "Underperform",
)

_RATING_SET = {r.lower() for r in RATINGS_5_TIER}
_RELATIVE_SET = {r.lower() for r in RELATIVE_RATINGS}

# Matches "Rating: X" / "rating - X" / "Rating: **X**" — tolerates markdown
# bold wrappers and either a colon or hyphen separator.
_RATING_LABEL_RE = re.compile(r"rating.*?[:\-][\s*]*(\w+)", re.IGNORECASE)

# Chinese 5-tier vocabulary → canonical English rating.
_CN_RATING_MAP = {
    "强烈买入": "Buy", "买入": "Buy", "买进": "Buy",
    "增持": "Overweight",
    "持有": "Hold", "中性": "Hold", "观望": "Hold", "维持": "Hold",
    "减持": "Underweight",
    "强烈卖出": "Sell", "清仓": "Sell", "卖出": "Sell",
}
# Longest-first so "强烈买入" beats "买入" and "强烈卖出" beats "卖出" at the
# same position (regex alternation is leftmost, first-listed among equals).
_CN_ALT = "|".join(sorted(_CN_RATING_MAP, key=len, reverse=True))

# Chinese relative-view vocabulary → canonical 3-tier.
_CN_RELATIVE_MAP = {
    "跑赢": "Outperform",
    "领先": "Outperform",
    "强于": "Outperform",
    "中性": "Neutral",
    "持平": "Neutral",
    "跑输": "Underperform",
    "落后": "Underperform",
    "弱于": "Underperform",
}
_CN_RELATIVE_ALT = "|".join(
    sorted(_CN_RELATIVE_MAP, key=len, reverse=True)
)
_RELATIVE_VALUE_ALT = (
    "outperform|neutral|underperform|" + _CN_RELATIVE_ALT
)

_CN_LABEL_PREFIX = (
    r"(?:最终评级|评级|投资评级|评级结论|最终投资建议|投资建议|操作建议|"
    r"推荐评级|建议|推荐)\s*[:：\-]\s*\*{0,2}\s*"
)

# A labelled Chinese rating, e.g. "最终评级：卖出" / "投资建议: **增持**".
_CN_LABEL_RE = re.compile(_CN_LABEL_PREFIX + r"(" + _CN_ALT + r")")

# 中文标签后面跟**英文**评级词，例如 "最终评级：Buy"。output_language 设为中文、
# 但模型保留了英文评级词时就是这个形状——而它躲过了上面每一条规则：
# 英文标签规则要求出现 "rating"；中文标签规则只认中文评级词；裸英文词扫描按
# 空白切分，"最终评级：Buy" 是**一个** token，`strip("*:.,")` 又剥不掉全角冒号。
# 结果是静默落到默认值 Hold —— 决策评级被悄悄改写，报告里完全看不出来。
# 评级词后面**不能延续成更长的词**。
#
# 判据刻意选"否定词字符"而不是"枚举允许的标点"——后者是个填不完的坑，这条规则
# 前后被修了三轮才收敛：
#   · `(?![A-Za-z])`  漏掉连字符与数字：`Sell-off risk`→Sell、`Buy2024`→Buy
#   · 枚举收尾标点     漏掉开引号：`Buy（基于风险收益比）`、`Underweight(估值偏高)`
#     被判成 Hold —— 而静默改写决策评级会一路污染记忆日志与绩效统计
# 现在只问一件事：紧跟其后的字符会不会让它变成另一个词？会就不算评级。
# 中文、各种括号、标点、空白、行尾一律放行。
# 「会让它变成另一个词」的字符。连字符要看后面：`Sell-off` 是构词，
# `Sell- 退出` 里的 `-` 只是分隔符，后者不该被判否。
_WORD_CONTINUATION = r"(?:[A-Za-z0-9_]|-(?=[A-Za-z0-9_]))"
# ⚠️ markdown 的收尾星号必须**放进前瞻内部**，不能写成 `\*{0,2}(?!...)` 先消耗再判断：
# 那样正则会回溯——`建议：**Sell**-off risk` 里 `\*{0,2}` 先吃掉 `**` 被 `-` 判否，
# 退一步只吃一个 `*`，剩下的 `*` 恰好满足边界，于是又判成 Sell。
# 写成"后面不能是（0~2 个星号 + 词字符）"就没有可回溯的余地。
# （不用占有量词 `(?>...)`：那是 Python 3.11+ 才有的，本项目声明支持 3.10。）
_RATING_VALUE_END = r"(?!\*{0,2}" + _WORD_CONTINUATION + r")"

_CN_LABEL_EN_RE = re.compile(
    _CN_LABEL_PREFIX + r"(" + "|".join(RATINGS_5_TIER) + r")" + _RATING_VALUE_END,
    re.IGNORECASE,
)
# Bare Chinese rating term anywhere (last-resort fallback).
_CN_TERM_RE = re.compile(_CN_ALT)


def parse_rating(text: str, default: str = "Hold") -> str:
    """Heuristically extract a 5-tier rating from English or Chinese prose.

    Pass order (first hit wins; explicit labels always beat bare words):
    1. English ``Rating: X`` label (tolerant of markdown bold).
    2. Chinese rating label, e.g. ``最终评级：卖出`` / ``投资建议: 增持``；
       也接受中文标签后跟英文评级词的混排（``最终评级：Buy``）。
    3. First bare English 5-tier word found anywhere.
    4. First bare Chinese rating term found anywhere (longest match wins).

    Returns a Title-cased canonical rating, or ``default`` if none appears.
    """
    # 1. English explicit label
    for line in text.splitlines():
        lower = line.lower()
        if (
            "absolute rating" in lower
            or "relative rating" in lower
            or "position rating" in lower
            or "position view" in lower
            or "绝对评级" in line
            or "相对评级" in line
            or "绝对观点" in line
            or "相对观点" in line
            or "仓位评级" in line
            or "持仓评级" in line
            or "仓位观点" in line
        ):
            continue
        m = _RATING_LABEL_RE.search(line)
        if m and m.group(1).lower() in _RATING_SET:
            return m.group(1).capitalize()

    # 2. Chinese explicit label (最终评级：卖出 …)
    m = _CN_LABEL_RE.search(text)
    if m:
        return _CN_RATING_MAP[m.group(1)]

    # 2b. Chinese label + English rating word (最终评级：Buy)
    m = _CN_LABEL_EN_RE.search(text)
    if m:
        return m.group(1).capitalize()

    # 3. Bare English rating word
    for line in text.splitlines():
        for word in line.lower().split():
            clean = word.strip("*:.,")
            if clean in _RATING_SET:
                return clean.capitalize()

    # 4. Bare Chinese rating term (last resort; leftmost, longest at that spot)
    m = _CN_TERM_RE.search(text)
    if m:
        return _CN_RATING_MAP[m.group(0)]

    # 5. Position-horizon fallback: the legacy rating is the 60d view.
    if "position rating" in text.lower() or "仓位评级" in text:
        for horizon in ("60", "20"):
            value = parse_position_rating(text, horizon)
            if value:
                return value

    return default


_ABSOLUTE_LABEL_RE = re.compile(
    r"(?:absolute\s*(?:rating|view)|绝对(?:评级|观点))\s*"
    r"\*{0,2}\s*[:\-：]\s*\*{0,2}\s*([A-Za-z\u4e00-\u9fff]+)",
    re.IGNORECASE,
)


def _canonical_5tier(value: str) -> str | None:
    text = str(value or "").strip("*:：.,， ")
    if not text:
        return None
    if text.lower() in _RATING_SET:
        return text.capitalize()
    return _CN_RATING_MAP.get(text)


def parse_absolute_rating(text: str) -> str | None:
    """Extract the explicit ``Absolute Rating`` / ``绝对评级`` label.

    Returns ``None`` when the decision has no dual-view section, so callers can
    fall back to the legacy single rating instead of inventing a view.
    """
    match = _ABSOLUTE_LABEL_RE.search(text or "")
    if not match:
        return None
    return _canonical_5tier(match.group(1))


def _relative_label_re(horizon: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?:relative\s*(?:rating|view)|相对(?:评级|观点))\s*"
        rf"[\(（]\s*{horizon}\s*(?:d|日|天)?\s*[\)）]\s*"
        rf"\*{{0,2}}\s*[:\-：]\s*\*{{0,2}}\s*({_RELATIVE_VALUE_ALT})",
        re.IGNORECASE,
    )


_RELATIVE_GENERIC_RE = re.compile(
    r"(?:relative\s*(?:rating|view)|相对(?:评级|观点))\s*"
    rf"\*{{0,2}}\s*[:\-：]\s*\*{{0,2}}\s*({_RELATIVE_VALUE_ALT})",
    re.IGNORECASE,
)


def _canonical_relative(value: str) -> str | None:
    text = str(value or "").strip("*:：.,， ")
    if not text:
        return None
    if text.lower() in _RELATIVE_SET:
        return text.capitalize()
    return _CN_RELATIVE_MAP.get(text)


def parse_relative_rating(text: str, horizon: str = "20") -> str | None:
    """Extract ``Relative Rating (20d/60d)`` or ``相对评级（20日）``.

    ``horizon`` accepts ``20``/``60`` (optionally with ``d``).  A generic
    ``Relative Rating: Outperform`` without a horizon is used for both windows
    only as a fallback; the PM prompt asks for both explicit windows.
    """
    normalized = str(horizon or "").lower().replace("d", "").replace("日", "")
    match = _relative_label_re(normalized).search(text or "")
    if match:
        return _canonical_relative(match.group(1))
    generic = _RELATIVE_GENERIC_RE.search(text or "")
    if generic:
        return _canonical_relative(generic.group(1))
    return None


def _position_label_re(horizon: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?:position\s*(?:rating|view)|仓位评级|持仓评级|仓位观点)\s*"
        rf"[\(（]\s*{horizon}\s*(?:d|日|天)?\s*[\)）]\s*"
        rf"\*{{0,2}}\s*[:\-：]\s*\*{{0,2}}\s*([A-Za-z\u4e00-\u9fff]+)",
        re.IGNORECASE,
    )


def parse_position_rating(text: str, horizon: str = "20") -> str | None:
    """Extract ``Position Rating (20d/60d)`` / ``仓位评级（20日）``.

    Returns ``None`` when the section is absent so callers can distinguish
    legacy single-rating records from dual-horizon records.
    """
    normalized = str(horizon or "").lower().replace("d", "").replace("日", "")
    match = _position_label_re(normalized).search(text or "")
    if not match:
        return None
    return _canonical_5tier(match.group(1))


_CONFLICT_RE = re.compile(
    r"conflict\s*\*{0,2}\s*[:\-：]\s*\*{0,2}\s*"
    r"(yes|no|true|false|是|否)",
    re.IGNORECASE,
)


def parse_conflict_flag(text: str) -> bool | None:
    """Parse ``**Conflict**: Yes/No``; ``None`` when the field is absent."""
    match = _CONFLICT_RE.search(text or "")
    if not match:
        return None
    return match.group(1).strip().lower() in {"yes", "true", "是"}


_CONFLICT_NOTE_RE = re.compile(
    r"(?:conflict\s*note|冲突说明|冲突原因)\s*\*{0,2}\s*[:\-：]\s*"
    r"\*{0,2}\s*([^\n]+)",
    re.IGNORECASE,
)


def parse_conflict_note(text: str) -> str:
    match = _CONFLICT_NOTE_RE.search(text or "")
    return str(match.group(1) if match else "").strip().strip("*").strip()


def _position_action_re(horizon: str) -> re.Pattern[str]:
    normalized = str(horizon or "").lower().replace("d", "").replace("日", "")
    return re.compile(
        rf"(?:position\s*action|仓位动作|操作动作)\s*"
        rf"[\(（]\s*{normalized}\s*(?:d|日|天)?\s*[\)）]\s*"
        rf"\*{{0,2}}\s*[:\-：]\s*\*{{0,2}}\s*([^\n]+)",
        re.IGNORECASE,
    )


_LEGACY_POSITION_ACTION_RE = re.compile(
    r"(?:position\s*action|仓位动作|操作动作)\s*"
    r"(?!\s*[\(（])\*{0,2}\s*[:\-：]\s*\*{0,2}\s*([^\n]+)",
    re.IGNORECASE,
)


def parse_position_action(
    text: str, horizon: str | None = "20"
) -> tuple[str, str]:
    """Return ``(action, size)`` for ``Position Action (20d/60d)``.

    ``horizon=None`` reads the legacy 60d ``Position Action`` field.  Missing
    fields return ``("", "")``.
    """
    pattern = (
        _LEGACY_POSITION_ACTION_RE
        if horizon is None
        else _position_action_re(horizon)
    )
    match = pattern.search(text or "")
    if not match:
        return "", ""
    raw = str(match.group(1) or "").strip().strip("*").strip()
    raw = re.sub(r"\s+", " ", raw)
    if "/" in raw:
        action, size = raw.split("/", 1)
        return action.strip(), size.strip()
    if "／" in raw:
        action, size = raw.split("／", 1)
        return action.strip(), size.strip()
    return raw, ""


def parse_legacy_rating(text: str) -> str:
    """Extract only explicit top-level ``Rating`` / 最终评级 labels.

    Unlike ``parse_rating`` this does not scan bare rating words, so a line
    such as ``Position Rating (20d): Underweight`` cannot silently become the
    legacy 60d rating.
    """
    raw = str(text or "")
    for line in raw.splitlines():
        lower = line.lower()
        if (
            "absolute rating" in lower
            or "relative rating" in lower
            or "position rating" in lower
            or "position view" in lower
            or "绝对评级" in line
            or "相对评级" in line
            or "绝对观点" in line
            or "相对观点" in line
            or "仓位评级" in line
            or "持仓评级" in line
            or "仓位观点" in line
        ):
            continue
        match = _RATING_LABEL_RE.search(line)
        if match and match.group(1).lower() in _RATING_SET:
            return match.group(1).capitalize()
    match = _CN_LABEL_RE.search(raw)
    if match:
        return _CN_RATING_MAP[match.group(1)]
    match = _CN_LABEL_EN_RE.search(raw)
    if match:
        return match.group(1).capitalize()
    return ""


def parse_position_views(text: str) -> dict[str, object]:
    """Extract the PM decision's dual-horizon view as a plain dictionary.

    Explicit ``Position Rating (20d/60d)`` fields are authoritative.  The
    legacy ``Rating`` / ``Position Action`` fields are the 60d medium-term
    aliases, so older reports still render one 60d view instead of inventing a
    tactical 20d rating.
    """
    raw = str(text or "")
    explicit_20 = parse_position_rating(raw, "20")
    explicit_60 = parse_position_rating(raw, "60")
    legacy_rating = parse_legacy_rating(raw)
    if not (explicit_20 or explicit_60) and not legacy_rating:
        legacy_rating = parse_rating(raw, default="") or ""
    action_20, size_20 = parse_position_action(raw, "20")
    action_60, size_60 = parse_position_action(raw, "60")
    legacy_action, legacy_size = parse_position_action(raw, None)
    if not action_60:
        action_60, size_60 = legacy_action, legacy_size
    return {
        "position_rating_20d": explicit_20 or "",
        "position_rating_60d": explicit_60 or legacy_rating,
        "position_action_20d": action_20,
        "position_size_20d": size_20,
        "position_action_60d": action_60,
        "position_size_60d": size_60,
        "legacy_rating": legacy_rating,
        "legacy_action": legacy_action,
        "legacy_size": legacy_size,
        "absolute_rating": parse_absolute_rating(raw) or "",
        "relative_rating_20d": parse_relative_rating(raw, "20") or "",
        "relative_rating_60d": parse_relative_rating(raw, "60") or "",
        "conflict": parse_conflict_flag(raw),
        "conflict_note": parse_conflict_note(raw),
        "has_dual": bool(explicit_20 or explicit_60),
    }
