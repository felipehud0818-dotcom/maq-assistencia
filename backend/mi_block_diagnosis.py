"""Diagnóstico seguro de 403/WAF no navegador em nuvem da MI.

Responde "por que o portal recusou?" com evidência, sem expor cookies,
tokens ou conteúdo de conta: status, URL final sanitizada, cabeçalhos
de WAF/CDN de uma allowlist fechada, título e trecho curto sanitizado
do corpo, sinais de login/CAPTCHA/desafio, IP de saída do worker e
região declarada. Classifica a causa provável em português e, quando
o backend sonda a mesma URL sem credencial, compara se a recusa é só
da nuvem ou de qualquer servidor.
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

# Só cabeçalhos que identificam WAF/CDN/servidor. Set-Cookie, Authorization
# e qualquer outro nunca entram no diagnóstico.
ALLOWED_HEADERS = (
    "server", "via", "cf-ray", "cf-cache-status", "x-cache",
    "x-amz-cf-id", "x-amz-cf-pop", "x-akamai-transformed",
    "x-sucuri-id", "x-sucuri-cache", "x-iinfo", "x-cdn",
    "content-type", "location", "retry-after", "www-authenticate",
)
_WAF_HEADERS = ("cf-ray", "x-sucuri-id", "x-iinfo", "x-akamai-transformed",
                "x-amz-cf-id", "x-cdn")
_SECRET_RE = re.compile(
    r"(?i)\b(token|session|cookie|password|senha|authorization|api[_-]?key|"
    r"secret|bearer)\b\s*[:=]?\s*[^\s,;\"']+")
_LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
_CAPTCHA_RE = re.compile(
    r"(captcha|recaptcha|hcaptcha|turnstile|n[aã]o sou um rob[oô]|"
    r"verifique que voc[eê] (é|e) humano|verify you are human|"
    r"checking your browser|just a moment|attention required)",
    re.IGNORECASE)
_SESSION_RE = re.compile(
    r"(sess[aã]o expirada|session expired|sess[aã]o inv[aá]lida|"
    r"fa[cç]a login novamente|login required|unauthorized|"
    r"n[aã]o autorizado)", re.IGNORECASE)
_NOT_FOUND_RE = re.compile(
    r"(404|not found|n[aã]o encontrad[oa]|p[aá]gina inexistente|"
    r"endere[cç]o inexistente)", re.IGNORECASE)
_DENIED_RE = re.compile(
    r"(403|forbidden|access denied|acesso negado|request blocked|"
    r"bloqueado|waf|firewall|your ip|seu ip|datacenter|bot)",
    re.IGNORECASE)


def sanitize_text(value: Any, limit: int = 300) -> str:
    """Trecho curto sem segredo, e-mail nem token longo."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = _SECRET_RE.sub(r"\1=[oculto]", text)
    text = _EMAIL_RE.sub("[e-mail oculto]", text)
    text = _LONG_TOKEN_RE.sub("[oculto]", text)
    return text[:limit]


