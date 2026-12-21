"""TradingAgents A股分析 — Streamlit Web UI."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# override=True：让 .env 的值优先于进程里可能残留的空/旧环境变量（#66）。
# 注意：load_dotenv 仅在进程启动时执行一次，启动后修改 .env 仍需重启 Web 服务才生效。
load_dotenv(_PROJECT_ROOT / ".env", override=True)

# File logging: streamlit runs app.py as the main script, so configure here
# (web/launch.py spawns streamlit via subprocess and cannot carry handlers over).
from tradingagents.utils.logging_setup import setup_file_logging  # noqa: E402

setup_file_logging(_PROJECT_ROOT / "logs", "tradingagents_web")

from tradingagents.default_config import DEFAULT_CONFIG  # noqa: E402
from tradingagents.analysis_stages import ANALYST_STAGE_IDS  # noqa: E402
from tradingagents.plan import build_research_plan  # noqa: E402

from web.components.plan_view import render_plan_confirmation  # noqa: E402
from web.components.progress_panel import render_progress  # noqa: E402
from web.components.queue_view import (
    render_batch_plan_confirmation,
    render_queue_panel,
)  # noqa: E402
from web.components.report_viewer import render_report  # noqa: E402
from web.components.sidebar import (  # noqa: E402
    DEFAULT_WEB_MODEL,
    DEFAULT_WEB_PROVIDER,
    render_sidebar,
    validate_model_selection,
)
from web.history import clear_incomplete_task, extract_signal, load_analysis  # noqa: E402
from web.progress import ProgressTracker  # noqa: E402
from web.runner import get_active_tracker, run_analysis_in_thread  # noqa: E402
from web.analysis_queue import get_queue_state, is_queue_active  # noqa: E402
from web.runs import reconcile_stale_runs  # noqa: E402

# ── Page config ──────────────────────────────────────────────────────────────

st.set_page_config(
    page_title="TradingAgents-Astock A股分析",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Custom CSS ───────────────────────────────────────────────────────────────

st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;900&display=swap');

    /* Hide Streamlit chrome for clean video recording.
       IMPORTANT: do NOT `display:none` the whole header OR the whole toolbar.
       In Streamlit >= 1.36 the "expand sidebar" button lives *inside* the
       toolbar (header > stToolbar > stExpandSidebarButton), so hiding either
       one makes a collapsed sidebar impossible to reopen (issue #36). Instead
       keep the header/toolbar in the DOM, make the header transparent, and
       hide only the individual chrome widgets we don't want on camera. */
    #MainMenu,
    footer,
    div[data-testid="stDecoration"],
    div[data-testid="stStatusWidget"],
    div[data-testid="stToolbarActions"],
    div[data-testid="stAppDeployButton"],
    span[data-testid="stMainMenu"] { display: none !important; }
    header[data-testid="stHeader"] {
        background: transparent !important;
        box-shadow: none !important;
    }
    /* Keep the sidebar collapse / expand controls always visible & clickable.
       Selector list spans multiple Streamlit versions. */
    button[data-testid="stExpandSidebarButton"],
    button[data-testid="stSidebarCollapseButton"],
    button[data-testid="collapsedControl"],
    [data-testid="stSidebarCollapsedControl"] {
        display: flex !important;
        visibility: visible !important;
        opacity: 1 !important;
    }

    html, body, [class*="css"] {
        font-family: 'Inter', -apple-system, sans-serif;
    }
    .stApp {
        background: #0a0a0a;
    }
    section[data-testid="stSidebar"] {
        background: #0f0f0f;
        border-right: 1px solid #1a1a1a;
    }
    .stMetric label { color: #888 !important; font-size: 0.8rem !important; }
    .stMetric [data-testid="stMetricValue"] {
        color: #ff5a1f !important;
        font-weight: 700 !important;
    }
    .stProgress > div > div > div {
        background: linear-gradient(90deg, #ff5a1f, #ff8c42) !important;
    }
    button[kind="primary"] {
        background: linear-gradient(135deg, #ff5a1f, #ff8c42) !important;
        border: none !important;
        font-weight: 700 !important;
        letter-spacing: 0.05em !important;
        box-shadow: 0 4px 15px rgba(255,90,31,0.3) !important;
        transition: all 0.2s ease !important;
    }
    button[kind="primary"]:hover {
        background: linear-gradient(135deg, #e04d15, #ff5a1f) !important;
        box-shadow: 0 6px 20px rgba(255,90,31,0.4) !important;
        transform: translateY(-1px) !important;
    }
    /* Secondary buttons (history items) */
    button[kind="secondary"] {
        background: #161616 !important;
        border: 1px solid #2a2a2a !important;
        color: #ccc !important;
        transition: all 0.2s ease !important;
    }
    button[kind="secondary"]:hover {
        background: #1e1e1e !important;
        border-color: #ff5a1f !important;
        color: #ff5a1f !important;
    }
    .stExpander {
        border: 1px solid #222 !important;
        border-radius: 8px !important;
    }
    .stTabs [data-baseweb="tab"] {
        color: #888 !important;
    }
    .stTabs [aria-selected="true"] {
        color: #ff5a1f !important;
        border-bottom-color: #ff5a1f !important;
    }
    div[data-testid="stDownloadButton"] button {
        background: #1a1a2e !important;
        border: 1px solid #ff5a1f !important;
        color: #ff5a1f !important;
    }
    /* Text input styling */
    input[data-testid="stTextInputRootElement"] input,
    .stTextInput input {
        background: #161616 !important;
        border-color: #2a2a2a !important;
        color: #f5f1eb !important;
    }
    .stTextInput input:focus {
        border-color: #ff5a1f !important;
        box-shadow: 0 0 0 1px #ff5a1f !important;
    }
    /* Date input styling */
    .stDateInput input {
        background: #161616 !important;
        border-color: #2a2a2a !important;
        color: #f5f1eb !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# ── Build config ─────────────────────────────────────────────────────────────

def _build_config() -> dict:
    config = DEFAULT_CONFIG.copy()
    config["llm_provider"] = st.session_state.get("llm_provider", DEFAULT_WEB_PROVIDER)
    config["deep_think_llm"] = st.session_state.get("deep_think_llm", DEFAULT_WEB_MODEL)
    config["quick_think_llm"] = st.session_state.get("quick_think_llm", DEFAULT_WEB_MODEL)
    # Optional third-party / proxy endpoint. Sidebar input wins, else .env BACKEND_URL.
    backend_url = (st.session_state.get("llm_base_url") or os.getenv("BACKEND_URL") or "").strip()
    config["backend_url"] = backend_url or None
    config["data_vendors"] = {
        "core_stock_apis": "a_stock",
        "technical_indicators": "a_stock",
        "fundamental_data": "a_stock",
        "news_data": "a_stock",
        "signal_data": "a_stock",
    }
    # Analysis window (#16): start-date input in the sidebar → look-back days.
    config["market_lookback_days"] = st.session_state.get("market_lookback_days")
    config["max_debate_rounds"] = 1
    config["max_risk_discuss_rounds"] = 1
    config["checkpoint_enabled"] = True
    config["output_language"] = "Chinese"
    # Optional: route nodes through a personal Claude Pro/Max subscription (Agent
    # SDK). Scope: "deep" = Research/Portfolio only; "all" = + the 7 analysts.
    # Leaving the fallback keys None makes the graph fall back to the
    # sidebar-selected llm_provider + models on quota/failure.
    scope = st.session_state.get("subscription_scope", "off")
    # 侧栏那个输入框只配**深度节点**的模型。不要把它同时赋给 quick——
    # quick 节点有 7 个分析师 + 多空/交易员/风险辩手，把深度节点的 opus 复制过去
    # 会让订阅额度烧得极快，也与 README / 侧栏提示所说的「quick 默认 sonnet」矛盾。
    # quick 的模型交给 DEFAULT_CONFIG（默认 sonnet），需要时在 config 层单独覆盖。
    sub_model = st.session_state.get("agent_sdk_model")
    if scope in ("deep", "all"):
        config["deep_think_provider_override"] = "claude_agent_sdk"
        if sub_model:
            config["agent_sdk_model"] = sub_model
    if scope == "all":
        config["quick_think_provider_override"] = "claude_agent_sdk"
    return config


# ── Sidebar ──────────────────────────────────────────────────────────────────

reconcile_stale_runs()

# Reattach after page refresh, and also switch to the next queue item's tracker
# when the previous item is already terminal.
current_tracker = st.session_state.get("tracker")
if current_tracker is None or (
    is_queue_active() and not current_tracker.is_running
):
    active_tracker = get_active_tracker()
    if active_tracker is not None:
        st.session_state["tracker"] = active_tracker

with st.sidebar:
    render_sidebar()


# ── Handle "Start Analysis" trigger ──────────────────────────────────────────

launch_request: tuple[dict, dict] | None = None
start_req = st.session_state.pop("start_analysis", None)
if start_req:
    # 唯一的消费点，所以模型校验挂在这里。`start_analysis` 有 4 个生产者——侧栏
    # 「开始分析」、侧栏「未完成任务」续跑、报告页「重新分析」、错误页「继续未完成
    # 任务」（历史记录只把它清空）——只在按钮里守一个，其余三条路径照样把空模型发给 API
    # （实测踩到：深模型选「Custom model ID」且留空、走续跑路径，收到 `but you passed .`）。
    # 校验的是 `_build_config()` 的产物，也就是真正要发出去的那份配置。
    config = _build_config()
    model_error = validate_model_selection(config)
    if model_error:
        st.error(f"❌ {model_error}")
    else:
        preview = (
            bool(start_req.get("fresh"))
            and bool(st.session_state.get("preview_plan", True))
            and not start_req.get("confirmed")
        )
        if preview:
            plan = build_research_plan(
                ticker=start_req["ticker"],
                trade_date=start_req["trade_date"],
                analysts=list(
                    config.get("selected_analysts") or ANALYST_STAGE_IDS
                ),
                config=config,
            )
            st.session_state["pending_plan"] = {
                "request": start_req,
                "plan": plan,
            }
            st.rerun()
        else:
            launch_request = (start_req, config)


def _launch_analysis(start_req: dict, config: dict) -> None:
    if start_req.get("fresh"):
        from tradingagents.graph.checkpointer import clear_checkpoint

        clear_incomplete_task(start_req["ticker"], start_req["trade_date"])
        clear_checkpoint(
            config["data_cache_dir"],
            start_req["ticker"],
            start_req["trade_date"],
        )

    tracker = ProgressTracker(
        ticker=start_req["ticker"],
        trade_date=start_req["trade_date"],
    )
    st.session_state["tracker"] = tracker
    st.session_state["viewing_history"] = None
    run_analysis_in_thread(
        ticker=start_req["ticker"],
        trade_date=start_req["trade_date"],
        config=config,
        tracker=tracker,
        session_id=start_req.get("session_id"),
    )


if launch_request is not None:
    _launch_analysis(*launch_request)


# ── Handle batch queue start ─────────────────────────────────────────────────

queue_launch_request: tuple[dict, dict] | None = None
start_queue_req = st.session_state.pop("start_queue", None)
if start_queue_req:
    config = _build_config()
    model_error = validate_model_selection(config)
    if model_error:
        st.error(f"❌ {model_error}")
    else:
        preview = (
            bool(start_queue_req.get("fresh"))
            and bool(st.session_state.get("preview_plan", True))
            and not start_queue_req.get("confirmed")
        )
        if preview:
            tickers = list(start_queue_req.get("tickers") or [])
            plan = build_research_plan(
                ticker=tickers[0],
                trade_date=start_queue_req["trade_date"],
                analysts=list(
                    config.get("selected_analysts") or ANALYST_STAGE_IDS
                ),
                config=config,
            )
            plan["tickers"] = tickers
            st.session_state["pending_batch_plan"] = {
                "request": start_queue_req,
                "plan": plan,
            }
            st.rerun()
        else:
            queue_launch_request = (start_queue_req, config)

if queue_launch_request is not None:
    from web.analysis_queue import start_batch

    request, config = queue_launch_request
    try:
        start_batch(
            list(request.get("tickers") or []),
            request["trade_date"],
            config,
        )
        st.session_state["tracker"] = None
        st.session_state["viewing_history"] = None
        st.rerun()
    except Exception as exc:
        st.error(f"❌ 启动分析队列失败: {exc}")


# ── Main area state machine ──────────────────────────────────────────────────

viewing_history: str | None = st.session_state.get("viewing_history")
pending_plan = st.session_state.get("pending_plan")
pending_batch_plan = st.session_state.get("pending_batch_plan")
if viewing_history and pending_plan:
    # Opening a history report should not leave a stale plan card behind.
    st.session_state.pop("pending_plan", None)
    pending_plan = None
if viewing_history and pending_batch_plan:
    st.session_state.pop("pending_batch_plan", None)
    pending_batch_plan = None

if pending_plan:
    def _confirm_plan() -> None:
        request = dict(pending_plan["request"])
        request["confirmed"] = True
        st.session_state["start_analysis"] = request
        st.session_state.pop("pending_plan", None)
        st.rerun()

    def _cancel_plan() -> None:
        st.session_state.pop("pending_plan", None)
        st.rerun()

    render_plan_confirmation(
        pending_plan["plan"], _confirm_plan, _cancel_plan
    )
    st.stop()

if pending_batch_plan:
    def _confirm_batch_plan() -> None:
        request = dict(pending_batch_plan["request"])
        request["confirmed"] = True
        st.session_state["start_queue"] = request
        st.session_state.pop("pending_batch_plan", None)
        st.rerun()

    def _cancel_batch_plan() -> None:
        st.session_state.pop("pending_batch_plan", None)
        st.rerun()

    render_batch_plan_confirmation(
        pending_batch_plan["request"],
        pending_batch_plan["plan"],
        _confirm_batch_plan,
        _cancel_batch_plan,
    )
    st.stop()

tracker: ProgressTracker | None = st.session_state.get("tracker")
queue_state = get_queue_state()
queue_running = is_queue_active()

# Queue panel is visible while a batch exists, including after completion so
# the user can review per-stock statuses and reopen completed reports.
if queue_state and not viewing_history:
    render_queue_panel(queue_state)

# State 1: Viewing a historical analysis
if viewing_history:
    if queue_state:
        if st.button("← 返回分析队列", key="back_to_queue"):
            st.session_state["viewing_history"] = None
            st.rerun()
    try:
        state = load_analysis(viewing_history)
        signal = extract_signal(state)
        ticker = Path(viewing_history).parent.parent.name
        trade_date = Path(viewing_history).stem.replace("full_states_log_", "")
        render_report(state, ticker, trade_date, signal)
    except Exception as exc:
        st.error(f"加载失败: {exc}")

# State 2: Analysis running / queue waiting for next item
elif tracker and tracker.is_running:
    render_progress(tracker)
    time.sleep(2)
    st.rerun()

elif queue_running:
    st.caption("队列运行中，正在准备下一只股票...")
    time.sleep(1)
    st.rerun()

# State 3: Analysis complete
elif tracker and tracker.is_complete:
    render_report(
        tracker.final_state,
        tracker.ticker,
        tracker.trade_date,
        tracker.signal,
        elapsed=tracker.elapsed,
    )

# State 4: Analysis errored
elif tracker and tracker.error:
    st.error(f"分析失败: {tracker.error}")
    st.caption("已完成阶段会保存在本地断点中；修复模型额度或配置后，可以继续未完成的部分。")
    if st.button("继续未完成任务", type="primary"):
        st.session_state["start_analysis"] = {
            "ticker": tracker.ticker,
            "trade_date": tracker.trade_date,
        }
        st.session_state["viewing_history"] = None
        st.rerun()

# State 0: Idle — welcome screen
else:
    st.markdown(
        """
        <div style="
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            min-height: 60vh;
            text-align: center;
        ">
            <div style="font-size: 4rem; margin-bottom: 1rem;">📈</div>
            <div style="
                font-size: 2.5rem;
                font-weight: 900;
                margin-bottom: 0.5rem;
            ">
                <span style="color: #ff5a1f;">Trading</span><span style="color: #f5f1eb;">Agents</span><span style="color: #f5f1eb;">-</span><span style="color: #ff5a1f;">Astock</span>
            </div>
            <div style="color: #888; font-size: 1.1rem; max-width: 500px; line-height: 1.6;">
                A股多Agent投研分析系统<br>
                7位AI分析师 → 质量门控 → 多空辩论 → 风控评估 → 最终决策
            </div>
            <div style="
                margin-top: 2rem;
                padding: 1rem 2rem;
                border: 1px solid #222;
                border-radius: 12px;
                color: #666;
                font-size: 0.9rem;
            ">
                ← 在左侧输入股票代码，开始分析
            </div>
            <div style="
                margin-top: 2.5rem;
                padding: 0.8rem 1.5rem;
                color: #555;
                font-size: 0.75rem;
                max-width: 500px;
                line-height: 1.6;
                border-top: 1px solid #1a1a1a;
            ">
                ⚠️ 本项目仅供学习研究与技术演示，不构成任何投资建议。<br>
                投资决策请咨询持牌专业机构。作者不对使用本工具产生的任何损失承担责任。
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
