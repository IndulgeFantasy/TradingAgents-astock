import logging
import threading
from typing import Any, Dict, List, Union

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_core.messages import AIMessage

from tradingagents.llm_clients.contracts import log_usage_anomaly_once, sanitize_usage

logger = logging.getLogger(__name__)


class StatsCallbackHandler(BaseCallbackHandler):
    """Callback handler that tracks LLM calls, tool calls, and token usage."""

    def __init__(self, *, provider: str = "", model: str = "") -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.provider = str(provider or "")
        self.default_model = str(model or "")
        self.llm_calls = 0
        self.tool_calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.usage_anomalies = 0

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        **kwargs: Any,
    ) -> None:
        """Increment LLM call counter when an LLM starts."""
        with self._lock:
            self.llm_calls += 1

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[Any]],
        **kwargs: Any,
    ) -> None:
        """Increment LLM call counter when a chat model starts."""
        with self._lock:
            self.llm_calls += 1

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        """Extract token usage from LLM response."""
        try:
            generation = response.generations[0][0]
        except (IndexError, TypeError):
            return

        usage_metadata = None
        model_name = self.default_model
        if hasattr(generation, "message"):
            message = generation.message
            if isinstance(message, AIMessage) and hasattr(message, "usage_metadata"):
                usage_metadata = message.usage_metadata
                metadata = getattr(message, "response_metadata", None) or {}
                if metadata.get("model_name"):
                    model_name = str(metadata["model_name"])

        if usage_metadata:
            raw_in = usage_metadata.get("input_tokens", 0)
            raw_out = usage_metadata.get("output_tokens", 0)
            safe_in, safe_out, plausible = sanitize_usage(
                raw_in,
                raw_out,
                provider=self.provider,
                model=model_name,
            )
            with self._lock:
                if plausible:
                    self.tokens_in += safe_in
                    self.tokens_out += safe_out
                else:
                    self.usage_anomalies += 1
                    log_usage_anomaly_once(
                        provider=self.provider,
                        model=model_name or "unknown",
                        raw_input=raw_in,
                        raw_output=raw_out,
                    )

    def on_tool_start(
        self,
        serialized: Dict[str, Any],
        input_str: str,
        **kwargs: Any,
    ) -> None:
        """Increment tool call counter when a tool starts."""
        with self._lock:
            self.tool_calls += 1

    def get_stats(self) -> Dict[str, Any]:
        """Return current statistics."""
        with self._lock:
            return {
                "llm_calls": self.llm_calls,
                "tool_calls": self.tool_calls,
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "usage_anomalies": self.usage_anomalies,
            }
