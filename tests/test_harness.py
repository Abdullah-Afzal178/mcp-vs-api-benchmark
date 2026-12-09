"""Offline tests: fake transports for the IP API, the MCP server and the OpenAI API.

Run: cd code && python -m pytest -q
"""
import json
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ip_tool  # noqa: E402
import measure  # noqa: E402
from mcp_http import McpError, McpHttpClient, _parse_sse, tool_result_text  # noqa: E402

KEY = "SECRET-KEY-123"


class FakeResponse:
    def __init__(self, status=200, body="", headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


class FakeMcpSession:
    """Acts as the hosted server: checks the key header, answers JSON-RPC."""

    def __init__(self, tools, call_handler=None, sse=False, page_size=None):
        self.tools = tools
        self.call_handler = call_handler or (lambda name, args: {
            "content": [{"type": "text", "text": json.dumps({"ip": args.get("ip")})}]})
        self.sse = sse
        self.page_size = page_size
        self.requests = []

    def post(self, url, json=None, headers=None, timeout=None):
        assert timeout is not None, "every call needs a timeout"
        self.requests.append({"json": json, "headers": headers})
        if headers.get("X-IPGeolocation-API-Key") != KEY:
            return FakeResponse(401, {"error": "api_key_required"})
        method = json.get("method")
        if "id" not in json:
            return FakeResponse(202, "")
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake", "version": "1"},
                      "capabilities": {"tools": {}}}
        elif method == "tools/list":
            start = int((json.get("params") or {}).get("cursor") or 0)
            size = self.page_size or len(self.tools)
            page = self.tools[start:start + size]
            result = {"tools": page}
            if start + size < len(self.tools):
                result["nextCursor"] = str(start + size)
        elif method == "tools/call":
            p = json["params"]
            result = self.call_handler(p["name"], p["arguments"])
        else:
            return FakeResponse(200, {"jsonrpc": "2.0", "id": json["id"],
                                      "error": {"code": -32601, "message": "nope"}})
        msg = {"jsonrpc": "2.0", "id": json["id"], "result": result}
        if self.sse:
            note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
            body = f"event: message\ndata: {json_dumps(note)}\n\nevent: message\ndata: {json_dumps(msg)}\n\n"
            return FakeResponse(200, body, {"Content-Type": "text/event-stream",
                                            "Mcp-Session-Id": "s-1"})
        return FakeResponse(200, msg, {"Content-Type": "application/json", "Mcp-Session-Id": "s-1"})


def json_dumps(obj):
    return json.dumps(obj)


TOOLS = [
    {"name": "lookup_ip", "description": "Look up an IP.",
     "inputSchema": {"type": "object", "properties": {"ip": {"type": "string"}},
                     "required": ["ip"]}},
    {"name": "check_security", "description": "Security data for an IP.",
     "inputSchema": {"type": "object", "properties": {"ip": {"type": "string"}}},
     "annotations": {"readOnlyHint": True}},
]


# ---------- MCP client ----------

@pytest.mark.parametrize("sse", [False, True])
def test_client_flow_json_and_sse(sse):
    fake = FakeMcpSession(TOOLS, sse=sse)
    c = McpHttpClient("https://mcp.example/mcp", {"X-IPGeolocation-API-Key": KEY}, session=fake)
    c.initialize()
    tools = c.list_tools()
    res = c.call_tool("lookup_ip", {"ip": "8.8.8.8"})
    assert [t["name"] for t in tools] == ["lookup_ip", "check_security"]
    assert json.loads(tool_result_text(res)) == {"ip": "8.8.8.8"}
    # Session id and negotiated protocol version ride on every later request.
    later = fake.requests[-1]["headers"]
    assert later["Mcp-Session-Id"] == "s-1"
    assert later["MCP-Protocol-Version"] == "2025-06-18"
    assert fake.requests[1]["json"]["method"] == "notifications/initialized"


def test_pagination_is_followed_and_bounded():
    fake = FakeMcpSession(TOOLS * 5, page_size=2)
    c = McpHttpClient("https://mcp.example/mcp", {"X-IPGeolocation-API-Key": KEY}, session=fake)
    c.initialize()
    assert len(c.list_tools()) == 10
    assert len(c.list_tools(max_pages=2)) == 4


def test_auth_failure_is_fixed_text():
    fake = FakeMcpSession(TOOLS)
    c = McpHttpClient("https://mcp.example/mcp", {"Authorization": f"Bearer {KEY}"}, session=fake)
    with pytest.raises(McpError) as exc:
        c.initialize()
    assert exc.value.kind == "auth" and exc.value.status == 401
    assert KEY not in str(exc.value) and "api_key_required" not in str(exc.value)


