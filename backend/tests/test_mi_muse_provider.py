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


class _FakeAPIError(Exception):
    def __init__(self, status_code, code=None, message="", error_type=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.type = error_type


def test_describe_api_error_model_not_found_is_actionable_without_secret(monkeypatch):
    monkeypatch.setenv("META_MUSE_API_KEY", "segredo-que-nao-pode-vazar")
    exc = _FakeAPIError(404, code="model_not_found",
                        message="model muse-x does not exist; key segredo-que-nao-pode-vazar",
                        error_type="invalid_request_error")
    err = muse.describe_api_error(exc, "muse-x")
    assert err.kind == "model_not_found"
    assert err.status_code == 404 and err.code == "model_not_found"
    assert "HTTP 404" in str(err) and "muse-x" in str(err)
    assert "META_MUSE_API_KEY" in str(err)
    assert "segredo-que-nao-pode-vazar" not in str(err)


def test_describe_api_error_distinguishes_key_and_endpoint(monkeypatch):
    monkeypatch.delenv("META_MUSE_BASE_URL", raising=False)
    key_err = muse.describe_api_error(
        _FakeAPIError(401, code="invalid_api_key", message="bad key"),
        muse.DEFAULT_MODEL)
    assert key_err.kind == "key_rejected"
    assert "idêntica à do Emergent" in str(key_err)
    endpoint_err = muse.describe_api_error(
        _FakeAPIError(404, message="route not found"), muse.DEFAULT_MODEL)
    assert endpoint_err.kind == "endpoint_not_found"
    assert "META_MUSE_BASE_URL" in str(endpoint_err)
    assert "https://api.meta.ai/v1" in str(endpoint_err)


def test_provider_config_never_exposes_key(monkeypatch):
    monkeypatch.setenv("META_MUSE_API_KEY", "segredo")
    monkeypatch.setenv("META_MUSE_MODEL", "muse-spark-1.3")
    monkeypatch.delenv("META_MUSE_BASE_URL", raising=False)
    cfg = muse.provider_config()
    assert cfg["model"] == "muse-spark-1.3" and cfg["model_is_default"]
    assert cfg["base_url"] == "https://api.meta.ai/v1"
    assert cfg["base_url_is_default"] and cfg["api_key_configured"]
    assert "segredo" not in str(cfg)


def test_notfound_falls_back_once_to_default_model(monkeypatch):
    import asyncio
    calls = []

    class FakeResponses:
        async def create(self, **kwargs):
            calls.append(kwargs["model"])
            if kwargs["model"] != muse.DEFAULT_MODEL:
                raise _FakeAPIError(404, code="model_not_found",
                                    message="model not found")
            return {"id": "resp_ok", "status": "completed", "output_text": "ok"}

    class FakeClient:
        responses = FakeResponses()

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())
    result = asyncio.run(muse.create_chat_response(
        [{"role": "user", "content": "oi"}], "Instruções",
        model="modelo-errado"))
    assert result["message"] == "ok"
    assert calls == ["modelo-errado", muse.DEFAULT_MODEL]


def test_notfound_on_default_model_names_key_and_base_url(monkeypatch):
    import asyncio
    import pytest
    calls = []

    class FakeResponses:
        async def create(self, **kwargs):
            calls.append(kwargs["model"])
            raise _FakeAPIError(404, message="not found")

    class FakeClient:
        responses = FakeResponses()

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())
    monkeypatch.delenv("META_MUSE_MODEL", raising=False)
    with pytest.raises(muse.MuseAPIError) as caught:
        asyncio.run(muse.create_chat_response(
            [{"role": "user", "content": "oi"}], "Instruções"))
    assert calls == [muse.DEFAULT_MODEL]  # sem fallback inútil
    assert "META_MUSE_API_KEY" in str(caught.value)
    assert "META_MUSE_BASE_URL" in str(caught.value)
