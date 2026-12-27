"""Voz da MI (ElevenLabs): streaming, cache, motivos e limites.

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
    def __init__(self, status=200, chunks=(b"mp3-", b"audio"), body=b""):
        self.status_code = status
        self._chunks = chunks
        self._body = body

    async def aread(self):
        return self._body

    async def aiter_bytes(self):
        for c in self._chunks:
            yield c

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Client:
    calls = []

    def __init__(self, status=200, body=b""):
        self.status = status
        self.body = body

    def stream(self, method, url, json=None, headers=None):
        _Client.calls.append((method, url, json, headers))
        return _Resp(self.status, body=self.body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _collect(text, status=200, body=b""):
    async def run():
        out = []
        async for chunk in vt.synthesize_stream(
                text, client_factory=lambda: _Client(status, body)):
            out.append(chunk)
        return b"".join(out)
    return asyncio.run(run())


def test_status_sem_expor_chave():
    status = vt.voice_status()
    assert status["elevenlabs_configured"] is True
    assert status["voice_id"] == "q0vgg5DmHqcpOMWgaYsu"
    assert "chave-de-teste" not in str(status)


def test_sem_chave_motivo_claro_sem_fallback(monkeypatch):
    monkeypatch.delenv("ELEVENLABS_API_KEY")
    # Sem fallback: o provedor continua sendo a ElevenLabs.
    assert vt.voice_status()["provider"] == "elevenlabs"
    assert vt.voice_status()["elevenlabs_configured"] is False
    with pytest.raises(vt.VoiceUnavailable) as exc:
        _collect("Entendi. Vou executar.")
    assert exc.value.code == "missing_api_key"
    assert "ELEVENLABS_API_KEY" in exc.value.reason
    assert vt.voice_status()["reason_code"] == "missing_api_key"


def test_desligado_motivo_claro(monkeypatch):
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
    assert "q0vgg5DmHqcpOMWgaYsu/stream" in url
    assert payload["model_id"] == "eleven_flash_v2_5"
    assert payload["language_code"] == "pt"
    assert headers["xi-api-key"] == "chave-de-teste"


def test_erro_da_api_vira_motivo_exato():
    with pytest.raises(vt.VoiceUnavailable):
        _collect("Frase qualquer", status=401)
    with pytest.raises(vt.VoiceUnavailable) as exc:
        _collect("Outra frase", status=429)
    assert exc.value.status == 429


def test_limite_de_tamanho_e_texto_vazio():
    assert len(vt.normalize_text("a" * 5000)) == vt.MAX_TEXT_CHARS
    with pytest.raises(vt.VoiceUnavailable):
        _collect("   ")


def test_motivos_exatos_sem_corpo_bruto():
    casos = [
        (401, b'{"detail":{"status":"invalid_api_key","message":"segredo"}}',
         "key_rejected"),
        (403, b"quota_exceeded: character limit reached", "quota_exceeded"),
        (404, b"voice_not_found", "voice_not_found"),
        (422, b"invalid model", "invalid_request"),
        (500, b"boom interno", "provider_error"),
    ]
    for status, body, code in casos:
        with pytest.raises(vt.VoiceUnavailable) as exc:
            _collect(f"Frase {code}", status=status, body=body)
        assert exc.value.code == code
        detail = exc.value.detail()
        assert detail["code"] == code
        assert detail["provider"] == "elevenlabs"
        assert "segredo" not in str(detail)
        assert "boom interno" not in str(detail)
        assert vt.voice_status()["last_error"]["code"] == code


def test_timeout_e_rede_tem_codigos_proprios():
    import httpx

    class _Boom:
        def __init__(self, exc):
            self.exc = exc

        def stream(self, *a, **k):
            raise self.exc

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def run(exc):
        async for _ in vt.synthesize_stream(
                "Olá", client_factory=lambda: _Boom(exc)):
            pass

    with pytest.raises(vt.VoiceUnavailable) as exc:
        asyncio.run(run(httpx.ReadTimeout("lento")))
    assert exc.value.code == "timeout"
    with pytest.raises(vt.VoiceUnavailable) as exc:
        asyncio.run(run(httpx.ConnectError("sem rede")))
    assert exc.value.code == "network"
