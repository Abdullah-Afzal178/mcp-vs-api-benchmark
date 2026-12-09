"""Measure one IP lookup two ways: a hand-written function over REST, and the
hosted ipgeolocation.io MCP server.

What it records (all from the machine it runs on, no model involved):
  - schema tokens: one function schema vs everything tools/list returns
  - result tokens: what each path would hand the model for the same IP
  - latency p50/p95: REST vs MCP tools/call, distinct IPs, keep-alive on both
  - credits: X-Credits-Charged on REST; what the MCP result says about cost and cache
  - auth: custom header vs bearer token against the hosted server
  - error text: exactly what each path would put in front of the model

Usage (the key comes from the environment, never the command line):
  export IPGEO_API_KEY=...
  python measure.py --runs 30 --out results/live.json
"""
import argparse
import json
import math
import os
import platform
import statistics
import sys
import time
from datetime import datetime, timezone

import requests
import tiktoken

import ip_tool
import security_tool
from mcp_http import McpError, McpHttpClient, tool_result_text

MCP_URL = "https://mcp.ipgeolocation.io/mcp"
REST_GEO = ip_tool.IPGEO_URL
REST_SECURITY = "https://api.ipgeolocation.io/v3/security"
TIMEOUT = (3.0, 20.0)  # (connect, read) for every HTTP call in this file
ENC = tiktoken.get_encoding("o200k_base")

# Real public addresses (resolvers, CDNs, big platforms). Distinct IPs keep
# the MCP server's 5-minute cache out of the latency numbers.
LATENCY_IPS = [
    "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9", "149.112.112.112",
    "208.67.222.222", "208.67.220.220", "4.2.2.2", "94.140.14.14", "185.228.168.9",
    "76.76.19.19", "156.154.70.1", "77.88.8.8", "84.200.69.80", "8.26.56.26",
    "2606:4700:4700::1111", "2001:4860:4860::8844", "13.107.42.14", "17.253.144.10",
    "151.101.1.140", "140.82.112.3", "104.16.132.229", "31.13.71.36",
    "142.250.72.14", "52.94.236.248", "23.192.228.80", "157.240.22.35",
    "98.137.11.163", "185.199.108.153", "199.232.68.133",
]
WARMUP_IP = "8.8.8.8"
SECURITY_IP = "145.223.7.7"  # the sample IP in the IP Security API docs
SECURITY_FIELDS = security_tool.SECURITY_FIELDS


def compact(obj) -> str:
    """Compact JSON with spaces after separators (json.dumps default)."""
    return json.dumps(obj, ensure_ascii=False)


