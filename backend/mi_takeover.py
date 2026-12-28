"""Takeover do navegador em nuvem (estilo Manus) + proxy de saída.

Takeover: quando a tarefa em nuvem pausa em login/MFA/CAPTCHA, o dono
assume a janela ao vivo (frames do Playwright via backend autenticado),
toca/clica/digita e clica em "Já entrei, continuar"; a MI retoma do
checkpoint na mesma janela. Regras:

- Só o dono da tarefa, com token de sessão curto (hash guardado,
  expiração curta). Auditoria registra tipo de evento, nunca conteúdo.
- O que o dono digita (inclusive senha) nunca passa pelo modelo, nunca
  é registrado em log/auditoria e fica no documento da tarefa só até o
  worker aplicar (poll de ~0,5s) e apagar.
- Takeover NÃO resolve bloqueio de borda/WAF por IP: 403 continua
  reencaminhando ao PC com diagnóstico. Takeover é para login/MFA/
  CAPTCHA. Quem passa da borda é o proxy de saída (abaixo) ou o PC.

Proxy de saída do worker: ``MI_CLOUD_PROXY_URL`` opcional
(http/https/socks5, credencial só na variável), aplicado só aos
domínios de ``MI_CLOUD_PROXY_DOMAINS`` (padrão: Telecontrol). O log
mostra host/porta, nunca usuário/senha. Falha do proxy reencaminha ao
PC com diagnóstico, igual ao 403.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

TAKEOVER_TTL_SECONDS = 600
EVENT_TYPES = {"click", "type", "key", "scroll"}
KEYS = {"Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowUp",
        "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End",
        "PageUp", "PageDown", " "}
MAX_TYPE_CHARS = 500
DEFAULT_PROXY_DOMAINS = "posvenda.telecontrol.com.br"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def issue_token(ttl_seconds: int = TAKEOVER_TTL_SECONDS) -> Dict[str, Any]:
    """Token curto do dono; só o hash é guardado no documento."""
    token = secrets.token_urlsafe(24)
    return {"token": token,
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "expires_at": (_now() + timedelta(seconds=ttl_seconds)).isoformat()}


def token_valid(task: Optional[dict], token: Optional[str],
                now: Optional[datetime] = None) -> bool:
    if not task or not token:
        return False
    stored = str(task.get("takeover_token_hash") or "")
    if not stored:
        return False
    digest = hashlib.sha256(str(token).encode()).hexdigest()
    if not hmac.compare_digest(stored, digest):
        return False
    expires = task.get("takeover_expires_at")
    if expires:
        try:
            when = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
        except ValueError:
            return False
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if (now or _now()) > when:
            return False
    return True


def validate_event(raw: Any) -> Optional[Dict[str, Any]]:
    """Evento do dono saneado; None se inválido. Sem conteúdo em log."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "")
    if kind not in EVENT_TYPES:
        return None
    if kind == "click":
        try:
            x, y = float(raw["x"]), float(raw["y"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return None
        return {"type": "click", "x": x, "y": y}
    if kind == "type":
        text = str(raw.get("text") or "")[:MAX_TYPE_CHARS]
        return {"type": "type", "text": text} if text else None
    if kind == "key":
        key = str(raw.get("key") or "")
        return {"type": "key", "key": key} if key in KEYS else None
    try:
        amount = int(raw.get("amount") or 600)
    except (TypeError, ValueError):
        return None
    return {"type": "scroll",
            "direction": "up" if raw.get("direction") == "up" else "down",
            "amount": max(50, min(2000, abs(amount)))}


def audit_record(task_id: str, user_email: str, action: str,
                 event_type: Optional[str] = None) -> Dict[str, Any]:
    """Auditoria sem conteúdo digitado: só ação e tipo de evento."""
    return {"task_id": task_id, "user_email": user_email,
            "action": action, "event_type": event_type,
            "at": _now().isoformat()}


# -- proxy de saída ---------------------------------------------------------

def proxy_domains() -> List[str]:
    raw = os.getenv("MI_CLOUD_PROXY_DOMAINS", DEFAULT_PROXY_DOMAINS)
    return [d.strip().lower().removeprefix("www.")
            for d in raw.split(",") if d.strip()]


def _host(domain: str) -> str:
    value = str(domain or "").strip().lower()
    if "://" in value:
        value = urlparse(value).hostname or value
    return value.removeprefix("www.").split("/")[0].split(":")[0]


def proxy_applies(domains: List[str]) -> bool:
    """Proxy só nos domínios configurados (padrão Telecontrol)."""
    if not os.getenv("MI_CLOUD_PROXY_URL"):
        return False
    configured = proxy_domains()
    for domain in domains or []:
        host = _host(domain)
        if any(host == c or host.endswith("." + c) for c in configured):
            return True
    return False


def proxy_config(domains: List[str]) -> Optional[Dict[str, Any]]:
    """Config do Playwright ou None. Credencial sai da variável, nunca
    de código/log; ``describe`` é a forma segura de registrar."""
    url = (os.getenv("MI_CLOUD_PROXY_URL") or "").strip()
    if not url or not proxy_applies(domains):
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https", "socks5") or not parsed.hostname:
        return None
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    config: Dict[str, Any] = {"server": server}
    if parsed.username:
        config["username"] = unquote(parsed.username)
    if parsed.password:
        config["password"] = unquote(parsed.password)
    return config


def proxy_describe(domains: List[str]) -> Optional[str]:
    config = proxy_config(domains)
    if not config:
        return None
    return (f"proxy de saída {config['server']} "
            f"(domínios: {', '.join(proxy_domains())})")


def is_proxy_failure(text: str) -> bool:
    value = str(text or "").lower()
    return any(marker in value for marker in (
        "err_proxy", "proxy connection failed", "proxyconnect",
        "tunnel connection failed", "err_tunnel_connection_failed"))
