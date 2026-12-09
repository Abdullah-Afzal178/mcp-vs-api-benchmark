"""Capture one MCP tools/call on the wire next to the same REST request.

Records the exact JSON-RPC request, the raw response body the hosted server
returns, and the REST body for the same fields, so you can see the envelope
MCP adds around the same data.

Usage (the key comes from the environment, never the command line):
  export IPGEO_API_KEY=...
  python wire_trace.py --out results/wire-trace.json
"""
import argparse
import json
import os
import sys

import requests

from mcp_http import PROTOCOL_VERSION, McpError, McpHttpClient

MCP_URL = "https://mcp.ipgeolocation.io/mcp"
REST_URL = "https://api.ipgeolocation.io/v3/ipgeo"
TIMEOUT = (3.0, 20.0)
IP = "8.8.8.8"
FIELDS = "location.city,asn.organization"


def run(key: str) -> dict:
    client = McpHttpClient(MCP_URL, {"X-IPGeolocation-API-Key": key}, timeout=TIMEOUT)
    client.initialize()
    arguments = {"ip": IP, "fields": FIELDS}
    client.call_tool("lookup_ip", arguments)
    trace = {
        # initialize used id 1, so the call is id 2 (see mcp_http.McpHttpClient).
        "request_json": {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "lookup_ip", "arguments": arguments}},
        "status": client.last_status,
        "raw_response_body": client.last_body,
        "protocol": PROTOCOL_VERSION,
    }
    try:
        rest = requests.get(REST_URL, params={"apiKey": key, "ip": IP, "fields": FIELDS},
                            timeout=TIMEOUT)
        trace["rest_same_fields"] = {"status": rest.status_code,
                                     "credits": rest.headers.get("X-Credits-Charged"),
                                     "body": rest.text}
    except requests.RequestException as exc:
        # The key is in the URL, so record the exception type only.
        trace["rest_same_fields"] = {"error": type(exc).__name__}
    return trace


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="wire-trace.json")
    args = parser.parse_args()
    key = os.environ.get("IPGEO_API_KEY")
    if not key:
        print("Set IPGEO_API_KEY first.", file=sys.stderr)
        return 2
    try:
        trace = run(key)
    except McpError as exc:
        print(f"MCP request failed: {exc.kind} (HTTP {exc.status})", file=sys.stderr)
        return 1
    text = json.dumps(trace, indent=2, ensure_ascii=False)
    if key in text:
        print("Refusing to write output that contains the API key.", file=sys.stderr)
        return 1
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
