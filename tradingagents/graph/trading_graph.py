# TradingAgents/graph/trading_graph.py

import logging
import os
from pathlib import Path
import json
import uuid
from datetime import date
from typing import Dict, Any, Tuple, List, Optional

logger = logging.getLogger(__name__)

from langgraph.prebuilt import ToolNode

from tradingagents.llm_clients import ModelRuntime, create_llm_client
from tradingagents.llm_clients.registry import OPENAI_COMPATIBLE_PROVIDERS

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.agents.utils.memory import TradingMemoryLog
from tradingagents.agents.utils.structured_memory import (
    StructuredMemoryLog,
    parse_decision_markdown,
)
from tradingagents.agents.utils.run_budget import new_analysis_budget
from tradingagents.observability import (
    RunMetricsCallbackHandler,
    drop_run_metrics,
    finalize_run_metrics,
    register_run_metrics,
)
from tradingagents.config_validation import validate_config
from tradingagents.dataflows.utils import safe_ticker_component
from tradingagents.agents.utils.agent_states import (
    AgentState,
    InvestDebateState,
    RiskDebateState,
)
from tradingagents.dataflows.config import set_config
from tradingagents.dataflows.missing_data import (
    attach_missing_data_snapshot,
    mark_resolved_tasks_consumed,
    make_tool_call_recorder,
    reset_missing_tasks_for_run,
)
from tradingagents.dataflows.evidence import (
    attach_evidence_snapshot,
    reset_evidence_for_run,
)

# Analyst tool sets are the single source of truth for bind_tools and ToolNode.
from tradingagents.agents.utils.agent_utils import ANALYST_TOOLSETS

from .checkpointer import (
    checkpoint_step,
    clear_checkpoint,
    get_checkpointer,
    maintenance_checkpoints,
    thread_id,
)
from .conditional_logic import ConditionalLogic
from .setup import DEEP_ROLES, ROLE_KEYS, GraphSetup
from .propagation import Propagator
from .reflection import Reflector
from .signal_processing import SignalProcessor
from ..llm_clients.factory import _OPENAI_COMPATIBLE

# 七个分析师角色——它们受 `selected_analysts` 控制，没选中就不会进图。
_ANALYST_ROLES = frozenset({
    "market", "social", "news", "fundamentals", "policy", "hot_money", "lockup",
})

# 各家 provider 私有的参数：换了 provider 就不能带过去（别家可能直接拒收）。
# ⚠️ 超时/重试**不在**这张表里——它们由 `_resilience_kwargs()` 按目标 provider
#    重算（见那里的注释）。放进来会变成第二道判据，两道判据迟早对不上。
_PROVIDER_SPECIFIC_KWARGS = frozenset({
    "reasoning_effort",   # openai
    "thinking_level",     # google
    "effort",             # anthropic
})

# 超时与重试三件套：由 `_resilience_kwargs()` 统一产出，也由它统一覆盖。
# 任何继承来的 llm_kwargs 在换目标 provider 时，这几个键都要先剔除再重算。
_RESILIENCE_KWARGS = frozenset({
    "timeout", "max_retries", "app_retries", "app_retry_delay",
})


def _normalize_yfinance_ticker(ticker: str) -> str:
    """Return the Yahoo Finance symbol for a ticker used by the graph.

    A-stock decisions are stored with their six-digit code (for example
    ``600519``), while Yahoo Finance requires an exchange suffix for mainland
    China listings (``600519.SS``).  Without the suffix ``Ticker.history``
    usually returns an empty frame, so deferred memory outcomes remain pending
    indefinitely.  Common A-share prefixes/suffixes are normalized as well;
    non-A-share symbols remain unchanged so the graph remains usable for other
    markets too.
    """
    symbol = str(ticker).strip().upper()

    # The A-stock layer accepts SH/SZ/BJ prefixes and uses .SH for Shanghai,
    # whereas Yahoo uses .SS.  Normalize those forms before handling bare
    # six-digit codes. Yahoo has no Beijing exchange suffix, so keep BJ codes
    # unqualified instead of inventing a symbol that cannot return data.
    if (
        len(symbol) == 9
        and symbol[:6].isdigit()
        and symbol[6:] in (".SH", ".SZ", ".BJ")
    ):
        code, exchange = symbol[:6], symbol[7:]
        if exchange == "SH":
            return f"{code}.SS"
        if exchange == "SZ":
            return f"{code}.SZ"
        return code
    if (
        len(symbol) == 8
        and symbol[:2] in ("SH", "SZ", "BJ")
        and symbol[2:].isdigit()
    ):
        code, exchange = symbol[2:], symbol[:2]
        if exchange == "SH":
            return f"{code}.SS"
        if exchange == "SZ":
            return f"{code}.SZ"
        return code

    if len(symbol) != 6 or not symbol.isdigit():
        return symbol

    # The 920xxx range is Beijing-listed; Yahoo has no supported suffix for it.
    if symbol.startswith("92"):
        return symbol
    # Shanghai-listed A shares, B shares and ETFs use the .SS suffix on Yahoo.
    if symbol.startswith(("5", "6", "9")):
        return f"{symbol}.SS"
    # Other Beijing-listed six-digit ranges are not covered by Yahoo either.
    if symbol.startswith(("4", "8")):
        return symbol
    # Shenzhen-listed stocks (000/001/002/003/300/301, etc.).
    return f"{symbol}.SZ"


def _is_unsupported_by_yfinance(symbol: str) -> bool:
    """True for codes Yahoo Finance has no coverage for at all.

    Beijing Stock Exchange listings (920xxx current, 43x/83x/87x legacy) are
    absent from Yahoo under every suffix — verified 2026-07-31: ``920002``,
    ``920002.BJ``, ``920002.SS`` and ``920002.SZ`` all return an empty frame.
    Retrying them every run only burns a request and leaves the memory entry
    pending forever with no stated reason, so short-circuit and say why once.
    """
    return (
        len(symbol) == 6
        and symbol.isdigit()
        and (symbol.startswith("92") or symbol[:2] in ("43", "83", "87"))
    )


