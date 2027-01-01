"""Run-level analysis budget and partial-report behaviour."""

from __future__ import annotations

import time

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import RunnableLambda

from tradingagents.agents.utils.run_budget import (
    PARTIAL_REPORT_MARKER,
    budget_exhausted_reason,
    budget_warning,
    count_tool_rounds,
    ensure_analysis_budget,
    ensure_partial_marker,
    force_partial_report,
    incomplete_debate_notice,
    mark_budget_limit,
    new_analysis_budget,
    partial_report_notice,
    research_time_expired,
    run_budget_exhausted,
    time_expired,
)


def _tool_call(call_id: str) -> dict:
    return {"name": "get_news", "args": {}, "id": call_id, "type": "tool_call"}


def _expired_budget() -> dict:
    budget = new_analysis_budget({"analysis_timeout": 1})
    budget["started_at"] = time.time() - 5
    return budget


def test_new_budget_defaults():
    budget = new_analysis_budget({})
    assert budget["max_tool_rounds"] == 12
    assert budget["timeout_seconds"] is None
    assert budget["token_budget"] is None
    assert budget["cost_budget_usd"] is None
    assert budget["limits_hit"] == []


def test_new_budget_reads_config():
    budget = new_analysis_budget(
        {
            "analysis_timeout": 90,
            "max_analyst_tool_rounds": 3,
            "analysis_token_budget": 1000,
            "analysis_cost_budget_usd": 1.5,
        }
    )
    assert budget["timeout_seconds"] == 90
    assert budget["max_tool_rounds"] == 3
    assert budget["token_budget"] == 1000
    assert budget["cost_budget_usd"] == 1.5


def test_count_tool_rounds_counts_messages_not_parallel_calls():
    messages = [
        HumanMessage(content="go"),
        AIMessage(content="", tool_calls=[_tool_call("1"), _tool_call("2")]),
        ToolMessage(content="a", tool_call_id="1"),
        ToolMessage(content="b", tool_call_id="2"),
        AIMessage(content="", tool_calls=[_tool_call("3")]),
    ]
    assert count_tool_rounds(messages) == 2


def test_time_expiry():
    budget = _expired_budget()
    assert time_expired(budget) is True
    budget["started_at"] = time.time()
    assert time_expired(budget) is False


def test_time_reserve_is_a_quarter_capped_at_two_minutes():
    assert new_analysis_budget({})["reserve_seconds"] is None
    assert new_analysis_budget({"analysis_timeout": 90})["reserve_seconds"] == 22.5
    assert new_analysis_budget({"analysis_timeout": 3_600})["reserve_seconds"] == 120


def test_research_deadline_stops_new_work_before_the_wall():
    budget = new_analysis_budget({"analysis_timeout": 100})
    budget["started_at"] = time.time() - 80  # research deadline is 75s

    assert research_time_expired(budget) is True
    assert time_expired(budget) is False
    assert budget_exhausted_reason({"analysis_budget": budget}, []) == "time"
    assert run_budget_exhausted({"analysis_budget": budget}) is True


def test_old_budget_without_reserve_gets_one():
    budget = ensure_analysis_budget(
        {
            "analysis_budget": {
                "timeout_seconds": 100,
                "started_at": time.time() - 80,
            }
        }
    )
    assert budget["reserve_seconds"] == 25
    assert research_time_expired(budget) is True


def test_time_partial_report_notice_names_the_reserve():
    budget = new_analysis_budget({"analysis_timeout": 100})
    notice = partial_report_notice("time", budget)
    assert "收尾" in notice
    assert "25" in notice


def test_budget_exhausted_reason_prefers_time():
    budget = _expired_budget()
    budget["max_tool_rounds"] = 1
    messages = [AIMessage(content="", tool_calls=[_tool_call("1")])]
    assert budget_exhausted_reason(
        {"analysis_budget": budget}, messages
    ) == "time"


def test_budget_exhausted_reason_steps():
    budget = new_analysis_budget({"max_analyst_tool_rounds": 1})
    messages = [AIMessage(content="", tool_calls=[_tool_call("1")])]
    assert budget_exhausted_reason(
        {"analysis_budget": budget}, messages
    ) == "steps"


def test_old_state_without_budget_gets_defaults():
    budget = ensure_analysis_budget({"messages": []})
    assert budget["max_tool_rounds"] == 12
    assert budget["limits_hit"] == []


def test_mark_budget_limit_is_idempotent():
    budget = mark_budget_limit(new_analysis_budget({}), "steps")
    budget = mark_budget_limit(budget, "steps")
    assert budget["limits_hit"] == ["steps"]
    assert len(budget["notes"]) == 1


