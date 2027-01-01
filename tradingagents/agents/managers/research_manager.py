"""Research Manager: turns the bull/bear debate into a structured investment plan for the trader."""

from __future__ import annotations

from tradingagents.agents.schemas import ResearchPlan, render_research_plan
from tradingagents.agents.utils.agent_utils import (
    build_instrument_context,
    get_language_instruction,
    get_memory_context_block,
)
from tradingagents.agents.utils.quality_context import quality_context_for_prompt
from tradingagents.agents.utils.report_consistency import (
    format_quality_conflicts,
)
from tradingagents.agents.utils.run_budget import (
    budget_warning,
    incomplete_debate_notice,
)
from tradingagents.agents.utils.structured import (
    bind_structured,
    invoke_structured_or_freetext,
)


def create_research_manager(llm):
    structured_llm = bind_structured(llm, ResearchPlan, "Research Manager")

    def research_manager_node(state) -> dict:
        instrument_context = build_instrument_context(state["company_of_interest"])
        history = state["investment_debate_state"].get("history", "")

        investment_debate_state = state["investment_debate_state"]
        budget_notice = budget_warning(state)
        debate_notice = incomplete_debate_notice(state, scope="investment")
        conflict_notice = format_quality_conflicts(
            state.get("quality_conflicts", [])
        )
        if conflict_notice:
            conflict_notice = "\n\n" + conflict_notice
        quality_context = quality_context_for_prompt(state)
        quality_notice = (
            "\n\n" + quality_context if quality_context else ""
        )

        prompt = f"""As the Research Manager and debate facilitator, your role is to critically evaluate this round of debate and deliver a clear, actionable investment plan for the trader.

{instrument_context}

Note: This is an A-share (China mainland) stock. Factor in regulatory policy impact, hot money / capital flow dynamics, and lockup expiry / insider reduction risks when synthesising the debate.

---

**Your role boundaries (IMPORTANT):**
- You are a debate judge, NOT a data analyst. Your job is to weigh the bull/bear arguments on their logical merit and decide which side carried the round.
- All data verification has already been done upstream by the analysts and the Quality Gate node. You must NOT attempt to fetch, verify, or cross-check any data yourself.
- You have NO tools available. Do NOT emit tool calls, function invocations, or XML tags like `<tool_calls>`. Any such output is a hallucination and will be discarded. Work purely from the debate history below.
- If you believe a key data point is missing or uncertain, say so explicitly in your rationale and factor that uncertainty into your recommendation — do not try to "verify" it.

---

**Rating Scale** (use exactly one):
- **Buy**: Strong conviction in the bull thesis; recommend taking or growing the position
- **Overweight**: Constructive view; recommend gradually increasing exposure
- **Hold**: Balanced view; recommend maintaining the current position
- **Underweight**: Cautious view; recommend trimming exposure
- **Sell**: Strong conviction in the bear thesis; recommend exiting or avoiding the position

Commit to a clear stance whenever the debate's strongest arguments warrant one; reserve Hold for situations where the evidence on both sides is genuinely balanced.

**Structured dual-view fields (fill when evidence allows):**
- `absolute_rating`: standalone 3-6 month absolute view (valuation, fundamentals, cash flow, risk).
- `relative_rating_20d` / `relative_rating_60d`: relative to CSI300 over 20/60 trading days.
- `recommendation` remains the legacy single medium-term stance; do not let it hide disagreement between the absolute and relative views.
- `thesis`: 2-4 sentence core thesis with `[eN]` evidence citations where available.
Weigh evidence strength, report quality grades and the deterministic market regime baseline at least as heavily as debate rhetoric. State the strongest counter-argument and explicit invalidation conditions; if key evidence is missing or graded C/D/F, lower confidence rather than asserting certainty.

---

**Debate History:**
{history}{budget_notice}{debate_notice}{conflict_notice}{quality_notice}""" + get_memory_context_block(
            state.get("memory_context", "")
        ) + get_language_instruction()

        investment_plan = invoke_structured_or_freetext(
            structured_llm,
            llm,
            prompt,
            render_research_plan,
            "Research Manager",
        )

        new_investment_debate_state = {
            "judge_decision": investment_plan,
            "history": investment_debate_state.get("history", ""),
            "bear_history": investment_debate_state.get("bear_history", ""),
            "bull_history": investment_debate_state.get("bull_history", ""),
            "current_response": investment_plan,
            "count": investment_debate_state["count"],
        }

        return {
            "investment_debate_state": new_investment_debate_state,
            "investment_plan": investment_plan,
        }

    return research_manager_node
