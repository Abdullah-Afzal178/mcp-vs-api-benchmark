# MCP vs API: one IP lookup, measured both ways

Write-up: [MCP vs API for AI Agents: What an MCP Server Costs Your Agent](https://dev.to/abdullah_afzal/mcp-vs-api-for-ai-agents-what-an-mcp-server-costs-your-agent-3dle)

This script measures the same IP lookup wired into an agent two ways:

- **Path A:** a hand-written function-calling tool that calls the ipgeolocation.io REST API (`/v3/ipgeo`).
- **Path B:** the hosted ipgeolocation.io MCP server (`https://mcp.ipgeolocation.io/mcp`) over Streamable HTTP.

It records what each path costs before a model is involved: tool-definition tokens, result tokens, latency, credits, auth behavior, and the error text a model would read. No OpenAI or Anthropic key is needed for the measurements.

## Results from December 8, 2026

The run was made from a cloud machine in San Francisco. Tokens were counted with tiktoken `o200k_base` on compact JSON.

| | Function (Path A) | Hosted MCP server (Path B) |
|---|---|---|
| Tool definitions per request | 202 tokens | 7,203 tokens (all 16 tools) |
| With `allowed_tools: ["lookup_ip"]` | n/a | 824 tokens |
| Result for 8.8.8.8 | 84 tokens | 785 tokens |
| Latency p50 / p95 (30 IPs) | 35 / 40 ms | 279 / 322 ms |
| Two tools (lookup + security) | 362 tokens | 1,204 tokens |

MCP tool definitions are counted as each tool's name, description and `inputSchema`; the raw `tools/list` response, every field included, is 19,536 tokens. Latency uses 30 different IPs, so no IP repeats within a run, but the harness doesn't force a cache bypass.

Raw output is in `results/`. Your numbers will differ with location and over time, and that's the point of publishing the script.

## Run it

You need Python 3.10 or newer and an ipgeolocation.io API key. The key is read from the environment and never from the command line. The script refuses to write a results file if the key shows up in it.

```bash
pip install -r requirements.txt
export IPGEO_API_KEY=your_key
python measure.py --runs 30 --out results/live.json
python wire_trace.py --out results/wire-trace.json
```

The measurements spend credits on your key. `--runs` sets how many IPs go into the latency sample (30 at most), and `--skip-latency` skips the latency sample entirely.

## Files

| File | What it does |
|---|---|
| `measure.py` | The full measurement: schemas, results, latency, session setup, network floor, auth, errors, and a probe for the 2026-07-28 MCP spec |
| `ip_tool.py` | Path A, the function-calling tool (schema, validation, error mapping, result shaping, cache) |
| `security_tool.py` | A second function, `check_ip_risk`, for the two-tool comparison |
| `mcp_http.py` | A minimal Streamable HTTP MCP client with fixed error messages |
| `path_b_openai.py` | Path B through OpenAI's `mcp` tool in the Responses API |
| `wire_trace.py` | One `tools/call` on the wire, next to the same REST request |
| `probe_extra.py` | The follow-up probes from the first run (bad-key tool call, response headers, result `_meta`) |
| `tests/` | Offline tests with fake transports. No API key needed; tiktoken downloads its encoding file on first run |

## Tests

```bash
python -m pytest -q
```

`path_b_openai.py` is tested against a mock of the OpenAI API, not a live model. The tests check the request it sends, the timeout and retry settings, and that a failed MCP call is logged without the server's error text.

## What it doesn't measure

- The tokens a model actually bills for tool definitions. Each provider wraps definitions in its own format, so treat the counts as a local measure of what each path sends, not billed tokens.
- End-to-end agent latency, which needs a model in the loop.
- Credits on the MCP side. MCP results carry no cost or cache field, so the script records only what REST reports in `X-Credits-Charged`.

## Running it against another provider

The token and auth comparisons work the same way against any MCP server that wraps an API, such as IPinfo's, IPstack's, or IP2Location.io's. Swap the URLs, the auth header, and the function in `ip_tool.py`.
