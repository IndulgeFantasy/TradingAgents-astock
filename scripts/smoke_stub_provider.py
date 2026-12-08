"""CI smoke: exercise the model adapter against a stub OpenAI-compatible server.

Run with:
    python scripts/smoke_stub_provider.py

It checks the real ``ChatOpenAI`` path, not a mocked client: streaming,
non-streaming, usage metadata and error classification.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from langchain_core.messages import HumanMessage

from tradingagents.llm_clients.contracts import ModelErrorKind
from tradingagents.llm_clients.errors import classify_exception
from tradingagents.llm_clients.runtime import ModelRuntime, create_model_runtime
from tradingagents.utils.redaction import redact

USAGE = {
    "prompt_tokens": 7,
    "completion_tokens": 3,
    "total_tokens": 10,
}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _json(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/v1/models":
            self._json(
                {
                    "object": "list",
                    "data": [{"id": "stub-model", "object": "model"}],
                }
            )
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        stream = bool(request.get("stream"))
        if not stream:
            self._json(
                {
                    "id": "stub-1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "stub-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "smoke answer",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": USAGE,
                }
            )
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        def chunk(delta: dict, finish: str | None = None, usage: dict | None = None) -> None:
            payload = {
                "id": "stub-1",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "stub-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish,
                    }
                ],
            }
            if usage is not None:
                payload["usage"] = usage
            self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
            self.wfile.flush()

        chunk({"role": "assistant", "content": "smoke "})
        chunk({"content": "answer"})
        chunk({}, finish="stop", usage=USAGE)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in content
        )
    return str(content)


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    os.environ.setdefault("OPENAI_COMPATIBLE_API_KEY", "smoke-key")
    os.environ.setdefault("TRADINGAGENTS_MAX_TOKENS", "1024")

    try:
        runtime = create_model_runtime(
            "openai_compatible",
            "stub-model",
            base_url=f"http://127.0.0.1:{port}/v1",
        )
        response = runtime.invoke([HumanMessage(content="say smoke")])
        answer = _text(response.content)
        assert "smoke answer" in answer, answer
        usage = ModelRuntime.usage_from_message(response)
        assert usage.input_tokens == 7, usage.to_dict()
        assert usage.output_tokens == 3, usage.to_dict()

        streamed = "".join(
            _text(chunk.content)
            for chunk in runtime.stream([HumanMessage(content="say smoke")])
        )
        assert "smoke answer" in streamed, streamed
        assert runtime.context_window is None
        assert runtime.descriptor.supports_structured_output

        error = classify_exception(
            RuntimeError("429 rate limit exceeded"),
            provider="stub",
            model="stub-model",
        )
        assert error.kind is ModelErrorKind.RATE_LIMITED, error.to_dict()
        assert error.retryable

        os.environ["OPENAI_API_KEY"] = "sk-smoke-secret-123456"
        scrubbed = redact("request failed with sk-smoke-secret-123456")
        assert "sk-smoke-secret-123456" not in scrubbed, scrubbed
        assert "***" in scrubbed, scrubbed
    finally:
        server.shutdown()
        server.server_close()

    print("smoke: model adapter ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
