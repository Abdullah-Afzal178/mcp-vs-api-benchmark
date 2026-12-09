"""Offline tests for Path B: a fake OpenAI transport, no network, no real keys."""
import json
import logging
import os
import sys

import httpx2
import openai
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import path_b_openai  # noqa: E402

KEY = "SECRET-KEY-123"


def _response(output):
    return {"id": "resp_1", "object": "response", "created_at": 0, "status": "completed",
            "model": "m", "output": output, "parallel_tool_calls": True,
            "tool_choice": "auto", "tools": []}


MESSAGE = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
           "content": [{"type": "output_text", "text": "8.8.8.8 is Google's network in Mountain View.",
                        "annotations": []}]}


def _client_factory(handler, calls):
    def factory(**kwargs):
        calls.append(kwargs)
        return openai.OpenAI(api_key="test", base_url="https://api.example/v1", **kwargs,
                             http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    return factory


def test_request_shape_and_answer(monkeypatch):
    seen, calls = {}, []

    def handler(request):
        seen["body"] = json.loads(request.content)
        call = {"type": "mcp_call", "id": "mcp_1", "server_label": "ipgeolocation",
                "name": "lookup_ip", "arguments": "{\"ip\": \"8.8.8.8\"}",
                "output": "{\"ip\": \"8.8.8.8\"}", "error": None}
        return httpx2.Response(200, json=_response([call, MESSAGE]))

    monkeypatch.setenv("IPGEO_API_KEY", KEY)
    monkeypatch.setattr(path_b_openai, "OpenAI", _client_factory(handler, calls))
    answer = path_b_openai.ask("Where is 8.8.8.8?")
    assert answer == "8.8.8.8 is Google's network in Mountain View."
    tool = seen["body"]["tools"][0]
    assert tool["headers"] == {"X-IPGeolocation-API-Key": KEY}
    assert tool["allowed_tools"] == ["lookup_ip"] and tool["require_approval"] == "never"
    assert seen["body"]["store"] is False
    assert calls == [{"timeout": 30.0, "max_retries": 1}]


def test_model_name_from_env(monkeypatch):
    seen, calls = {}, []

    def handler(request):
        seen["model"] = json.loads(request.content)["model"]
        return httpx2.Response(200, json=_response([MESSAGE]))

    monkeypatch.setenv("IPGEO_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_MODEL", "some-new-model")
    monkeypatch.setattr(path_b_openai, "OpenAI", _client_factory(handler, calls))
    path_b_openai.ask("q")
    assert seen["model"] == "some-new-model"


def test_missing_key_makes_no_request(monkeypatch):
    calls = []
    monkeypatch.delenv("IPGEO_API_KEY", raising=False)
    monkeypatch.setattr(path_b_openai, "OpenAI", _client_factory(lambda r: None, calls))
    assert path_b_openai.ask("q") == "The IP lookup tool has no API key."
    assert calls == []


def test_api_error_returns_type_only(monkeypatch):
    attempts, calls = [], []

    def handler(request):
        attempts.append(1)
        return httpx2.Response(500, json={"error": {"message": f"boom {KEY}", "type": "server_error"}})

    monkeypatch.setenv("IPGEO_API_KEY", KEY)
    monkeypatch.setattr(path_b_openai, "OpenAI", _client_factory(handler, calls))
    out = path_b_openai.ask("q")
    assert out == "Model request failed: InternalServerError"
    assert KEY not in out
    assert len(attempts) == 2  # one try plus max_retries=1


def test_failed_mcp_call_logged_without_server_text(monkeypatch, caplog):
    calls = []

    def handler(request):
        call = {"type": "mcp_call", "id": "mcp_1", "server_label": "ipgeolocation",
                "name": "lookup_ip", "arguments": "{}", "output": None,
                "error": "Upstream message: Provided API key is not valid."}
        return httpx2.Response(200, json=_response([call, MESSAGE]))

    monkeypatch.setenv("IPGEO_API_KEY", KEY)
    monkeypatch.setattr(path_b_openai, "OpenAI", _client_factory(handler, calls))
    with caplog.at_level(logging.WARNING, logger="mcp_agent"):
        path_b_openai.ask("q")
    assert "MCP tool lookup_ip failed" in caplog.text
    assert "Upstream message" not in caplog.text