def test_network_error_never_carries_url():
    class Boom:
        def post(self, *a, **k):
            raise requests.ConnectionError(f"Max retries exceeded with url: /mcp?apiKey={KEY}")

    c = McpHttpClient("https://mcp.example/mcp", {}, session=Boom())
    with pytest.raises(McpError) as exc:
        c.initialize()
    assert str(exc.value) == "network"
    assert exc.value.__suppress_context__ is True


def test_rpc_error_is_kept_for_measurement_not_raised_text():
    fake = FakeMcpSession(TOOLS)
    c = McpHttpClient("https://mcp.example/mcp", {"X-IPGeolocation-API-Key": KEY}, session=fake)
    c.initialize()
    with pytest.raises(McpError) as exc:
        c._request("does/not/exist")
    assert str(exc.value) == "rpc"
    assert c.last_rpc_error["code"] == -32601


def test_sse_parser_skips_notifications_and_garbage():
    text = "data: not json\n\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"x\"}\n\ndata: {\"id\":7,\"result\":{}}\n"
    assert _parse_sse(text, 7) == {"id": 7, "result": {}}
    assert _parse_sse(text, 8) is None


# ---------- measurement helpers ----------

def test_percentile_nearest_rank():
    xs = list(range(1, 31))  # 1..30
    assert measure.pct(xs, 50) == 15
    assert measure.pct(xs, 95) == 29
    assert measure.pct([], 95) is None


def test_redaction():
    assert measure.redact(f"x {KEY} y", KEY) == "x <IPGEO_API_KEY> y"
    assert measure.has_key(f"..{KEY}..", KEY) and not measure.has_key("clean", KEY)


def test_schema_tokens_counts_one_vs_all():
    s = measure.measure_schemas(TOOLS)
    assert s["path_b_tool_count"] == 2
    assert s["path_b_all_tools_as_served"] > s["path_b_lookup_ip_model_facing"]
    assert set(s["path_b_per_tool_model_facing"]) == {"lookup_ip", "check_security"}
    # The published row 54 schema, tokenized the same way every time.
    assert s["path_a_lookup_ip_function"] == measure.tokens(measure.compact(ip_tool.OPENAI_TOOL))


def test_model_facing_drops_annotations():
    assert "annotations" not in measure.model_facing(TOOLS[1])


# ---------- Path A: the published function ----------

