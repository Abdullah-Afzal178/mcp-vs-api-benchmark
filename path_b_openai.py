import logging
import os

import openai
from openai import OpenAI

log = logging.getLogger("mcp_agent")


def mcp_tool(api_key: str) -> dict:
    return {
        "type": "mcp",
        "server_label": "ipgeolocation",
        "server_url": "https://mcp.ipgeolocation.io/mcp",
        # This server wants a custom header, so the OAuth `authorization` field won't do.
        "headers": {"X-IPGeolocation-API-Key": api_key},
        # Import one tool, not all 16: every imported definition is billed as input.
        "allowed_tools": ["lookup_ip"],
        # A read-only lookup. Keep approvals on for tools that change something.
        "require_approval": "never",
    }


def ask(question: str) -> str:
    api_key = os.environ.get("IPGEO_API_KEY")
    if not api_key:
        return "The IP lookup tool has no API key."
    client = OpenAI(timeout=30.0, max_retries=1)  # SDK default: 10 minutes, 2 retries
    model = os.environ.get("OPENAI_MODEL", "gpt-6.2-sol")  # names change; check the docs
    try:
        response = client.responses.create(
            model=model, input=question, tools=[mcp_tool(api_key)], store=False)
    except openai.APIError as exc:
        return f"Model request failed: {type(exc).__name__}"
    for item in response.output:
        if item.type == "mcp_call" and item.error:
            # Log which tool failed, not the server's error text.
            log.warning("MCP tool %s failed", item.name)
    return response.output_text
