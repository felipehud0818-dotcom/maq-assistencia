"""Web Push / PWA notifications for MI (backend completo).

Configuração SOMENTE por ambiente (nenhum segredo no repo):

- ``MI_VAPID_PUBLIC_KEY``   chave pública VAPID (base64url, 65 bytes)
- ``MI_VAPID_PRIVATE_KEY``  chave privada VAPID (base64url, 32 bytes)
- ``MI_VAPID_SUBJECT``      ``mailto:voce@empresa.com.br`` (ou https://)

Gerar um par novo (uma vez, guardar no env do backend/Railway e
reiniciar o backend)::

    python -m mi_notifications generate-vapid

Sem as chaves o push degrada com status claro em
``GET /api/mi-notifications/status`` e toda notificação continua
chegando como mensagem no chat da MI (fallback sempre). Não há infra
de e-mail no projeto, então e-mail não é usado.

O envio implementa RFC 8291 (aes128gcm) + VAPID (RFC 8292) com a
biblioteca ``cryptography`` (já fixada em requirements.txt) e httpx.
Inscrições mortas (404/410 do push service) são apagadas.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

COLLECTION = "mi_push_subscriptions"
MAX_FAILURES = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64url_decode(value: str) -> bytes:
    text = str(value or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def vapid_config(env: Optional[dict] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env
    public = (env.get("MI_VAPID_PUBLIC_KEY") or "").strip()
    private = (env.get("MI_VAPID_PRIVATE_KEY") or "").strip()
    subject = (env.get("MI_VAPID_SUBJECT") or "").strip()
    problems = []
    if not public:
        problems.append("MI_VAPID_PUBLIC_KEY não definida")
    if not private:
        problems.append("MI_VAPID_PRIVATE_KEY não definida")
    if not subject:
        problems.append("MI_VAPID_SUBJECT não definida (ex.: mailto:...)")
    if public:
        try:
            if len(_b64url_decode(public)) != 65:
                problems.append("MI_VAPID_PUBLIC_KEY inválida (esperado ponto P-256 de 65 bytes em base64url)")
        except Exception:
            problems.append("MI_VAPID_PUBLIC_KEY não é base64url válido")
    if private:
        try:
            if len(_b64url_decode(private)) != 32:
                problems.append("MI_VAPID_PRIVATE_KEY inválida (esperado escalar P-256 de 32 bytes em base64url)")
        except Exception:
            problems.append("MI_VAPID_PRIVATE_KEY não é base64url válido")
    if subject and not (subject.startswith("mailto:")
                        or subject.startswith("https://")):
        problems.append("MI_VAPID_SUBJECT deve começar com mailto: ou https://")
    try:
        import cryptography  # noqa: F401
        sender_available = True
    except Exception:
        sender_available = False
        problems.append("biblioteca cryptography ausente no backend")
    return {
        "configured": not problems,
        "public_key": public or None,
        "subject_configured": bool(subject),
        "sender_available": sender_available,
        "problems": problems,
        "chat_fallback": True,
        "email": "unavailable_no_infra",
    }


def generate_vapid_keys() -> Dict[str, str]:
    """Novo par VAPID. A privada vai SÓ para o env do backend."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    key = ec.generate_private_key(ec.SECP256R1())
    public_raw = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    private_raw = key.private_numbers().private_value.to_bytes(32, "big")
    return {"public_key": _b64url_encode(public_raw),
            "private_key": _b64url_encode(private_raw)}


def build_payload(*, title: str, body: str, url: str = "/mi",
                  tag: Optional[str] = None,
                  data: Optional[dict] = None,
                  actions: Optional[List[dict]] = None) -> Dict[str, Any]:
    """Payload que o service worker da tela recebe no evento push."""
    return {
        "title": str(title or "MI — Mastermaq")[:120],
        "body": str(body or "")[:500],
        "icon": "/icon-192.png",
        "badge": "/icon-192.png",
        "tag": tag or "mi-aviso",
        "url": url or "/mi",
        "data": {**(data or {}), "url": url or "/mi"},
        "actions": [{"action": str(a.get("id") or a.get("action") or ""),
                     "title": str(a.get("label") or a.get("title") or "")[:40]}
                    for a in (actions or [])[:2]
                    if a.get("id") or a.get("action")],
    }


