import os

from tradingagents.config.paths import resolve_paths
from tradingagents.contracts.limits import (
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_RETRY_DELAY_SECONDS,
    DEFAULT_LLM_TIMEOUT_SECONDS,
    DEFAULT_MAX_RECUR_LIMIT,
    DEFAULT_MAX_TOOL_ROUNDS,
    MODEL_TOOL_MESSAGE_MAX_CHARS,
)

_PATHS = resolve_paths()
_TRADINGAGENTS_HOME = str(_PATHS.home)

DEFAULT_CONFIG = {
    "project_dir": os.path.abspath(os.path.join(os.path.dirname(__file__), ".")),
    "results_dir": str(_PATHS.results),
    "data_cache_dir": str(_PATHS.cache),
    "memory_log_path": str(_PATHS.memory_log),
    # Structured decisions/outcomes/lessons (JSONL) default to a sibling of
    # memory_log_path; set structured_memory_path to override.
    # Settle at most this many due decisions per run (all tickers); lessons
    # are capped separately so one run cannot spend the model budget.
    "memory_settlements_per_run": 5,
    "memory_lessons_per_run": 2,
    "memory_give_up_days": 45,
    "memory_recall_chars": 6000,
    # Memoize identical tool calls within one run (never across runs).
    "tool_memoization_enabled": True,
    # Graph ToolNode soft cap for model-facing tool text; full result stays in the
    # evidence ledger. 0 disables the cap.
    "tool_message_max_chars": MODEL_TOOL_MESSAGE_MAX_CHARS,
    # Optional cap on the number of resolved memory log entries. When set,
    # the oldest resolved entries are pruned once this limit is exceeded.
    # Pending entries are never pruned. None disables rotation entirely.
    "memory_log_max_entries": None,
    # LLM settings
    "llm_provider": "openai",
    "deep_think_llm": "gpt-5.4",
    "quick_think_llm": "gpt-5.4-mini",
    # When None, each provider's client falls back to its own default endpoint
    # (api.openai.com for OpenAI, generativelanguage.googleapis.com for Gemini, ...).
    # The CLI overrides this per provider when the user picks one. Keeping a
    # provider-specific URL here would leak (e.g. OpenAI's /v1 was previously
    # being forwarded to Gemini, producing malformed request URLs).
    "backend_url": None,
    # 网页搜索引擎: "quark"(夸克 AI, 结构化总结+资讯) | "bing"(Bing cn, SERP 列表)
    "search_engine": "quark",
    # 单次回复的最大输出 token 数。None = 用 provider 自己的默认值。
    # 报告写到一半就断，通常就是撞了这个上限（不是上下文超长）——把它调大即可（#91）。
    # 走 anthropic 通道跑**第三方模型**（Kimi 等）时尤其要注意：langchain-anthropic
    # 认不出这些模型名，会落到一个很小的兜底值，所以 anthropic 客户端对非 Claude
    # 模型自带一个更宽的默认值，见 llm_clients/anthropic_client.py。
    "max_tokens": (
        int(os.environ["TRADINGAGENTS_MAX_TOKENS"])
        if os.environ.get("TRADINGAGENTS_MAX_TOKENS")
        else None
    ),
    # 单次 LLM 请求超时（秒）。None = 用 provider/客户端默认值。设具体值可兜底
    # 「请求挂起导致静默卡死」——超时后由客户端抛异常，而非进程 alive 但永久无输出。
    # 经 _resilience_kwargs → 各 client 的 _PASSTHROUGH_KWARGS 透传，**对所有走
    # LangChain 客户端的 provider 生效**（含订阅降级客户端）：langchain 的三个封装层
    # 在没给超时时都把 None 显式传给底层 SDK，而 httpx 收到显式 None = 不设超时
    #（"各家 SDK 自带 600 秒"只对裸 SDK 成立，本项目不走裸 SDK）。
    # ⚠️ 例外：claude_agent_sdk 订阅覆盖的**主路径**（AgentSDKChatModel 直连 Agent SDK
    # 子进程）不走该链路，暂不受此超时保护（已知缺口）。
    "llm_timeout": DEFAULT_LLM_TIMEOUT_SECONDS,
    # 应用层重试次数，覆盖 408 / 409 / 429 / 5xx 与连接类错误（含读超时）——即 OpenAI SDK
    # 原本会重试的那一套。SDK 层恒 0 重试（仅限 OpenAI 兼容客户端，见 _resilience_kwargs），
    # 由 openai_client.invoke 按下面的退避节奏重试，而非 SDK 的 0.5s 起步退避。
    "llm_max_retries": DEFAULT_LLM_MAX_RETRIES,
    # 重试的初始退避（秒），指数翻倍：第 1 次重试等 5s、第 2 次 10s、第 3 次 20s...
    # 避免对刚报错的上游立即重试造成雪崩，也避免固定间隔在持续故障时反复撞击。
    "llm_retry_delay": DEFAULT_LLM_RETRY_DELAY_SECONDS,
    # 可选：给单个角色单独指定模型（#39）。留空 = 全部角色沿用上面的
    # quick/deep 两档，行为与以前完全一致——大多数人只有一家模型，不需要碰这里。
    #
    # 用途：让多空辩手用**不同厂商**的模型。同一个模型分饰多角时倾向于互相附和，
    # 换成不同底座才会真的出现反驳。例：
    #   "role_llms": {
    #       "bull": {"provider": "deepseek", "model": "deepseek-chat"},
    #       "bear": {"provider": "qwen",     "model": "qwen-plus"},
    #   }
    # provider 省略则沿用 llm_provider；合法角色名见 graph/setup.py 的 ROLE_KEYS。
    "role_llms": {},
    # Provider-specific thinking configuration
    "google_thinking_level": None,      # "high", "minimal", etc.
    "openai_reasoning_effort": None,    # "medium", "high", "low"
    "anthropic_effort": None,           # "high", "medium", "low"
    # ── Claude Agent SDK provider（走个人 Pro/Max 订阅额度，可选依赖 [agentsdk]）──
    # 与内置 anthropic provider 的区别：anthropic 走 ANTHROPIC_API_KEY = **按 token 计费**；
    # 本 provider 走本机已登录的 claude CLI = **消耗订阅额度，不产生 API 账单**。
    # 设为 "claude_agent_sdk" 时，仅 deep_thinking_llm 节点（Research Manager /
    # Portfolio Manager）走订阅。None = 维持原行为。
    "deep_think_provider_override": None,
    # 同上，作用于 QUICK 节点（7 个工具分析师 + 多空/交易员/风险辩手）。
    # 与上一项同时开启 = 全节点走订阅。None = 分析师仍走 llm_provider（维持原行为）。
    "quick_think_provider_override": None,
    # Agent SDK 使用的 Claude 模型。**必须是真实 Claude 模型**，不要复用 deep_think_llm。
    # 用别名而非写死版本号：claude CLI 的 "opus"/"sonnet" 恒指向最新模型，
    # 写死 "claude-opus-4-8" 这类 ID 会随版本迭代过期。
    "agent_sdk_model": "opus",
    # QUICK/分析师节点用的 Claude 模型。默认 sonnet 而非 opus——quick 节点数量多
    # （7 分析师 + 辩手），订阅是按额度限流的，全用 opus 很快会撞到上限。
    "agent_sdk_quick_model": "sonnet",
    # 订阅调用失败 / 撞额度时的兜底。None → 回落到 llm_provider + deep_think_llm。
    "agent_sdk_fallback_provider": None,
    "agent_sdk_fallback_model": None,
    # Checkpoint/resume: when True, LangGraph saves state after each node
    # so a crashed run can resume from the last successful step.
    "checkpoint_enabled": False,
    # Output language for analyst reports and final decision
    # Internal agent debate stays in English for reasoning quality
    "output_language": "Chinese",
    # Output length budget (characters).  Long reports are the dominant LLM
    # latency cost in evaluation; these limits keep the evidence chain while
    # cutting repetition.  Set any value to 0 to disable that limit.
    "report_char_limit": 3_000,
    "debate_char_limit": 1_800,
    "decision_char_limit": 4_000,
    # How many days of price/indicator history the market analyst covers
    # (the "analysis window", ending at the analysis date). Drives the
    # look_back_days the market analyst passes to get_stock_data /
    # get_indicators. The Web sidebar / CLI derive this from a user-picked
    # start date (default: first day of the current month → "monthly" view);
    # None keeps the previous behaviour (the model's own default, ~30). (#16)
    "market_lookback_days": None,
    # Debate and discussion settings
    "max_debate_rounds": 1,
    "max_risk_discuss_rounds": 1,
    "max_recur_limit": DEFAULT_MAX_RECUR_LIMIT,
    # Per-analyst tool-round cap.  When an analyst reaches it, the node stops
    # calling tools and writes a report marked as partial instead of looping
    # until the graph recursion limit.  8 rounds are enough for the widest
    # analyst (market: up to 7 tools, usually in 2-4 rounds).
    "max_analyst_tool_rounds": DEFAULT_MAX_TOOL_ROUNDS,
    # Whole-run wall-clock budget in seconds.  None keeps the previous
    # unlimited behaviour.  When set, analysts/debates stop starting new work
    # and the final decision includes a partial-report warning.
    "analysis_timeout": None,
    # Seconds kept back from analysis_timeout for the final decision.  None
    # keeps the legacy min(120s, 25%) reserve; production/eval profiles should
    # set 180-300s because a single PM call has been observed at 141s.
    "analysis_reserve_seconds": None,
    # Cumulative run budgets.  The per-request ContextBudget still protects a
    # single call; these caps stop the whole run once total usage crosses them.
    # None disables the corresponding cap.
    "analysis_token_budget": None,
    "analysis_cost_budget_usd": None,
    # Optional per-model prices for cost estimates:
    # {"deepseek-v4-flash": {"input_per_million": 0.14,
    #                        "output_per_million": 0.28}}
    "model_pricing": {},
    # Data vendor configuration
    # Category-level configuration (default for all tools in category)
    "data_vendors": {
        "core_stock_apis": "a_stock",        # Options: a_stock, alpha_vantage, yfinance
        "technical_indicators": "a_stock",   # Options: a_stock, alpha_vantage, yfinance
        "fundamental_data": "a_stock",       # Options: a_stock, alpha_vantage, yfinance
        "news_data": "a_stock",              # Options: a_stock, alpha_vantage, yfinance
        "signal_data": "a_stock",            # A-stock only: topic attribution, capital flow, consensus
    },
    # Tool-level configuration (takes precedence over category-level)
    "tool_vendors": {
        # Example: "get_stock_data": "alpha_vantage",  # Override category default
        "get_fund_flow": "playwright",  # 问财版含 DDE 散户数量趋势
        "get_profit_forecast": "playwright",  # 同花顺F10详细版（轻量直连HTTP易被反爬）
        "get_concept_blocks": "playwright",  # 问财版含三级行业分类+同花顺概念
    },
}