def test_mark_budget_limit_records_partial_role():
    budget = mark_budget_limit(new_analysis_budget({}), "time", role="market")
    budget = mark_budget_limit(budget, "time", role="market")
    assert budget["partial_reports"] == ["market"]
    assert budget["limits_hit"] == ["time"]


def test_reserve_override_keeps_final_call_window():
    budget = new_analysis_budget(
        {"analysis_timeout": 1_800, "analysis_reserve_seconds": 240}
    )
    assert budget["reserve_seconds"] == 240


def test_budget_warning_names_partial_reports():
    budget = mark_budget_limit(new_analysis_budget({}), "steps", role="news")
    warning = budget_warning({"analysis_budget": budget})
    assert "分析预算告警" in warning
    assert "news" in warning


def test_incomplete_debate_notice_does_not_treat_silence_as_agreement():
    state = {
        "investment_debate_state": {
            "bull_history": "看多",
            "bear_history": "",
        },
        "risk_debate_state": {
            "aggressive_history": "激进",
            "conservative_history": "",
            "neutral_history": "",
        },
    }
    notice = incomplete_debate_notice(state)
    assert "Bear" in notice
    assert "Conservative" in notice
    assert "不要把缺席视为同意" in notice
    investment_only = incomplete_debate_notice(state, scope="investment")
    assert "Bear" in investment_only
    assert "Conservative" not in investment_only
    risk_only = incomplete_debate_notice(state, scope="risk")
    assert "Bull" not in risk_only
    assert "Conservative" in risk_only
    assert incomplete_debate_notice(
        {
            "investment_debate_state": {"bull_history": "a", "bear_history": "b"},
            "risk_debate_state": {
                "aggressive_history": "a",
                "conservative_history": "b",
                "neutral_history": "c",
            },
        }
    ) == ""


def test_partial_marker_is_added_once():
    text = ensure_partial_marker("正文", "steps")
    assert text.startswith(PARTIAL_REPORT_MARKER)
    assert ensure_partial_marker(text, "steps") == text


def test_force_partial_report_uses_no_tools_and_marks_budget():
    prompt = ChatPromptTemplate.from_messages(
        [("system", "system"), MessagesPlaceholder(variable_name="messages")]
    )
    captured = {}

    def fake_llm(value):
        captured["messages"] = value.to_messages()
        return AIMessage(content="部分分析正文")

    state = {
        "messages": [HumanMessage(content="分析 600519")],
        "analysis_budget": new_analysis_budget({"max_analyst_tool_rounds": 1}),
    }
    result, report, budget = force_partial_report(
        prompt, RunnableLambda(fake_llm), state, "market", "steps"
    )

    assert result.content == "部分分析正文"
    assert report.startswith(PARTIAL_REPORT_MARKER)
    assert "系统提示" in captured["messages"][-1].content
    assert budget["limits_hit"] == ["steps"]
    assert budget["partial_reports"] == ["market"]


def test_market_analyst_skips_tools_when_budget_expired(monkeypatch):
    from tradingagents.agents.analysts import market_analyst as module

    monkeypatch.setattr(module, "get_config", lambda: {"market_lookback_days": 30})

    def fake_llm(value):
        return AIMessage(content="部分技术分析")

    node = module.create_market_analyst(RunnableLambda(fake_llm))
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "messages": [],
        "analysis_budget": _expired_budget(),
    }
    result = node(state)

    assert result["market_report"].startswith(PARTIAL_REPORT_MARKER)
    assert result["analysis_budget"]["limits_hit"] == ["time"]


def test_conditional_logic_ends_debates_on_timeout():
    from tradingagents.graph.conditional_logic import ConditionalLogic

    logic = ConditionalLogic(max_debate_rounds=5, max_risk_discuss_rounds=5)
    state = {"analysis_budget": _expired_budget()}

    assert logic.should_continue_debate(state) == "Research Manager"
    assert logic.should_continue_risk_analysis(state) == "Portfolio Manager"


def test_budget_warning_lists_limits():
    budget = mark_budget_limit(new_analysis_budget({}), "time")
    warning = budget_warning({"analysis_budget": budget})
    assert "分析预算告警" in warning
    assert "时间预算" in warning
    assert budget_warning({"analysis_budget": new_analysis_budget({})}) == ""


def test_default_tool_round_budget_allows_eight_rounds_and_stops_at_twelve():
    budget = new_analysis_budget({})

    def _rounds(count):
        return [
            AIMessage(content="", tool_calls=[_tool_call(str(i))])
            for i in range(count)
        ]

    assert budget_exhausted_reason({"analysis_budget": budget}, _rounds(8)) is None
    assert budget_exhausted_reason({"analysis_budget": budget}, _rounds(11)) is None
    assert budget_exhausted_reason({"analysis_budget": budget}, _rounds(12)) == "steps"


