"""Voz da MI via ElevenLabs (TTS em streaming, frase a frase).

A chave fica SÓ no servidor (``ELEVENLABS_API_KEY``); o navegador nunca
a vê — ele pede o áudio ao endpoint autenticado da MI e toca o MP3 em
streaming. Sem chave, sem crédito ou com falha da API, o serviço levanta
``VoiceUnavailable`` com motivo claro e o frontend cai para a voz do
navegador sem quebrar a chamada.

Cache em memória de frases repetidas (confirmações "Entendi. Vou...",
avisos de conclusão) economiza crédito e corta latência. Nada de chave
nem de texto completo em log.
"""
import asyncio
import hashlib
import logging
import os
import re
from collections import OrderedDict

logger = logging.getLogger(__name__)

DEFAULT_VOICE_ID = "q0vgg5DmHqcp0MWgaYsu"  # voz da MI (ID não é segredo)
DEFAULT_MODEL = "eleven_flash_v2_5"  # rápido, multilíngue (pt-BR)
API_BASE = "https://api.elevenlabs.io/v1"
MAX_TEXT_CHARS = 600
_CACHE_MAX = 64
_cache: "OrderedDict[str, bytes]" = OrderedDict()
_cache_lock = asyncio.Lock()


class VoiceUnavailable(Exception):
    """Voz ElevenLabs indisponível; frontend usa a voz do navegador."""

    def __init__(self, reason: str, status: int = 503):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def voice_config() -> dict:
    return {
        "api_key": _env("ELEVENLABS_API_KEY"),
        "voice_id": _env("ELEVENLABS_VOICE_ID", DEFAULT_VOICE_ID),
        "model": _env("ELEVENLABS_MODEL", DEFAULT_MODEL),
        "enabled": _env("MI_VOICE_ELEVENLABS_ENABLED", "true").lower()
        not in ("0", "false", "no", "off", "nao", "não"),
    }


def voice_status() -> dict:
    """Status público (sem segredo) para /api/version e tela da MI."""
    cfg = voice_config()
    return {
        "provider": "elevenlabs" if cfg["enabled"] and cfg["api_key"]
        else "browser",
        "elevenlabs_configured": bool(cfg["enabled"] and cfg["api_key"]),
        "voice_id": cfg["voice_id"],
        "model": cfg["model"],
    }


def normalize_text(text: str) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    return clean[:MAX_TEXT_CHARS]


def _cache_key(cfg: dict, text: str) -> str:
    raw = f"{cfg['voice_id']}|{cfg['model']}|{text}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _cache_get(key: str):
    async with _cache_lock:
        data = _cache.get(key)
        if data is not None:
            _cache.move_to_end(key)
        return data


async def _cache_put(key: str, data: bytes) -> None:
    if not data or len(data) > 2 * 1024 * 1024:
        return
    async with _cache_lock:
        _cache[key] = data
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)


def clear_cache() -> None:
    _cache.clear()


async def synthesize_stream(text: str, *, client_factory=None):
    """Gera o MP3 da frase em streaming (async generator de bytes).

    Levanta VoiceUnavailable antes do primeiro byte quando não dá para
    usar a ElevenLabs (sem chave, desligado, crédito, erro da API), para
    o endpoint responder erro claro e o frontend cair para a voz do
    navegador na mesma frase.
    """
    cfg = voice_config()
    clean = normalize_text(text)
    if not clean:
        raise VoiceUnavailable("texto vazio", status=422)
    if not cfg["enabled"]:
        raise VoiceUnavailable("voz ElevenLabs desligada no servidor")
    if not cfg["api_key"]:
        raise VoiceUnavailable(
            "ELEVENLABS_API_KEY não configurada no servidor")

    key = _cache_key(cfg, clean)
    cached = await _cache_get(key)
    if cached:
        yield cached
        return

    import httpx

    url = (f"{API_BASE}/text-to-speech/{cfg['voice_id']}/stream"
           "?output_format=mp3_44100_128")
    payload = {
        "text": clean,
        "model_id": cfg["model"],
        "language_code": "pt",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
            "style": 0.0,
            "use_speaker_boost": True,
        },
    }
    headers = {
        "xi-api-key": cfg["api_key"],
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    timeout = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
    chunks = []
    try:
        async with factory() as client:
            async with client.stream("POST", url, json=payload,
                                     headers=headers) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    if resp.status_code in (401, 403):
                        raise VoiceUnavailable(
                            "ElevenLabs recusou a chave ou sem crédito",
                            status=503)
                    if resp.status_code == 429:
                        raise VoiceUnavailable(
                            "ElevenLabs no limite de uso; tente de novo",
                            status=429)
                    raise VoiceUnavailable(
                        f"ElevenLabs respondeu {resp.status_code}")
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        chunks.append(chunk)
                        yield chunk
    except VoiceUnavailable:
        raise
    except Exception as exc:  # rede/timeout: fallback, sem vazar detalhe
        logger.warning("[MI voz] falha ElevenLabs: %s", type(exc).__name__)
        raise VoiceUnavailable("falha de rede com a ElevenLabs") from exc
    if chunks:
        await _cache_put(key, b"".join(chunks))
