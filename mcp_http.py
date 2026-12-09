"""A minimal MCP client over Streamable HTTP, written for measurement.

It speaks JSON-RPC 2.0 over HTTPS POST and handles both plain JSON and
Server-Sent Events responses. It does just enough (initialize, tools/list,
tools/call) to see exactly what an MCP server sends a model, byte for byte.
For a real agent, use an MCP SDK or your model provider's MCP connector.
"""
import json

import requests

PROTOCOL_VERSION = "2025-06-18"


class McpError(Exception):
    """Fixed-message error. Never carries a response body, URL, or header."""

    def __init__(self, kind: str, status: int | None = None):
        super().__init__(kind if status is None else f"{kind} (HTTP {status})")
        self.kind = kind
        self.status = status


def _parse_json(text: str, want_id) -> dict | None:
    data = json.loads(text)
    if isinstance(data, list):  # a JSON-RPC batch; keep the reply to our request
        data = next((m for m in data if isinstance(m, dict) and m.get("id") == want_id), None)
    return data if isinstance(data, dict) else None


def _parse_sse(text: str, want_id) -> dict | None:
    """Return the JSON-RPC response with our id from an SSE stream."""
    data_lines: list[str] = []
    for line in text.splitlines() + [""]:
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line == "" and data_lines:
            try:
                msg = json.loads("\n".join(data_lines))
            except json.JSONDecodeError:
                msg = None
            data_lines = []
            # Servers may interleave notifications; skip anything that isn't our reply.
            if isinstance(msg, dict) and msg.get("id") == want_id:
                return msg
    return None


class McpHttpClient:
    def __init__(self, url: str, headers: dict, timeout=(3.0, 20.0), session=None):
        self.url = url
        self._auth_headers = dict(headers)
        self.timeout = timeout  # (connect, read); requests has no default
        self.session = session or requests.Session()
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self.server_info: dict | None = None
        self._next_id = 0
        # Kept for measurement only. Callers must redact before saving.
        self.last_status: int | None = None
        self.last_body: str | None = None
        self.last_rpc_error: dict | None = None

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json",
             "Accept": "application/json, text/event-stream",
             **self._auth_headers}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            h["MCP-Protocol-Version"] = self.protocol_version
        return h

    def _post(self, payload: dict, expect_reply: bool = True):
        try:
            resp = self.session.post(self.url, json=payload, headers=self._headers(),
                                     timeout=self.timeout)
        except requests.Timeout:
            raise McpError("timeout") from None
        except requests.RequestException:
            # from None: the original exception text can contain the URL.
            raise McpError("network") from None
        self.last_status = resp.status_code
        self.last_body = resp.text
        if resp.status_code in (401, 403):
            raise McpError("auth", resp.status_code)
        if not expect_reply:
            if resp.status_code >= 400:
                raise McpError("http", resp.status_code)
            return None
        if resp.status_code != 200:
            raise McpError("http", resp.status_code)
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            self.session_id = sid
        ctype = resp.headers.get("Content-Type", "")
        try:
            if "text/event-stream" in ctype:
                msg = _parse_sse(resp.text, payload["id"])
            else:
                msg = _parse_json(resp.text, payload["id"])
        except (json.JSONDecodeError, ValueError):
            raise McpError("protocol") from None
        if msg is None:
            raise McpError("protocol")
        if "error" in msg:
            self.last_rpc_error = msg["error"]
            raise McpError("rpc")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise McpError("protocol")
        return result

    def _request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            payload["params"] = params
        return self._post(payload)

    def initialize(self) -> dict:
        result = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "mcp-vs-api-harness", "version": "0.1"},
        })
        self.protocol_version = result.get("protocolVersion") or PROTOCOL_VERSION
        self.server_info = result.get("serverInfo")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                   expect_reply=False)
        return result

    def list_tools(self, max_pages: int = 10) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(max_pages):  # bound pagination; a broken server can loop
            result = self._request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(t for t in result.get("tools", []) if isinstance(t, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict) -> dict:
        return self._request("tools/call", {"name": name, "arguments": arguments})


def tool_result_text(result: dict) -> str:
    """The text blocks of a tools/call result, joined: what a connector hands the model."""
    parts = [c.get("text", "") for c in result.get("content", [])
             if isinstance(c, dict) and c.get("type") == "text"]
    return "\n".join(parts)