def test_published_function_hides_key_on_connection_error(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError(f"Max retries exceeded with url: /v3/ipgeo?apiKey={KEY}")

    monkeypatch.setenv("IPGEO_API_KEY", KEY)
    monkeypatch.setattr(ip_tool.requests, "get", boom)
    ip_tool._cache.clear()
    out = ip_tool.lookup_ip("8.8.8.8")
    assert out == {"error": "network", "message": "The IP lookup service could not be reached.",
                   "retryable": True}


def test_rest_get_returns_type_not_message():
    class Boom:
        def get(self, *a, **k):
            raise requests.ConnectionError(f"url: /v3/ipgeo?apiKey={KEY}")

    r = measure.rest_get(Boom(), "https://api.example/v3/ipgeo", {"apiKey": KEY})
    assert r["error"] == "ConnectionError" and KEY not in json.dumps(r)


# ---------- SDK-level checks (no network) ----------

def test_openai_sdk_sends_custom_header_in_mcp_tool():
    """The Responses API request body carries `headers` exactly as configured."""
    import httpx2
    from openai import OpenAI

    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx2.Response(200, json={
            "id": "resp_1", "object": "response", "created_at": 0, "status": "completed",
            "model": "m", "output": [], "parallel_tool_calls": True, "tool_choice": "auto",
            "tools": []})

    client = OpenAI(api_key="test", base_url="https://api.example/v1", timeout=5.0,
                    max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    tool = {"type": "mcp", "server_label": "ipgeolocation",
            "server_url": "https://mcp.ipgeolocation.io/mcp",
            "headers": {"X-IPGeolocation-API-Key": KEY},
            "allowed_tools": ["lookup_ip"], "require_approval": "never"}
    client.responses.create(model="m", input="Where is 8.8.8.8?", tools=[tool], store=False)
    sent = seen["body"]["tools"][0]
    assert sent["headers"] == {"X-IPGeolocation-API-Key": KEY}
    assert sent["allowed_tools"] == ["lookup_ip"]


def test_anthropic_sdk_mcp_server_has_no_header_field():
    from anthropic.types.beta import BetaRequestMCPServerURLDefinitionParam as P
    assert set(P.__annotations__) == {"name", "type", "url", "authorization_token",
                                      "tool_configuration"}


# ---------- full harness run against fakes ----------

class FakeRest:
    def get(self, url, params=None, timeout=None):
        assert timeout is not None
        if params.get("apiKey") != KEY:
            return FakeResponse(401, {"message": "Provided API key is not valid."})
        ip = params.get("ip", "203.0.113.9")
        if ip == "10.0.0.1":
            return FakeResponse(423, {"message": "'10.0.0.1' is a bogon IP address."})
        if url.endswith("/security"):
            return FakeResponse(200, {"ip": ip, "security": {"threat_score": 90, "is_vpn": True}},
                                {"X-Credits-Charged": "2"})
        body = {"ip": ip, "location": {"country_name": "United States", "city": "Mountain View",
                                       "latitude": "37.42240", "longitude": "-122.08421"},
                "asn": {"as_number": "AS15169", "organization": "Google LLC"},
                "time_zone": {"name": "America/Los_Angeles"}}
        return FakeResponse(200, body, {"X-Credits-Charged": "1"})


class FakeCombined(FakeRest):
    def __init__(self):
        def handler(name, args):
            ip = args.get("ip")
            if ip in ("10.0.0.1", "8.8.8"):
                return {"isError": True, "content": [{"type": "text", "text": f"{ip} rejected"}]}
            return {"content": [{"type": "text", "text": json.dumps({"ip": ip, "city": "X"})}]}
        self._mcp = FakeMcpSession(TOOLS, call_handler=handler)

    def post(self, *a, **k):
        return self._mcp.post(*a, **k)


def test_full_run_offline(monkeypatch):
    monkeypatch.setattr(requests, "Session", FakeCombined)
    monkeypatch.setattr(ip_tool.requests, "get", FakeRest().get)
    monkeypatch.setenv("IPGEO_API_KEY", KEY)
    out = measure.run(KEY, runs=4)
    text = json.dumps(out)
    assert KEY not in text
    assert out["schemas"]["path_b_tool_count"] == 2
    assert out["latency"]["rest"]["n"] == 4 and out["latency"]["mcp"]["n"] == 4
    assert out["latency"]["rest_credits_per_call"] == ["1"]
    assert out["errors"]["path_a_private_ip"]["error"] == "not_public"
    assert out["errors"]["path_a_bad_key"]["error"] == "rejected"
    assert out["errors"]["mcp_private_ip"]["is_error"] is True
    assert out["errors"]["mcp_real_key_as_bearer"]["status"] == 401
    assert out["results"]["path_a_function_result_8888"]["tokens_compact"] > 0
    assert out["security"]["mcp_lookup_ip_include_security"] == {
        "skipped": "argument not in schema",
        "schema": TOOLS[0]["inputSchema"]}
    assert out["network_floor"]["mcp_unauthenticated_post"]["n"] == 15
    assert out["network_floor"]["rest_private_ip"]["n"] == 15
    # The env var the published function reads is restored after the bad-key test.
    assert os.environ["IPGEO_API_KEY"] == KEY


def test_modern_probe_sends_2026_headers_and_redacts(monkeypatch):
    seen = []

    class Rec:
        def post(self, url, json=None, headers=None, timeout=None):
            assert timeout is not None
            seen.append(headers)
            return FakeResponse(400, {"jsonrpc": "2.0", "id": 1, "error": {
                "code": -32000, "message": f"unsupported; key {KEY}",
                "data": {"supported": ["2025-06-18"]}}}, {"Content-Type": "application/json"})

    out = measure.probe_modern(KEY, session=Rec())
    assert seen[0]["MCP-Protocol-Version"] == "2026-07-28" and seen[0]["Mcp-Method"] == "tools/list"
    assert seen[1]["Mcp-Name"] == "lookup_ip"
    assert out["tools_list"]["status"] == 400
    assert KEY not in json.dumps(out)


def test_security_tool_shape_and_schema_tokens():
    import security_tool
    data = {"ip": "145.223.7.7", "security": {
        "threat_score": 90, "is_vpn": True, "vpn_provider_names": ["SurfShark VPN"],
        "is_proxy": True, "proxy_provider_names": ["A", "B"], "is_residential_proxy": True,
        "is_tor": False, "is_relay": False, "is_cloud_provider": False,
        "cloud_provider_name": "Should Not Appear"}}
    shaped = security_tool.shape_security(data)
    assert shaped["cloud_provider"] is None and shaped["threat_score"] == 90
    assert security_tool.shape_security({}) == {
        "ip": None, "threat_score": None, "vpn": None, "vpn_providers": [], "proxy": None,
        "residential_proxy": None, "proxy_providers": [], "tor": None, "relay": None,
        "cloud_provider": None}
    s = measure.measure_schemas(TOOLS)
    assert s["path_a_two_functions"] == s["path_a_lookup_ip_function"] + measure.tokens(
        measure.compact(security_tool.SECURITY_TOOL))
