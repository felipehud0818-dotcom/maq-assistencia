"""Avisos da MI fixados no topo do chat.

Todo aviso espontâneo da MI (proatividade Telecontrol/roteiro, WhatsApp
Web, agendamentos e demais ``notify_user``) vira um documento em
``mi_notices`` por usuário, além da mensagem na conversa "Avisos da MI"
e do push. A tela lê ``GET /api/mi/notices`` e mostra o bloco fixado
acima do histórico; dispensar/concluir tira do bloco e marcar como
lido zera o contador, tudo persistido por usuário.

Avisos anteriores a esta coleção continuam aparecendo: alertas de
``mi_proactivity_alerts`` ainda ativos e mensagens recentes da conversa
proativa sem alerta vinculado (ex.: avisos antigos do WhatsApp) entram
na listagem como legado, e o primeiro lido/dispensar materializa o
estado em ``mi_notices`` (ou no próprio alerta), sobrevivendo a
recarregar a tela.
"""
from __future__ import annotations

import copy
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

COLLECTION = "mi_notices"
PREFS_COLLECTION = "mi_user_prefs"
ALERTS_COLLECTION = "mi_proactivity_alerts"
ACTIVE_STATUSES = ("new", "read")
LEGACY_MESSAGE_DAYS = 14
LEGACY_MESSAGE_LIMIT = 30
LIST_LIMIT = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return str(value or "")