def validate_subscription(body: dict) -> Dict[str, Any]:
    """Normaliza PushSubscription do navegador; ValueError se inválida."""
    sub = body.get("subscription") if isinstance(body, dict) else None
    if not isinstance(sub, dict):
        sub = body if isinstance(body, dict) else {}
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    parsed = urlparse(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Inscrição push inválida: endpoint https obrigatório.")
    try:
        if len(_b64url_decode(p256dh)) != 65:
            raise ValueError("keys.p256dh inválida.")
        if len(_b64url_decode(auth)) < 16:
            raise ValueError("keys.auth inválida.")
    except ValueError:
        raise
    except Exception:
        raise ValueError("Inscrição push inválida: chaves não são base64url.")
    return {"endpoint": endpoint,
            "keys": {"p256dh": p256dh, "auth": auth},
            "expiration_time": sub.get("expirationTime")}


def _endpoint_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode()).hexdigest()[:32]


class InMemoryPushStore:
    def __init__(self):
        self.items: Dict[str, dict] = {}

    async def upsert(self, doc: dict) -> dict:
        self.items[doc["id"]] = copy.deepcopy(doc)
        return copy.deepcopy(doc)

    async def list_for_user(self, user_email: str) -> List[dict]:
        return copy.deepcopy([d for d in self.items.values()
                              if d.get("user_email") == user_email])

    async def delete(self, sub_id: str) -> bool:
        return self.items.pop(sub_id, None) is not None

    async def update(self, sub_id: str, fields: dict) -> Optional[dict]:
        doc = self.items.get(sub_id)
        if doc:
            doc.update(copy.deepcopy(fields))
        return copy.deepcopy(doc) if doc else None

    async def count_for_user(self, user_email: str) -> int:
        return len(await self.list_for_user(user_email))


class MongoPushStore:
    def __init__(self, mongo_db):
        self.col = mongo_db[COLLECTION]

    async def upsert(self, doc: dict) -> dict:
        await self.col.update_one({"id": doc["id"]}, {"$set": doc},
                                  upsert=True)
        return doc

    async def list_for_user(self, user_email: str) -> List[dict]:
        return await self.col.find({"user_email": user_email},
                                   {"_id": 0}).to_list(50)

    async def delete(self, sub_id: str) -> bool:
        res = await self.col.delete_one({"id": sub_id})
        return bool(getattr(res, "deleted_count", 0))

    async def update(self, sub_id: str, fields: dict) -> Optional[dict]:
        await self.col.update_one({"id": sub_id}, {"$set": fields})
        return await self.col.find_one({"id": sub_id}, {"_id": 0})

    async def count_for_user(self, user_email: str) -> int:
        return await self.col.count_documents({"user_email": user_email})


# ---------------------------------------------------------------------------
# RFC 8291 encryption + RFC 8292 VAPID (cryptography)
# ---------------------------------------------------------------------------

