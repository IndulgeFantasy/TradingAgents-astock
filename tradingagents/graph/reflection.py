# TradingAgents/graph/reflection.py

from typing import Any


class Reflector:
    """Handles reflection on trading decisions."""

    def __init__(self, quick_thinking_llm: Any):
        """Initialize the reflector with an LLM."""
        self.quick_thinking_llm = quick_thinking_llm
        self.log_reflection_prompt = self._get_log_reflection_prompt()

    def _get_log_reflection_prompt(self) -> str:
        """Concise prompt for reflect_on_final_decision (Phase B log entries).

        Produces 2-4 sentences of plain prose — compact enough to be re-injected
        into future agent prompts without bloating the context window.
        """
        return (
            "You are a trading analyst reviewing your own past decision now that the outcome is known.\n"
            "Write exactly 2-4 sentences of plain prose (no bullets, no headers, no markdown).\n\n"
            "Cover in order:\n"
            "1. Was the directional call correct? (cite the alpha figure)\n"
            "2. Which part of the investment thesis held or failed?\n"
            "3. One concrete lesson to apply to the next similar analysis.\n\n"
            "Be specific and terse. Your output will be stored verbatim in a decision log "
            "and re-read by future analysts, so every word must earn its place."
        )

    def _get_settled_reflection_prompt(self) -> str:
        """Prompt for structured memory: the outcome is an observation, not a verdict."""
        return (
            "You are a trading analyst reviewing a past decision now that its first "
            "forward observation is known.\n"
            "Write exactly 2-4 sentences of plain prose (no bullets, no headers, no markdown).\n\n"
            "State what the observation is consistent with, what remains uncertain, and one "
            "process lesson for the next similar analysis. Do not claim causality the price "
            "move cannot show; the observation covers only the first few sessions, not the "
            "decision's full horizon."
        )

    def reflect_on_settled_decision(self, decision: dict, outcome: dict) -> str:
        """Reflection for one settled structured-memory decision."""
        ticker = decision.get("ticker", "?")
        rating = decision.get("rating", "?")
        horizon = decision.get("horizon") or "horizon not stated"
        thesis = str(decision.get("thesis") or "").strip()
        def pct(value):
            try:
                return f"{float(value):+.2%}"
            except (TypeError, ValueError):
                return "n/a"

        raw = pct(outcome.get("raw"))
        alpha = pct(outcome.get("alpha"))
        benchmark_return = pct(outcome.get("benchmark_return"))
        sessions = outcome.get("sessions", "?")
        entry = (outcome.get("entry") or {}).get("date", "?")
        exit_ = (outcome.get("exit") or {}).get("date", "?")
        basis = outcome.get("basis") or "basis not recorded"
        messages = [
            ("system", self._get_settled_reflection_prompt()),
            (
                "human",
                (
                    f"Decision as of {decision.get('effective', '?')}: {rating} on {ticker}, "
                    f"horizon {horizon}.\n"
                    f"Thesis:\n{thesis}\n\n"
                    f"Observation: {sessions} trading sessions ({entry} to {exit_}, {basis}), "
                    f"raw {raw}, benchmark {benchmark_return}, alpha {alpha}.\n"
                    "This is an observation of the first sessions, not a verdict on the "
                    "decision's horizon; the price move alone does not show which part of "
                    "the thesis was right or wrong, or what caused it."
                ),
            ),
        ]
        return self.quick_thinking_llm.invoke(messages).content

    def reflect_on_final_decision(
        self,
        final_decision: str,
        raw_return: float,
        alpha_return: float,
    ) -> str:
        """Single reflection call on the final trade decision with outcome context.

        Used by Phase B deferred reflection. The final_trade_decision already
        synthesises all analyst insights, so no separate market context is needed.
        """
        messages = [
            ("system", self.log_reflection_prompt),
            (
                "human",
                (
                    f"Raw return: {raw_return:+.1%}\n"
                    f"Alpha vs CSI 300 (沪深300): {alpha_return:+.1%}\n\n"
                    f"Final Decision:\n{final_decision}"
                ),
            ),
        ]
        return self.quick_thinking_llm.invoke(messages).content