def minified(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def tokens(text: str) -> int:
    return len(ENC.encode(text))


def pct(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile. With 30 samples, p95 is the 29th smallest."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def redact(text, key: str):
    if not isinstance(text, str) or not key:
        return text
    return text.replace(key, "<IPGEO_API_KEY>")


def has_key(text, key: str) -> bool:
    return bool(key) and isinstance(text, str) and key in text


def model_facing(tool: dict) -> dict:
    """The parts of an MCP tool definition a connector turns into a function schema."""
    return {k: tool[k] for k in ("name", "description", "inputSchema") if k in tool}


# ---------- REST (Path A) ----------

def rest_get(session, url: str, params: dict) -> dict:
    """One REST call. Returns status, credits header, body text and wall time."""
    start = time.perf_counter()
    try:
        resp = session.get(url, params=params, timeout=TIMEOUT)
    except requests.RequestException as exc:
        # Type only: str(exc) from requests contains the URL, and the URL has apiKey.
        return {"status": None, "error": type(exc).__name__,
                "ms": (time.perf_counter() - start) * 1000}
    return {
        "status": resp.status_code,
        "ms": (time.perf_counter() - start) * 1000,
        "credits": resp.headers.get("X-Credits-Charged"),
        "body": resp.text,
    }


def json_or_none(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


# ---------- measurements ----------

def measure_schemas(tools: list[dict]) -> dict:
    by_name = {t.get("name"): t for t in tools}
    out = {
        "path_a_lookup_ip_function": tokens(compact(ip_tool.OPENAI_TOOL)),
        "path_a_two_functions": tokens(compact(ip_tool.OPENAI_TOOL))
        + tokens(compact(security_tool.SECURITY_TOOL)),
        "path_b_tool_count": len(tools),
        "path_b_tool_names": sorted(by_name),
        "path_b_all_tools_as_served": tokens(compact(tools)),
        "path_b_all_tools_model_facing": tokens(compact([model_facing(t) for t in tools])),
        "path_b_per_tool_model_facing": {
            name: tokens(compact(model_facing(t))) for name, t in sorted(by_name.items())
        },
        "path_b_fields_present": sorted({k for t in tools for k in t}),
    }
    if "lookup_ip" in by_name:
        out["path_b_lookup_ip_model_facing"] = tokens(compact(model_facing(by_name["lookup_ip"])))
        out["path_b_lookup_ip_input_schema"] = by_name["lookup_ip"].get("inputSchema")
    return out


def measure_results(session, mcp: McpHttpClient, key: str, tools: list[dict]) -> dict:
    out: dict = {}
    full = rest_get(session, REST_GEO, {"apiKey": key, "ip": "8.8.8.8"})
    full_json = json_or_none(full.get("body"))
    out["rest_full_8888"] = {
        "status": full["status"], "credits": full.get("credits"),
        "tokens_compact": tokens(compact(full_json)) if full_json else None,
        "tokens_minified": tokens(minified(full_json)) if full_json else None,
        "top_level_keys": sorted(full_json) if isinstance(full_json, dict) else None,
    }
    trimmed = rest_get(session, REST_GEO, {"apiKey": key, "ip": "8.8.8.8",
                                           "fields": ip_tool.FIELDS})
    trimmed_json = json_or_none(trimmed.get("body"))
    shaped = ip_tool._shape(trimmed_json) if isinstance(trimmed_json, dict) else None
    out["path_a_function_result_8888"] = {
        "status": trimmed["status"], "credits": trimmed.get("credits"),
        "result": shaped, "tokens_compact": tokens(compact(shaped)) if shaped else None,
    }
    try:
        res = mcp.call_tool("lookup_ip", {"ip": "8.8.8.8"})
        text = tool_result_text(res)
        out["path_b_lookup_ip_8888"] = {
            "is_error": res.get("isError", False),
            "text_tokens": tokens(text),
            "structured_tokens": tokens(compact(res["structuredContent"]))
            if "structuredContent" in res else None,
            "content_types": [c.get("type") for c in res.get("content", [])],
            "text": redact(text, key),
            "has_key": has_key(text, key),
        }
    except McpError as err:
        out["path_b_lookup_ip_8888"] = {"error": str(err)}
    # If the server lets the model ask for fewer fields, measure that too.
    schema = next((t.get("inputSchema", {}) for t in tools if t.get("name") == "lookup_ip"), {})
    if "fields" in schema.get("properties", {}):
        try:
            res = mcp.call_tool("lookup_ip", {"ip": "8.8.8.8", "fields": ip_tool.FIELDS})
            text = tool_result_text(res)
            out["path_b_lookup_ip_8888_with_fields"] = {
                "is_error": res.get("isError", False), "text_tokens": tokens(text),
                "text": redact(text, key)}
        except McpError as err:
            out["path_b_lookup_ip_8888_with_fields"] = {"error": str(err)}
    return out


def measure_latency(session, mcp: McpHttpClient, key: str, ips: list[str]) -> dict:
    # Warm both connections so TLS setup isn't in the samples.
    rest_get(session, REST_GEO, {"apiKey": key, "ip": WARMUP_IP, "fields": ip_tool.FIELDS})
    try:
        mcp.call_tool("lookup_ip", {"ip": WARMUP_IP})
    except McpError:
        pass
    rest_ms, mcp_ms, credits, failures = [], [], [], []
    for i, ip in enumerate(ips):
        def do_rest():
            r = rest_get(session, REST_GEO, {"apiKey": key, "ip": ip, "fields": ip_tool.FIELDS})
            if r["status"] == 200:
                rest_ms.append(r["ms"])
                credits.append(r.get("credits"))
            else:
                failures.append({"path": "rest", "ip": ip, "status": r["status"]})

        def do_mcp():
            start = time.perf_counter()
            try:
                res = mcp.call_tool("lookup_ip", {"ip": ip})
            except McpError as err:
                failures.append({"path": "mcp", "ip": ip, "error": str(err)})
                return
            if res.get("isError"):
                failures.append({"path": "mcp", "ip": ip, "error": "isError"})
                return
            mcp_ms.append((time.perf_counter() - start) * 1000)

        # Alternate the order so neither path always goes first.
        for step in ((do_rest, do_mcp) if i % 2 == 0 else (do_mcp, do_rest)):
            step()

    # Same IP again within seconds: the server's cache should answer.
    cached = []
    for _ in range(5):
        start = time.perf_counter()
        try:
            mcp.call_tool("lookup_ip", {"ip": ips[0]})
            cached.append((time.perf_counter() - start) * 1000)
        except McpError:
            pass

    def summary(xs):
        return {"n": len(xs), "p50_ms": round(statistics.median(xs), 1) if xs else None,
                "p95_ms": round(pct(xs, 95), 1) if xs else None,
                "min_ms": round(min(xs), 1) if xs else None,
                "max_ms": round(max(xs), 1) if xs else None}

    return {"rest": summary(rest_ms), "mcp": summary(mcp_ms),
            "mcp_cache_hit_same_ip": summary(cached),
            "rest_credits_per_call": sorted(set(credits)),
            "failures": failures, "percentile_method": "nearest rank"}


def measure_network_floor(key: str, n: int = 15) -> dict:
    """Round trip to each endpoint with almost no work behind it, keep-alive.

    MCP: an unauthenticated POST (rejected with 401). REST: a private IP
    (rejected with 423, no credit). The difference is distance, not processing.
    """
    def timed(fn):
        fn()  # warm the connection
        xs = []
        for _ in range(n):
            start = time.perf_counter()
            try:
                fn()
            except requests.RequestException:
                continue
            xs.append((time.perf_counter() - start) * 1000)
        return {"n": len(xs), "p50_ms": round(statistics.median(xs), 1) if xs else None}

    mcp_sess, rest_sess = requests.Session(), requests.Session()
    return {
        "mcp_unauthenticated_post": timed(lambda: mcp_sess.post(
            MCP_URL, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"}, timeout=TIMEOUT)),
        "rest_private_ip": timed(lambda: rest_sess.get(
            REST_GEO, params={"apiKey": key, "ip": "10.0.0.1"}, timeout=TIMEOUT)),
    }


def measure_session_setup(key: str, runs: int = 5) -> dict:
    """One-time cost per conversation: initialize + tools/list on a new session."""
    times = []
    for _ in range(runs):
        client = McpHttpClient(MCP_URL, {"X-IPGeolocation-API-Key": key}, timeout=TIMEOUT)
        start = time.perf_counter()
        try:
            client.initialize()
            client.list_tools()
            times.append((time.perf_counter() - start) * 1000)
        except McpError:
            pass
    return {"n": len(times), "p50_ms": round(statistics.median(times), 1) if times else None,
            "note": "includes a fresh TLS connection each run"}


def measure_security(session, mcp: McpHttpClient, key: str, tools: list[dict]) -> dict:
    out: dict = {}
    full = rest_get(session, REST_SECURITY, {"apiKey": key, "ip": SECURITY_IP})
    fj = json_or_none(full.get("body"))
    out["rest_security_full"] = {"status": full["status"], "credits": full.get("credits"),
                                 "tokens_compact": tokens(compact(fj)) if fj else None,
                                 "keys": sorted(fj.get("security", {})) if isinstance(fj, dict) else None}
    part = rest_get(session, REST_SECURITY, {"apiKey": key, "ip": SECURITY_IP,
                                             "fields": SECURITY_FIELDS})
    pj = json_or_none(part.get("body"))
    out["rest_security_fields"] = {"status": part["status"], "credits": part.get("credits"),
                                   "tokens_compact": tokens(compact(pj)) if pj else None,
                                   "body": redact(part.get("body"), key)}
    if isinstance(pj, dict):
        shaped = security_tool.shape_security(pj)
        out["path_a_security_function_result"] = {"result": shaped,
                                                  "tokens_compact": tokens(compact(shaped))}
    combo = rest_get(session, REST_GEO, {"apiKey": key, "ip": SECURITY_IP,
                                         "include": "security",
                                         "fields": ip_tool.FIELDS + "," + SECURITY_FIELDS})
    cj = json_or_none(combo.get("body"))
    out["rest_geo_plus_security_fields"] = {"status": combo["status"],
                                            "credits": combo.get("credits"),
                                            "tokens_compact": tokens(compact(cj)) if cj else None}
    names = {t.get("name") for t in tools}
    for tool, args in (("check_security", {"ip": SECURITY_IP}),
                       ("lookup_ip", {"ip": SECURITY_IP, "include": "security"})):
        label = f"mcp_{tool}" + ("_include_security" if "include" in args else "")
        if tool not in names:
            out[label] = {"skipped": "tool not listed"}
            continue
        schema = next(t.get("inputSchema", {}) for t in tools if t.get("name") == tool)
        if any(k not in schema.get("properties", {}) for k in args):
            out[label] = {"skipped": "argument not in schema", "schema": schema}
            continue
        try:
            res = mcp.call_tool(tool, args)
            text = tool_result_text(res)
            out[label] = {"is_error": res.get("isError", False), "text_tokens": tokens(text),
                          "text": redact(text, key), "has_key": has_key(text, key)}
        except McpError as err:
            out[label] = {"error": str(err), "rpc_error": mcp.last_rpc_error}
    return out


def measure_errors(session, mcp: McpHttpClient, key: str) -> dict:
    out: dict = {}
    # Path A: the published function, unchanged.
    ip_tool._cache.clear()
    out["path_a_private_ip"] = ip_tool.lookup_ip("10.0.0.1")
    saved = os.environ.get("IPGEO_API_KEY")
    os.environ["IPGEO_API_KEY"] = "not-a-real-key-0000"
    try:
        ip_tool._cache.clear()
        out["path_a_bad_key"] = ip_tool.lookup_ip("8.8.4.4")
    finally:
        if saved is None:
            os.environ.pop("IPGEO_API_KEY", None)
        else:
            os.environ["IPGEO_API_KEY"] = saved
    # Raw REST, for reference: what the API itself says.
    for label, params in (("rest_private_ip", {"apiKey": key, "ip": "10.0.0.1"}),
                          ("rest_bad_key", {"apiKey": "not-a-real-key-0000", "ip": "8.8.4.4"})):
        r = rest_get(session, REST_GEO, params)
        out[label] = {"status": r["status"], "credits": r.get("credits"),
                      "body": redact(r.get("body"), key)}
    # Path B: tool errors the model would see in the tool result.
    for label, ip in (("mcp_private_ip", "10.0.0.1"), ("mcp_malformed_ip", "8.8.8")):
        try:
            res = mcp.call_tool("lookup_ip", {"ip": ip})
            text = tool_result_text(res)
            out[label] = {"is_error": res.get("isError", False), "text": redact(text, key),
                          "has_key": has_key(text, key)}
        except McpError as err:
            out[label] = {"error": str(err), "rpc_error": mcp.last_rpc_error,
                          "status": mcp.last_status}
    # Path B: transport-level auth failures (the model never gets a tool result).
    for label, headers in (
        ("mcp_bad_key_header", {"X-IPGeolocation-API-Key": "not-a-real-key-0000"}),
        ("mcp_real_key_as_bearer", {"Authorization": f"Bearer {key}"}),
        ("mcp_no_key", {}),
    ):
        client = McpHttpClient(MCP_URL, headers, timeout=TIMEOUT)
        try:
            client.initialize()
            tools = client.list_tools()
            out[label] = {"status": client.last_status, "tools_listed": len(tools)}
            # The listing can succeed with a bad key; the key is checked on the first call.
            res = client.call_tool("lookup_ip", {"ip": "8.8.4.4"})
            text = tool_result_text(res)
            out[label]["first_call"] = {"is_error": res.get("isError", False),
                                        "text": redact(text, key), "has_key": has_key(text, key)}
        except McpError as err:
            out[label] = {"error": str(err), "status": client.last_status,
                          "body": redact(client.last_body, key)}
    return out


def probe_modern(key: str, session=None) -> dict:
    """Try the 2026-07-28 shape: one POST per call, no initialize, no session.

    Records whether the hosted server accepts it, and the versions it lists if not.
    """
    session = session or requests.Session()
    version = "2026-07-28"
    out: dict = {}
    for label, method, params, name in (
        ("tools_list", "tools/list", {}, None),
        ("tools_call_lookup_ip", "tools/call", {"name": "lookup_ip",
                                                "arguments": {"ip": "8.8.8.8"}}, "lookup_ip"),
    ):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {
            **params, "_meta": {
                "io.modelcontextprotocol/protocolVersion": version,
                "io.modelcontextprotocol/clientInfo": {"name": "mcp-vs-api-harness",
                                                       "version": "0.1"},
                "io.modelcontextprotocol/clientCapabilities": {}}}}
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": version, "Mcp-Method": method,
                   "X-IPGeolocation-API-Key": key}
        if name:
            headers["Mcp-Name"] = name
        start = time.perf_counter()
        try:
            resp = session.post(MCP_URL, json=body, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as exc:
            out[label] = {"error": type(exc).__name__}
            continue
        out[label] = {"status": resp.status_code,
                      "ms": round((time.perf_counter() - start) * 1000, 1),
                      "content_type": resp.headers.get("Content-Type"),
                      "session_id_issued": "Mcp-Session-Id" in resp.headers,
                      "body_head": redact(resp.text[:600], key)}
    return out


def caller_location(session, key: str) -> dict:
    """Where the measurements ran from (city, country, network), not the IP itself."""
    r = rest_get(session, REST_GEO, {"apiKey": key,
                                     "fields": "location.city,location.country_name,asn.organization"})
    j = json_or_none(r.get("body")) or {}
    loc, asn = j.get("location") or {}, j.get("asn") or {}
    return {"city": loc.get("city"), "country": loc.get("country_name"),
            "network": asn.get("organization")}


def run(key: str, runs: int, skip_latency: bool = False) -> dict:
    session = requests.Session()
    mcp = McpHttpClient(MCP_URL, {"X-IPGeolocation-API-Key": key}, timeout=TIMEOUT,
                        session=requests.Session())
    init = mcp.initialize()
    tools = mcp.list_tools()
    results = {
        "measured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "conditions": {
            "ran_from": caller_location(session, key),
            "python": platform.python_version(), "requests": requests.__version__,
            "tokenizer": "tiktoken o200k_base",
            "json_format": "compact with spaces (json.dumps defaults), ensure_ascii=False",
            "mcp_url": MCP_URL,
            "mcp_protocol_version": mcp.protocol_version,
            "mcp_server_info": init.get("serverInfo"),
            "mcp_session_id_issued": mcp.session_id is not None,
        },
        "tools_list_raw": tools,
        "schemas": measure_schemas(tools),
        "results": measure_results(session, mcp, key, tools),
        "security": measure_security(session, mcp, key, tools),
        "errors": measure_errors(session, mcp, key),
        "modern_protocol_probe": probe_modern(key),
    }
    if not skip_latency:
        ips = LATENCY_IPS[:runs]
        results["conditions"]["latency_ips"] = ips
        results["latency"] = measure_latency(session, mcp, key, ips)
        results["session_setup"] = measure_session_setup(key)
        results["network_floor"] = measure_network_floor(key)
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--out", default="results/live.json")
    parser.add_argument("--skip-latency", action="store_true")
    args = parser.parse_args(argv)
    key = os.environ.get("IPGEO_API_KEY", "").strip()
    if not key:
        print("Set IPGEO_API_KEY first.", file=sys.stderr)
        return 2
    try:
        results = run(key, min(args.runs, len(LATENCY_IPS)), args.skip_latency)
    except McpError as err:
        print(f"MCP setup failed: {err}", file=sys.stderr)  # fixed text, no body
        return 1
    text = json.dumps(results, ensure_ascii=False, indent=2)
    if key in text:  # belt and braces: never write the key to disk
        print("Refusing to write results: the key appeared in the output.", file=sys.stderr)
        return 1
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
