"""Cofre de credenciais da MI (AES-256-GCM, chave fora do banco).

Envelope (documentado, versão 1) — um documento por credencial na coleção
``mi_vault_credentials``::

    {
      "id": "<uuid>", "domain": "portal.exemplo.com",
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


def vault_status() -> Dict[str, Any]:
    try:
        load_vault_key()
        return {"enabled": True, "alg": "AES-256-GCM",
                "message": "Cofre ativo (chave fora do banco)."}
    except VaultDisabled as exc:
        return {"enabled": False, "alg": "AES-256-GCM", "message": str(exc)}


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


def _public(doc: dict) -> Dict[str, Any]:
    """Visão do dono: metadados e username; NUNCA senha/envelope."""
    return {
        "id": doc.get("id"), "domain": doc.get("domain"),
        "label": doc.get("label") or "", "username": doc.get("username") or "",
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
# CRUD do dono
# ---------------------------------------------------------------------------

async def create_credential(mongo_db, payload: dict, *, domain: str,
                            username: str, password: str, label: str = "",
                            scope: str = "user") -> Dict[str, Any]:
    key = load_vault_key()  # VaultDisabled se o cofre estiver desligado
    email = (payload or {}).get("email") or ""
    if not email:
        raise ValueError("Usuário não identificado.")
    scope = "company" if str(scope).lower() in ("company", "empresa") else "user"
    company_id = company_id_of(payload)
    if scope == "company" and not company_id:
        raise ValueError("Credencial de empresa exige empresa no cadastro do usuário.")
    domain = normalize_domain(domain)
    username = str(username or "").strip()
    password = str(password or "")
    if not username or len(username) > 256:
        raise ValueError("Informe o usuário/login da credencial (máx. 256 caracteres).")
    if not password or len(password) > 1024:
        raise ValueError("Informe a senha da credencial (máx. 1024 caracteres).")
    credential_id = str(uuid.uuid4())
    now = _now_iso()
    doc = {
        "id": credential_id, "domain": domain, "scope": scope,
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
    load_vault_key()
    rows = await mongo_db[CREDENTIALS_COLLECTION].find(
        _owned_query(payload), {"_id": 0}).sort("created_at", -1).to_list(200)
    return [_public(row) for row in rows]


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
                           run_id: Optional[str] = None) -> Dict[str, str]:
    """Decifra a credencial ativa do dono para o domínio.

    SOMENTE para o executor preencher o login dentro do navegador. O
    retorno nunca deve ir para o modelo, log, prompt ou resposta ao
    usuário. Sem aprovação registrada: VaultAccessDenied + auditoria.
    """
    email = (payload or {}).get("email") or ""
    company_id = company_id_of(payload)
    try:
        key = load_vault_key()
        requested = normalize_domain(domain)
        decided_by = await _check_approval(
            mongo_db, approval_id=approval_id, approved_by=approved_by,
            run_id=run_id)
        rows = await mongo_db[CREDENTIALS_COLLECTION].find(
            {**_owned_query(payload), "status": "active"}, {"_id": 0}
        ).sort("created_at", -1).to_list(200)
        doc = next((r for r in rows
                    if _domain_matches(r.get("domain") or "", requested)), None)
        if not doc:
            raise VaultAccessDenied(
                f"Sem credencial ativa no cofre para {requested}.")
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
    return {"credential_id": doc["id"], "domain": doc["domain"],
            "username": secret["username"], "password": secret["password"]}


async def fill_credential(mongo_db, payload: dict, *, domain: str, driver: Any,
                          approval_id: Optional[str] = None,
                          approved_by: Optional[str] = None,
                          run_id: Optional[str] = None,
                          username_selector: Optional[str] = None,
                          password_selector: Optional[str] = None) -> bool:
    """Preenche o login dentro do executor; o segredo não sai daqui.

    Driver suportado: ``fill_credential(username, password)`` ou, com
    seletores, ``fill(selector, value)`` (sync ou async). Erros do driver
    viram VaultError genérico (a mensagem original pode conter o valor
    digitado e nunca é propagada/logada).
    """
    import inspect
    secret = await get_for_executor(
        mongo_db, payload, domain=domain, approval_id=approval_id,
        approved_by=approved_by, run_id=run_id)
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
                 company_id: Optional[str] = None):
        self.mongo_db = mongo_db
        self.approval_id = approval_id
        self.approved_by = approved_by
        self.run_id = run_id
        self.company_id = company_id

    async def fill(self, *, user_email: str, domain: str, driver: Any) -> bool:
        payload = {"email": user_email, "company_id": self.company_id}
        try:
            return await fill_credential(
                self.mongo_db, payload, domain=domain, driver=driver,
                approval_id=self.approval_id, approved_by=self.approved_by,
                run_id=self.run_id)
        except VaultError:
            return False


class _DisabledVault:
    """Mesmo comportamento do NoVault de mi_cloud.py (cofre desligado)."""

    async def fill(self, *, user_email: str, domain: str, driver: Any) -> bool:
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

    @router.get("/status")
    async def status(_: dict = Depends(require_admin)):
        return vault_status()

    @router.post("/credentials")
    async def create(body: dict, payload: dict = Depends(require_admin)):
        try:
            created = await create_credential(
                mongo_db, payload, domain=body.get("domain") or "",
                username=body.get("username") or "",
                password=body.get("password") or "",
                label=body.get("label") or "", scope=body.get("scope") or "user")
        except (VaultError, ValueError) as exc:
            raise _http(exc)
        return {"ok": True, "credential": created}

    @router.get("/credentials")
    async def list_all(payload: dict = Depends(require_admin)):
        try:
            return {"credentials": await list_credentials(mongo_db, payload)}
        except (VaultError, ValueError) as exc:
            raise _http(exc)

    @router.post("/credentials/{credential_id}/revoke")
    async def revoke(credential_id: str, payload: dict = Depends(require_admin)):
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
