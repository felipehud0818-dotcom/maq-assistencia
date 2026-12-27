"""Voz da MI via ElevenLabs (TTS em streaming, frase a frase).

A chave fica SÓ no servidor (``ELEVENLABS_API_KEY``); o navegador nunca
a vê — ele pede o áudio ao endpoint autenticado da MI e toca o MP3 em
streaming. Na chamada a voz é SEMPRE a da MI: sem pular frase e sem cair
para a voz do navegador. Sem chave, sem crédito ou com falha da API, o
serviço levanta ``VoiceUnavailable`` com motivo claro; o frontend tenta
de novo com backoff na mesma frase e, na falha definitiva, pausa a
chamada mostrando o motivo.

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

DEFAULT_VOICE_ID = "q0vgg5DmHqcpOMWgaYsu"  # voz da MI (ID não é segredo)
DEFAULT_MODEL = "eleven_flash_v2_5"  # rápido, multilíngue (pt-BR)
API_BASE = "https://api.elevenlabs.io/v1"
MAX_TEXT_CHARS = 600
_CACHE_MAX = 64
_cache: "OrderedDict[str, bytes]" = OrderedDict()
_cache_lock = asyncio.Lock()
_last_error = None  # {code, message} da última falha (sem segredo/corpo bruto)

# Motivos seguros e acionáveis: o frontend mostra a frase, nunca o corpo
# bruto da ElevenLabs nem qualquer segredo.
REASON_MESSAGES = {
    "empty_text": "Texto vazio para a voz da MI.",
    "disabled": "Voz da MI desligada no servidor (MI_VOICE_ELEVENLABS_ENABLED).",
    "missing_api_key": (
        "Chave da ElevenLabs não configurada no servidor "
        "(ELEVENLABS_API_KEY); cadastre nos Secrets/ambiente e republice."),
    "key_rejected": (
        "ElevenLabs recusou a chave configurada; confira a "
        "ELEVENLABS_API_KEY no servidor."),
    "quota_exceeded": (
        "ElevenLabs sem crédito ou no limite do plano; confira o saldo "
        "da conta."),
    "rate_limited": "ElevenLabs no limite de uso agora; tente de novo em instantes.",
    "voice_not_found": (
        "Voice ID da MI não encontrado na ElevenLabs; confira o "
        "ELEVENLABS_VOICE_ID."),
    "invalid_request": "ElevenLabs recusou o pedido de voz (configuração inválida).",
    "provider_error": "ElevenLabs respondeu com erro.",
    "timeout": "ElevenLabs demorou demais para responder (timeout).",
    "network": "Falha de rede entre o servidor e a ElevenLabs.",
}


def reason_message(code: str) -> str:
    return REASON_MESSAGES.get(code, REASON_MESSAGES["provider_error"])


def _remember_error(code: str) -> None:
    global _last_error
    _last_error = {"code": code, "message": reason_message(code)}


def _clear_error() -> None:
    global _last_error
    _last_error = None


class VoiceUnavailable(Exception):
    """Voz ElevenLabs indisponível; a chamada pausa com o motivo."""

    def __init__(self, reason: str, status: int = 503, code: str = "provider_error"):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.code = code
        _remember_error(code)

    @classmethod
    def from_code(cls, code: str, status: int = 503):
        return cls(reason_message(code), status=status, code=code)

    def detail(self) -> dict:
        """Detalhe seguro para a API: código + frase, sem segredo."""
        return {"code": self.code, "message": self.reason,
                "provider": "elevenlabs"}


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
    configured = bool(cfg["enabled"] and cfg["api_key"])
    if not cfg["enabled"]:
        code = "disabled"
    elif not cfg["api_key"]:
        code = "missing_api_key"
    elif _last_error:
        code = _last_error["code"]
    else:
        code = None
    return {
        "provider": "elevenlabs",
        "elevenlabs_configured": configured,
        "enabled": cfg["enabled"],
        "voice_id": cfg["voice_id"],
        "model": cfg["model"],
        "reason_code": code,
        "reason": reason_message(code) if code else None,
        "last_error": _last_error,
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
    o endpoint responder erro claro e o frontend tentar a mesma frase de
    novo ou pausar a chamada com o motivo.
    """
    cfg = voice_config()
    clean = normalize_text(text)
    if not clean:
        raise VoiceUnavailable.from_code("empty_text", status=422)
    if not cfg["enabled"]:
        raise VoiceUnavailable.from_code("disabled")
    if not cfg["api_key"]:
        raise VoiceUnavailable.from_code("missing_api_key")

    key = _cache_key(cfg, clean)
    cached = await _cache_get(key)
    if cached:
        _clear_error()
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
                    body = (await resp.aread())[:4096].decode(
                        "utf-8", "ignore").lower()
                    # Só palavras-chave internas; o corpo bruto nunca sai.
                    if any(k in body for k in (
                            "quota", "credit", "insufficient", "character limit")):
                        raise VoiceUnavailable.from_code("quota_exceeded")
                    if any(k in body for k in (
                            "voice_not_found", "voice not found",
                            "invalid_voice", "voice_id")):
                        raise VoiceUnavailable.from_code("voice_not_found")
                    if resp.status_code in (401, 403):
                        raise VoiceUnavailable.from_code("key_rejected")
                    if resp.status_code == 404:
                        raise VoiceUnavailable.from_code("voice_not_found")
                    if resp.status_code == 429:
                        raise VoiceUnavailable.from_code(
                            "rate_limited", status=429)
                    if resp.status_code in (400, 422):
                        raise VoiceUnavailable.from_code("invalid_request")
                    raise VoiceUnavailable.from_code("provider_error")
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        chunks.append(chunk)
                        yield chunk
    except VoiceUnavailable:
        raise
    except Exception as exc:  # rede/timeout: motivo claro, sem vazar detalhe
        logger.warning("[MI voz] falha ElevenLabs: %s", type(exc).__name__)
        code = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
        raise VoiceUnavailable.from_code(code) from exc
    if chunks:
        _clear_error()
        await _cache_put(key, b"".join(chunks))
