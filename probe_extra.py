"""Follow-up probes after the first live run (Dec 8, 2026).

1. What a tool call returns when the key header is wrong (initialize and
   tools/list accepted it).
2. Network floor to the MCP endpoint vs the REST endpoint: an unauthenticated
   POST (rejected at the edge or origin) and a cheap REST error, both on
   keep-alive sessions, to separate distance from processing.
3. Response headers on REST that might expose credits or remaining balance,
   and the full shape of an MCP tools/call result (_meta, structuredContent).
"""
import json
import os
import statistics
import sys
import time

import requests

from measure import MCP_URL, REST_GEO, TIMEOUT, redact
from mcp_http import McpError, McpHttpClient, tool_result_text

KEY = os.environ.get("IPGEO_API_KEY", "").strip()
if not KEY:
    sys.exit("Set IPGEO_API_KEY first.")
out: dict = {}

# 1. Wrong key, then a tool call.
bad = McpHttpClient(MCP_URL, {"X-IPGeolocation-API-Key": "not-a-real-key-0000"}, timeout=TIMEOUT)
bad.initialize()
try:
    res = bad.call_tool("lookup_ip", {"ip": "8.8.4.4"})
    out["bad_key_tool_call"] = {"is_error": res.get("isError"), "text": tool_result_text(res)}
except McpError as err:
    out["bad_key_tool_call"] = {"error": str(err), "status": bad.last_status,
                                "body": redact(bad.last_body, KEY)}


# 2. Network floor, keep-alive, 15 samples each after one warm-up.
def timed(fn, n=15):
    fn()
    xs = []
    for _ in range(n):
        start = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - start) * 1000)
    return {"n": n, "p50_ms": round(statistics.median(xs), 1), "min_ms": round(min(xs), 1)}


mcp_sess, rest_sess = requests.Session(), requests.Session()
out["floor_mcp_unauthenticated_post"] = timed(lambda: mcp_sess.post(
    MCP_URL, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    headers={"Accept": "application/json, text/event-stream"}, timeout=TIMEOUT))
out["floor_rest_private_ip_423"] = timed(lambda: rest_sess.get(
    REST_GEO, params={"apiKey": KEY, "ip": "10.0.0.1"}, timeout=TIMEOUT))
good = McpHttpClient(MCP_URL, {"X-IPGeolocation-API-Key": KEY}, timeout=TIMEOUT)
good.initialize()
out["mcp_tools_list_keepalive"] = timed(lambda: good.list_tools(), n=10)

# 3. REST headers and the raw MCP result shape.
r = rest_sess.get(REST_GEO, params={"apiKey": KEY, "ip": "1.1.1.1",
                                    "fields": "location.city"}, timeout=TIMEOUT)
out["rest_headers"] = {k: v for k, v in r.headers.items()
                       if k.lower().startswith("x-") or "credit" in k.lower()
                       or "rate" in k.lower()}
res = good.call_tool("lookup_ip", {"ip": "9.9.9.9", "fields": "location.city"})
out["mcp_result_keys"] = sorted(res)
out["mcp_result_meta"] = res.get("_meta")
out["mcp_result_text"] = tool_result_text(res)
res2 = good.call_tool("lookup_ip", {"ip": "9.9.9.9", "fields": "location.city"})
out["mcp_repeat_same_args_identical"] = res2 == res
out["mcp_repeat_meta"] = res2.get("_meta")

text = json.dumps(out, ensure_ascii=False, indent=2)
if KEY in text:
    sys.exit("Key found in output; not writing.")
with open("results/probe-extra.json", "w", encoding="utf-8") as fh:
    fh.write(text)
print(text)
