"""Voz da MI (ElevenLabs): streaming, cache, fallback e limites.

HTTP fake: nada chama a ElevenLabs real (sem chave neste ambiente).
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mi_voice_tts as vt  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    vt.clear_cache()
    monkeypatch.setenv("ELEVENLABS_API_KEY", "chave-de-teste")
    monkeypatch.delenv("ELEVENLABS_VOICE_ID", raising=False)
    monkeypatch.delenv("MI_VOICE_ELEVENLABS_ENABLED", raising=False)
    yield
    vt.clear_cache()


class _Resp:
    def __init__(self, status=200, chunks=(b"mp3-", b"audio")):
        self.status_code = status
        self._chunks = chunks

    async def aread(self):
        return b""

    async def aiter_bytes(self):
        for c in self._chunks:
            yield c

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Client:
    calls = []

    def __init__(self, status=200):
        self.status = status

    def stream(self, method, url, json=None, headers=None):
        _Client.calls.append((method, url, json, headers))
        return _Resp(self.status)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _collect(text, status=200):
    async def run():
        out = []
        async for chunk in vt.synthesize_stream(
                text, client_factory=lambda: _Client(status)):
            out.append(chunk)
        return b"".join(out)
    return asyncio.run(run())


def test_status_sem_expor_chave():
    status = vt.voice_status()
    assert status["elevenlabs_configured"] is True
    assert status["voice_id"] == "q0vgg5DmHqcp0MWgaYsu"
    assert "chave-de-teste" not in str(status)


def test_sem_chave_fallback_claro(monkeypatch):
    monkeypatch.delenv("ELEVENLABS_API_KEY")
    assert vt.voice_status()["provider"] == "browser"
    with pytest.raises(vt.VoiceUnavailable) as exc:
        _collect("Entendi. Vou executar.")
    assert "ELEVENLABS_API_KEY" in exc.value.reason


def test_desligado_fallback(monkeypatch):
    monkeypatch.setenv("MI_VOICE_ELEVENLABS_ENABLED", "false")
    with pytest.raises(vt.VoiceUnavailable):
        _collect("Olá")


def test_streaming_e_cache_de_frase_repetida():
    _Client.calls = []
    assert _collect("Entendi. Vou gerar o relatório.") == b"mp3-audio"
    assert _collect("Entendi. Vou gerar o relatório.") == b"mp3-audio"
    assert len(_Client.calls) == 1  # segunda veio do cache
    method, url, payload, headers = _Client.calls[0]
    assert method == "POST"
    assert "q0vgg5DmHqcp0MWgaYsu/stream" in url
    assert payload["model_id"] == "eleven_flash_v2_5"
    assert payload["language_code"] == "pt"
    assert headers["xi-api-key"] == "chave-de-teste"


def test_erro_da_api_vira_fallback():
    with pytest.raises(vt.VoiceUnavailable):
        _collect("Frase qualquer", status=401)
    with pytest.raises(vt.VoiceUnavailable) as exc:
        _collect("Outra frase", status=429)
    assert exc.value.status == 429


def test_limite_de_tamanho_e_texto_vazio():
    assert len(vt.normalize_text("a" * 5000)) == vt.MAX_TEXT_CHARS
    with pytest.raises(vt.VoiceUnavailable):
        _collect("   ")