def merge_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """用户传入的 config 是**覆盖项**，不是完整配置：缺的键一律取 DEFAULT_CONFIG。

    README 快速开始的示例只给 4 个键（llm_provider / 两个模型 / output_language）。
    此前这里是 ``config or DEFAULT_CONFIG`` —— 整体替换、不合并，紧接着
    ``os.makedirs(config["data_cache_dir"])`` 就 KeyError，照 README 粘贴即崩（#101）。
    dataflows 层的 set_config() 本来就是合并语义，这里与之对齐。
    浅合并：嵌套字典（如 role_llms）按用户给的整份为准。
    """
    merged = DEFAULT_CONFIG.copy()
    if config:
        merged.update(config)
    return merged


class TradingAgentsGraph:
    """Main class that orchestrates the trading agents framework."""

    def __init__(
        self,
        selected_analysts=["market", "social", "news", "fundamentals", "policy", "hot_money", "lockup"],
        debug=False,
        config: Dict[str, Any] = None,
        callbacks: Optional[List] = None,
    ):
        """Initialize the trading agents graph and components.

        Args:
            selected_analysts: List of analyst types to include
            debug: Whether to run in debug mode
            config: Configuration dictionary. If None, uses default config
            callbacks: Optional list of callback handlers (e.g., for tracking LLM/tool stats)
        """
        self.debug = debug
        self.selected_analysts = list(selected_analysts or [])
        self.config = merge_config(config)
        if not self.config.get("evidence_run_id"):
            self.config["evidence_run_id"] = uuid.uuid4().hex
        self.config_issues = validate_config(self.config)
        for issue in self.config_issues:
            log = logger.error if issue.severity == "error" else logger.warning
            log("config %s: %s", issue.field, issue.message)
        self.run_metrics = register_run_metrics(
            self.config["evidence_run_id"], self.config
        )
        self.callbacks = list(callbacks or []) + [
            RunMetricsCallbackHandler(self.run_metrics)
        ]

        # Update the interface's config
        set_config(self.config)

        # Create necessary directories
        os.makedirs(self.config["data_cache_dir"], exist_ok=True)
        os.makedirs(self.config["results_dir"], exist_ok=True)

        # Initialize LLMs with provider-specific thinking configuration
        llm_kwargs = self._get_provider_kwargs()

        # Add callbacks to kwargs if provided (passed to LLM constructor)
        if self.callbacks:
            llm_kwargs["callbacks"] = self.callbacks

        # Optional: route nodes through a personal Claude Pro/Max subscription
        # via the Claude Agent SDK. `deep_think_provider_override` covers the
        # deep nodes (Research / Portfolio Manager); `quick_think_provider_override`
        # covers the quick nodes (7 tool-using analysts + Bull/Bear / trader /
        # risk debaters). Both on ⇒ every node runs on the subscription. Off by
        # default — behaviour is unchanged when both are None.
        deep_on = self.config.get("deep_think_provider_override") == "claude_agent_sdk"
        quick_on = self.config.get("quick_think_provider_override") == "claude_agent_sdk"

        # F-004 guardrail: ANTHROPIC_API_KEY outranks the subscription OAuth token
        # and would silently bill the pay-per-token API instead of the subscription.
        # Refuse to start rather than surprise-bill the user.
        if (deep_on or quick_on) and os.getenv("ANTHROPIC_API_KEY"):
            # 该 key 优先级高于订阅凭据，泄进 Agent SDK 子进程就会悄悄走按 token
            # 计费的 API。客户端已在子进程环境里把它显式置空，所以这里**不再一律
            # 中止**——否则把 anthropic 用作降级 provider 就成了死结：留着 key 启动
            # 被拦，删掉 key 又会在撞额度真要降级时认证失败。
            logger.warning(
                "ANTHROPIC_API_KEY is set while the claude_agent_sdk override is on. "
                "It is stripped from the Agent SDK subprocess so subscription quota is "
                "used, and kept in this process only so an `anthropic` fallback can "
                "still authenticate. If you did not intend to keep a paid Anthropic "
                "fallback, unset it."
            )

        # 降级配置必须成对给：只改 provider 不改 model，会把主 provider 的模型名
        # 配到另一家去（如 AnthropicClient(model="deepseek-chat")），而这条路径
        # **恰好在撞额度、最需要它工作的时候才被走到**——那时再炸就太晚了。
        # 启动时就校验，而不是留到运行中。
        _fb_provider = self.config.get("agent_sdk_fallback_provider")
        _fb_model = self.config.get("agent_sdk_fallback_model")
        if (deep_on or quick_on) and bool(_fb_provider) != bool(_fb_model):
            missing = "agent_sdk_fallback_model" if _fb_provider else "agent_sdk_fallback_provider"
            given = "agent_sdk_fallback_provider" if _fb_provider else "agent_sdk_fallback_model"
            raise ValueError(
                f"{given} is set but {missing} is not — the two must be configured "
                f"together. Otherwise the fallback pairs one provider with another "
                f"provider's model name and fails exactly when the subscription hits "
                f"its quota. Set both, or leave both unset to fall back to "
                f"llm_provider + its own model."
            )

        def _make_client(override_on, sdk_model_key, fallback_model_key):
            """Build a subscription-backed client when overridden, else the normal
            llm_provider client. Fallback rejoins the paid provider on quota/failure."""
            if override_on:
                # backend_url 是为 llm_provider 配的端点。显式指定了**另一家**
                # provider 做降级时不能把它带过去（例如把 anthropic 降级请求发到
                # MiniMax 网关），否则同样是撞额度那一刻才炸。None ⇒ 该 provider
                # 用自己的默认端点。
                # provider 比较一律 strip+lower：配成 "DeepSeek" 时**同一家**会被判成
                # 跨厂商，`backend_url` 就被扔掉，降级请求发去该 provider 的默认端点
                # ——同样是撞额度那一刻才炸。
                _fb_norm = str(_fb_provider or "").strip().lower()
                _main_norm = str(self.config["llm_provider"] or "").strip().lower()
                cross_provider = bool(_fb_norm) and _fb_norm != _main_norm
                _fb_effective = _fb_norm or _main_norm
                fallback_spec = {
                    "provider": _fb_effective,
                    "model": _fb_model or self.config[fallback_model_key],
                    "base_url": None if cross_provider else self.config.get("backend_url"),
                    # 带上 callbacks：降级意味着**开始计费**，此时统计/成本回调
                    # 反而看不到这些调用的话，恰好在花钱的时候统计是瞎的。
                    **({"callbacks": self.callbacks} if self.callbacks else {}),
                    # 用户显式配的输出上限也要带过去。否则撞额度降级之后，降级
                    # provider 用它自己的默认上限，报告照样被截断——而这正是
                    # 用户配 max_tokens 想避免的事（#91）。
                    **({"max_tokens": self.config["max_tokens"]}
                       if self.config.get("max_tokens") else {}),
                    # 超时与应用层重试同样要带过去，理由和上面两条一样：降级是
                    # **撞额度那一刻**才走到的路径，而降级目标往往就是一个 OpenAI
                    # 兼容网关——正是 #100 那个"永不返回"的洞所在。漏带的话，这个
                    # 挂死会恰好在最需要它工作的时候原样复现。
                    # 判据按 `_fb_effective`（真正的目标）算，不是按 llm_provider。
                    **self._resilience_kwargs(_fb_effective),
                }
                return create_llm_client(
                    provider="claude_agent_sdk",
                    model=self.config[sdk_model_key],
                    base_url=self.config.get("backend_url"),
                    fallback_spec=fallback_spec,
                    # 订阅**主路径**自己也要超时。它不走 LangChain 客户端，所以
                    # v0.5.19 给所有 provider 加的那份 timeout 一点都罩不到它——
                    # 上面 fallback_spec 里那个只在**已经降级之后**才生效，
                    # 而卡死恰恰发生在降级之前。判据按 "claude_agent_sdk" 自己算：
                    # 它不是 OpenAI 兼容客户端，只该拿 timeout，不该拿应用层重试。
                    **self._resilience_kwargs("claude_agent_sdk"),
                )
            return create_llm_client(
                provider=self.config["llm_provider"],
                model=self.config[fallback_model_key],
                base_url=self.config.get("backend_url"),
                **llm_kwargs,
            )

        deep_client = _make_client(deep_on, "agent_sdk_model", "deep_think_llm")
        quick_client = _make_client(quick_on, "agent_sdk_quick_model", "quick_think_llm")

        self.deep_thinking_llm = deep_client.get_llm()
        self.quick_thinking_llm = quick_client.get_llm()

        # Normalized runtime metadata for new callers (CLI --json, smoke,
        # future budget/compaction code).  Agents still receive the LangChain
        # model below, so bind_tools / with_structured_output / ToolNode keep
        # working exactly as before.
        self.deep_runtime = ModelRuntime.from_client(
            deep_client,
            provider="claude_agent_sdk" if deep_on else self.config["llm_provider"],
            model=self.config["agent_sdk_model"] if deep_on else self.config["deep_think_llm"],
            base_url=self.config.get("backend_url"),
            langchain_model=self.deep_thinking_llm,
            max_output_tokens=self.config.get("max_tokens"),
        )
        self.quick_runtime = ModelRuntime.from_client(
            quick_client,
            provider="claude_agent_sdk" if quick_on else self.config["llm_provider"],
            model=self.config["agent_sdk_quick_model"] if quick_on else self.config["quick_think_llm"],
            base_url=self.config.get("backend_url"),
            langchain_model=self.quick_thinking_llm,
            max_output_tokens=self.config.get("max_tokens"),
        )
        self.model_runtimes = {
            "deep": self.deep_runtime,
            "quick": self.quick_runtime,
        }

        # 可选：给单个角色指定模型（#39）。不配 = 完全维持 quick/deep 两档的原行为。
        self.role_llms = self._build_role_llms(
            llm_kwargs, deep_on or quick_on, selected_analysts
        )
        self.role_runtimes = self._build_role_runtimes()

        self.memory_log = TradingMemoryLog(self.config)
        self.structured_memory = StructuredMemoryLog(self.config)

        # Create tool nodes
        self.tool_nodes = self._create_tool_nodes()

        # Initialize components
        self.conditional_logic = ConditionalLogic(
            max_debate_rounds=self.config["max_debate_rounds"],
            max_risk_discuss_rounds=self.config["max_risk_discuss_rounds"],
        )
        self.graph_setup = GraphSetup(
            self.quick_runtime,
            self.deep_runtime,
            self.tool_nodes,
            self.conditional_logic,
            resolve_llm=self.role_runtimes.get,
        )

        self.propagator = Propagator(
            max_recur_limit=self.config.get("max_recur_limit", 100)
        )
        self.reflector = Reflector(self.quick_runtime)
        self.signal_processor = SignalProcessor(self.quick_runtime)

        # State tracking
        self.curr_state = None
        self.ticker = None
        self.log_states_dict = {}  # date to full state dict

        # Set up the graph: keep the workflow for recompilation with a checkpointer.
        self.workflow = self.graph_setup.setup_graph(selected_analysts)
        self.graph = self.workflow.compile()
        self._checkpointer_ctx = None

    def _build_role_llms(
        self,
        llm_kwargs: Dict[str, Any],
        subscription_on: bool,
        selected_analysts=None,
    ) -> Dict[str, Any]:
        """按 `config["role_llms"]` 给单个角色单独建 LLM（#39）。

        默认是空表 —— 不配任何角色时行为与以前完全一致（全部走 quick/deep 两档）。
        配了才有意义：让多空辩手用不同厂商的模型，避免同源模型互相不反驳。

        相同 (provider, model, endpoint) 的角色复用同一个实例，不会因为写了 7 个
        角色就建 7 条连接。
        """
        specs = self.config.get("role_llms") or {}
        if not specs:
            return {}

        unknown = sorted(set(specs) - set(ROLE_KEYS))
        if unknown:
            raise ValueError(
                f"role_llms 里有无法识别的角色名：{unknown}。"
                f"合法角色：{', '.join(ROLE_KEYS)}。"
                f"（写错的角色名如果被静默忽略，你会以为配置生效了，实际没有。）"
            )

        # 没被选中的分析师不会进图，就别为它建模型：那会让一个**永远不执行**的节点
        # 因为缺 API key 或缺可选依赖，把一次本来完全正常的分析在启动时就打断。
        if selected_analysts is not None:
            active = set(selected_analysts)
            skipped = [r for r in specs if r in _ANALYST_ROLES and r not in active]
            if skipped:
                specs = {k: v for k, v in specs.items() if k not in skipped}
                logger.info(
                    "role_llms: 跳过未选中的分析师角色 %s（不建模型）",
                    ", ".join(sorted(skipped)),
                )
            if not specs:
                return {}

        if subscription_on:
            # 订阅覆盖是为了不产生 API 账单，这里显式点名哪些角色会绕开它去计费，
            # 不能让人以为"全部走订阅"却在某几个角色上悄悄花钱。
            logger.warning(
                "role_llms 为以下角色单独指定了模型，它们会绕开 claude_agent_sdk "
                "订阅覆盖、按 token 计费：%s", ", ".join(sorted(specs)),
            )

        main_provider = self.config["llm_provider"]
        cache: Dict[tuple, Any] = {}
        resolved: Dict[str, Any] = {}
        for role, spec in specs.items():
            if not isinstance(spec, dict) or not spec.get("model"):
                raise ValueError(
                    f"role_llms['{role}'] 必须是带 model 的字典，"
                    f'例如 {{"provider": "deepseek", "model": "deepseek-chat"}}。'
                )
            provider = spec.get("provider") or main_provider
            # role_llms 的 provider 是用户手写的自由字符串（README 通篇写作
            # "DeepSeek"）。下面四处判据 —— base_url / 专属参数 / 韧性参数 / 缓存键
            # —— 必须用**同一个**归一化结果，否则会出现"这处算同一家、那处算跨厂商"。
            # 口径与 factory.create_llm_client 一致：strip().lower()。
            provider_norm = provider.strip().lower()
            main_norm = str(main_provider or "").strip().lower()
            # backend_url 是给主 provider 配的端点。换了厂商还把它带过去，请求就会
            # 发到另一家的网关（和 agent_sdk 降级那里同一个坑）。None = 用该
            # provider 自己的默认端点。
            if "backend_url" in spec:
                base_url = spec["backend_url"]
            elif provider_norm == main_norm:
                base_url = self.config.get("backend_url")
            else:
                base_url = None

            # 主 provider 的**专属**参数不能带给另一家：openai 的
            # `reasoning_effort`、google 的 `thinking_level`、anthropic 的 `effort`
            # 都是各家私有的，塞进 qwen / glm / 自建网关的请求体里可能直接被拒。
            # 通用参数（max_tokens / callbacks 等）保留。
            # `dict(...)` 是防御性的：下面要 pop 韧性键，同名分支直接复用引用就会
            # 就地改掉调用方的 llm_kwargs。**当前观察不到后果**（主 quick/deep 两个
            # 客户端已在本方法之前建好），所以没有测试钉它；留着是为了别人挪动建
            # 客户端的顺序时不会踩到。
            role_kwargs = (
                dict(llm_kwargs) if provider_norm == main_norm
                else {k: v for k, v in llm_kwargs.items()
                      if k not in _PROVIDER_SPECIFIC_KWARGS}
            )
            # 超时/重试按**这个角色的** provider 重算，不沿用主 provider 的那份：
            # 主 anthropic + bull=deepseek 时，deepseek 角色本该拿到应用层退避重试
            # （它的 SDK 重试被我们置 0 了）；反方向则绝不能把 max_retries=0 套到
            # anthropic 头上。两个方向都只有按目标算才对。
            for key in _RESILIENCE_KWARGS:
                role_kwargs.pop(key, None)
            role_kwargs.update(self._resilience_kwargs(provider_norm))

            key = (provider_norm, spec["model"], base_url, spec.get("api_key"))
            if key not in cache:
                client_kwargs = dict(role_kwargs)
                if spec.get("api_key"):
                    client_kwargs["api_key"] = spec["api_key"]
                cache[key] = create_llm_client(
                    provider=provider,
                    model=spec["model"],
                    base_url=base_url,
                    **client_kwargs,
                ).get_llm()
            resolved[role] = cache[key]

        logger.info(
            "role_llms: %d 个角色单独配置，实际建了 %d 个模型实例",
            len(resolved), len(cache),
        )
        return resolved

    def _build_role_runtimes(self) -> Dict[str, ModelRuntime]:
        """Wrap already-built role LLMs with provider/model metadata.

        ``_build_role_llms`` deliberately returns plain LangChain models so
        existing graph code and tests stay unchanged.  This method only adds
        the normalized descriptor; it never calls ``get_llm`` again.
        """
        role_llms = getattr(self, "role_llms", None) or {}
        if not role_llms:
            return {}
        specs = self.config.get("role_llms") or {}
        main_provider = str(self.config.get("llm_provider") or "").strip().lower()
        runtimes: Dict[str, ModelRuntime] = {}
        for role, llm in role_llms.items():
            spec = specs.get(role) or {}
            provider = str(spec.get("provider") or self.config.get("llm_provider") or "").strip().lower()
            model = str(spec.get("model") or "")
            if not provider or not model:
                continue
            if "backend_url" in spec:
                base_url = spec.get("backend_url")
            elif provider == main_provider:
                base_url = self.config.get("backend_url")
            else:
                base_url = None
            try:
                runtimes[role] = ModelRuntime.from_client(
                    None,  # metadata-only; the LangChain model is supplied below
                    provider=provider,
                    model=model,
                    base_url=base_url,
                    langchain_model=llm,
                    max_output_tokens=self.config.get("max_tokens"),
                )
            except Exception as exc:  # noqa: BLE001 - metadata must not block startup
                logger.debug("Could not build runtime descriptor for role %s: %s", role, exc)
        return runtimes

    def runtime_for(self, role: str) -> ModelRuntime:
        """Return the normalized runtime for a role (falls back to quick/deep)."""
        role_runtimes = getattr(self, "role_runtimes", None) or {}
        if role in role_runtimes:
            return role_runtimes[role]
        return self.model_runtimes["deep" if role in DEEP_ROLES else "quick"]

    def _resilience_kwargs(self, target_provider: Any) -> Dict[str, Any]:
        """超时与重试参数 —— 按**目标 provider** 算，而不是按 `llm_provider`。

        这份 kwargs 有三个消费方（主客户端 / 订阅降级 fallback_spec / role_llms），
        每一个都可能指向**不同的** provider，所以判据必须跟着目标走，不能当成
        共享字典的一个属性（v0.5.19：三个调用点各自调本方法）。

        · `timeout` —— **所有 provider 都给**。这不是 OpenAI 专属问题：
          langchain 的三个封装层（ChatOpenAI / ChatAnthropic / AzureChatOpenAI）
          在用户没给超时时都把 `None` **显式**传给底层 SDK，而 httpx 收到显式
          `None` 的语义是"不设超时"，不是"用 SDK 默认值"。实测构造出来的对象：
              不给 timeout → client.timeout=None（无限等）
              给 timeout=150 → client.timeout=150.0
          所以"另几家 SDK 本来就有 600 秒读超时"是假的 —— 那是**裸 SDK**
          的常量，本项目一次都没走过裸 SDK。不给超时 = 给它们重开 #100 那个
          "进程活着、零输出、永不返回"的洞。
        · `max_retries=0` + `app_retries` / `app_retry_delay` —— **只给走
          OpenAIClient 的 provider**。应用层退避重试只在 NormalizedChatOpenAI 里
          实现；给别家注入 `max_retries=0` 等于静默关掉它们 SDK 自带的重试，
          而 `app_retries` 它们根本不读。
        """
        provider = str(target_provider or "").strip().lower()
        kwargs: Dict[str, Any] = {}

        timeout = self.config.get("llm_timeout")
        if timeout is not None:
            kwargs["timeout"] = timeout

        if provider in _OPENAI_COMPATIBLE:
            kwargs["max_retries"] = 0
            kwargs["app_retries"] = self.config.get("llm_max_retries", 3)
            kwargs["app_retry_delay"] = self.config.get("llm_retry_delay", 5)

        return kwargs

    def _get_provider_kwargs(self) -> Dict[str, Any]:
        """Get provider-specific kwargs for LLM client creation."""
        kwargs = {}
        provider = self.config.get("llm_provider", "").strip().lower()

        # 与 provider 无关：单次回复的输出上限。撞上它就是报告写一半被截断（#91）。
        max_tokens = self.config.get("max_tokens")
        if max_tokens:
            kwargs["max_tokens"] = max_tokens

        # 项目级 LLM 请求超时/重试（#300705 静默卡死兜底）。
        kwargs.update(self._resilience_kwargs(provider))

        # OpenCode Go routes text requests by a stable session id.  Use the
        # per-run evidence id so one analysis is one routing/caching session;
        # direct callers without one fall back to env / a process-scoped uuid.
        kwargs["opencode_session"] = (
            self.config.get("evidence_run_id")
            or self.config.get("session_id")
            or ""
        )

        if provider == "google":
            thinking_level = self.config.get("google_thinking_level")
            if thinking_level:
                kwargs["thinking_level"] = thinking_level

        elif provider in OPENAI_COMPATIBLE_PROVIDERS or provider == "azure":
            # `openai_reasoning_effort` is not OpenAI-only: opencodego,
            # deepseek, qwen, glm and other compatible gateways accept the same
            # field.  Before this branch only provider == "openai" forwarded it,
            # so `--reasoning-effort low` was silently ignored on opencodego and
            # the model could spend 40+ minutes thinking.
            reasoning_effort = self.config.get("openai_reasoning_effort")
            if reasoning_effort:
                kwargs["reasoning_effort"] = reasoning_effort

        elif provider == "anthropic":
            effort = self.config.get("anthropic_effort")
            if effort:
                kwargs["effort"] = effort

        # config 里显式配 max_tokens 可覆盖全局默认（优先级最高）。
        # 读取入口在 llm_clients/factory.py（setdefault 不覆盖显式传入值）。
        mt = self.config.get("max_tokens")
        if mt:
            try:
                kwargs["max_tokens"] = int(mt)
            except (TypeError, ValueError):
                logger.warning("config 里 max_tokens=%r 不是整数，忽略", mt)

        return kwargs

    def _create_tool_nodes(self) -> Dict[str, ToolNode]:
        """Create ToolNodes from the same ANALYST_TOOLSETS registry as analysts.

        Each ToolNode must match the analyst's bind_tools list exactly.  Keeping
        both sides derived from one registry removes the old four-list drift.
        """
        return {
            role: ToolNode(
                list(ANALYST_TOOLSETS[role]),
                wrap_tool_call=make_tool_call_recorder(role),
            )
            for role in ANALYST_TOOLSETS
        }

    def _fetch_returns(
        self, ticker: str, trade_date: str, holding_days: int = 5
    ) -> Tuple[Optional[float], Optional[float], Optional[int]]:
        from .returns import fetch_returns

        return fetch_returns(ticker, trade_date, holding_days)

    def _resolve_pending_entries(self, ticker: str) -> None:
        """Resolve pending log entries for ticker at the start of a new run.

        Fetches returns for each same-ticker pending entry, generates reflections,
        then writes all updates in a single atomic batch write to avoid redundant I/O.
        Skips entries whose price data is not yet available (too recent or delisted).

        Trade-off: only same-ticker entries are resolved per run.  Entries for
        other tickers accumulate until that ticker is run again.
        """
        pending = [e for e in self.memory_log.get_pending_entries() if e["ticker"] == ticker]
        if not pending:
            return

        updates = []
        for entry in pending:
            raw, alpha, days = self._fetch_returns(ticker, entry["date"])
            if raw is None:
                continue  # price not available yet — try again next run
            reflection = self.reflector.reflect_on_final_decision(
                final_decision=entry.get("decision", ""),
                raw_return=raw,
                alpha_return=alpha,
            )
            updates.append({
                "ticker": ticker,
                "trade_date": entry["date"],
                "raw_return": raw,
                "alpha_return": alpha,
                "holding_days": days,
                "reflection": reflection,
            })

        if updates:
            self.memory_log.batch_update_with_outcomes(updates)

    def _fetch_return_observation(
        self,
        ticker: str,
        trade_date: str,
        holding_days: int = 5,
        benchmark: str = "000300",
    ):
        """Rich observation used by structured memory (prices + basis)."""
        from .returns import fetch_return_observation

        return fetch_return_observation(
            ticker, trade_date, holding_days, benchmark=benchmark
        )

    def _migrate_legacy_pending(self) -> None:
        """Seed structured memory from Markdown entries written before it existed.

        The old log only knows the trade date, so it becomes ``recorded`` too;
        that is the conservative choice for point-in-time recall (the entry is
        never visible before the day it was about).
        """
        memory = getattr(self, "structured_memory", None)
        if not isinstance(memory, StructuredMemoryLog) or not memory.enabled:
            return
        try:
            pending = self.memory_log.get_pending_entries()
            existing = {
                str(item.get("id"))
                for item in memory.fold()["decisions"]
            }
        except Exception as exc:
            logger.warning("Could not read legacy pending entries: %s", str(exc)[:200])
            return
        for entry in pending:
            ticker = str(entry.get("ticker") or "")
            trade_date = str(entry.get("date") or "")[:10]
            if not ticker or not trade_date:
                continue
            if memory.decision_id(ticker, trade_date) in existing:
                continue
            parsed = parse_decision_markdown(str(entry.get("decision") or ""))
            memory.store_decision(
                ticker=ticker,
                trade_date=trade_date,
                rating=str(entry.get("rating") or parsed["rating"]),
                thesis=parsed["thesis"],
                horizon=parsed["horizon"],
                recorded=trade_date,
                position_ratings=parsed.get("position_ratings"),
                calibration=parsed.get("calibration"),
            )

    def _settle_structured_memory(self) -> None:
        """Settle due decisions across tickers, then mirror them to Markdown.

        Unlike the legacy same-ticker resolver this walks every structured
        decision, so a name analysed once no longer stays pending forever.
        Both the number of decisions and the number of paid lesson calls are
        capped per run.
        """
        memory = getattr(self, "structured_memory", None)
        if not isinstance(memory, StructuredMemoryLog) or not memory.enabled:
            return

        self._migrate_legacy_pending()

        try:
            limit = int(self.config.get("memory_settlements_per_run", 5) or 0)
        except (TypeError, ValueError):
            limit = 5
        if limit <= 0:
            return
        try:
            lesson_cap = int(self.config.get("memory_lessons_per_run", 2) or 0)
        except (TypeError, ValueError):
            lesson_cap = 2

        updates: list[dict] = []
        lessons_done = 0
        for decision in memory.due_decisions(
            limit=limit, include_lessons=lesson_cap > 0
        ):
            decision_id = str(decision.get("id") or "")
            ticker = str(decision.get("ticker") or "")
            effective = str(decision.get("effective") or "")[:10]
            views = decision.get("horizon_views") or {}
            benchmark = str(
                (decision.get("observation") or {}).get("benchmark")
                or "000300"
            )
            settled_updates: list[tuple[str, Any]] = []
            try:
                for horizon in memory.horizons_for(decision):
                    if horizon in memory.outcomes_by_horizon(decision_id):
                        continue
                    if horizon == "legacy":
                        sessions = int(
                            (decision.get("observation") or {}).get("sessions")
                            or 5
                        )
                        markdown_horizon = None
                    else:
                        sessions = int(horizon[:-1])
                        markdown_horizon = horizon
                    observation = self._fetch_return_observation(
                        ticker,
                        effective,
                        sessions,
                        benchmark=benchmark,
                    )
                    if observation is None:
                        if memory.is_old_enough_to_give_up(decision):
                            reason = (
                                "no final prices after "
                                f"{memory.give_up_days} days"
                            )
                            memory.record_outcome(
                                decision_id,
                                {
                                    "state": "unsettleable",
                                    "reason": reason,
                                    "resolved": decision.get("recorded")
                                    or effective,
                                },
                                horizon=markdown_horizon,
                            )
                            self.memory_log.mark_unsettleable(
                                ticker,
                                effective,
                                reason,
                                horizon=markdown_horizon,
                            )
                        continue
                    memory.record_outcome(
                        decision_id,
                        observation.as_dict(),
                        horizon=markdown_horizon,
                    )
                    settled_updates.append((horizon, observation))

                outcome = memory.outcome_for(decision_id)
                by_horizon = memory.outcomes_by_horizon(decision_id)
                all_required = all(
                    horizon in by_horizon
                    for horizon in memory.horizons_for(decision)
                )
                if (
                    all_required
                    and outcome
                    and outcome.get("state") == "settled"
                    and memory.lesson_for(decision_id) is None
                    and lessons_done < lesson_cap
                ):
                    try:
                        lesson = self.reflector.reflect_on_settled_decision(
                            decision, outcome
                        )
                    except Exception as exc:  # a lesson is optional
                        logger.warning(
                            "Structured memory lesson failed for %s: %s",
                            decision_id,
                            str(exc)[:200],
                        )
                        lesson = ""
                    if lesson:
                        memory.record_lesson(
                            decision_id,
                            lesson,
                            model=str(self.config.get("deep_think_llm") or ""),
                            resolved=outcome.get("resolved"),
                        )
                        lessons_done += 1

                lesson = memory.lesson_for(decision_id)
                for horizon, observation in settled_updates:
                    reflection = (
                        str(lesson.get("text"))
                        if lesson
                        else (
                            "Settled: "
                            f"{float(observation.raw or 0.0):+.1%} raw, "
                            f"{float(observation.alpha or 0.0):+.1%} alpha "
                            f"over {observation.actual_days} sessions."
                        )
                    )
                    updates.append(
                        {
                            "ticker": ticker,
                            "trade_date": effective,
                            "raw_return": float(observation.raw or 0.0),
                            "alpha_return": float(observation.alpha or 0.0),
                            "holding_days": int(observation.actual_days),
                            "reflection": reflection,
                            "horizon": None if horizon == "legacy" else horizon,
                        }
                    )
            except Exception as exc:
                logger.warning(
                    "Structured memory settlement failed for %s: %s",
                    decision_id,
                    str(exc)[:200],
                )

        if updates:
            self.memory_log.batch_update_with_outcomes(updates)

    def _past_context_for(self, company_name: str, trade_date: str) -> str:
        """Point-in-time memory for the PM prompt.

        The legacy Markdown log has no settlement timestamp, so its reflection
        may contain an outcome that happened after a historical analysis date.
        Use it only for a current/future run; historical replays rely on the
        structured store, which filters by ``recorded`` and ``resolved``.
        """
        structured = getattr(self, "structured_memory", None)
        if isinstance(structured, StructuredMemoryLog):
            context = structured.get_past_context(
                company_name, as_of=str(trade_date)
            )
            if context:
                return context
        if str(trade_date)[:10] >= date.today().isoformat():
            return self.memory_log.get_past_context(company_name)
        return ""

    def _memory_context_for(self, company_name: str, trade_date: str) -> str:
        """Compact memory for analysts and the debate, not the PM's full context."""
        structured = getattr(self, "structured_memory", None)
        if isinstance(structured, StructuredMemoryLog) and structured.enabled:
            context = structured.get_past_context(
                company_name,
                as_of=str(trade_date),
                n_same=3,
                n_cross=2,
                max_chars=2_000,
            )
            if context:
                return context
        # Legacy Markdown has no settlement timestamp; only use it for a
        # current/future run, never for a historical replay.
        if str(trade_date)[:10] >= date.today().isoformat():
            return self.memory_log.get_past_context(company_name)[:2_000]
        return ""

    def propagate(self, company_name, trade_date):
        """Run the trading agents graph for a company on a specific date.

        When ``checkpoint_enabled`` is set in config, the graph is recompiled
        with a per-ticker SqliteSaver so a crashed run can resume from the last
        successful node on a subsequent invocation with the same ticker+date.
        """
        return self._run_graph(company_name, trade_date)

    def prepare_graph_run(
        self,
        company_name,
        trade_date,
        callbacks: Optional[List] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any], Optional[int]]:
        """Prepare graph input/args for a fresh or resumed run.

        Returns ``(initial_state, args, checkpoint_step)``. When a checkpoint
        already exists, ``initial_state`` is ``None`` so LangGraph resumes the
        existing thread instead of replaying completed nodes.
        """
        self.ticker = company_name

        # A crashed run may leave memoized results behind; a new run must not
        # reuse them even when it has the same ticker/date.
        from tradingagents.dataflows import run_memo

        run_memo.clear(
            run_memo.scope_for(
                company_name,
                trade_date,
                str(self.config.get("evidence_run_id") or ""),
            )
        )

        # Settle structured memory across tickers, then let the legacy
        # same-ticker resolver handle entries written before the JSONL store
        # existed.  Structured outcomes already mirror into the Markdown log,
        # so this second call only sees genuinely old pending entries.
        self._settle_structured_memory()
        self._resolve_pending_entries(company_name)

        checkpoint_enabled = self.config.get("checkpoint_enabled")
        resume_step = None

        # Recompile with a checkpointer if the user opted in.
        if checkpoint_enabled:
            try:
                maintenance_checkpoints(self.config["data_cache_dir"])
            except Exception:
                pass
            self._checkpointer_ctx = get_checkpointer(
                self.config["data_cache_dir"], company_name
            )
            saver = self._checkpointer_ctx.__enter__()
            self.graph = self.workflow.compile(checkpointer=saver)

            resume_step = checkpoint_step(
                self.config["data_cache_dir"], company_name, str(trade_date)
            )
            if resume_step is not None:
                logger.info(
                    "Resuming from step %d for %s on %s",
                    resume_step,
                    company_name,
                    trade_date,
                )
            else:
                logger.info("Starting fresh for %s on %s", company_name, trade_date)

        args = self.propagator.get_graph_args(callbacks=callbacks)

        # Inject thread_id so same ticker+date resumes, different date starts fresh.
        if checkpoint_enabled:
            tid = thread_id(company_name, str(trade_date))
            args.setdefault("config", {}).setdefault("configurable", {})["thread_id"] = tid

        if checkpoint_enabled and resume_step is not None:
            return None, args, resume_step

        # Initialize state only for fresh runs. Passing a new initial state to
        # LangGraph would start a new run and replay completed nodes.
        if not self.config.get("evidence_append"):
            reset_missing_tasks_for_run(
                company_name,
                str(trade_date),
                str(self.config.get("evidence_run_id") or ""),
            )
            reset_evidence_for_run(
                company_name,
                str(trade_date),
                str(self.config.get("evidence_run_id") or ""),
            )
        past_context = self._past_context_for(company_name, trade_date)
        memory_context = self._memory_context_for(company_name, trade_date)
        init_agent_state = self.propagator.create_initial_state(
            company_name,
            trade_date,
            past_context=past_context,
            memory_context=memory_context,
            evidence_run_id=str(self.config.get("evidence_run_id") or ""),
            analysis_budget=new_analysis_budget(self.config),
            selected_analysts=getattr(self, "selected_analysts", None),
        )
        return init_agent_state, args, resume_step

    def finalize_graph_run(self, company_name, trade_date, final_state):
        """Persist a completed run and clear its checkpoint."""
        if final_state.get("final_trade_decision"):
            from tradingagents.agents.utils.report_consistency import (
                append_residual_conflict_warning,
            )

            checked_decision = append_residual_conflict_warning(
                str(final_state.get("final_trade_decision") or ""),
                final_state.get("quality_conflicts", []),
            )
            if checked_decision != final_state.get("final_trade_decision"):
                final_state["final_trade_decision"] = checked_decision
                risk_state = final_state.get("risk_debate_state")
                if isinstance(risk_state, dict):
                    risk_state["judge_decision"] = checked_decision
        run_id = str(
            final_state.get("evidence_run_id")
            or self.config.get("evidence_run_id")
            or ""
        )
        attach_missing_data_snapshot(
            final_state,
            company_name,
            str(trade_date),
            run_id=run_id,
        )
        attach_evidence_snapshot(
            final_state, company_name, str(trade_date), run_id
        )
        final_state["run_metrics"] = finalize_run_metrics(run_id, final_state)
        self.curr_state = final_state

        # Log state to disk.
        self._log_state(trade_date, final_state)
        mark_resolved_tasks_consumed(company_name, str(trade_date), run_id)

        # Store decision for deferred reflection.  The Markdown log keeps the
        # full prose (and remains what `tradingagents performance` reads); the
        # structured JSONL adds rating/thesis/horizon and later the outcome.
        self.memory_log.store_decision(
            ticker=company_name,
            trade_date=trade_date,
            final_trade_decision=final_state["final_trade_decision"],
        )
        structured = getattr(self, "structured_memory", None)
        if isinstance(structured, StructuredMemoryLog):
            parsed = parse_decision_markdown(final_state["final_trade_decision"])
            structured.store_decision(
                ticker=company_name,
                trade_date=trade_date,
                rating=parsed["rating"],
                thesis=parsed["thesis"],
                horizon=parsed["horizon"],
                model=str(self.config.get("deep_think_llm") or ""),
                position_ratings=parsed.get("position_ratings"),
                calibration=parsed.get("calibration"),
            )

        # Close the checkpointer connection before deleting its DB; on Windows
        # an open SQLite handle blocks unlinking an empty checkpoint file.
        if self._checkpointer_ctx is not None:
            try:
                self._checkpointer_ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._checkpointer_ctx = None
            self.graph = self.workflow.compile()

        # Clear checkpoint on successful completion to avoid stale state.
        if self.config.get("checkpoint_enabled"):
            clear_checkpoint(
                self.config["data_cache_dir"], company_name, str(trade_date)
            )

        from tradingagents.dataflows import run_memo

        run_memo.clear(run_memo.scope_for(company_name, trade_date, run_id))

        return self.process_signal(final_state["final_trade_decision"])

    def close_graph_run(self) -> None:
        """Close the active checkpointer context, if any."""
        run_id = str(self.config.get("evidence_run_id") or "")
        drop_run_metrics(run_id)
        from tradingagents.dataflows import run_memo

        if run_id:
            run_memo.clear(run_id)
        if self._checkpointer_ctx is not None:
            self._checkpointer_ctx.__exit__(None, None, None)
            self._checkpointer_ctx = None
            self.graph = self.workflow.compile()

    def _run_graph(self, company_name, trade_date):
        """Execute the graph and write the resulting state to disk and memory log."""
        init_agent_state, args, _ = self.prepare_graph_run(company_name, trade_date)

        try:
            if self.debug:
                trace = []
                for chunk in self.graph.stream(init_agent_state, **args):
                    if len(chunk["messages"]) == 0:
                        pass
                    else:
                        chunk["messages"][-1].pretty_print()
                        trace.append(chunk)
                final_state = trace[-1]
            else:
                final_state = self.graph.invoke(init_agent_state, **args)

            signal = self.finalize_graph_run(company_name, trade_date, final_state)
            return final_state, signal
        finally:
            self.close_graph_run()

    def _log_state(self, trade_date, final_state):
        """Log the final state to a JSON file."""
        self.log_states_dict[str(trade_date)] = {
            "company_of_interest": final_state["company_of_interest"],
            "trade_date": final_state["trade_date"],
            "market_report": final_state["market_report"],
            "sentiment_report": final_state["sentiment_report"],
            "news_report": final_state["news_report"],
            "fundamentals_report": final_state["fundamentals_report"],
            "policy_report": final_state.get("policy_report", ""),
            "hot_money_report": final_state.get("hot_money_report", ""),
            "lockup_report": final_state.get("lockup_report", ""),
            "missing_data_tasks": final_state.get("missing_data_tasks", []),
            "missing_data_complete": final_state.get("missing_data_complete", True),
            "missing_data_requires_reanalysis": final_state.get("missing_data_requires_reanalysis", False),
            "missing_data_updated_at": final_state.get("missing_data_updated_at"),
            "missing_data_run_id": final_state.get("missing_data_run_id", ""),
            "data_quality_summary": final_state.get("data_quality_summary", ""),
            "quality_conflicts": final_state.get("quality_conflicts", []),
            "market_regime": final_state.get("market_regime", ""),
            "evidence_records": final_state.get("evidence_records", []),
            "evidence_sources": final_state.get("evidence_sources", []),
            "evidence_count": final_state.get("evidence_count", 0),
            "evidence_run_id": final_state.get("evidence_run_id", ""),
            "analysis_budget": final_state.get("analysis_budget", {}),
            "run_metrics": final_state.get("run_metrics", {}),
            "investment_debate_state": {
                "bull_history": final_state["investment_debate_state"]["bull_history"],
                "bear_history": final_state["investment_debate_state"]["bear_history"],
                "history": final_state["investment_debate_state"]["history"],
                "current_response": final_state["investment_debate_state"][
                    "current_response"
                ],
                "judge_decision": final_state["investment_debate_state"][
                    "judge_decision"
                ],
            },
            "trader_investment_decision": final_state["trader_investment_plan"],
            "risk_debate_state": {
                "aggressive_history": final_state["risk_debate_state"]["aggressive_history"],
                "conservative_history": final_state["risk_debate_state"]["conservative_history"],
                "neutral_history": final_state["risk_debate_state"]["neutral_history"],
                "history": final_state["risk_debate_state"]["history"],
                "judge_decision": final_state["risk_debate_state"]["judge_decision"],
            },
            "investment_plan": final_state["investment_plan"],
            "final_trade_decision": final_state["final_trade_decision"],
        }

        # Save to file. Reject ticker values that would escape the
        # results directory when joined as a path component.
        safe_ticker = safe_ticker_component(self.ticker)
        directory = Path(self.config["results_dir"]) / safe_ticker / "TradingAgentsStrategy_logs"
        directory.mkdir(parents=True, exist_ok=True)

        log_path = directory / f"full_states_log_{trade_date}.json"
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(self.log_states_dict[str(trade_date)], f, indent=4)

    def process_signal(self, full_signal):
        """Process a signal to extract the core decision."""
        return self.signal_processor.process_signal(full_signal)
