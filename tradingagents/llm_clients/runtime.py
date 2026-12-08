"""Thin runtime facade over the LangChain-compatible model.

Agents keep using ``BaseChatModel`` (``bind_tools``, ``with_structured_output``
and LangGraph's ToolNode) exactly as before.  This facade is the seam for new
callers that need normalized errors, usage and context-window metadata without
importing every provider SDK.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncIterator, Iterator, Optional

from .base_client import BaseLLMClient
from .capabilities import ModelCapabilities, get_capabilities
from .contracts import (
    ModelDescriptor,
    ModelError,
    ModelInvocationError,
    ModelUsage,
)
from .errors import classify_exception
from .registry import context_window_for_model, get_provider_spec


@dataclass
class ModelRuntime:
    provider: str
    model: str
    langchain_model: Any
    base_url: Optional[str] = None
    capabilities: ModelCapabilities | None = None
    context_window: Optional[int] = None

    @classmethod
    def from_client(
        cls,
        client: BaseLLMClient | None,
        *,
        provider: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        langchain_model: Any | None = None,
    ) -> "ModelRuntime":
        provider_name = (provider or getattr(client, "provider", None) or "").strip().lower()
        model_name = model or getattr(client, "model", "")
        runtime_model = langchain_model if langchain_model is not None else client.get_llm()
        spec = get_provider_spec(provider_name)
        return cls(
            provider=spec.name,
            model=model_name,
            base_url=base_url if base_url is not None else getattr(client, "base_url", None),
            langchain_model=runtime_model,
            capabilities=get_capabilities(model_name),
            context_window=context_window_for_model(spec.name, model_name),
        )

    @property
    def descriptor(self) -> ModelDescriptor:
        cap = self.capabilities or get_capabilities(self.model)
        return ModelDescriptor(
            provider=self.provider,
            model=self.model,
            base_url=self.base_url,
            context_window=self.context_window,
            max_output_tokens=cap.default_max_tokens,
            supports_tools=cap.supports_tool_choice or cap.supports_structured_output,
            supports_structured_output=cap.supports_structured_output,
            supports_streaming=cap.supports_streaming,
            supports_reasoning=cap.supports_reasoning,
            supports_replay=cap.supports_replay,
        )

    def _raise(self, exc: BaseException) -> None:
        raise ModelInvocationError(
            classify_exception(exc, provider=self.provider, model=self.model),
            exc,
        ) from exc

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        try:
            return self.langchain_model.invoke(input, config, **kwargs)
        except ModelInvocationError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalized at this boundary
            self._raise(exc)

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        try:
            if hasattr(self.langchain_model, "ainvoke"):
                return await self.langchain_model.ainvoke(input, config, **kwargs)
            return self.invoke(input, config, **kwargs)
        except ModelInvocationError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._raise(exc)

    def stream(self, input: Any, config: Any = None, **kwargs: Any) -> Iterator[Any]:
        stream = getattr(self.langchain_model, "stream", None)
        if stream is None:
            yield self.invoke(input, config, **kwargs)
            return
        try:
            yield from stream(input, config, **kwargs)
        except ModelInvocationError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._raise(exc)

    async def astream(
        self, input: Any, config: Any = None, **kwargs: Any
    ) -> AsyncIterator[Any]:
        astream = getattr(self.langchain_model, "astream", None)
        if astream is None:
            yield self.invoke(input, config, **kwargs)
            return
        try:
            async for chunk in astream(input, config, **kwargs):
                yield chunk
        except ModelInvocationError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._raise(exc)

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        try:
            return self.langchain_model.bind_tools(tools, **kwargs)
        except ModelInvocationError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._raise(exc)

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        try:
            return self.langchain_model.with_structured_output(schema, **kwargs)
        except ModelInvocationError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._raise(exc)

    @staticmethod
    def usage_from_message(message: Any) -> ModelUsage:
        return ModelUsage.from_message(message)

    @staticmethod
    def error_from_exception(
        exc: BaseException,
        *,
        provider: str = "",
        model: str = "",
    ) -> ModelError:
        return classify_exception(exc, provider=provider, model=model)

    def __getattr__(self, name: str) -> Any:
        # Keep compatibility with callers that expect the wrapped LangChain
        # model (callbacks, .with_config, `.model_name`, ...).
        return getattr(self.langchain_model, name)


def create_model_runtime(
    provider: str,
    model: str,
    base_url: str | None = None,
    **kwargs: Any,
) -> ModelRuntime:
    """Build a provider client and wrap its LangChain model in a runtime."""
    from .factory import create_llm_client

    client = create_llm_client(provider, model, base_url, **kwargs)
    return ModelRuntime.from_client(
        client,
        provider=provider,
        model=model,
        base_url=base_url,
    )
