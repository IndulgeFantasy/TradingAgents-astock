# Analyst prompt overrides

Optional full-prompt overrides live here as `<role>.md`:

```text
market.md
social.md
news.md
fundamentals.md
policy.md
hot_money.md
lockup.md
```

A file replaces the built-in analyst prompt for that role. Dynamic placeholders
use double braces: `{{current_date}}`, `{{ticker}}`, and (market only)
`{{lookback}}`. If no file exists, the Python prompt remains the fallback.

User overrides take precedence:

```text
~/.tradingagents/prompts/analysts/<role>.md
```

Set `TRADINGAGENTS_PROMPTS_DIR` to use a different prompts root. Markdown
checklists are separate and live under `~/.tradingagents/skills/`.
