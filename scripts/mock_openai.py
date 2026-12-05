"""A tiny OpenAI-compatible upstream for exercising the gateway locally.

It needs no API key and can fail on purpose, which is the easiest way to see
the gateway's failover chain work:

    python scripts/mock_openai.py --port 8081 --fail-first 1
    OPENAI_BASE_URL=http://127.0.0.1:8081/v1 OPENAI_API_KEY=mock uvicorn app.main:app

``--fail-first 1`` makes the first provider call return 503, so a request to the
``smart`` route (gpt-4o -> gpt-4o-mini) is answered by the fallback with
``x-gateway-attempts: 2``.
"""

from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CALLS = {"count": 0}
ARGS = argparse.Namespace(port=8081, fail_first=0, fail_status=503)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:  # keep the output quiet
        pass

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path.rstrip("/") == "/v1/models":
            self._send_json(
                200,
                {"object": "list", "data": [{"id": "gpt-4o", "object": "model"}]},
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model", "gpt-4o-mini")
        CALLS["count"] += 1

        if CALLS["count"] <= ARGS.fail_first:
            print(f"mock: #{CALLS['count']} model={model} -> {ARGS.fail_status}", flush=True)
            self._send_json(
                ARGS.fail_status, {"error": {"message": "simulated upstream failure"}}
            )
            return

        print(f"mock: #{CALLS['count']} model={model} -> 200", flush=True)

        usage = {"prompt_tokens": 800, "completion_tokens": 200, "total_tokens": 1000}

        if body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("connection", "close")
            self.end_headers()
            chunks = [
                {"id": "mock-1", "model": model, "choices": [{"delta": {"content": "Hello"}}]},
                {"id": "mock-1", "model": model, "choices": [{"delta": {"content": " from the mock"}}]},
                {"id": "mock-1", "model": model, "choices": [], "usage": usage},
            ]
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.close_connection = True
            return

        self._send_json(
            200,
            {
                "id": "mock-1",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello from the mock"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": usage,
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Mock OpenAI-compatible upstream")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument(
        "--fail-first",
        type=int,
        default=0,
        help="return an error for the first N provider calls (to trigger failover)",
    )
    parser.add_argument("--fail-status", type=int, default=503)
    args = parser.parse_args()

    ARGS.port = args.port
    ARGS.fail_first = args.fail_first
    ARGS.fail_status = args.fail_status

    print(
        f"mock openai listening on http://{args.host}:{args.port}/v1 "
        f"(fail first {args.fail_first} calls with {args.fail_status})",
        flush=True,
    )
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
