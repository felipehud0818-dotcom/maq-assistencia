"""Contract tests for the shared Meta Muse provider; no network calls are made."""
import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_muse_provider as muse


def test_responses_tools_converts_legacy_function_schema():
    source = [{
        "type": "function",
        "function": {
            "name": "buscar_os",
            "description": "Pesquisa OS",
            "parameters": {"type": "object", "properties": {"texto": {"type": "string"}}},
        },
    }]
    result = muse.responses_tools(source)
    assert result == [{
        "type": "function",
        "name": "buscar_os",
        "description": "Pesquisa OS",
        "parameters": {"type": "object", "properties": {"texto": {"type": "string"}}},
        "strict": False,
    }]


def test_responses_tools_preserves_native_tools():
    native = {"type": "computer"}
    assert muse.responses_tools([native]) == [native]


def test_parse_response_extracts_function_calls_and_text():
    result = muse.parse_response({
        "id": "resp_123",
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "buscar_os",
                "arguments": '{"texto":"cliente teste"}',
                "status": "completed",
            },
            {
                "type": "message",
                "content": [{"type": "output_text", "text": "Encontrei uma OS."}],
            },
        ],
    })
    assert result["response_id"] == "resp_123"
    assert result["function_calls"][0]["call_id"] == "call_1"
    assert result["function_calls"][0]["arguments"] == {"texto": "cliente teste"}
    assert result["message"] == "Encontrei uma OS."
    assert result["computer_calls"] == []


def test_parse_response_keeps_computer_use_compatibility():
    result = muse.parse_response({
        "id": "resp_visual",
        "output": [{
            "type": "computer_call",
            "id": "cc_1",
            "call_id": "computer_1",
            "actions": [{"type": "click", "x": 10, "y": 20}],
            "pending_safety_checks": [],
            "status": "completed",
        }],
    })
    assert result["computer_calls"][0]["call_id"] == "computer_1"
    assert result["function_calls"] == []


def test_image_data_url_validates_and_encodes_jpeg():
    encoded = muse.image_data_url(b"image-bytes", "image/jpeg")
    assert encoded == "data:image/jpeg;base64," + base64.b64encode(b"image-bytes").decode("ascii")


def test_image_data_url_rejects_empty_and_unsupported_images():
    import pytest
    with pytest.raises(ValueError):
        muse.image_data_url(b"")
    with pytest.raises(ValueError):
        muse.image_data_url(b"abc", "image/gif")


def test_function_arguments_never_returns_non_object():
    assert muse._function_arguments('["x"]') == {"_invalid_arguments_type": "list"}
    assert "_invalid_json_arguments" in muse._function_arguments("{broken")


def test_create_chat_response_uses_meta_responses_api(monkeypatch):
    import asyncio

    captured = {}

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return {"id": "resp_chat", "status": "completed", "output_text": "Olá"}

    class FakeClient:
        responses = FakeResponses()

        async def close(self):
            return None

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())
    result = asyncio.run(muse.create_chat_response(
        [{"role": "user", "content": "Olá"}],
        "Instruções",
        tools=[{
            "type": "function",
            "function": {"name": "buscar_os", "parameters": {"type": "object", "properties": {}}},
        }],
        max_output_tokens=900,
    ))
    assert result["message"] == "Olá"
    assert captured["model"] == muse.DEFAULT_MODEL
    assert captured["tools"][0]["name"] == "buscar_os"
    assert captured["max_output_tokens"] == 900


def test_continue_chat_response_sends_function_call_output(monkeypatch):
    import asyncio

    captured = {}

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return {"id": "resp_next", "status": "completed", "output_text": "Consulta concluída"}

    class FakeClient:
        responses = FakeResponses()

        async def close(self):
            return None

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())
    result = asyncio.run(muse.continue_chat_response(
        "resp_previous",
        [{"call_id": "call_123", "output": {"ok": True, "total": 2}}],
        instructions="Continue",
    ))
    assert result["message"] == "Consulta concluída"
    assert captured["previous_response_id"] == "resp_previous"
    assert captured["input"][0]["type"] == "function_call_output"
    assert captured["input"][0]["call_id"] == "call_123"
    assert '"total": 2' in captured["input"][0]["output"]


def test_provider_never_falls_back_to_legacy_llm_keys(monkeypatch):
    import pytest

    monkeypatch.delenv("META_MUSE_API_KEY", raising=False)
    monkeypatch.setenv("MI_LLM_KEY", "legacy-key-must-not-be-used")
    monkeypatch.setenv("EMERGENT_LLM_KEY", "universal-key-must-not-be-used")
    with pytest.raises(muse.MuseConfigurationError):
        muse._client()