def test_news_analyst_does_not_force_partial_at_eight_rounds():
    from tradingagents.agents.analysts import news_analyst as module

    class FakeNewsLLM:
        def __init__(self):
            self.bound_tools = []

        def bind_tools(self, tools, **kwargs):
            self.bound_tools.append([tool.name for tool in tools])
            return RunnableLambda(
                lambda value: AIMessage(content="正常新闻分析报告")
            )

        def __call__(self, value):
            return AIMessage(content="部分报告正文")

    llm = FakeNewsLLM()
    node = module.create_news_analyst(llm)
    messages = [
        AIMessage(content="", tool_calls=[_tool_call(str(i))])
        for i in range(8)
    ]
    messages.append(
        ToolMessage(
            name="get_news",
            content="## 600519 News\n### 2026-12-01 公司公告 (source: 测试)",
            tool_call_id="t1",
        )
    )
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "messages": messages,
        "analysis_budget": new_analysis_budget({}),
    }
    result = node(state)
    assert llm.bound_tools, "8 rounds under default budget should bind tools normally"
    assert result["news_report"] == "正常新闻分析报告"
    assert not result["news_report"].startswith(PARTIAL_REPORT_MARKER)


def test_news_analyst_marks_partial_at_default_twelve_rounds():
    from tradingagents.agents.analysts import news_analyst as module

    class FakeNewsLLM:
        def bind_tools(self, tools, **kwargs):
            raise AssertionError("budget exhausted path must not bind tools")

        def __call__(self, value):
            return AIMessage(content="部分报告正文")

    node = module.create_news_analyst(FakeNewsLLM())
    messages = [
        AIMessage(content="", tool_calls=[_tool_call(str(i))])
        for i in range(12)
    ]
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "messages": messages,
        "analysis_budget": new_analysis_budget({}),
    }
    result = node(state)
    assert result["news_report"].startswith(PARTIAL_REPORT_MARKER)
    assert result["analysis_budget"]["limits_hit"] == ["steps"]
    assert result["analysis_budget"]["partial_reports"] == ["news"]


def test_news_search_cap_forces_report_without_tools():
    from tradingagents.agents.analysts import news_analyst as module

    class FakeNewsLLM:
        def __init__(self):
            self.called = 0

        def __call__(self, value):
            self.called += 1
            return AIMessage(content="达上限后的完整报告")

    llm = FakeNewsLLM()
    node = module.create_news_analyst(llm)
    messages = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "get_web_search",
                    "args": {},
                    "id": f"s{i}",
                    "type": "tool_call",
                }
            ],
        )
        for i in range(module._NEWS_TOOL_CAP)
    ]
    messages.append(
        ToolMessage(
            name="get_web_search",
            content=(
                "# 网页搜索: 测试 | 共 1 条（工具返回条数）\n"
                "## 搜索结果\n### [1] 公司发布公告\n链接: https://example.com"
            ),
            tool_call_id="s0",
        )
    )
    state = {
        "trade_date": "2026-12-08",
        "company_of_interest": "600519",
        "messages": messages,
        "analysis_budget": new_analysis_budget(
            {"max_analyst_tool_rounds": 50}
        ),
    }
    result = node(state)
    assert llm.called == 1
    assert result["news_report"] == "达上限后的完整报告"


def test_prepare_graph_run_creates_run_budget(monkeypatch, tmp_path):
    import types

    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.graph import trading_graph as tg

    class _FakeModel:
        def bind_tools(self, tools, **kwargs):
            return self

        def with_structured_output(self, schema, **kwargs):
            return self

        def invoke(self, *args, **kwargs):
            return types.SimpleNamespace(content="ok")

    class _FakeClient:
        def get_llm(self, **kwargs):
            return _FakeModel()

    monkeypatch.setattr(tg, "create_llm_client", lambda *args, **kwargs: _FakeClient())
    config = {
        **DEFAULT_CONFIG,
        "data_cache_dir": str(tmp_path / "cache"),
        "results_dir": str(tmp_path / "results"),
        "memory_log_path": str(tmp_path / "memory.md"),
        "analysis_timeout": 120,
        "max_analyst_tool_rounds": 3,
        "evidence_append": True,
    }
    graph = tg.TradingAgentsGraph(["market"], config=config)
    state, _args, _step = graph.prepare_graph_run("600519", "2026-12-08")
    graph.close_graph_run()

    budget = state["analysis_budget"]
    assert budget["timeout_seconds"] == 120
    assert budget["max_tool_rounds"] == 3
