"""Raw transports for the MCP gateway: newline-delimited stdio and Streamable HTTP."""

from __future__ import annotations

import json
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO

from gateway.server import Gateway, MODERN_VERSION


def _inject_x402_headers(raw: bytes, headers: dict[str, str]) -> bytes:
    """Map x402 HTTP headers onto the JSON-RPC params for one request."""
    lower = {k.lower(): v for k, v in headers.items()}
    sig = lower.get("payment-signature") or lower.get("x-payment")
    client = lower.get("x-client-id")
    if not sig and not client:
        return raw
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw
    if not isinstance(message, dict):
        return raw
    params = message.get("params")
    if not isinstance(params, dict):
        params = {}
        message["params"] = params
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        meta = {}
        params["_meta"] = meta
    if sig and "x402/receipt" not in meta:
        meta["x402/receipt"] = sig
    if client and "x402/client_id" not in meta:
        meta["x402/client_id"] = client
    return json.dumps(message, ensure_ascii=False).encode("utf-8")


def handle_line(
    gateway: Gateway,
    raw: bytes,
    *,
    headers: dict[str, str] | None = None,
    response_headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    return gateway.dispatch(message, headers=headers, response_headers=response_headers)


def serve_stdio(gateway: Gateway, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> None:
    """Serve MCP JSON-RPC messages, one per line, over stdin/stdout."""
    reader = stdin or sys.stdin.buffer
    writer = stdout or sys.stdout.buffer
    for line in reader:
        if not line.strip():
            continue
        response = handle_line(gateway, line)
        if response is None:
            continue
        writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
        writer.flush()


def make_http_handler(gateway: Gateway, *, sse: bool = False) -> type[BaseHTTPRequestHandler]:
    session_id = secrets.token_hex(12)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            print(f"[http] {self.address_string()} {format % args}", file=sys.stderr)

        def _send(
            self, status: int, body: dict[str, Any], *,
            allow_sse: bool = False, extra_headers: dict[str, str] | None = None,
        ) -> None:
            text = json.dumps(body, ensure_ascii=False)
            use_sse = (
                allow_sse
                and sse
                and "text/event-stream" in self.headers.get("Accept", "")
            )
            if use_sse:
                raw = (f"event: message\ndata: {text}\n\n").encode("utf-8")
                content_type = "text/event-stream"
            else:
                raw = text.encode("utf-8")
                content_type = "application/json"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("MCP-Protocol-Version", MODERN_VERSION)
            self.send_header("Mcp-Session-Id", session_id)
            if use_sse:
                self.send_header("Cache-Control", "no-cache")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            self._send(status, body)

        def do_POST(self) -> None:  # noqa: N802
            # Always drain the body before responding, even on 404, so HTTP/1.1
            # keep-alive cannot parse leftover bytes as the next request line.
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
            except ValueError:
                self._send_json(400, {"error": "invalid Content-Length"})
                return
            if self.path.split("?")[0] != "/mcp":
                self._send_json(404, {"error": "not found"})
                return
            incoming = dict(self.headers)
            raw = _inject_x402_headers(raw, incoming)
            response_headers: dict[str, str] = {}
            response = handle_line(
                gateway, raw, headers=incoming, response_headers=response_headers
            )
            if response is None:
                self.send_response(202)
                self.send_header("Mcp-Session-Id", session_id)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, response, allow_sse=True, extra_headers=response_headers)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?")[0] == "/health":
                self._send_json(200, {"status": "ok", "service": "x402-mcp-gateway",
                                      "scheme": gateway.facilitator.scheme})
                return
            self._send_json(405, {"error": "use POST /mcp for JSON-RPC"})

    return Handler


def serve_http(
    gateway: Gateway, host: str = "127.0.0.1", port: int = 3002, *, sse: bool = False
) -> ThreadingHTTPServer:
    """Serve Streamable HTTP on POST /mcp (JSON, or SSE frames when sse=True)."""
    server = ThreadingHTTPServer((host, port), make_http_handler(gateway, sse=sse))
    mode = "SSE" if sse else "JSON"
    print(f"x402-mcp-gateway listening on http://{host}:{port}/mcp ({mode})", file=sys.stderr)
    return server
