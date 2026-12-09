from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import build_instrument_context, get_analyst_prompt_suffix, get_fund_flow, get_industry_hotmap, get_market_context, get_news, retry_report_generation
from tradingagents.agents.utils.prompt_library import load_prompt
from tradingagents.agents.utils.run_budget import budget_exhausted_reason, force_partial_report
from tradingagents.dataflows.config import get_config

import logging
logger = logging.getLogger(__name__)


def create_social_media_analyst(llm):
    def social_media_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        # 情绪不能只靠读新闻推断（#61）：光看文本，模型很容易把"这条新闻听起来利好"
        # 当成"市场情绪乐观"，而资金可能正在流出。加上资金流 / 热度榜 / 量价三样
        # 可核对的硬数据，让情绪判断有据可依，也能暴露"消息面与资金面背离"。
        tools = [
            get_news,
            get_fund_flow,
            get_market_context,
            get_industry_hotmap,
        ]

        system_message = (
            load_prompt(
                "social",
                values={"current_date": current_date, "ticker": state["company_of_interest"]},
            )
            + get_analyst_prompt_suffix("social")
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

        budget_reason = budget_exhausted_reason(state, state["messages"])
        if budget_reason:
            result, report, analysis_budget = force_partial_report(
                prompt, llm, state, "social", budget_reason
            )
            return {
                "messages": [result],
                "sentiment_report": report,
                "analysis_budget": analysis_budget,
            }

        chain = prompt | llm.bind_tools(tools)

        result = chain.invoke(state["messages"])

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content if result.content else ""
            if not report.strip():
                report = retry_report_generation(
                    llm, state["messages"], result, "social_media_analyst"
                )
        else:
            # LLM may return both tool_calls and content simultaneously.
            # Keep the content as a candidate report so it's not lost.
            report = result.content if result.content else ""
            tool_names = [tc.get("name", "?") for tc in result.tool_calls]
            logger.info("social_media_analyst: tool_calls=%s", tool_names)

        return {
            "messages": [result],
            "sentiment_report": report,
        }

    return social_media_analyst_node