def encrypt_payload(subscription: dict, payload: bytes) -> bytes:
    """aes128gcm body for one subscription (testable round-trip)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    ua_public_raw = _b64url_decode(subscription["keys"]["p256dh"])
    auth_secret = _b64url_decode(subscription["keys"]["auth"])
    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), ua_public_raw)
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    server_public_raw = ephemeral.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    shared = ephemeral.exchange(ec.ECDH(), ua_public)
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth_secret,
               info=b"WebPush: info\x00" + ua_public_raw
               + server_public_raw).derive(shared)
    salt = os.urandom(16)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt,
               info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt,
                 info=b"Content-Encoding: nonce\x00").derive(ikm)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    record_size = (4096).to_bytes(4, "big")
    return salt + record_size + bytes([len(server_public_raw)]) \
        + server_public_raw + ciphertext


def vapid_authorization(endpoint: str, *, public_key: str,
                        private_key: str, subject: str) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    parsed = urlparse(endpoint)
    audience = f"{parsed.scheme}://{parsed.netloc}"
    header = _b64url_encode(json.dumps(
        {"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = _b64url_encode(json.dumps(
        {"aud": audience, "exp": int(time.time()) + 12 * 3600,
         "sub": subject}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    scalar = int.from_bytes(_b64url_decode(private_key), "big")
    key = ec.derive_private_key(scalar, ec.SECP256R1())
    der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    signature = _b64url_encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={header}.{claims}.{signature}, k={public_key}"


async def _native_sender(subscription: dict, payload: Dict[str, Any],
                         config: Dict[str, Any]) -> int:
    """POST one encrypted push; returns the HTTP status code."""
    import httpx
    env = os.environ
    body = encrypt_payload(
        subscription, json.dumps(payload, ensure_ascii=False).encode())
    headers = {
        "Authorization": vapid_authorization(
            subscription["endpoint"],
            public_key=config["public_key"],
            private_key=(env.get("MI_VAPID_PRIVATE_KEY") or "").strip(),
            subject=(env.get("MI_VAPID_SUBJECT") or "").strip()),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": "86400",
        "Urgency": "normal",
    }
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(subscription["endpoint"],
                                     content=body, headers=headers)
    return response.status_code


class PushService:
    """sender(subscription, payload, config) -> HTTP status (injetável)."""

    def __init__(self, store, *, sender: Optional[Callable] = None,
                 env: Optional[dict] = None):
        self.store = store
        self.sender = sender or _native_sender
        self.env = env

    def status(self) -> Dict[str, Any]:
        return vapid_config(self.env)

    async def subscribe(self, user_email: str, body: dict,
                        user_agent: str = "") -> Dict[str, Any]:
        sub = validate_subscription(body)
        doc = {
            "id": _endpoint_id(sub["endpoint"]),
            "user_email": user_email,
            "endpoint": sub["endpoint"],
            "keys": sub["keys"],
            "expiration_time": sub.get("expiration_time"),
            "user_agent": str(user_agent or "")[:300],
            "failures": 0,
            "created_at": _now(),
            "updated_at": _now(),
        }
        await self.store.upsert(doc)
        return {"ok": True, "id": doc["id"],
                "push_configured": self.status()["configured"]}

    async def unsubscribe(self, user_email: str,
                          endpoint: str = "",
                          sub_id: str = "") -> Dict[str, Any]:
        target = sub_id or (_endpoint_id(endpoint) if endpoint else "")
        removed = False
        for doc in await self.store.list_for_user(user_email):
            if doc["id"] == target:
                removed = await self.store.delete(doc["id"])
        return {"ok": True, "removed": removed}

    async def send_to_user(self, user_email: str,
                           payload: Dict[str, Any]) -> Dict[str, Any]:
        config = self.status()
        subs = await self.store.list_for_user(user_email)
        if not config["configured"]:
            return {"sent": 0, "failed": 0, "removed": 0,
                    "skipped": "vapid_nao_configurado",
                    "problems": config["problems"],
                    "subscriptions": len(subs),
                    "chat_fallback": True}
        sent = failed = removed = 0
        for doc in subs:
            subscription = {"endpoint": doc["endpoint"],
                            "keys": doc["keys"]}
            try:
                status = await self.sender(subscription, payload, config)
            except Exception as exc:  # rede/push service fora do ar
                logger.warning("[MI push] envio falhou: %s", exc)
                status = 0
            if 200 <= int(status or 0) < 300:
                sent += 1
                await self.store.update(doc["id"], {
                    "failures": 0, "last_sent_at": _now(),
                    "updated_at": _now()})
            elif int(status or 0) in (404, 410):
                # Inscrição morta (app desinstalado/permissão revogada).
                if await self.store.delete(doc["id"]):
                    removed += 1
            else:
                failed += 1
                failures = int(doc.get("failures") or 0) + 1
                if failures >= MAX_FAILURES:
                    if await self.store.delete(doc["id"]):
                        removed += 1
                else:
                    await self.store.update(doc["id"], {
                        "failures": failures, "updated_at": _now()})
        return {"sent": sent, "failed": failed, "removed": removed,
                "skipped": None, "subscriptions": len(subs),
                "chat_fallback": True}


async def deliver_chat_message(mongo_db, user_email: str, content: str,
                               *, suggested_actions: Optional[list] = None,
                               alert_id: Optional[str] = None,
                               title: str = "Avisos da MI") -> Dict[str, Any]:
    """Fallback sempre: aviso vira mensagem na conversa de avisos."""
    convs, msgs = mongo_db["mi_conversations"], mongo_db["mi_messages"]
    conv = await convs.find_one(
        {"user_email": user_email, "kind": "proactive"},
        {"_id": 0}, sort=[("updated_at", -1)])
    now = _now()
    if not conv:
        conv = {"id": str(uuid.uuid4()), "user_email": user_email,
                "title": title, "kind": "proactive",
                "created_at": now, "updated_at": now}
        await convs.insert_one(dict(conv))
    message = {
        "id": str(uuid.uuid4()), "conversation_id": conv["id"],
        "role": "assistant", "content": content,
        "actions": [], "suggested_actions": suggested_actions or [],
        "proactive_alert_id": alert_id, "created_at": now,
    }
    await msgs.insert_one(dict(message))
    await convs.update_one({"id": conv["id"]},
                           {"$set": {"updated_at": now}})
    return {"conversation_id": conv["id"], "message_id": message["id"]}


async def notify_user(mongo_db, user_email: str, *, title: str, body: str,
                      chat_content: Optional[str] = None,
                      url: str = "/mi", tag: Optional[str] = None,
                      suggested_actions: Optional[list] = None,
                      alert_id: Optional[str] = None,
                      severity: Optional[str] = None,
                      push_service: Optional[PushService] = None
                      ) -> Dict[str, Any]:
    """Chat sempre + aviso fixado + push quando configurado.

    Nunca levanta exceção: o aviso também entra no bloco fixado no topo
    do chat (mi_notices), para não se perder no meio da conversa.
    """
    chat = await deliver_chat_message(
        mongo_db, user_email, chat_content or f"**{title}**\n\n{body}",
        suggested_actions=suggested_actions, alert_id=alert_id)
    import mi_notices
    notice = await mi_notices.record_notice(
        mongo_db, user_email, title=title, body=body,
        chat_content=chat_content or f"**{title}**\n\n{body}",
        suggested_actions=suggested_actions, alert_id=alert_id,
        tag=tag, severity=severity,
        conversation_id=chat["conversation_id"],
        message_id=chat["message_id"])
    service = push_service or PushService(MongoPushStore(mongo_db))
    try:
        push = await service.send_to_user(user_email, build_payload(
            title=title, body=body, url=url, tag=tag,
            data={"alert_id": alert_id,
                  "conversation_id": chat["conversation_id"]},
            actions=suggested_actions))
    except Exception as exc:
        logger.warning("[MI push] notify falhou: %s", exc)
        push = {"sent": 0, "skipped": "erro_envio", "chat_fallback": True}
    return {"chat": chat, "push": push,
            "notice_id": (notice or {}).get("id")}


# ---------------------------------------------------------------------------
# Routes (contrato para a tela — ver MI_INTELIGENCIA_PROATIVIDADE.md)
# ---------------------------------------------------------------------------

def setup_mi_notification_routes(api_router, mongo_db, require_admin):
    from fastapi import Depends, HTTPException, Request

    def service() -> PushService:
        return PushService(MongoPushStore(mongo_db))

    async def status(payload: dict = Depends(require_admin)):
        cfg = vapid_config()
        return {**cfg,
                "subscriptions": await MongoPushStore(mongo_db)
                .count_for_user(payload["email"]),
                "subscribe_endpoint": "/api/mi-notifications/subscribe",
                "hint": None if cfg["configured"] else
                "Defina MI_VAPID_PUBLIC_KEY, MI_VAPID_PRIVATE_KEY e "
                "MI_VAPID_SUBJECT no env do backend e reinicie. Gere "
                "com: python -m mi_notifications generate-vapid. "
                "Enquanto isso os avisos chegam no chat da MI."}

    async def subscribe(body: dict, request: Request,
                        payload: dict = Depends(require_admin)):
        try:
            return await service().subscribe(
                payload["email"], body,
                user_agent=request.headers.get("user-agent") or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    async def unsubscribe(body: dict,
                          payload: dict = Depends(require_admin)):
        return await service().unsubscribe(
            payload["email"], endpoint=str(body.get("endpoint") or ""),
            sub_id=str(body.get("id") or ""))

    async def test_push(payload: dict = Depends(require_admin)):
        result = await notify_user(
            mongo_db, payload["email"],
            title="MI — teste de notificação",
            body="Push e chat funcionando. Você receberá os avisos "
                 "importantes por aqui.",
            tag="mi-teste")
        return {"ok": True, **result}

    for prefix in ("/mi-notifications", "/mi/notifications"):
        api_router.get(f"{prefix}/status")(status)
        api_router.post(f"{prefix}/subscribe")(subscribe)
        api_router.post(f"{prefix}/unsubscribe")(unsubscribe)
        api_router.delete(f"{prefix}/subscribe")(unsubscribe)
        api_router.post(f"{prefix}/test")(test_push)


if __name__ == "__main__":  # pragma: no cover - CLI do Felipe
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "generate-vapid":
        keys = generate_vapid_keys()
        print("# Cole no env do backend (Railway) e reinicie o backend.")
        print("# A chave privada é segredo: nunca commite no repo.")
        print(f"MI_VAPID_PUBLIC_KEY={keys['public_key']}")
        print(f"MI_VAPID_PRIVATE_KEY={keys['private_key']}")
        print("MI_VAPID_SUBJECT=mailto:seu-email@empresa.com.br")
    else:
        print("Uso: python -m mi_notifications generate-vapid")
