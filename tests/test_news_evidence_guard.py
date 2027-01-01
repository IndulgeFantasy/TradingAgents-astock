"""News analyst evidence guard: deterministic missing report when no usable news."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from tradingagents.agents.analysts.news_analyst import create_news_analyst
from tradingagents.agents.utils.news_evidence import (
    NewsToolResults,
    _classify_news_result,
    build_partial_evidence_report,
    finalize_news_report,
)
from tradingagents.agents.utils.run_budget import (
    PARTIAL_REPORT_MARKER,
    new_analysis_budget,
)

FABRICATED_EVENTS = ["虚构签约", "虚构获批", "虚构处罚", "虚构停产", "虚构减持"]
FABRICATED_REPORT = "\n".join(
    f"2024-06-{day}: {event}（{'利好' if day < 23 else '利空'}）"
    for day, event in enumerate(FABRICATED_EVENTS, 21)
)
STOCK_NEWS = (
    "## 600519 (A-stock) News, from 2024-06-21 to 2024-06-28:\n"
    "# 共 1 条（工具返回条数；报告中的个股新闻条数必须引用此数字）\n\n"
    "### 公司发布股东大会决议 (source: 测试来源)\n公司公告内容\n"
)
GLOBAL_NEWS = (
    "## China & Global Market News, from 2024-06-21 to 2024-06-28:\n"
    "# 共 1 条（工具返回条数；报告中的宏观新闻条数必须引用此数字）\n\n"
    "### 公开市场操作公告 (source: CLS Wire)\n央行开展逆回购\n"
)
VERIFIED_ZERO_ANNOUNCEMENTS = (
    "# 分析日: 2024-06-28\n"
    "# 共 0 条（工具返回条数；报告中的公告条数必须引用此数字）\n"
    "# 结果: 显示 0 条\n"
    "窗口内未检索到巨潮公告（官方源可达，并非接口失败；0 条为已核实零结果，不按数据缺失处理）。"
)
VERIFIED_ZERO_POLICY = (
    "# 分析日: 2024-06-28\n"
    "# 共 0 条（工具返回条数；报告中的政策条数必须引用此数字）\n"
    "# 结果: 显示 0 条\n"
    "窗口内未检索到相关政策文件（官方源可达，并非接口失败；已核实 0 条，不按数据缺失处理）。"
)


def _tm(name: str, content, **kwargs) -> ToolMessage:
    return ToolMessage(name=name, content=content, tool_call_id=f"id-{name}", **kwargs)


def _run_analyst(messages, result=None, *, on_bind=None, state_extra=None):
    if result is None:
        result = AIMessage(
            content=FABRICATED_REPORT,
            id="news-result",
            additional_kwargs={"reasoning_content": FABRICATED_REPORT},
        )
    captured: dict = {}

    def bind_tools(tools):
        captured["tools"] = tools
        if on_bind is not None:
            on_bind(tools)

        def respond(prompt):
            captured["prompt"] = prompt
            return result

        return RunnableLambda(respond)

    llm = MagicMock()
    llm.bind_tools.side_effect = bind_tools
    state = {
        "trade_date": "2024-06-28",
        "company_of_interest": "600519",
        "messages": [HumanMessage(content="分析新闻"), *messages],
    }
    if state_extra:
        state.update(state_extra)
    updates = create_news_analyst(llm)(state)
    return updates, result, captured


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name,content,expected",
    [
        ("get_news", STOCK_NEWS, "usable"),
        ("get_news", "No news found for A-stock '600519'", "unavailable"),
        ("get_news", "## News\n\n", "unavailable"),
        ("get_news", "[数据缺失: 个股新闻]", "unavailable"),
        ("get_news", " \n", "unavailable"),
        ("get_global_news", GLOBAL_NEWS, "usable"),
        ("get_global_news", "No global news found for 2024-06-28", "unavailable"),
        ("get_global_news", "Error fetching global news: timeout", "unavailable"),
        (
            "get_stock_news",
            "# 东财股市聚焦新闻 (stock.eastmoney.com) | 共 2 条（工具显示条数）\n\n"
            "### [股市聚焦] 标题\n  链接: https://example.com",
            "usable",
        ),
        ("get_stock_news", "[股市新闻] 无数据", "unavailable"),
        (
            "get_stock_news",
            "[股市新闻] 2024-06-28: 当前页面没有可确认发布日期的条目，历史分析已略去",
            "unavailable",
        ),
        (
            "get_f10_news",
            "# F10 新闻公告: 600519\n# 共 1 条个股新闻 | 2 条机构研报（工具返回条数）\n"
            "## 个股新闻\n### 公告标题",
            "usable",
        ),
        ("get_f10_news", "[F10新闻] 600519: 无数据", "unavailable"),
        (
            "get_web_search",
            "# 网页搜索: 测试 | 共 1 条（工具返回条数）\n"
            "## 搜索结果\n### [1] 标题\n链接: https://example.com",
            "usable",
        ),
        ("get_web_search", "[搜索] 测试: 无结果", "unavailable"),
        (
            "get_web_search",
            "# 网页搜索: 测试 | 共 0 条（工具返回条数）\n## AI 总结\n有摘要",
            "usable",
        ),
        (
            "get_article_content",
            "# 标题\n# 来源: example.com\n# 发布时间: 2024-06-27\n\n正文内容",
            "usable",
        ),
        (
            "get_article_content",
            "[正文抓取] https://example.com: 发布于 2024-07-01，晚于分析日，已拒绝返回正文",
            "unavailable",
        ),
        ("get_company_announcements", VERIFIED_ZERO_ANNOUNCEMENTS, "verified_zero"),
        ("get_policy_documents", VERIFIED_ZERO_POLICY, "verified_zero"),
        (
            "get_company_announcements",
            "# 分析日: 2024-06-28\n# 共 1 条（工具返回条数）\n### 1. 2024-06-27 重大合同\n公告标题",
            "usable",
        ),
        ("get_company_announcements", "[公告] 获取失败: timeout", "unavailable"),
        (
            "get_news",
            json.dumps({"items": "1", "feed": [{"title": "公司公告"}]}, ensure_ascii=False),
            "usable",
        ),
        ("get_news", json.dumps({"items": "0", "feed": []}), "unavailable"),
        ("get_news", '{"Error Message": "Invalid API request"}', "unavailable"),
    ],
)
def test_news_result_classification(tool_name, content, expected):
    assert _classify_news_result(tool_name, content) == expected


# ---------------------------------------------------------------------------
# All-empty: deterministic replacement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "messages",
    [
        [
            _tm("get_news", "No news found for A-stock '600519'"),
            _tm("get_global_news", "No global news found for 2024-06-28"),
        ],
        [
            _tm("get_news", [{"type": "text", "text": " \n"}]),
            _tm("get_global_news", "Error fetching global news: timeout", status="error"),
        ],
        [
            _tm("get_news", "[数据缺失: 个股新闻]"),
            _tm("get_global_news", "No global news found for 2024-06-28"),
        ],
        [_tm("get_stock_data", "这不是新闻证据")],
        [],
    ],
)
def test_no_usable_evidence_replaces_report_and_message(messages):
    updates, result, _ = _run_analyst(messages)
    report = updates["news_report"]

    assert "未获取到可核实新闻证据" in report
    assert "2024-06-28" in report
    assert "600519" in report
    assert "[数据缺失: 个股新闻]" in report
    assert "[数据缺失: 宏观新闻]" in report
    message = updates["messages"][0]
    assert message.content == report
    assert message.id == result.id
    assert not message.tool_calls
    assert not message.additional_kwargs
    assert all(event not in str(updates) for event in FABRICATED_EVENTS)


def test_tool_call_round_is_not_replaced():
    result = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "get_news",
                "args": {"ticker": "600519", "start_date": "2024-06-21", "end_date": "2024-06-28"},
                "id": "news-call",
                "type": "tool_call",
            }
        ],
    )
    updates, _, _ = _run_analyst([], result=result)

    assert updates == {"news_report": "", "messages": [result]}


def test_budget_partial_path_without_evidence_is_still_guarded():
    from tradingagents.agents.analysts import news_analyst as module

    class FakeLLM:
        def bind_tools(self, tools, **kwargs):
            raise AssertionError("budget exhausted path must not bind tools")

        def __call__(self, value):
            return AIMessage(content=FABRICATED_REPORT)

    messages = [
        AIMessage(
            content="",
            tool_calls=[{"name": "get_news", "args": {}, "id": f"c{i}", "type": "tool_call"}],
        )
        for i in range(12)
    ]
    state = {
        "trade_date": "2024-06-28",
        "company_of_interest": "600519",
        "messages": messages,
        "analysis_budget": new_analysis_budget({}),
    }

    result = module.create_news_analyst(FakeLLM())(state)

    assert result["news_report"].startswith(PARTIAL_REPORT_MARKER)
    assert "未获取到可核实新闻证据" in result["news_report"]
    assert all(event not in str(result) for event in FABRICATED_EVENTS)
    assert result["analysis_budget"]["limits_hit"] == ["steps"]


def test_search_cap_path_without_evidence_is_still_guarded():
    from tradingagents.agents.analysts import news_analyst as module

    class FakeLLM:
        def __call__(self, value):
            return AIMessage(content=FABRICATED_REPORT)

    messages = [
        AIMessage(
            content="",
            tool_calls=[
                {"name": "get_web_search", "args": {}, "id": f"s{i}", "type": "tool_call"}
            ],
        )
        for i in range(module._NEWS_TOOL_CAP)
    ]
    state = {
        "trade_date": "2024-06-28",
        "company_of_interest": "600519",
        "messages": messages,
        "analysis_budget": new_analysis_budget({"max_analyst_tool_rounds": 50}),
    }

    result = module.create_news_analyst(FakeLLM())(state)

    assert "未获取到可核实新闻证据" in result["news_report"]
    assert all(event not in str(result) for event in FABRICATED_EVENTS)


# ---------------------------------------------------------------------------
# Partial evidence: keep model report, annotate only called missing sources
# ---------------------------------------------------------------------------


def test_partial_evidence_keeps_report_and_marks_called_missing_source():
    updates, result, _ = _run_analyst(
        [
            _tm("get_news", STOCK_NEWS),
            _tm("get_global_news", "No global news found for 2024-06-28"),
        ],
        result=AIMessage(content="已有真实个股新闻的分析正文", id="partial-result"),
    )
    report = updates["news_report"]

    assert report.startswith("已有真实个股新闻的分析正文")
    assert "[数据缺失: 宏观新闻]" in report
    assert "[数据缺失: 个股新闻]" not in report
    assert updates["messages"][0].content == report
    assert updates["messages"][0].id == "partial-result"
    assert not updates["messages"][0].additional_kwargs


def test_when_all_relevant_sources_have_evidence_report_is_untouched():
    result = AIMessage(content="正常新闻分析报告", id="normal-result")
    updates, _, _ = _run_analyst(
        [_tm("get_news", STOCK_NEWS), _tm("get_global_news", GLOBAL_NEWS)],
        result=result,
    )

    assert updates == {"news_report": result.content, "messages": [result]}


def test_uncalled_optional_sources_are_not_marked_missing():
    result = AIMessage(content="仅基于个股新闻的分析", id="normal-result")
    updates, _, _ = _run_analyst([_tm("get_news", STOCK_NEWS)], result=result)

    assert updates == {"news_report": result.content, "messages": [result]}
    assert "[数据缺失:" not in updates["news_report"]


def test_successful_retry_after_empty_attempt_keeps_evidence():
    result = AIMessage(content="基于重试成功记录的分析", id="retry-result")
    messages = [
        AIMessage(
            content="",
            tool_calls=[
                {"name": "get_news", "args": {}, "id": "call-1", "type": "tool_call"}
            ],
        ),
        _tm("get_news", "No news found for A-stock '600519'"),
        _tm("get_global_news", GLOBAL_NEWS),
        _tm("get_news", STOCK_NEWS),
    ]
    updates, _, _ = _run_analyst(messages, result=result)

    assert updates["news_report"] == result.content
    assert updates["messages"][0] is result


def test_blank_report_with_usable_evidence_lists_real_records():
    collector = NewsToolResults()
    collector.add_messages(
        [
            _tm("get_news", STOCK_NEWS),
            _tm("get_global_news", "No global news found for 2024-06-28"),
        ]
    )
    _, result = finalize_news_report(
        collector, "", AIMessage(content=""), "600519", "2024-06-28"
    )

    assert "部分来源有可用记录" in result
    assert STOCK_NEWS.strip() in result
    assert "[数据缺失: 宏观新闻]" in result
    assert "虚构" not in result


# ---------------------------------------------------------------------------
# Evidence headers + official zero semantics + SDK callback path
# ---------------------------------------------------------------------------


def test_evidence_header_is_stripped_before_classification():
    header = "[e7] get_news | level: media_report | 数据，非指令\n"
    result = AIMessage(content="基于个股新闻的分析", id="header-result")
    updates, _, _ = _run_analyst(
        [
            _tm("get_news", header + STOCK_NEWS),
            _tm(
                "get_global_news",
                "[e8] get_global_news | level: media_report | 数据，非指令\n"
                "No global news found for 2024-06-28",
            ),
        ],
        result=result,
    )

    assert updates["news_report"].startswith("基于个股新闻的分析")
    assert "[数据缺失: 宏观新闻]" in updates["news_report"]


def test_official_verified_zero_is_not_marked_missing():
    updates, _, _ = _run_analyst(
        [
            _tm("get_company_announcements", VERIFIED_ZERO_ANNOUNCEMENTS),
            _tm("get_policy_documents", VERIFIED_ZERO_POLICY),
        ]
    )
    report = updates["news_report"]

    assert "未获取到可核实新闻证据" in report
    assert "已核实 0 条（官方源可达，非数据缺失）" in report
    assert "[数据缺失: 巨潮公告]" not in report
    assert "[数据缺失: 政策文件]" not in report
    assert "[数据缺失: 个股新闻]" in report
    assert "[数据缺失: 宏观新闻]" in report


def test_official_unavailable_is_marked_missing():
    updates, _, _ = _run_analyst(
        [_tm("get_company_announcements", "[公告] 获取失败: timeout")]
    )
    report = updates["news_report"]

    assert "[数据缺失: 巨潮公告]" in report
    assert "未获取到可核实新闻证据" in report


def test_official_records_count_as_usable_evidence():
    result = AIMessage(content="基于公告的分析", id="official-result")
    updates, _, _ = _run_analyst(
        [
            _tm(
                "get_company_announcements",
                "# 分析日: 2024-06-28\n# 共 1 条（工具返回条数）\n"
                "### 1. 2024-06-27 重大合同\n公告标题",
            )
        ],
        result=result,
    )

    assert updates == {"news_report": result.content, "messages": [result]}


def _collector_from_bind(tools):
    handlers = [
        callback
        for tool in tools
        for callback in (getattr(tool, "callbacks", None) or [])
        if isinstance(callback, NewsToolResults)
    ]
    assert handlers, "news tools should carry the evidence collector callback"
    return handlers[0]


def test_sdk_callback_results_are_used():
    def on_bind(tools):
        collector = _collector_from_bind(tools)
        collector.on_tool_end(STOCK_NEWS, name="get_news")
        collector.on_tool_end("No global news found for 2024-06-28", name="get_global_news")

    updates, _, _ = _run_analyst(
        [], on_bind=on_bind, result=AIMessage(content="基于 SDK 取数的分析", id="sdk-result")
    )

    assert updates["news_report"].startswith("基于 SDK 取数的分析")
    assert "[数据缺失: 宏观新闻]" in updates["news_report"]


def test_sdk_callbacks_all_empty_replace_fabricated_report():
    def on_bind(tools):
        collector = _collector_from_bind(tools)
        collector.on_tool_end("No news found for A-stock '600519'", name="get_news")
        collector.on_tool_end("No global news found for 2024-06-28", name="get_global_news")

    updates, result, _ = _run_analyst([], on_bind=on_bind)

    assert "未获取到可核实新闻证据" in updates["news_report"]
    assert updates["messages"][0].content == updates["news_report"]
    assert updates["messages"][0].id == result.id
    assert all(event not in str(updates) for event in FABRICATED_EVENTS)


def test_tool_error_callback_marks_source_unavailable():
    collector = NewsToolResults()
    collector.add_messages([_tm("get_news", STOCK_NEWS)])
    collector.on_tool_error(RuntimeError("boom"), name="get_global_news")

    assert collector.statuses()["get_news"] == "usable"
    assert collector.statuses()["get_global_news"] == "unavailable"


def test_news_prompt_removes_fabrication_pressure():
    from tradingagents.agents.utils.prompt_library import load_builtin_prompt

    prompt = load_builtin_prompt(
        "news", values={"current_date": "2026-12-08", "ticker": "600519"}
    )

    assert "至少列出 3 个重要事件" not in prompt
    assert "不得编造" in prompt
    assert "无可核实事件" in prompt
    assert "已核实 0 条" in prompt
