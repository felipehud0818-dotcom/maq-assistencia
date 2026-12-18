"""Offline tests for MI latency/connection fixes; no network calls are made."""
import asyncio
import io
import json
import os
import sys
import zipfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_fast_path as fast
import mi_local_agent as local
import mi_muse_provider as muse


def test_parse_response_separates_commentary_and_keeps_usage():
    result = muse.parse_response({
        "id": "resp_1",
        "status": "completed",
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "output": [
            {"type": "message", "phase": "commentary",
             "content": [{"type": "output_text", "text": "Vou verificar isso."}]},
            {"type": "message", "phase": "final_answer",
             "content": [{"type": "output_text", "text": "Resposta final."}]},
        ],
        "output_text": "Vou verificar isso.\nResposta final.",
    })
    assert result["message"] == "Resposta final."
    assert result["commentary"] == "Vou verificar isso."
    assert result["usage"]["output_tokens"] == 20


def test_create_chat_response_sends_reasoning_and_parallel_tools(monkeypatch):
    captured = {}

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return {"id": "resp_2", "status": "completed", "output_text": "Olá"}

    class FakeClient:
        responses = FakeResponses()

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())
    asyncio.run(muse.create_chat_response(
        [{"role": "user", "content": "oi"}],
        "Instruções",
        tools=[{"type": "function",
                "function": {"name": "buscar_os", "parameters": {"type": "object", "properties": {}}}}],
        reasoning_effort="minimal",
    ))
    assert captured["reasoning"] == {"effort": "minimal"}
    assert captured["parallel_tool_calls"] is True


def test_invalid_reasoning_effort_rejected():
    import pytest
    with pytest.raises(ValueError):
        muse.validate_reasoning_effort("turbo")


def test_stream_chat_response_yields_deltas_and_completed(monkeypatch):
    class FakeStream:
        def __aiter__(self):
            self._events = iter([
                {"type": "response.output_text.delta", "delta": "Ol"},
                {"type": "response.output_text.delta", "delta": "á"},
                {"type": "response.completed",
                 "response": {"id": "resp_s", "status": "completed",
                              "output": [{"type": "message",
                                          "content": [{"type": "output_text", "text": "Olá"}]}],
                              "usage": {"output_tokens": 3}}},
            ])
            return self

        async def __anext__(self):
            try:
                return next(self._events)
            except StopIteration:
                raise StopAsyncIteration

    class FakeResponses:
        async def create(self, **kwargs):
            assert kwargs["stream"] is True
            assert kwargs["reasoning"] == {"effort": "minimal"}
            return FakeStream()

    class FakeClient:
        responses = FakeResponses()

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())

    async def collect():
        return [event async for event in muse.stream_chat_response(
            [{"role": "user", "content": "oi"}], "Instruções")]

    events = asyncio.run(collect())
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Ol", "á"]
    assert events[-1]["response"]["message"] == "Olá"
    assert events[-1]["response"]["usage"]["output_tokens"] == 3


def test_fast_path_classifier_is_conservative():
    assert fast.is_fast_path_message("oi")
    assert fast.is_fast_path_message("bom dia, tudo bem?")
    assert fast.is_fast_path_message("o que é fotossíntese?")
    assert fast.is_fast_path_message("traduza hello para português")
    assert not fast.is_fast_path_message("quantas OSs estão atrasadas?")
    assert not fast.is_fast_path_message("qual o status da 28013?")
    assert not fast.is_fast_path_message("crie um roteiro para amanhã")
    assert not fast.is_fast_path_message("abra o Telecontrol")
    assert not fast.is_fast_path_message("oi", has_attachment=True)
    assert not fast.is_fast_path_message("oi", has_photos=True)
    assert not fast.is_fast_path_message("x" * 601)


def test_validate_backend_url():
    import pytest
    assert local.validate_backend_url("https://mastermaq-system.online/") == \
        "https://mastermaq-system.online"
    with pytest.raises(ValueError):
        local.validate_backend_url("https://example.com/api")
    with pytest.raises(ValueError):
        local.validate_backend_url("ftp://example.com")
    with pytest.raises(ValueError):
        local.validate_backend_url("https://user:pass@example.com")


def test_agent_package_injects_backend_config(tmp_path):
    for name in ["mi_local_agent.py", "requirements.txt", "setup.bat",
                 "start.bat", "login.bat", "README.md"]:
        (tmp_path / name).write_text("x", encoding="utf-8")
    payload = local.build_agent_package(tmp_path, "https://homolog.example.com")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        config = json.loads(archive.read("mi-local-agent/mi-agent-config.json"))
    assert config == {"backend_url": "https://homolog.example.com"}


def test_lease_is_in_the_future_and_long_enough():
    lease = datetime.fromisoformat(local._lease_until())
    assert lease > datetime.now(timezone.utc)
    assert local.LEASE_SECONDS >= 180
