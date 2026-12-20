"""Engineering bounds shared by the application.

Two kinds of limit exist and they are not the same:

- **User-facing limits** (analyst tool rounds, analysis timeout, token and cost
  budgets, recursion limit) are resolved from config, may be overridden per
  run, and are passed to their consumers.
- **Engineering bounds** below are defaults a developer changes.  They protect
  a model window, a market-data source or a file from unbounded work.

Keeping them here means one place to change and one place for tests to lock.
Modules keep their historical names as aliases so existing imports and
monkeypatching continue to work.
"""

from __future__ import annotations

# Fitting a request into a model's context window.
# Market data tokenizes densely (digits/tables); two characters per token is
# deliberately conservative.
CHARS_PER_TOKEN = 2.0
DEFAULT_OUTPUT_TOKENS = 8_192
RESERVE_TOKENS = 2_048
MIN_TRUNCATED_CHARS = 240

# A normal analyst run: one round is one assistant message carrying tool calls.
# News/policy analysts may need several multi-tool research rounds; 12 leaves
# headroom after the initial collection rounds.
DEFAULT_MAX_TOOL_ROUNDS = 12

# Of a wall-clock analysis budget, what is kept for writing the final report:
# the smaller of this many seconds and this share of the budget.
ANALYSIS_RESERVE_SECONDS = 120
ANALYSIS_RESERVE_SHARE = 0.25

# Evidence ledger: the most characters of one tool result kept for audit.
EVIDENCE_MAX_CONTENT_CHARS = 200_000
# Explicit full content supplied in a structured artifact payload may be larger
# than the regular text cap so source-side slimming never loses audit data.
EVIDENCE_MAX_FULL_CONTENT_CHARS = 500_000

# Graph ToolNode soft cap for model-facing ToolMessage content.  The evidence
# ledger keeps the full result; the model gets a truncated preview with a
# pointer to the evidence id.  0 disables the cap.
MODEL_TOOL_MESSAGE_MAX_CHARS = 60_000

# Market-data sources.
EM_MIN_INTERVAL_SECONDS = 1.0
MOOTDX_RETRY_AFTER_SECONDS = 300.0

# Defaults written into DEFAULT_CONFIG; users may override them.
DEFAULT_MAX_RECUR_LIMIT = 150
DEFAULT_LLM_TIMEOUT_SECONDS = 150
DEFAULT_LLM_MAX_RETRIES = 3
DEFAULT_LLM_RETRY_DELAY_SECONDS = 5
