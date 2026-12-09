# Analyst prompts

The built-in prompts for the seven analysts live here as `<role>.md`:

```text
market.md
social.md
news.md
fundamentals.md
policy.md
hot_money.md
lockup.md
```

Edit these files to change the built-in prompts; no Python change is needed.
Dynamic values use double braces: `{{current_date}}`, `{{ticker}}`, and
(market only) `{{lookback}}`. Tool lists, dates and state are still injected by
Python around these prompts.

User overrides take precedence:

```text
~/.tradingagents/prompts/analysts/<role>.md
```

Set `TRADINGAGENTS_PROMPTS_DIR` to use a different prompts root. Markdown
checklists are separate and live under `~/.tradingagents/skills/`.

If a built-in prompt file is missing the analyst raises `FileNotFoundError`
instead of silently running with an empty system message.
