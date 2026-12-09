from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import (
    build_instrument_context,
    get_analyst_prompt_suffix,
    get_article_content,
    get_web_search,
    get_global_news,
    get_news,
    get_stock_news,
    get_f10_news,
    retry_report_generation,
)
from tradingagents.agents.utils.prompt_library import load_prompt
from tradingagents.agents.utils.run_budget import budget_exhausted_reason, force_partial_report
from tradingagents.dataflows.config import get_config

import logging
logger = logging.getLogger(__name__)

# 搜索/正文工具单次分析硬上限。达到上限后节点自动切换为"无工具 LLM 调用",
# 强制基于已有信息生成最终报告(避免只记录搜索过程而无分析结论)。
_NEWS_TOOL_CAP = 12
_NEWS_TOOL_NAMES = ("get_web_search", "get_article_content")


def _count_news_tools(messages) -> int:
    """统计 messages 中 news 专用工具(搜索/正文)的调用次数。"""
    count = 0
    for msg in messages:
        if isinstance(msg, dict):
            tools = msg.get("tool_calls") or []
        else:
            tools = getattr(msg, "tool_calls", None) or []
        for tc in tools:
            if isinstance(tc, dict) and tc.get("name") in _NEWS_TOOL_NAMES:
                count += 1
    return count


def create_news_analyst(llm):
    def news_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        tools = [
            get_news,
            get_global_news,
            get_web_search,
            get_article_content,
            get_stock_news,
            get_f10_news,
        ]

        system_message = (
            load_prompt(
                "news",
                values={"current_date": current_date, "ticker": state["company_of_interest"]},
            )
            + get_analyst_prompt_suffix("news")
        )

        prompt = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    "You are a helpful AI assistant, collaborating with other assistants."
                    " Use the provided tools to progress towards answering the question."
                    " If you are unable to fully answer, that's OK; another assistant with different tools"
                    " will help where you left off. Execute what you can to make progress."
                    " If you or any other assistant has the FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** or deliverable,"
                    " prefix your response with FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** so the team knows to stop."
                    " You have access to the following tools: {tool_names}.\n{system_message}"
                    "For your reference, the current date is {current_date}. {instrument_context}",
                ),
                MessagesPlaceholder(variable_name="messages"),
            ]
        )

        prompt = prompt.partial(system_message=system_message)
        prompt = prompt.partial(tool_names=", ".join([tool.name for tool in tools]))
        prompt = prompt.partial(current_date=current_date)
        prompt = prompt.partial(instrument_context=instrument_context)

        messages = state["messages"]

        budget_reason = budget_exhausted_reason(state, state["messages"])
        if budget_reason:
            result, report, analysis_budget = force_partial_report(
                prompt, llm, state, "news", budget_reason
            )
            return {
                "messages": [result],
                "news_report": report,
                "analysis_budget": analysis_budget,
            }

        # 硬上限: 搜索/正文工具达上限后, 强制切换为无工具 LLM 调用生成最终报告。
        # 这样即使 LLM 一直想继续检索, 也绝不会出现"只记录搜索过程无分析结论"。
        news_tool_count = _count_news_tools(messages)
        if news_tool_count >= _NEWS_TOOL_CAP:
            logger.warning(
                "news_analyst: 搜索/正文工具达上限 %d 次, 强制生成最终报告",
                news_tool_count,
            )
            final_chain = prompt | llm
            cap_notice = (
                "\n\n[系统提示] 你的检索工具（get_web_search/get_article_content）"
                f"已使用满 {_NEWS_TOOL_CAP} 次上限。请立即停止检索，"
                "基于以上已获取的所有新闻/搜索信息，撰写完整的新闻分析报告"
                "（必须包含必采清单全部 5 项，无法覆盖的标注 [数据缺失]）。"
                "不要调用任何工具。"
            )
            final_messages = list(messages) + [
                {"role": "user", "content": cap_notice}
            ]
            result = final_chain.invoke(final_messages)
            report = result.content if result.content else ""
            if not report.strip():
                report = retry_report_generation(
                    llm, final_messages, result, "news_analyst"
                )
                # retry 用的是无工具 llm, 返回新消息避免残留 tool_calls 导致循环不停
                return {
                    "messages": [AIMessage(content=report)] if report.strip()
                               else [result],
                    "news_report": report,
                }
            return {
                "messages": [result],
                "news_report": report,
            }

        chain = prompt | llm.bind_tools(tools)
        result = chain.invoke(messages)

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content if result.content else ""
            if not report.strip():
                report = retry_report_generation(
                    llm, messages, result, "news_analyst"
                )
        else:
            # LLM may return both tool_calls and content simultaneously.
            # Keep the content as a candidate report so it's not lost.
            report = result.content if result.content else ""
            tool_names = [tc.get("name", "?") for tc in result.tool_calls]
            logger.info("news_analyst: tool_calls=%s", tool_names)

        return {
            "messages": [result],
            "news_report": report,
        }

    return news_analyst_node