def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(
            tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(
        tzinfo=timezone.utc)


def _email(value: Any) -> str:
    return str(value or "").strip().lower()


def normalize_notice(doc: dict, *, source: str = "notice") -> Dict[str, Any]:
    status = str(doc.get("status") or "new")
    if status not in ("new", "read", "dismissed", "done"):
        status = "new"
    content = doc.get("content") or doc.get("chat_content") or ""
    if not content:
        lines = []
        if doc.get("title"):
            lines.append(f"**{doc['title']}**")
        if doc.get("body"):
            lines.append(str(doc["body"]))
        if doc.get("recommendation"):
            lines.append(f"**Recomendação:** {doc['recommendation']}")
        content = "\n\n".join(lines)
    return {
        "id": str(doc.get("id") or ""),
        "title": doc.get("title") or "Aviso da MI",
        "body": doc.get("body") or "",
        "content": content,
        "recommendation": doc.get("recommendation"),
        "suggested_actions": doc.get("suggested_actions") or [],
        "severity": doc.get("severity") or "media",
        "type": doc.get("type") or doc.get("tag") or source,
        "tag": doc.get("tag"),
        "status": status,
        "unread": status == "new",
        "created_at": _iso(doc.get("created_at")),
        "alert_id": doc.get("alert_id") or (
            doc.get("id") if source == "alert" else None),
        "conversation_id": doc.get("conversation_id"),
        "message_id": doc.get("message_id") or doc.get("source_message_id"),
        "source": source,
    }


async def record_notice(mongo_db, user_email: str, *, title: str,
                        body: str = "",
                        chat_content: Optional[str] = None,
                        suggested_actions: Optional[list] = None,
                        alert_id: Optional[str] = None,
                        tag: Optional[str] = None,
                        severity: Optional[str] = None,
                        conversation_id: Optional[str] = None,
                        message_id: Optional[str] = None) -> Optional[dict]:
    """Registra o aviso fixado do usuário (idempotente por alerta/mensagem).

    Nunca levanta: aviso fixado é reforço do chat/push, não pode
    derrubar a entrega principal.
    """
    email = _email(user_email)
    if not email:
        return None
    col = mongo_db[COLLECTION]
    try:
        for key, value in (("alert_id", alert_id),
                           ("message_id", message_id)):
            if value:
                found = await col.find_one(
                    {"user_email": email, key: value}, {"_id": 0})
                if found:
                    return found
        doc = {
            "id": str(uuid.uuid4()),
            "user_email": email,
            "title": title,
            "body": body or "",
            "content": chat_content or f"**{title}**\n\n{body}".strip(),
            "suggested_actions": suggested_actions or [],
            "severity": severity or "media",
            "tag": tag,
            "alert_id": alert_id,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "status": "new",
            "created_at": _now().isoformat(),
            "updated_at": _now().isoformat(),
        }
        await col.insert_one(copy.deepcopy(doc))
        return doc
    except Exception as exc:  # pragma: no cover - reforço, não caminho crítico
        logger.warning("[MI avisos] não registrou aviso fixado: %s", exc)
        return None


async def _notice_docs(mongo_db, email: str) -> List[dict]:
    try:
        return await mongo_db[COLLECTION].find(
            {"user_email": email}, {"_id": 0}).sort(
            "created_at", -1).to_list(500)
    except Exception:
        return []


async def _legacy_alerts(mongo_db, email: str,
                         represented_alerts: set) -> List[dict]:
    try:
        rows = await mongo_db[ALERTS_COLLECTION].find(
            {"recipient": email}, {"_id": 0}).sort(
            "created_at", -1).to_list(200)
    except Exception:
        return []
    out = []
    for row in rows:
        if str(row.get("status") or "new") not in ACTIVE_STATUSES:
            continue
        if row.get("id") in represented_alerts:
            continue
        out.append(normalize_notice(row, source="alert"))
    return out


async def _legacy_messages(mongo_db, email: str,
                           represented_messages: set,
                           now: Optional[datetime] = None) -> List[dict]:
    """Mensagens recentes da conversa proativa sem aviso registrado.

    Cobre avisos antigos do WhatsApp/agendamentos, que só existiam como
    mensagem no chat. Janela curta para não ressuscitar histórico velho
    no bloco fixado.
    """
    now = now or _now()
    floor = now - timedelta(days=LEGACY_MESSAGE_DAYS)
    try:
        convs = await mongo_db["mi_conversations"].find(
            {"user_email": email, "kind": "proactive"},
            {"_id": 0}).to_list(20)
    except Exception:
        return []
    out = []
    for conv in convs:
        try:
            msgs = await mongo_db["mi_messages"].find(
                {"conversation_id": conv["id"], "role": "assistant"},
                {"_id": 0}).sort("created_at", -1).to_list(100)
        except Exception:
            continue
        for msg in msgs:
            if msg.get("proactive_alert_id"):
                continue  # alerta de proatividade entra pelo alerta
            if msg.get("id") in represented_messages:
                continue
            created = _parse_dt(msg.get("created_at"))
            if created and created < floor:
                continue
            doc = {
                "id": f"msg:{msg.get('id')}",
                "title": "Aviso da MI",
                "body": "",
                "content": msg.get("content") or "",
                "suggested_actions": msg.get("suggested_actions") or [],
                "severity": "media",
                "tag": "mi-aviso",
                "status": "new",
                "created_at": msg.get("created_at"),
                "conversation_id": conv["id"],
                "message_id": msg.get("id"),
            }
            out.append(normalize_notice(doc, source="message"))
    out.sort(key=lambda n: n["created_at"], reverse=True)
    return out[:LEGACY_MESSAGE_LIMIT]


async def list_notices(mongo_db, user_email: str, *,
                       limit: int = LIST_LIMIT,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    email = _email(user_email)
    docs = await _notice_docs(mongo_db, email)
    represented_alerts = {d.get("alert_id") for d in docs
                          if d.get("alert_id")}
    represented_messages = set()
    for doc in docs:
        for key in ("message_id", "source_message_id"):
            if doc.get(key):
                represented_messages.add(doc[key])
    notices = [normalize_notice(d) for d in docs
               if str(d.get("status") or "new") in ACTIVE_STATUSES]
    notices += await _legacy_alerts(mongo_db, email, represented_alerts)
    notices += await _legacy_messages(
        mongo_db, email, represented_messages, now=now)
    notices.sort(key=lambda n: n["created_at"], reverse=True)
    notices = notices[:max(1, int(limit or LIST_LIMIT))]
    return {
        "notices": notices,
        "total": len(notices),
        "unread_count": sum(1 for n in notices if n["unread"]),
        "collapsed": await get_collapsed(mongo_db, email),
    }


async def _materialize_message(mongo_db, email: str, message_id: str,
                               status: str) -> Optional[dict]:
    """Primeiro lido/dispensar de aviso legado grava o estado."""
    col = mongo_db[COLLECTION]
    existing = await col.find_one(
        {"user_email": email, "source_message_id": message_id},
        {"_id": 0})
    fields = {"status": status, "updated_at": _now().isoformat(),
              f"{status}_at": _now().isoformat()}
    if existing:
        await col.update_one({"id": existing["id"]}, {"$set": fields})
        return normalize_notice({**existing, **fields})
    msg = await mongo_db["mi_messages"].find_one(
        {"id": message_id}, {"_id": 0})
    if not msg:
        return None
    conv = await mongo_db["mi_conversations"].find_one(
        {"id": msg.get("conversation_id"), "user_email": email,
         "kind": "proactive"}, {"_id": 0})
    if not conv:
        return None
    doc = {
        "id": str(uuid.uuid4()),
        "user_email": email,
        "title": "Aviso da MI",
        "body": "",
        "content": msg.get("content") or "",
        "suggested_actions": msg.get("suggested_actions") or [],
        "severity": "media",
        "tag": "mi-aviso",
        "alert_id": msg.get("proactive_alert_id"),
        "conversation_id": conv["id"],
        "message_id": message_id,
        "source_message_id": message_id,
        "created_at": _iso(msg.get("created_at")) or _now().isoformat(),
        **fields,
    }
    await col.insert_one(copy.deepcopy(doc))
    return normalize_notice(doc)


async def set_notice_status(mongo_db, user_email: str, notice_id: str,
                            status: str) -> Optional[dict]:
    """read/dismissed/done por usuário; None se não é do usuário."""
    if status not in ("read", "dismissed", "done"):
        raise ValueError(f"status de aviso inválido: {status}")
    email = _email(user_email)
    notice_id = str(notice_id or "")
    if notice_id.startswith("msg:"):
        return await _materialize_message(
            mongo_db, email, notice_id[4:], status)
    col = mongo_db[COLLECTION]
    doc = await col.find_one(
        {"id": notice_id, "user_email": email}, {"_id": 0})
    fields = {"status": status, "updated_at": _now().isoformat(),
              f"{status}_at": _now().isoformat()}
    if doc:
        await col.update_one({"id": notice_id}, {"$set": fields})
        if doc.get("alert_id"):
            # Mantém o alerta de proatividade coerente com o bloco.
            try:
                await mongo_db[ALERTS_COLLECTION].update_one(
                    {"id": doc["alert_id"], "recipient": email},
                    {"$set": fields})
            except Exception:
                pass
        return normalize_notice({**doc, **fields})
    alert = await mongo_db[ALERTS_COLLECTION].find_one(
        {"id": notice_id, "recipient": email}, {"_id": 0})
    if alert:
        await mongo_db[ALERTS_COLLECTION].update_one(
            {"id": notice_id}, {"$set": fields})
        return normalize_notice({**alert, **fields}, source="alert")
    return None


async def mark_all_read(mongo_db, user_email: str) -> Dict[str, Any]:
    email = _email(user_email)
    listing = await list_notices(mongo_db, email, limit=200)
    changed = 0
    for notice in listing["notices"]:
        if notice["unread"]:
            if await set_notice_status(
                    mongo_db, email, notice["id"], "read"):
                changed += 1
    return {"ok": True, "marked_read": changed,
            **await list_notices(mongo_db, email)}


async def get_collapsed(mongo_db, user_email: str) -> bool:
    try:
        pref = await mongo_db[PREFS_COLLECTION].find_one(
            {"id": _email(user_email)}, {"_id": 0}) or {}
    except Exception:
        pref = {}
    return bool(pref.get("notices_collapsed"))


async def set_collapsed(mongo_db, user_email: str,
                        collapsed: bool) -> Dict[str, Any]:
    email = _email(user_email)
    await mongo_db[PREFS_COLLECTION].update_one(
        {"id": email},
        {"$set": {"id": email, "user_email": email,
                  "notices_collapsed": bool(collapsed),
                  "updated_at": _now().isoformat()}},
        upsert=True)
    return {"ok": True, "collapsed": bool(collapsed)}


def setup_mi_notice_routes(api_router, mongo_db, require_admin):
    from fastapi import Depends, HTTPException

    @api_router.get("/mi/notices")
    async def notices_list(payload: dict = Depends(require_admin)):
        return await list_notices(mongo_db, payload["email"])

    @api_router.post("/mi/notices/read-all")
    async def notices_read_all(payload: dict = Depends(require_admin)):
        return await mark_all_read(mongo_db, payload["email"])

    @api_router.put("/mi/notices/prefs")
    async def notices_prefs(body: dict,
                            payload: dict = Depends(require_admin)):
        return await set_collapsed(
            mongo_db, payload["email"],
            bool((body or {}).get("collapsed")))

    async def _set(notice_id: str, status: str, payload: dict):
        result = await set_notice_status(
            mongo_db, payload["email"], notice_id, status)
        if result is None:
            raise HTTPException(status_code=404,
                                detail="Aviso não encontrado")
        return {"ok": True, "notice": result,
                **await list_notices(mongo_db, payload["email"])}

    @api_router.post("/mi/notices/{notice_id}/read")
    async def notices_read(notice_id: str,
                           payload: dict = Depends(require_admin)):
        return await _set(notice_id, "read", payload)

    @api_router.post("/mi/notices/{notice_id}/dismiss")
    async def notices_dismiss(notice_id: str,
                              payload: dict = Depends(require_admin)):
        return await _set(notice_id, "dismissed", payload)

    @api_router.post("/mi/notices/{notice_id}/done")
    async def notices_done(notice_id: str,
                           payload: dict = Depends(require_admin)):
        return await _set(notice_id, "done", payload)
