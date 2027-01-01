from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import (
    ANALYST_TOOLSETS,
    build_instrument_context,
    get_analyst_prompt_suffix,
    retry_report_generation,
)
from tradingagents.agents.utils.prompt_library import load_prompt
from tradingagents.agents.utils.run_budget import budget_exhausted_reason, force_partial_report
from tradingagents.dataflows.config import get_config

import logging
logger = logging.getLogger(__name__)


def create_policy_analyst(llm):
    """A-stock policy analyst: tracks regulatory and industrial policy signals."""

    def policy_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        tools = list(ANALYST_TOOLSETS["policy"])

        system_message = (
            load_prompt(
                "policy",
                values={"current_date": current_date, "ticker": state["company_of_interest"]},
            )
            + get_analyst_prompt_suffix(
                "policy",
                state.get("memory_context", ""),
                state.get("market_regime", ""),
            )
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
                prompt, llm, state, "policy", budget_reason
            )
            return {
                "messages": [result],
                "policy_report": report,
                "analysis_budget": analysis_budget,
            }

        chain = prompt | llm.bind_tools(tools)
        result = chain.invoke(state["messages"])

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content if result.content else ""
            if not report.strip():
                report = retry_report_generation(
                    llm, state["messages"], result, "policy_analyst"
                )
        else:
            # Intermediate tool-call turn: do not publish partial content as
            # the report; stage.completed and final state must wait for the
            # no-tool-call final answer.
            tool_names = [tc.get("name", "?") for tc in result.tool_calls]
            logger.info("policy_analyst: tool_calls=%s", tool_names)

        return {
            "messages": [result],
            "policy_report": report,
        }

    return policy_analyst_node