def sanitize_url(value: Any) -> str:
    """URL final sem query/fragmento (podem carregar token de sessão)."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return sanitize_text(raw, 200)
    if not parsed.netloc:
        return sanitize_text(raw, 200)
    return f"{parsed.scheme or 'https'}://{parsed.netloc}{parsed.path}"[:300]


def pick_headers(headers: Optional[dict]) -> Dict[str, str]:
    """Allowlist fechada de cabeçalhos de WAF/CDN, valores sanitizados."""
    if not isinstance(headers, dict):
        return {}
    lowered = {str(k).lower(): v for k, v in headers.items()}
    picked = {}
    for name in ALLOWED_HEADERS:
        value = lowered.get(name)
        if value:
            picked[name] = sanitize_text(value, 160)
    return picked


def _signals(observation: dict) -> Dict[str, bool]:
    text = f"{observation.get('title') or ''} {observation.get('text') or ''}"
    elements = observation.get("elements") or []
    has_password = any(
        (e.get("type") or "").lower() == "password"
        for e in elements if isinstance(e, dict))
    url = str(observation.get("url") or "").lower()
    return {
        "captcha_or_challenge": bool(_CAPTCHA_RE.search(text)),
        "login_form": has_password,
        "session_expired_text": bool(_SESSION_RE.search(text)),
        "login_redirect": bool(re.search(r"/(login|entrar|signin|auth)\b", url)),
        "not_found_text": bool(_NOT_FOUND_RE.search(text)),
        "denied_text": bool(_DENIED_RE.search(text)),
    }


def classify(observation: dict, headers: Dict[str, str],
             backend_probe: Optional[dict] = None) -> Dict[str, Any]:
    """Causa provável + evidências, em português."""
    obs = observation or {}
    status = obs.get("http_status")
    signals = _signals(obs)
    evidence: List[str] = []
    if status:
        evidence.append(f"status HTTP {status}")
    waf = [h for h in _WAF_HEADERS if headers.get(h)]
    if waf:
        evidence.append("cabeçalho de WAF/CDN presente: " + ", ".join(waf))
    if headers.get("server"):
        evidence.append(f"server: {headers['server']}")
    if signals["captcha_or_challenge"]:
        evidence.append("página de desafio/CAPTCHA detectada")
    if signals["login_form"]:
        evidence.append("formulário de login visível")
    if signals["session_expired_text"]:
        evidence.append("texto de sessão expirada/não autorizado")
    if signals["login_redirect"]:
        evidence.append("redirecionamento para tela de login")
    if signals["not_found_text"]:
        evidence.append("texto de página não encontrada")
    backend_status = (backend_probe or {}).get("http_status")
    if backend_status:
        evidence.append(
            f"mesma URL sondada pelo backend: HTTP {backend_status}")

    if signals["captcha_or_challenge"]:
        cause, label = "desafio_anti_bot", (
            "desafio anti-bot/CAPTCHA: o portal pediu verificação "
            "humana ao navegador automatizado")
    elif status == 404 or (signals["not_found_text"] and status != 403):
        cause, label = "caminho_inexistente", (
            "caminho inexistente: a URL/caminho acessado não existe "
            "neste portal")
    elif (signals["session_expired_text"] or signals["login_redirect"]
          or (signals["login_form"] and status in (401, 403))):
        cause, label = "sessao_expirada", (
            "sessão expirada ou ausente: o portal pediu login em vez "
            "de entregar a página")
    elif status == 403 and backend_status and backend_status != 403:
        cause, label = "bloqueio_ip_datacenter", (
            "bloqueio por IP/datacenter: o portal recusou o endereço "
            "do worker em nuvem, mas respondeu ao backend")
    elif status == 403 and (waf or signals["denied_text"]
                            or not signals["login_form"]):
        cause, label = "bloqueio_ip_datacenter", (
            "bloqueio por IP/datacenter ou navegador automatizado: "
            "recusa 403 antes do login, sem formulário nem desafio")
    else:
        cause, label = "indeterminado", (
            "indeterminado: a evidência capturada não fecha uma causa")
    if status == 403 and backend_status == 403:
        evidence.append(
            "backend também recebeu 403: o portal recusa servidor "
            "em geral, não só o worker")
    return {"cause": cause, "cause_label": label,
            "evidence": evidence, "signals": signals}


def declared_region() -> Optional[str]:
    for name in ("MI_CLOUD_REGION", "RAILWAY_REGION",
                 "RAILWAY_ENVIRONMENT_NAME"):
        value = (os.getenv(name) or "").strip()
        if value:
            return sanitize_text(value, 80)
    return None


def build_diagnosis(observation: dict, *, egress_ip: Optional[str] = None,
                    region: Optional[str] = None,
                    backend_probe: Optional[dict] = None) -> Dict[str, Any]:
    """Diagnóstico completo e seguro de uma página bloqueada."""
    obs = observation or {}
    headers = pick_headers(obs.get("response_headers"))
    probe = None
    if isinstance(backend_probe, dict) and backend_probe:
        probe = {
            "http_status": backend_probe.get("http_status"),
            "final_url": sanitize_url(backend_probe.get("final_url")),
            "headers": pick_headers(backend_probe.get("headers")),
            "error": sanitize_text(backend_probe.get("error"), 160) or None,
        }
    verdict = classify(obs, headers, probe)
    return {
        "http_status": obs.get("http_status"),
        "final_url": sanitize_url(obs.get("final_url") or obs.get("url")),
        "headers": headers,
        "title": sanitize_text(obs.get("title"), 160),
        "body_snippet": sanitize_text(obs.get("text"), 300),
        "signals": verdict["signals"],
        "egress_ip": sanitize_text(egress_ip, 64) or None,
        "region": region if region is not None else declared_region(),
        "backend_probe": probe,
        "cause": verdict["cause"],
        "cause_label": verdict["cause_label"],
        "evidence": verdict["evidence"],
    }


def format_diagnosis(diagnosis: dict) -> str:
    """Texto curto para o cartão/log, sem segredo."""
    d = diagnosis or {}
    parts = [f"Diagnóstico do bloqueio: causa provável — "
             f"{d.get('cause_label') or 'indeterminado'}."]
    facts = []
    if d.get("http_status"):
        facts.append(f"HTTP {d['http_status']}")
    if d.get("final_url"):
        facts.append(f"URL final {d['final_url']}")
    headers = d.get("headers") or {}
    for name in ("server", "via", "cf-ray", "x-sucuri-id", "x-iinfo",
                 "content-type"):
        if headers.get(name):
            facts.append(f"{name}: {headers[name]}")
    if d.get("egress_ip"):
        facts.append(f"IP de saída do worker: {d['egress_ip']}")
    if d.get("region"):
        facts.append(f"região: {d['region']}")
    if facts:
        parts.append("Evidência: " + "; ".join(facts) + ".")
    probe = d.get("backend_probe") or {}
    if probe.get("http_status"):
        parts.append(
            "Comparação: a mesma URL sondada pelo backend (sem "
            f"credencial) respondeu HTTP {probe['http_status']}, "
            + ("ou seja, a recusa é específica do endereço da nuvem."
               if probe["http_status"] != d.get("http_status") else
               "ou seja, o portal recusa servidor em geral."))
    elif probe.get("error"):
        parts.append("Comparação com o backend indisponível: "
                     + str(probe["error"]) + ".")
    if d.get("body_snippet"):
        parts.append(f"Trecho da página: “{d['body_snippet'][:180]}”")
    return " ".join(parts)[:1600]


async def fetch_egress_ip() -> Optional[str]:
    """IP de saída do worker, por variável ou serviço configurável.

    ``MI_CLOUD_EGRESS_IP`` fixa o valor (ex.: IP estático do Railway);
    ``MI_CLOUD_EGRESS_IP_URL`` aponta o serviço de consulta
    (``off`` desliga). Padrão: ipify, timeout curto, falha vira None.
    """
    fixed = (os.getenv("MI_CLOUD_EGRESS_IP") or "").strip()
    if fixed:
        return sanitize_text(fixed, 64)
    url = (os.getenv("MI_CLOUD_EGRESS_IP_URL")
           or "https://api.ipify.org?format=json").strip()
    if url.lower() in ("off", "none", ""):
        return None
    try:
        import httpx
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(url)
            response.raise_for_status()
            try:
                value = str(response.json().get("ip") or "")
            except Exception:
                value = response.text.strip()
        return sanitize_text(value, 64) or None
    except Exception:
        return None


async def probe_url(url: str) -> Dict[str, Any]:
    """Sonda status/cabeçalhos de uma URL, sem credencial nem cookie.

    Usada pelo backend para comparar: o portal recusa só a nuvem ou
    qualquer servidor? Lê no máximo um trecho curto do corpo.
    """
    target = sanitize_url(url)
    if not target.startswith("https://"):
        return {"http_status": None, "final_url": target,
                "headers": {}, "error": "URL não HTTPS recusada"}
    try:
        import httpx
        async with httpx.AsyncClient(
                timeout=15, follow_redirects=True, max_redirects=5,
                headers={"Accept-Language": "pt-BR,pt;q=0.9"}) as client:
            response = await client.get(target)
            return {
                "http_status": response.status_code,
                "final_url": sanitize_url(str(response.url)),
                "headers": pick_headers(dict(response.headers)),
                "body_snippet": sanitize_text(response.text, 300),
                "error": None,
            }
    except Exception as exc:  # rede/DNS/TLS: diagnóstico, não exceção
        return {"http_status": None, "final_url": target, "headers": {},
                "error": sanitize_text(
                    f"{type(exc).__name__}: {exc}", 160)}
