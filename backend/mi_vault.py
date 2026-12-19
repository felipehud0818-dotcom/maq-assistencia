"""Cofre de credenciais da MI (AES-256-GCM, chave fora do banco).

Envelope (documentado, versão 1) — um documento por credencial na coleção
``mi_vault_credentials``::

    {
      "id": "<uuid>", "domain": "portal.exemplo.com",
      "url": "https://portal.exemplo.com/login",  # URL de login informada
      "scope": "user" | "company",
      "user_email": "<dono>", "company_id": "<empresa ou None>",
      "label": "...", "username": "...",        # username não é segredo
      "status": "active" | "revoked",
      "envelope": {
        "v": 1, "alg": "AES-256-GCM",
        "nonce": "<base64, 12 bytes aleatórios por credencial>",
        "tag": "<base64, 16 bytes (tag GCM separada do ciphertext)>",
        "ciphertext": "<base64, AES-GCM(plaintext)>"
      },
      "created_at": "...", "updated_at": "...", "revoked_at": None,
      "last_used_at": None
    }

- Plaintext é JSON ``{"username": ..., "password": ...}``; a senha nunca
  existe em claro no banco, em log, em prompt ou em retorno de listagem.
- AAD = ``mi-vault:v1|<escopo>:<dono>|<domínio>|<credential_id>``: trocar
  dono/domínio/id do documento invalida a autenticação GCM.
- Chave: ``MI_VAULT_KEY`` com 32 bytes em base64 (padrão ou urlsafe) ou
  hex (64 caracteres), fora do banco (variável de ambiente do servidor).
  Sem a variável o cofre fica DESLIGADO e toda operação falha com
  ``VaultDisabled`` e mensagem clara — nunca há fallback em claro.
- Uso: só o executor (navegador cloud/local), via ``get_for_executor`` /
  ``fill_credential``, com aprovação registrada (``approval_id`` de uma
  aprovação ``approved`` em ``mi_approvals`` ou ``approved_by`` de quem
  confirmou o cartão). Toda tentativa gera auditoria em
  ``mi_vault_audit`` SEM segredo (nem senha, nem username).
- Revogação apaga o envelope do documento: mesmo com a chave, não há o
  que decifrar depois.
- VÁRIAS credenciais podem coexistir para o mesmo domínio/URL (ex.: dois
  logins de logística no mesmo Telecontrol, "Telecontrol HQ" e
  "Telecontrol Hisense"): não há unicidade por domínio; o que diferencia
  é o nome (``label``). A seleção pelo nome/contexto do pedido é
  ``select_credential`` / ``find_credentials_for_domain``; se o texto não
  distingue entre várias do domínio, o resultado é ambiguidade com as
  opções (id, label, username mascarado) para a MI perguntar — nunca se
  escolhe pela ordem de criação, e nada é decifrado na ambiguidade.
  ``get_for_executor`` aceita ``credential_id`` (só a selecionada é
  decifrada) ou ``task_text`` para selecionar pelo contexto.

Compatível com a interface ``CredentialVault``/``NoVault`` de
``mi_cloud.py``: ``VaultCredentialFiller`` implementa
``fill(user_email, domain, driver) -> bool`` e ``get_vault(mongo_db)``
devolve o filler ou um objeto que sempre retorna ``False`` quando o
cofre está desligado (mesmo comportamento do ``NoVault``).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

CREDENTIALS_COLLECTION = "mi_vault_credentials"
AUDIT_COLLECTION = "mi_vault_audit"
APPROVALS_COLLECTION = "mi_approvals"
ENVELOPE_VERSION = 1
_NONCE_BYTES = 12
_TAG_BYTES = 16
_KEY_BYTES = 32


class VaultError(RuntimeError):
    """Erro do cofre (mensagem segura: nunca contém segredo)."""


class VaultDisabled(VaultError):
    """MI_VAULT_KEY ausente/inválida: cofre desligado."""


class VaultAccessDenied(VaultError):
    """Sem aprovação registrada, dono errado ou credencial revogada."""


class VaultAmbiguousCredential(VaultAccessDenied):
    """Várias credenciais para o domínio e nada distingue qual usar.

    Carrega ``options`` (id, label, username mascarado — sem segredo e
    sem username completo) e ``question`` pronta para a MI perguntar ao
    usuário. Nada foi decifrado quando esta exceção é levantada.
    """

    def __init__(self, domain: str, options: List[Dict[str, Any]],
                 question: str):
        self.domain = domain
        self.options = options
        self.question = question
        super().__init__(question)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Chave
# ---------------------------------------------------------------------------

def load_vault_key(raw: Optional[str] = None) -> bytes:
    """Lê a chave de 32 bytes de MI_VAULT_KEY (base64 ou hex).

    Levanta VaultDisabled com mensagem clara se ausente/inválida. O valor
    da variável nunca é incluído na mensagem nem em log.
    """
    value = (os.getenv("MI_VAULT_KEY") if raw is None else raw) or ""
    value = value.strip()
    if not value:
        raise VaultDisabled(
            "Cofre de credenciais desligado: defina MI_VAULT_KEY no servidor "
            "com uma chave de 32 bytes em base64 ou hex (fora do banco).")
    key: Optional[bytes] = None
    if re.fullmatch(r"[0-9a-fA-F]{64}", value):
        key = bytes.fromhex(value)
    else:
        padded = value + "=" * (-len(value) % 4)
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                key = decoder(padded, validate=False)
                break
            except (binascii.Error, ValueError):
                key = None
    if key is None or len(key) != _KEY_BYTES:
        raise VaultDisabled(
            "Cofre de credenciais desligado: MI_VAULT_KEY inválida; esperados "
            "32 bytes em base64 ou 64 caracteres hexadecimais.")
    return key


def vault_enabled() -> bool:
    try:
        load_vault_key()
        return True
    except VaultDisabled:
        return False


_VAULT_SETUP_HINT = (
    "Para ativar, o administrador define MI_VAULT_KEY no ambiente do "
    "servidor (nunca no banco nem no frontend) com uma chave de 32 bytes "
    "em base64 ou 64 caracteres hexadecimais e reinicia o backend. "
    "Faça backup da chave fora do servidor: sem ela, as senhas guardadas "
    "ficam ilegíveis e precisam ser cadastradas de novo.")


def vault_status() -> Dict[str, Any]:
    """Status do cofre; sempre responde (nunca levanta por falta de chave)."""
    try:
        load_vault_key()
        return {"enabled": True, "alg": "AES-256-GCM",
                "message": "Cofre ativo (chave fora do banco).",
                "setup": _VAULT_SETUP_HINT}
    except VaultDisabled as exc:
        return {"enabled": False, "alg": "AES-256-GCM",
                "message": f"{exc} {_VAULT_SETUP_HINT}",
                "setup": _VAULT_SETUP_HINT}


# ---------------------------------------------------------------------------
# Domínio / dono
# ---------------------------------------------------------------------------

def normalize_domain(value: str) -> str:
    """Normaliza para host puro (sem esquema, caminho, porta ou www.)."""
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError("Informe o domínio da credencial.")
    if "://" in text or "/" in text:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        text = parsed.hostname or ""
    text = text.split(":")[0].strip().strip(".")
    if text.startswith("www."):
        text = text[4:]
    if (not text or " " in text or "*" in text or "." not in text
            or text == "localhost" or text.endswith((".local", ".internal"))
            or not re.fullmatch(r"[a-z0-9.-]+", text)):
        raise ValueError(f"Domínio inválido para o cofre: {value!r}")
    return text


def normalize_login_url(value: str) -> "tuple[str, str]":
    """Valida a URL de login informada e devolve ``(url, domínio)``.

    - Só ``https`` (sem esquema, assume https; ``http`` explícito é
      recusado: senha nunca vai para página sem TLS).
    - Credencial embutida na URL (``https://user:pass@host``) é recusada
      para a senha nunca ficar gravada em claro no campo ``url``.
    - Fragmento (``#...``) é descartado; caminho e query são mantidos.
    - O domínio derivado passa por ``normalize_domain`` (host puro, sem
      ``www.``/porta), que é o que casa com o executor e entra no AAD.
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError("Informe a URL de login da credencial.")
    if len(text) > 2048 or any(ch.isspace() for ch in text):
        raise ValueError("URL de login inválida (máx. 2048 caracteres, sem espaços).")
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    if parsed.scheme.lower() != "https":
        raise ValueError(
            "A URL de login precisa ser https (a MI nunca preenche senha "
            "em página sem TLS).")
    if parsed.username or parsed.password:
        raise ValueError(
            "Não coloque usuário/senha dentro da URL; use os campos "
            "usuário e senha do cofre.")
    host = (parsed.hostname or "").lower()
    domain = normalize_domain(host)  # valida e tira www./porta
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("URL de login inválida (porta inválida).")
    netloc = host + (f":{port}" if port and port != 443 else "")
    url = f"https://{netloc}{parsed.path or '/'}"
    if parsed.query:
        url = f"{url}?{parsed.query}"
    return url, domain


def _resolve_url_domain(url: Optional[str], domain: Optional[str]) -> "tuple[str, str]":
    """URL informada manda; ``domain`` antigo (host ou URL) vira URL https."""
    if str(url or "").strip():
        return normalize_login_url(str(url))
    text = str(domain or "").strip()
    if not text:
        raise ValueError("Informe a URL de login da credencial.")
    if "://" in text or "/" in text:
        return normalize_login_url(text)
    normalized = normalize_domain(text)
    return f"https://{normalized}/", normalized


def _domain_matches(stored: str, requested: str) -> bool:
    """Credencial de portal.exemplo.com serve em os.portal.exemplo.com,
    nunca o contrário nem em domínio parecido (portal.exemplo.com.evil)."""
    return requested == stored or requested.endswith("." + stored)


def company_id_of(payload: Optional[dict]) -> Optional[str]:
    payload = payload or {}
    for key in ("company_id", "empresa_id", "tenant_id"):
        if payload.get(key):
            return str(payload[key])
    return None


def _owner_key(scope: str, user_email: str, company_id: Optional[str]) -> str:
    return f"company:{company_id}" if scope == "company" else f"user:{user_email}"


def _aad(scope: str, user_email: str, company_id: Optional[str],
         domain: str, credential_id: str) -> bytes:
    return (f"mi-vault:v{ENVELOPE_VERSION}|"
            f"{_owner_key(scope, user_email, company_id)}|{domain}|{credential_id}"
            ).encode("utf-8")


# ---------------------------------------------------------------------------
# Cifra (envelope v1)
# ---------------------------------------------------------------------------

def encrypt_secret(key: bytes, *, scope: str, user_email: str,
                   company_id: Optional[str], domain: str,
                   credential_id: str, username: str, password: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(_NONCE_BYTES)
    plaintext = json.dumps({"username": username, "password": password},
                           ensure_ascii=False).encode("utf-8")
    sealed = AESGCM(key).encrypt(
        nonce, plaintext, _aad(scope, user_email, company_id, domain, credential_id))
    ciphertext, tag = sealed[:-_TAG_BYTES], sealed[-_TAG_BYTES:]
    b64 = lambda raw: base64.b64encode(raw).decode("ascii")  # noqa: E731
    return {"v": ENVELOPE_VERSION, "alg": "AES-256-GCM",
            "nonce": b64(nonce), "tag": b64(tag), "ciphertext": b64(ciphertext)}


def decrypt_secret(key: bytes, doc: dict) -> Dict[str, str]:
    """Decifra o envelope de um documento. Só o executor deve chamar."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    envelope = doc.get("envelope") or {}
    if envelope.get("v") != ENVELOPE_VERSION or envelope.get("alg") != "AES-256-GCM":
        raise VaultError("Envelope de credencial em formato não suportado.")
    try:
        nonce = base64.b64decode(envelope["nonce"])
        sealed = (base64.b64decode(envelope["ciphertext"])
                  + base64.b64decode(envelope["tag"]))
        plaintext = AESGCM(key).decrypt(
            nonce, sealed,
            _aad(doc.get("scope") or "user", doc.get("user_email") or "",
                 doc.get("company_id"), doc.get("domain") or "", doc.get("id") or ""))
        data = json.loads(plaintext.decode("utf-8"))
    except (InvalidTag, KeyError, ValueError, TypeError) as exc:
        raise VaultError(
            "Não foi possível decifrar a credencial (chave ou documento "
            "incompatível).") from exc
    return {"username": str(data.get("username") or ""),
            "password": str(data.get("password") or "")}


# ---------------------------------------------------------------------------
# Auditoria (sem segredo)
# ---------------------------------------------------------------------------

async def _audit(mongo_db, event: str, *, credential_id: Optional[str] = None,
                 domain: Optional[str] = None, user_email: Optional[str] = None,
                 company_id: Optional[str] = None, run_id: Optional[str] = None,
                 approval_id: Optional[str] = None,
                 approved_by: Optional[str] = None,
                 outcome: str = "ok", reason: Optional[str] = None) -> None:
    try:
        await mongo_db[AUDIT_COLLECTION].insert_one({
            "id": str(uuid.uuid4()), "event": event,
            "credential_id": credential_id, "domain": domain,
            "user_email": user_email, "company_id": company_id,
            "run_id": run_id, "approval_id": approval_id,
            "approved_by": approved_by, "outcome": outcome,
            "reason": (reason or "")[:300] or None, "at": _now_iso(),
        })
    except Exception:  # auditoria nunca derruba o fluxo, mas fica o log
        logger.warning("[MI vault] falha ao auditar evento %s", event)


def mask_username(username: Optional[str]) -> str:
    """Username mascarado para cartão de aprovação/opções (ex.: ma***a).

    Mesma regra da tela (MiPage.js): 2 primeiros + último caractere da
    parte local, domínio do e-mail mantido. Nunca devolve o username
    completo de contas curtas nem a senha (que nem chega aqui).
    """
    value = str(username or "").strip()
    if not value:
        return "—"
    local, sep, domain = value.partition("@")
    if len(local) <= 2:
        masked = f"{local[:1]}***" if local else "***"
    else:
        masked = f"{local[:2]}***{local[-1]}"
    return f"{masked}@{domain}" if sep and domain else masked


def _public(doc: dict) -> Dict[str, Any]:
    """Visão do dono: metadados e username; NUNCA senha/envelope."""
    return {
        "id": doc.get("id"), "domain": doc.get("domain"),
        # Credenciais antigas (só domínio) ganham a URL derivada na leitura.
        "url": doc.get("url") or (f"https://{doc.get('domain')}/"
                                  if doc.get("domain") else ""),
        "label": doc.get("label") or "", "name": doc.get("label") or "",
        "username": doc.get("username") or "",
        # Para o cartão de aprovação e a troca de conta no executor:
        # nome + usuário mascarado identificam a conta sem expor o login.
        "username_masked": mask_username(doc.get("username")),
        "scope": doc.get("scope") or "user",
        "status": doc.get("status") or "active",
        "created_at": doc.get("created_at"), "updated_at": doc.get("updated_at"),
        "revoked_at": doc.get("revoked_at"), "last_used_at": doc.get("last_used_at"),
    }


def _owned_query(payload: dict) -> Dict[str, Any]:
    email = (payload or {}).get("email") or ""
    company_id = company_id_of(payload)
    clauses: List[dict] = [{"scope": "user", "user_email": email}]
    if company_id:
        clauses.append({"scope": "company", "company_id": company_id})
    return {"$or": clauses} if len(clauses) > 1 else clauses[0]


def _is_owned(doc: dict, payload: dict) -> bool:
    if (doc.get("scope") or "user") == "company":
        company_id = company_id_of(payload)
        return bool(company_id and doc.get("company_id") == company_id)
    return bool(doc.get("user_email")) and doc.get("user_email") == (payload or {}).get("email")


# ---------------------------------------------------------------------------
# Seleção entre várias credenciais do mesmo domínio (ex.: HQ x Hisense)
# ---------------------------------------------------------------------------

# Termos genéricos do nome não distinguem conta nenhuma.
_LABEL_STOPWORDS = {
    "a", "o", "e", "de", "da", "do", "das", "dos", "para", "com", "em",
    "no", "na", "conta", "login", "credencial", "acesso", "portal",
    "site", "usuario", "senha", "mastermaq",
}

# Sinônimos óbvios de termos conhecidos: o nome cadastrado e o pedido do
# usuário podem usar grafias diferentes para a mesma conta.
_TERM_SYNONYMS = {
    "hq": {"hq"},
    "hisense": {"hisense"},
}


def _normalize_text(value: Any) -> str:
    """Minúsculas sem acentos, para comparar nome x texto do pedido."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.lower()


def _text_tokens(value: Any) -> "set[str]":
    tokens = re.findall(r"[a-z0-9]+", _normalize_text(value))
    result = set(tokens)
    # "H.Q." / "h q" viram "hq": junta sequências de letras soltas.
    run: List[str] = []
    for token in tokens + [""]:
        if len(token) == 1 and token.isalpha():
            run.append(token)
        else:
            if len(run) >= 2:
                result.add("".join(run))
            run = []
    # Expande sinônimos conhecidos nos dois sentidos.
    for term, synonyms in _TERM_SYNONYMS.items():
        if result & synonyms:
            result.add(term)
            result |= synonyms
    return result


def _label_tokens(doc: dict) -> "set[str]":
    label = doc.get("label") or doc.get("name") or ""
    return {token for token in _text_tokens(label)
            if len(token) >= 2 and token not in _LABEL_STOPWORDS}


def credential_option(doc: dict) -> Dict[str, Any]:
    """Opção segura para perguntar/aprovar: id, nome, usuário mascarado.

    Sem senha, sem envelope e sem username completo — é o que o cartão
    de aprovação e a pergunta de ambiguidade podem mostrar.
    """
    label = doc.get("label") or doc.get("name") or doc.get("domain") or ""
    return {
        "id": doc.get("id"), "credential_id": doc.get("id"),
        "label": label, "name": label,
        "username_masked": doc.get("username_masked")
        or mask_username(doc.get("username")),
        "domain": doc.get("domain"),
        "url": doc.get("url") or (f"https://{doc.get('domain')}/"
                                  if doc.get("domain") else ""),
        "status": doc.get("status") or "active",
    }


def _sorted_credentials(rows: List[dict]) -> List[dict]:
    """Ordem estável de exibição: domínio, depois nome (nunca é critério
    de escolha em ambiguidade — só organiza lista/opções)."""
    return sorted(rows, key=lambda r: (
        str(r.get("domain") or ""),
        _normalize_text(r.get("label") or r.get("name") or ""),
        str(r.get("created_at") or "")))


def _ambiguity_question(domain: str, options: List[Dict[str, Any]]) -> str:
    listed = "; ".join(
        f"“{opt['label']}” (usuário {opt['username_masked']})"
        for opt in options)
    where = f" para {domain}" if domain else ""
    return (f"Há mais de uma credencial no cofre{where}: {listed}. "
            "Qual devo usar?")


def select_credential(candidates: List[dict],
                      task_text: Optional[str] = "") -> Dict[str, Any]:
    """Escolhe a credencial pelo nome/contexto do pedido, sem decifrar.

    ``candidates`` são documentos ou visões públicas do mesmo domínio
    (revogadas são ignoradas). Retorna::

        {"status": "selected" | "ambiguous" | "none",
         "credential": opção escolhida ou None,
         "options": [opções seguras, ordenadas por domínio+nome],
         "question": pergunta pronta (só em ambiguidade) ou None,
         "reason": "single" | "label_match" | "ambiguous" | "none"}

    Regras: uma só ativa -> ela; várias -> só os termos do nome que são
    exclusivos de uma candidata distinguem (termo comum a todas, como
    "Telecontrol" em "Telecontrol HQ"/"Telecontrol Hisense", não conta;
    acentos/caixa são normalizados e sinônimos conhecidos expandidos).
    Sem termo exclusivo no texto, ou empate entre candidatas, o
    resultado é ambiguidade para a MI perguntar — nunca se chuta pela
    ordem de criação.
    """
    active = [c for c in (candidates or [])
              if (c.get("status") or "active") == "active"]
    active = _sorted_credentials(active)
    options = [credential_option(c) for c in active]
    if not active:
        return {"status": "none", "credential": None, "options": [],
                "question": None, "reason": "none"}
    if len(active) == 1:
        return {"status": "selected", "credential": options[0],
                "options": options, "question": None, "reason": "single"}

    token_sets = [_label_tokens(c) for c in active]
    task_tokens = _text_tokens(task_text)
    scores = []
    for index, tokens in enumerate(token_sets):
        others = set().union(
            *(token_sets[j] for j in range(len(active)) if j != index))
        distinctive = tokens - others
        scores.append(len(distinctive & task_tokens))
    best = max(scores)
    winners = [i for i, score in enumerate(scores) if score == best]
    if best > 0 and len(winners) == 1:
        return {"status": "selected", "credential": options[winners[0]],
                "options": options, "question": None,
                "reason": "label_match"}
    domain = str(active[0].get("domain") or "")
    return {"status": "ambiguous", "credential": None, "options": options,
            "question": _ambiguity_question(domain, options),
            "reason": "ambiguous"}


def _most_specific(rows: List[dict]) -> List[dict]:
    """Só o nível de domínio mais específico que casa com o host pedido
    (portal.exemplo.com ganha de exemplo.com), como já fazia o executor.
    Dentro do nível, várias contas coexistem e a seleção decide."""
    if not rows:
        return rows
    longest = max(len(r.get("domain") or "") for r in rows)
    return [r for r in rows if len(r.get("domain") or "") == longest]


async def _active_owned_rows(mongo_db, payload: dict) -> List[dict]:
    return await mongo_db[CREDENTIALS_COLLECTION].find(
        {**_owned_query(payload), "status": "active"}, {"_id": 0}
    ).sort("created_at", -1).to_list(200)


async def find_credentials_for_domain(mongo_db, payload: dict, *,
                                      domain: str,
                                      task_text: Optional[str] = ""
                                      ) -> Dict[str, Any]:
    """Seleção (metadados) das credenciais ativas do dono para o domínio.

    Para o executor montar o cartão de aprovação ANTES de decifrar:
    devolve ``select_credential`` + ``domain`` pedido. Em ambiguidade a
    MI pergunta usando ``question``/``options`` e depois chama o
    executor com o ``credential_id`` escolhido. Não exige aprovação
    (nada é decifrado), mas exige o cofre ativo.
    """
    load_vault_key()
    requested = normalize_domain(domain)
    rows = [r for r in await _active_owned_rows(mongo_db, payload)
            if _domain_matches(r.get("domain") or "", requested)]
    selection = select_credential(_most_specific(rows), task_text)
    selection["domain"] = requested
    return selection


# ---------------------------------------------------------------------------
# CRUD do dono
# ---------------------------------------------------------------------------

async def create_credential(mongo_db, payload: dict, *, domain: str = "",
                            username: str, password: str, label: str = "",
                            scope: str = "user",
                            url: Optional[str] = None) -> Dict[str, Any]:
    """Cadastra uma credencial. Sem unicidade por domínio/URL: o mesmo
    site pode ter várias contas, diferenciadas pelo ``label``."""
    key = load_vault_key()  # VaultDisabled se o cofre estiver desligado
    email = (payload or {}).get("email") or ""
    if not email:
        raise ValueError("Usuário não identificado.")
    scope = "company" if str(scope).lower() in ("company", "empresa") else "user"
    company_id = company_id_of(payload)
    if scope == "company" and not company_id:
        raise ValueError("Credencial de empresa exige empresa no cadastro do usuário.")
    url, domain = _resolve_url_domain(url, domain)
    username = str(username or "").strip()
    password = str(password or "")
    if not username or len(username) > 256:
        raise ValueError("Informe o usuário/login da credencial (máx. 256 caracteres).")
    if not password or len(password) > 1024:
        raise ValueError("Informe a senha da credencial (máx. 1024 caracteres).")
    credential_id = str(uuid.uuid4())
    now = _now_iso()
    doc = {
        "id": credential_id, "domain": domain, "url": url, "scope": scope,
        "user_email": email, "company_id": company_id if scope == "company" else None,
        "label": str(label or "")[:120], "username": username,
        "status": "active",
        "envelope": encrypt_secret(
            key, scope=scope, user_email=email,
            company_id=company_id if scope == "company" else None,
            domain=domain, credential_id=credential_id,
            username=username, password=password),
        "created_at": now, "updated_at": now,
        "revoked_at": None, "revoked_by": None, "last_used_at": None,
    }
    await mongo_db[CREDENTIALS_COLLECTION].insert_one(doc)
    await _audit(mongo_db, "created", credential_id=credential_id, domain=domain,
                 user_email=email, company_id=doc["company_id"])
    logger.info("[MI vault] credencial criada domain=%s scope=%s", domain, scope)
    return _public(doc)


async def list_credentials(mongo_db, payload: dict) -> List[Dict[str, Any]]:
    """Credenciais do dono/empresa, ordenadas por domínio + nome.

    Várias do mesmo domínio aparecem juntas (ex.: Telecontrol HQ e
    Telecontrol Hisense), diferenciadas pelo nome e usuário mascarado.
    """
    load_vault_key()
    rows = await mongo_db[CREDENTIALS_COLLECTION].find(
        _owned_query(payload), {"_id": 0}).sort("created_at", -1).to_list(200)
    return [_public(row) for row in _sorted_credentials(rows)]


async def update_credential(mongo_db, payload: dict, credential_id: str, *,
                            label: Optional[str] = None,
                            name: Optional[str] = None,
                            url: Optional[str] = None,
                            domain: Optional[str] = None,
                            username: Optional[str] = None,
                            password: Optional[str] = None
                            ) -> Optional[Dict[str, Any]]:
    """Edita nome/URL/usuário e, opcionalmente, troca a senha.

    ``None`` (e senha vazia) = não mexer. Trocar usuário, domínio (via
    URL) ou senha re-cifra o envelope com nonce novo; domínio novo muda
    o AAD, então a senha atual é decifrada com o AAD antigo antes de
    re-cifrar — ela nunca sai desta função. Devolve ``None`` se a
    credencial não existe ou não é do dono/empresa (rota responde 404,
    sem vazar existência). Credencial revogada não é editável.
    """
    key = load_vault_key()
    doc = await mongo_db[CREDENTIALS_COLLECTION].find_one(
        {"id": str(credential_id)}, {"_id": 0})
    if not doc or not _is_owned(doc, payload):
        return None
    if doc.get("status") == "revoked" or not doc.get("envelope"):
        raise ValueError(
            "Credencial revogada não pode ser editada; cadastre uma nova.")

    new_label = doc.get("label") or ""
    if label is not None or name is not None:
        new_label = str(label if label is not None else name or "")[:120]
    new_url = doc.get("url") or f"https://{doc.get('domain')}/"
    new_domain = doc.get("domain") or ""
    if str(url or "").strip() or str(domain or "").strip():
        new_url, new_domain = _resolve_url_domain(url, domain)
    new_username = doc.get("username") or ""
    if username is not None:
        new_username = str(username or "").strip()
        if not new_username or len(new_username) > 256:
            raise ValueError(
                "Informe o usuário/login da credencial (máx. 256 caracteres).")
    new_password = str(password) if password else None
    if new_password is not None and len(new_password) > 1024:
        raise ValueError("Informe a senha da credencial (máx. 1024 caracteres).")

    changed = []
    if new_label != (doc.get("label") or ""):
        changed.append("label")
    if new_url != (doc.get("url") or "") or new_domain != (doc.get("domain") or ""):
        changed.append("url")
    if new_username != (doc.get("username") or ""):
        changed.append("username")
    if new_password is not None:
        changed.append("password")

    updates: Dict[str, Any] = {
        "label": new_label, "url": new_url, "domain": new_domain,
        "username": new_username, "updated_at": _now_iso(),
    }
    if new_password is not None or "username" in changed or "url" in changed:
        # Re-cifra: senha nova, ou a atual decifrada com o AAD antigo
        # (domínio/usuário novos entram no envelope/AAD novos).
        secret_password = new_password
        if secret_password is None:
            secret_password = decrypt_secret(key, doc)["password"]
        updates["envelope"] = encrypt_secret(
            key, scope=doc.get("scope") or "user",
            user_email=doc.get("user_email") or "",
            company_id=doc.get("company_id"), domain=new_domain,
            credential_id=doc["id"], username=new_username,
            password=secret_password)
        secret_password = ""
    await mongo_db[CREDENTIALS_COLLECTION].update_one(
        {"id": doc["id"]}, {"$set": updates})
    await _audit(mongo_db, "updated", credential_id=doc["id"],
                 domain=new_domain, user_email=(payload or {}).get("email"),
                 company_id=doc.get("company_id"),
                 reason=",".join(changed) or "sem_alteracao")
    return _public({**doc, **updates})


async def revoke_credential(mongo_db, payload: dict, credential_id: str) -> bool:
    """Revoga e apaga o envelope. Só o dono (ou a empresa dona) revoga."""
    load_vault_key()
    doc = await mongo_db[CREDENTIALS_COLLECTION].find_one(
        {"id": str(credential_id)}, {"_id": 0})
    if not doc or not _is_owned(doc, payload):
        return False
    if doc.get("status") == "revoked":
        return True
    now = _now_iso()
    await mongo_db[CREDENTIALS_COLLECTION].update_one(
        {"id": doc["id"]},
        {"$set": {"status": "revoked", "envelope": None, "revoked_at": now,
                  "revoked_by": (payload or {}).get("email"), "updated_at": now}})
    await _audit(mongo_db, "revoked", credential_id=doc["id"],
                 domain=doc.get("domain"),
                 user_email=(payload or {}).get("email"),
                 company_id=doc.get("company_id"))
    return True


# ---------------------------------------------------------------------------
# Uso pelo executor (único caminho que decifra)
# ---------------------------------------------------------------------------

async def _check_approval(mongo_db, *, approval_id: Optional[str],
                          approved_by: Optional[str],
                          run_id: Optional[str]) -> str:
    """Exige aprovação registrada; devolve quem aprovou."""
    if approval_id:
        approval = await mongo_db[APPROVALS_COLLECTION].find_one(
            {"id": str(approval_id)}, {"_id": 0})
        if not approval or approval.get("status") != "approved":
            raise VaultAccessDenied(
                "Uso de credencial sem aprovação registrada e aprovada.")
        if run_id and approval.get("run_id") and approval["run_id"] != run_id:
            raise VaultAccessDenied(
                "Aprovação registrada pertence a outra tarefa.")
        return str(approval.get("decided_by") or approved_by or "")
    if approved_by:
        # Executor obteve a confirmação do usuário (cartão) neste processo;
        # quem aprovou fica registrado na auditoria do acesso.
        return str(approved_by)
    raise VaultAccessDenied(
        "Uso de credencial exige aprovação registrada do usuário.")


async def get_for_executor(mongo_db, payload: dict, *, domain: str,
                           approval_id: Optional[str] = None,
                           approved_by: Optional[str] = None,
                           run_id: Optional[str] = None,
                           credential_id: Optional[str] = None,
                           task_text: Optional[str] = None) -> Dict[str, Any]:
    """Decifra UMA credencial ativa do dono para o domínio.

    SOMENTE para o executor preencher o login dentro do navegador. O
    retorno nunca deve ir para o modelo, log, prompt ou resposta ao
    usuário. Sem aprovação registrada: VaultAccessDenied + auditoria.

    Com várias contas no mesmo domínio (ex.: Telecontrol HQ/Hisense),
    informe ``credential_id`` (a escolhida no cartão/pergunta) ou
    ``task_text`` (contexto do pedido, seleciona pelo nome). Sem os
    dois e com mais de uma candidata: VaultAmbiguousCredential com as
    opções mascaradas, sem decifrar nada e sem chutar pela ordem de
    criação. Com uma só candidata, o comportamento antigo se mantém.
    ``credential_id`` é validado contra dono/empresa, status ativo e
    domínio pedido; id de outra conta/domínio é negado sem vazar qual.
    O retorno inclui ``label``/``username_masked`` (metadados seguros)
    para o executor saber em qual conta está e detectar troca de conta.
    """
    email = (payload or {}).get("email") or ""
    company_id = company_id_of(payload)
    try:
        key = load_vault_key()
        requested = normalize_domain(domain)
        decided_by = await _check_approval(
            mongo_db, approval_id=approval_id, approved_by=approved_by,
            run_id=run_id)
        rows = await _active_owned_rows(mongo_db, payload)
        if credential_id:
            doc = next((r for r in rows
                        if str(r.get("id")) == str(credential_id)
                        and _domain_matches(r.get("domain") or "", requested)),
                       None)
            if not doc:
                raise VaultAccessDenied(
                    f"Sem credencial ativa no cofre para {requested}.")
        else:
            candidates = _most_specific(
                [r for r in rows
                 if _domain_matches(r.get("domain") or "", requested)])
            selection = select_credential(candidates, task_text or "")
            if selection["status"] == "none":
                raise VaultAccessDenied(
                    f"Sem credencial ativa no cofre para {requested}.")
            if selection["status"] == "ambiguous":
                raise VaultAmbiguousCredential(
                    requested, selection["options"], selection["question"])
            chosen_id = selection["credential"]["id"]
            doc = next(r for r in candidates if r.get("id") == chosen_id)
        secret = decrypt_secret(key, doc)
    except (VaultError, ValueError) as exc:
        await _audit(mongo_db, "access_denied", domain=str(domain)[:200],
                     user_email=email or None, company_id=company_id,
                     run_id=run_id, approval_id=approval_id,
                     approved_by=approved_by, outcome="denied",
                     reason=str(exc))
        raise
    now = _now_iso()
    await mongo_db[CREDENTIALS_COLLECTION].update_one(
        {"id": doc["id"]}, {"$set": {"last_used_at": now, "updated_at": now}})
    await _audit(mongo_db, "access_granted", credential_id=doc["id"],
                 domain=doc.get("domain"), user_email=email or None,
                 company_id=doc.get("company_id"), run_id=run_id,
                 approval_id=approval_id, approved_by=decided_by or None)
    label = doc.get("label") or doc.get("name") or doc["domain"]
    return {"credential_id": doc["id"], "id": doc["id"],
            "domain": doc["domain"], "label": label, "name": label,
            "username_masked": mask_username(doc.get("username")),
            "url": doc.get("url") or f"https://{doc['domain']}/",
            "username": secret["username"], "password": secret["password"]}


async def fill_credential(mongo_db, payload: dict, *, domain: str, driver: Any,
                          approval_id: Optional[str] = None,
                          approved_by: Optional[str] = None,
                          run_id: Optional[str] = None,
                          credential_id: Optional[str] = None,
                          task_text: Optional[str] = None,
                          username_selector: Optional[str] = None,
                          password_selector: Optional[str] = None) -> bool:
    """Preenche o login dentro do executor; o segredo não sai daqui.

    Driver suportado: ``fill_credential(username, password)`` ou, com
    seletores, ``fill(selector, value)`` (sync ou async). Erros do driver
    viram VaultError genérico (a mensagem original pode conter o valor
    digitado e nunca é propagada/logada). Com várias contas no domínio,
    ``credential_id``/``task_text`` selecionam qual preencher; ambiguidade
    levanta VaultAmbiguousCredential sem tocar no driver.
    """
    import inspect
    secret = await get_for_executor(
        mongo_db, payload, domain=domain, approval_id=approval_id,
        approved_by=approved_by, run_id=run_id,
        credential_id=credential_id, task_text=task_text)
    try:
        if hasattr(driver, "fill_credential"):
            result = driver.fill_credential(secret["username"], secret["password"])
            if inspect.isawaitable(result):
                await result
        elif username_selector and password_selector and hasattr(driver, "fill"):
            for selector, value in ((username_selector, secret["username"]),
                                    (password_selector, secret["password"])):
                result = driver.fill(selector, value)
                if inspect.isawaitable(result):
                    await result
        else:
            raise VaultError("Executor sem método de preenchimento de credencial.")
    except VaultError:
        raise
    except Exception as exc:
        await _audit(mongo_db, "fill_failed", credential_id=secret["credential_id"],
                     domain=secret["domain"],
                     user_email=(payload or {}).get("email"),
                     run_id=run_id, approval_id=approval_id,
                     approved_by=approved_by, outcome="error",
                     reason=type(exc).__name__)
        raise VaultError("Falha ao preencher a credencial no navegador.") from None
    finally:
        secret["password"] = ""
    await _audit(mongo_db, "filled", credential_id=secret["credential_id"],
                 domain=secret["domain"],
                 user_email=(payload or {}).get("email"),
                 run_id=run_id, approval_id=approval_id,
                 approved_by=approved_by)
    return True


class VaultCredentialFiller:
    """Adapter para a interface CredentialVault de mi_cloud.py.

    Construído pelo executor depois da confirmação do usuário, com a
    aprovação registrada (approval_id e/ou approved_by) e o run_id.
    """

    def __init__(self, mongo_db, *, approval_id: Optional[str] = None,
                 approved_by: Optional[str] = None,
                 run_id: Optional[str] = None,
                 company_id: Optional[str] = None,
                 credential_id: Optional[str] = None,
                 task_text: Optional[str] = None):
        self.mongo_db = mongo_db
        self.approval_id = approval_id
        self.approved_by = approved_by
        self.run_id = run_id
        self.company_id = company_id
        self.credential_id = credential_id
        self.task_text = task_text

    async def fill(self, *, user_email: str, domain: str, driver: Any,
                   credential_id: Optional[str] = None,
                   task_text: Optional[str] = None) -> bool:
        payload = {"email": user_email, "company_id": self.company_id}
        try:
            return await fill_credential(
                self.mongo_db, payload, domain=domain, driver=driver,
                approval_id=self.approval_id, approved_by=self.approved_by,
                run_id=self.run_id,
                credential_id=credential_id or self.credential_id,
                task_text=task_text if task_text is not None else self.task_text)
        except VaultError:
            return False


class _DisabledVault:
    """Mesmo comportamento do NoVault de mi_cloud.py (cofre desligado)."""

    async def fill(self, *, user_email: str, domain: str, driver: Any,
                   credential_id: Optional[str] = None,
                   task_text: Optional[str] = None) -> bool:
        return False


def get_vault(mongo_db, **approval_kwargs):
    """Filler real se MI_VAULT_KEY existir; senão, equivalente ao NoVault."""
    if not vault_enabled():
        return _DisabledVault()
    return VaultCredentialFiller(mongo_db, **approval_kwargs)


# ---------------------------------------------------------------------------
# Rotas (dono autenticado; senha só entra, nunca sai)
# ---------------------------------------------------------------------------

def setup_mi_vault_routes(api_router, mongo_db, require_admin):
    from fastapi import APIRouter, Depends, HTTPException

    router = APIRouter(prefix="/mi-vault", tags=["mi-vault"])

    def _http(exc: Exception) -> HTTPException:
        if isinstance(exc, VaultDisabled):
            return HTTPException(status_code=503, detail=str(exc))
        if isinstance(exc, VaultAccessDenied):
            return HTTPException(status_code=403, detail=str(exc))
        return HTTPException(status_code=400, detail=str(exc))

    def _rate_limit(payload: dict) -> None:
        # Mesmo padrão de security.hit usado no login: escrita no cofre é
        # operação sensível; 30/min por usuário basta para a tela.
        try:
            import security
        except Exception:  # ambiente de teste sem a camada de segurança
            return
        if security.hit(f"mi-vault:{(payload or {}).get('email') or '?'}", 30, 60):
            raise HTTPException(
                status_code=429,
                detail="Muitas operações no cofre. Aguarde um minuto.")

    @router.get("/status")
    async def status(_: dict = Depends(require_admin)):
        # Sempre 200: a tela mostra o estado desligado e o que configurar.
        return vault_status()

    @router.post("/credentials")
    async def create(body: dict, payload: dict = Depends(require_admin)):
        _rate_limit(payload)
        try:
            created = await create_credential(
                mongo_db, payload, domain=body.get("domain") or "",
                url=body.get("url") or None,
                username=body.get("username") or "",
                password=body.get("password") or "",
                label=body.get("label") or body.get("name") or "",
                scope=body.get("scope") or "user")
        except (VaultError, ValueError) as exc:
            raise _http(exc)
        return {"ok": True, "credential": created}

    @router.patch("/credentials/{credential_id}")
    async def update(credential_id: str, body: dict,
                     payload: dict = Depends(require_admin)):
        _rate_limit(payload)
        try:
            updated = await update_credential(
                mongo_db, payload, credential_id,
                label=body.get("label"), name=body.get("name"),
                url=body.get("url"), domain=body.get("domain"),
                username=body.get("username"),
                password=body.get("password"))
        except (VaultError, ValueError) as exc:
            raise _http(exc)
        if updated is None:
            raise HTTPException(status_code=404, detail="Credencial não encontrada.")
        return {"ok": True, "credential": updated}

    @router.get("/credentials")
    async def list_all(payload: dict = Depends(require_admin)):
        try:
            return {"credentials": await list_credentials(mongo_db, payload)}
        except (VaultError, ValueError) as exc:
            raise _http(exc)

    @router.post("/credentials/{credential_id}/revoke")
    async def revoke(credential_id: str, payload: dict = Depends(require_admin)):
        _rate_limit(payload)
        try:
            revoked = await revoke_credential(mongo_db, payload, credential_id)
        except (VaultError, ValueError) as exc:
            raise _http(exc)
        if not revoked:
            raise HTTPException(status_code=404, detail="Credencial não encontrada.")
        return {"ok": True, "revoked": True}

    @router.delete("/credentials/{credential_id}")
    async def delete(credential_id: str, payload: dict = Depends(require_admin)):
        return await revoke(credential_id, payload)

    api_router.include_router(router)
    return router
