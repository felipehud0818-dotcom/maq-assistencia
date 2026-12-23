"""Monitor do WhatsApp Web + atendimento automático de primeiro contato.

Fluxo autorizado pelo Felipe (22/12/2026), substituindo a WhatsApp API
oficial (desativada por padrão em ``whatsapp_module``):

- O agente Windows (2.5.0+) lê periodicamente a lista de conversas da
  sessão persistente do WhatsApp Web (sem fechar a janela) e reporta
  para ``POST /api/mi-local-agent/whatsapp/chats`` (auth do dispositivo).
- Conversa nova/não lida de número SEM histórico/OS anterior = primeiro
  contato: saudação automática "Olá! Como posso te ajudar" + formulário
  de ordem de serviço (link configurável ou perguntas estruturadas uma
  a uma), coleta validada, OS criada no Mastermaq, confirmação ao
  cliente e aviso ao usuário no chat + push (``mi_notifications``).
- Guardas: grupo nunca recebe resposta automática; saudação nunca
  duplica (checkpoint por conversa + dedupe por mensagem); horário de
  atendimento configurável (padrão 8h–19h America/Sao_Paulo); opt-out
  ("parar"); pausa do automático por empresa/usuário e por conversa
  (API + status); auditoria de tudo; dado inválido/ambíguo pergunta de
  novo e, persistindo, chama o usuário em vez de chutar.
- Envio automático SÓ neste fluxo (spec ``auto_approved`` gerado aqui);
  qualquer outro envio pelo WhatsApp Web continua com aprovação.
- Sessão desconectada/QR pendente ou PC offline: mensagens detectadas e
  envios ficam em fila (outbox + tarefa na fila do agente), o usuário é
  avisado uma vez e tudo retoma ao reconectar, sem perder nada.

Contrato para a tela: ``backend/MI_WHATSAPP_WEB_E_CELULAR.md``.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import mi_notifications
import mi_whatsapp as whatsapp

logger = logging.getLogger(__name__)

CONVERSATIONS = "mi_whatsapp_conversations"
OUTBOX = "mi_whatsapp_outbox"
AUDIT = "mi_whatsapp_audit"
STATE = "mi_whatsapp_state"
GREETING = "Olá! Como posso te ajudar?"

# Perguntas estruturadas do formulário de OS (uma a uma).
QUESTIONS = [
    ("customer_name", "Qual é o seu nome completo?"),
    ("address", "Qual é o endereço completo (rua/avenida e número)?"),
    ("neighborhood", "Qual é o bairro?"),
    ("city", "Qual é a cidade?"),
    ("cep", "Qual é o CEP? (só números, ex.: 30110000)"),
    ("product", "Qual é o produto/equipamento? (ex.: geladeira, "
                "ar-condicionado, lavadora)"),
    ("brand", "Qual é a marca do produto?"),
    ("model", "Qual é o modelo? (se não souber, responda 'não sei')"),
    ("reported_defect", "Qual é o defeito apresentado?"),
    ("warranty", "O produto está na garantia? Responda sim ou não."),
]
OPT_OUT_RE = re.compile(
    r"^\s*(parar|pare|sair|cancelar atendimento|nao quero|não quero)\s*[.!]?\s*$",
    re.IGNORECASE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Optional[datetime] = None) -> str:
    return (value or _now()).isoformat()


def _fold(text: Any) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(c for c in folded if not unicodedata.combining(c))


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def phone_key(value: Any) -> str:
    """Chave da conversa: DDD+número (sem 55), p/ casar com phone1 da OS."""
    digits = _digits(value)
    if digits.startswith("55") and len(digits) >= 12:
        digits = digits[2:]
    return digits[-11:] if len(digits) > 11 else digits


def default_config(env: Optional[dict] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env

    def _int(name, fallback):
        try:
            return int(env.get(name) or fallback)
        except (TypeError, ValueError):
            return fallback

    return {
        "enabled": str(env.get("MI_WHATSAPP_AUTO_ENABLED") or "true")
        .strip().lower() not in ("0", "false", "nao", "off"),
        "paused": False,
        "start_hour": min(23, max(0, _int("MI_WHATSAPP_START_HOUR", 8))),
        "end_hour": min(24, max(1, _int("MI_WHATSAPP_END_HOUR", 19))),
        "timezone": (env.get("MI_WHATSAPP_TIMEZONE")
                     or "America/Sao_Paulo").strip(),
        "form_url": (env.get("MI_WHATSAPP_OS_FORM_URL") or "").strip(),
        "greeting": (env.get("MI_WHATSAPP_GREETING") or GREETING).strip(),
        "group_auto_reply": False,
        "poll_seconds": max(20, _int("MI_WHATSAPP_POLL_SECONDS", 60)),
        "recipients": [r.strip().lower() for r in str(
            env.get("MI_WHATSAPP_NOTIFY_RECIPIENTS") or "").split(",")
            if r.strip()],
    }


async def load_config(mongo_db, env: Optional[dict] = None) -> Dict[str, Any]:
    config = default_config(env)
    try:
        saved = await mongo_db["mi_settings"].find_one(
            {"id": "whatsapp_auto"}, {"_id": 0}) or {}
    except Exception:
        saved = {}
    for key in config:
        if saved.get(key) is not None:
            config[key] = saved[key]
    return config


def in_window(config: dict, now: Optional[datetime] = None) -> bool:
    try:
        tz = ZoneInfo(config.get("timezone") or "America/Sao_Paulo")
    except Exception:
        tz = ZoneInfo("America/Sao_Paulo")
    local = (now or _now()).astimezone(tz)
    start, end = int(config.get("start_hour", 8)), int(config.get("end_hour", 19))
    minutes = local.hour * 60 + local.minute
    if start <= end:
        return start * 60 <= minutes < end * 60
    return minutes >= start * 60 or minutes < end * 60


def validate_answer(field: str, text: str) -> tuple:
    """(ok, valor normalizado, dica). Dado do cliente validado antes da OS."""
    value = str(text or "").strip()
    if field == "customer_name":
        if len(value) < 3 or not re.search(r"[A-Za-zÀ-ÿ]{2,}", value):
            return False, value, "preciso do nome completo"
        return True, value.title() if value.isupper() else value, ""
    if field == "cep":
        digits = _digits(value)
        if len(digits) != 8:
            return False, value, "o CEP precisa ter 8 números"
        return True, f"{digits[:5]}-{digits[5:]}", ""
    if field == "warranty":
        folded = _fold(value)
        if re.search(r"\b(sim|esta|está|garantia sim)\b", folded) or \
                folded in ("s", "yes"):
            return True, "sim", ""
        if re.search(r"\b(nao|não|fora|sem garantia)\b", folded) or \
                folded in ("n", "no"):
            return True, "não", ""
        return False, value, "responda sim ou não"
    if field == "model" and _fold(value) in ("nao sei", "não sei", "-"):
        return True, "", ""
    if len(value) < 2:
        return False, value, "resposta muito curta"
    return True, value, ""


def os_fields_from_answers(phone: str, answers: dict) -> Dict[str, Any]:
    address = str(answers.get("address") or "").strip()
    number = ""
    match = re.search(r"^(.*?)[,\s]+(\d+[A-Za-z]?)\s*$", address)
    if match and len(match.group(1)) >= 3:
        address, number = match.group(1).strip(" ,"), match.group(2)
    brand = str(answers.get("brand") or "").strip()
    warranty = answers.get("warranty") == "sim"
    brand_lc = brand.lower()
    if warranty and "hisense" in brand_lc:
        service_type = "Garantia Hisense"
    elif warranty and (brand_lc == "hq" or brand_lc.startswith("hq ")):
        service_type = "Garantia HQ"
    elif warranty and "franke" in brand_lc:
        service_type = "Garantia Franke"
    else:
        service_type = "Orçamento"
    digits = phone_key(phone)
    return {
        "customer_name": answers.get("customer_name") or "",
        "phone1": digits,
        "address": address, "number": number,
        "neighborhood": answers.get("neighborhood") or "",
        "city": answers.get("city") or "Belo Horizonte",
        "state": "MG", "cep": answers.get("cep") or "",
        "product": answers.get("product") or "",
        "brand": brand, "model": answers.get("model") or "",
        "reported_defect": answers.get("reported_defect") or "",
        "service_type": service_type,
        "status": "Aguardando Analise A.T",
        "observations": (
            "OS aberta automaticamente pelo atendimento de primeiro "
            "contato do WhatsApp Web. Garantia informada pelo cliente: "
            + ("sim" if warranty else "não") + "."),
    }


class WhatsAppMonitor:
    """Serviço do monitor; dependências injetáveis para teste offline."""

    def __init__(self, db, mongo_db, *, create_os: Optional[Callable] = None,
                 sender: Optional[Callable] = None,
                 notify: Optional[Callable] = None,
                 history_lookup: Optional[Callable] = None,
                 push_service=None, env: Optional[dict] = None):
        self.db = db
        self.mongo = mongo_db
        self._create_os = create_os
        self._sender = sender
        self._notify = notify
        self._history_lookup = history_lookup
        self.push_service = push_service
        self.env = env

    # -- infra ------------------------------------------------------------
    async def config(self) -> Dict[str, Any]:
        return await load_config(self.mongo, self.env)

    async def _audit(self, kind: str, **fields) -> None:
        try:
            await self.mongo[AUDIT].insert_one({
                "id": str(uuid.uuid4()), "kind": kind, "at": _iso(),
                **fields})
        except Exception:
            logger.warning("[MI WhatsApp] auditoria não gravada (%s)", kind)

    async def recipients(self, config: dict,
                         owner: str = "") -> List[str]:
        emails = [owner] if owner else []
        try:
            users = await self.mongo["users"].find(
                {"active": {"$ne": False}},
                {"_id": 0, "email": 1, "role": 1}).to_list(500)
        except Exception:
            users = []
        for user in users:
            email = str(user.get("email") or "").strip().lower()
            if email and user.get("role") == "admin":
                emails.append(email)
        emails += config.get("recipients") or []
        if not emails:
            fallback = (os.environ.get("APP_LOGIN_EMAIL") or "").strip().lower()
            if fallback:
                emails.append(fallback)
        return list(dict.fromkeys([e for e in emails if e]))

    async def notify_users(self, config: dict, owner: str, *,
                           title: str, body: str,
                           tag: str = "mi-whatsapp") -> Dict[str, Any]:
        results = {}
        for email in await self.recipients(config, owner):
            try:
                if self._notify is not None:
                    results[email] = await self._notify(
                        email, title=title, body=body, tag=tag)
                else:
                    results[email] = await mi_notifications.notify_user(
                        self.mongo, email, title=title, body=body,
                        url="/mi", tag=tag, push_service=self.push_service)
            except Exception as exc:
                logger.warning("[MI WhatsApp] aviso falhou: %s", exc)
                results[email] = {"error": str(exc)[:200]}
        return results

    async def _send_auto(self, owner: str, conv: dict, text: str,
                         kind: str) -> Dict[str, Any]:
        """Enfileira envio automático (outbox + tarefa WhatsApp Web).

        PC offline/QR pendente: a tarefa fica na fila do agente e o
        outbox registra; nada se perde e o usuário é avisado uma vez.
        """
        outbox = {
            "id": str(uuid.uuid4()), "phone": conv.get("phone") or "",
            "contact": conv.get("name") or "", "text": text,
            "kind": kind, "status": "queued", "attempts": 1,
            "conversation_key": conv.get("id"), "owner_email": owner,
            "created_at": _iso(), "updated_at": _iso(),
        }
        await self.mongo[OUTBOX].insert_one(dict(outbox))
        spec = {"action": "enviar", "contact": conv.get("name") or "",
                "phone": conv.get("phone") or "", "text": text,
                "auto_approved": True, "auto_kind": kind,
                "outbox_id": outbox["id"]}
        try:
            if self._sender is not None:
                sent = await self._sender(owner, spec)
            else:
                sent = await self._default_sender(owner, spec)
        except Exception as exc:
            logger.warning("[MI WhatsApp] envio não enfileirado: %s", exc)
            sent = {"task_id": None, "agent_online": False,
                    "error": str(exc)[:300]}
        await self.mongo[OUTBOX].update_one(
            {"id": outbox["id"]},
            {"$set": {"task_id": sent.get("task_id"),
                      "agent_online": bool(sent.get("agent_online")),
                      "error": sent.get("error"),
                      "updated_at": _iso()}})
        await self._audit("auto_send_queued", phone=conv.get("phone"),
                          send_kind=kind, outbox_id=outbox["id"],
                          task_id=sent.get("task_id"),
                          agent_online=bool(sent.get("agent_online")))
        already_queued = any(
            row.get("conversation_key") == conv.get("id")
            and row.get("id") != outbox["id"]
            for row in await self.mongo[OUTBOX].find(
                {"status": "queued"}, {"_id": 0}).to_list(100))
        if not sent.get("agent_online") and not already_queued:
            config = await self.config()
            await self.notify_users(
                config, owner,
                title="MI: WhatsApp Web aguardando o PC",
                body=(f"A mensagem automática para "
                      f"{conv.get('name') or conv.get('phone')} está na "
                      "fila: o PC/agente está offline ou o WhatsApp Web "
                      "aguarda QR. Ela sai sozinha ao reconectar."),
                tag="mi-whatsapp-fila")
        return {**outbox, **sent}

    async def _default_sender(self, owner: str, spec: dict) -> Dict[str, Any]:
        import mi_local_agent
        task_id = await mi_local_agent.queue_whatsapp_task(
            self.mongo, {"email": owner}, spec, auto=True)
        online = await mi_local_agent.mi_local_agent_device_online(
            self.mongo, {"email": owner})
        return {"task_id": task_id, "agent_online": online}

    async def _has_os_history(self, phone: str) -> Optional[dict]:
        if self._history_lookup is not None:
            return await self._history_lookup(phone)
        key = phone_key(phone)
        if len(key) < 8 or self.db is None:
            return None
        try:
            doc = await self.db.service_orders.find_one(
                {"phone1": {"$regex": key[-8:]}},
                {"_id": 0, "os_number": 1, "customer_name": 1, "phone1": 1})
            if doc and phone_key(doc.get("phone1"))[-8:] == key[-8:]:
                return doc
        except Exception:
            pass
        try:
            rows = await self.db.service_orders.find(
                {}, {"_id": 0, "os_number": 1, "customer_name": 1,
                     "phone1": 1}).to_list(1000)
        except Exception:
            return None
        for row in rows:
            if phone_key(row.get("phone1"))[-8:] == key[-8:]:
                return row
        return None

    async def _create_service_order(self, fields: dict,
                                    owner: str) -> Dict[str, Any]:
        if self._create_os is not None:
            result = await self._create_os(fields, {"email": owner})
        else:
            import mi_agent
            if mi_agent.CREATE_OS is None:
                raise RuntimeError(
                    "Criação de OS da MI não injetada pelo servidor.")
            result = await mi_agent.CREATE_OS(fields, {"email": owner})
        if isinstance(result, dict):
            return result
        return {"os_number": getattr(result, "os_number", None)}

    # -- conversas ----------------------------------------------------------
    async def _get_conv(self, key: str) -> Optional[dict]:
        return await self.mongo[CONVERSATIONS].find_one(
            {"id": key}, {"_id": 0})

    async def _save_conv(self, conv: dict) -> dict:
        conv["updated_at"] = _iso()
        existing = await self._get_conv(conv["id"])
        if existing:
            await self.mongo[CONVERSATIONS].update_one(
                {"id": conv["id"]}, {"$set": conv})
        else:
            conv.setdefault("created_at", _iso())
            await self.mongo[CONVERSATIONS].insert_one(dict(conv))
        return conv

    @staticmethod
    def _message_key(phone: str, message: dict) -> str:
        mid = str(message.get("id") or "").strip()
        if mid:
            return mid[:160]
        raw = f"{phone_key(phone)}|{_fold(message.get('text'))}"
        return "hash:" + hashlib.sha256(raw.encode()).hexdigest()[:24]

    async def handle_message(self, owner: str, chat: dict, message: dict,
                             *, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Uma mensagem recebida -> decisão do atendimento automático."""
        now = now or _now()
        config = await self.config()
        text = str(message.get("text") or "").strip()
        name = str(chat.get("name") or "").strip()
        phone = _digits(chat.get("phone") or "")
        result: Dict[str, Any] = {"action": "ignored", "phone": phone,
                                  "name": name}
        if not text or message.get("from_me"):
            return result
        if chat.get("is_group"):
            await self._audit("group_message", name=name,
                              preview=text[:200])
            await self.notify_users(
                config, owner, title="MI: mensagem em grupo do WhatsApp",
                body=f"Grupo “{name or 'sem nome'}”: {text[:180]}. "
                     "Não respondi automaticamente (grupo).",
                tag="mi-whatsapp-grupo")
            return {**result, "action": "group_notified"}
        if not phone or len(phone_key(phone)) < 10:
            # Contato salvo sem número visível: não dá para validar
            # primeiro contato; avisa o usuário, nunca chuta.
            await self._audit("unknown_phone", name=name,
                              preview=text[:200])
            await self.notify_users(
                config, owner, title="MI: mensagem no WhatsApp Web",
                body=f"{name or 'Contato'}: {text[:180]}. Sem número "
                     "visível na conversa, não respondi automaticamente.",
                tag="mi-whatsapp")
            return {**result, "action": "unknown_phone_notified"}

        key = phone_key(phone)
        conv = await self._get_conv(key) or {
            "id": key, "phone": phone, "name": name, "state": "new",
            "answers": {}, "question_index": 0, "invalid_attempts": 0,
            "seen_message_ids": [], "pending_messages": [],
            "owner_email": owner,
        }
        conv["name"] = name or conv.get("name") or ""
        conv["phone"] = phone
        conv["owner_email"] = owner or conv.get("owner_email") or ""
        mkey = self._message_key(phone, message)
        if mkey in (conv.get("seen_message_ids") or []):
            return {**result, "action": "duplicate"}
        conv["seen_message_ids"] = (
            (conv.get("seen_message_ids") or []) + [mkey])[-80:]
        conv["last_message"] = text[:500]
        conv["last_message_at"] = _iso(now)

        if OPT_OUT_RE.match(_fold(text)) or OPT_OUT_RE.match(text):
            was_collecting = conv.get("state") == "collecting"
            conv["state"] = "opted_out"
            await self._save_conv(conv)
            await self._audit("opt_out", phone=phone, name=name)
            await self.notify_users(
                config, owner, title="MI: cliente pediu para parar",
                body=f"{name or phone} respondeu “{text[:60]}” no "
                     "WhatsApp; atendimento automático encerrado para "
                     "esse número.", tag="mi-whatsapp-optout")
            if was_collecting and in_window(config, now):
                await self._send_auto(
                    owner, conv,
                    "Tudo bem, não enviarei mais mensagens automáticas. "
                    "Se precisar, é só chamar por aqui.",
                    "opt_out_confirm")
            return {**result, "action": "opted_out"}

        if conv.get("state") == "opted_out":
            await self._save_conv(conv)
            return {**result, "action": "opted_out_silent"}
        if not config.get("enabled", True) or config.get("paused") or \
                conv.get("paused"):
            conv.setdefault("pending_messages", []).append(
                {"text": text, "at": _iso(now)})
            await self._save_conv(conv)
            await self._audit("paused_message", phone=phone, name=name)
            await self.notify_users(
                config, owner, title="MI: mensagem no WhatsApp Web",
                body=f"{name or phone}: {text[:180]}. Atendimento "
                     "automático pausado; não respondi.",
                tag="mi-whatsapp-pausado")
            return {**result, "action": "paused_notified"}

        state = conv.get("state") or "new"
        if state in ("done", "known", "awaiting_form", "needs_user"):
            await self._save_conv(conv)
            await self._audit("known_message", phone=phone, name=name,
                              state=state)
            await self.notify_users(
                config, owner, title="MI: mensagem no WhatsApp Web",
                body=f"{name or phone}: {text[:200]}",
                tag="mi-whatsapp")
            return {**result, "action": "known_notified"}

        if not in_window(config, now):
            # Fora do horário: registra e responde na abertura, sem
            # perder a mensagem nem saudar de madrugada.
            conv.setdefault("pending_messages", []).append(
                {"text": text, "at": _iso(now)})
            if state == "new":
                conv["state"] = "pending_hours"
            await self._save_conv(conv)
            await self._audit("outside_hours", phone=phone, name=name,
                              state=conv["state"])
            if state == "new":
                await self.notify_users(
                    config, owner,
                    title="MI: primeiro contato fora do horário",
                    body=f"{name or phone} chamou no WhatsApp fora do "
                         f"horário ({config['start_hour']}h–"
                         f"{config['end_hour']}h). A saudação sai "
                         "automaticamente na abertura.",
                    tag="mi-whatsapp-horario")
            return {**result, "action": "queued_outside_hours"}

        if state == "collecting":
            return await self._collect_answer(owner, conv, text, config)
        # new / pending_hours dentro da janela: primeiro contato?
        history = await self._has_os_history(phone)
        if history:
            conv["state"] = "known"
            conv["history_os_number"] = history.get("os_number")
            await self._save_conv(conv)
            await self._audit("known_customer", phone=phone, name=name,
                              os_number=history.get("os_number"))
            await self.notify_users(
                config, owner, title="MI: cliente conhecido no WhatsApp",
                body=f"{name or phone} (OS {history.get('os_number')}) "
                     f"mandou: {text[:180]}. Não é primeiro contato; "
                     "não respondi automaticamente.",
                tag="mi-whatsapp")
            return {**result, "action": "known_notified"}
        return await self._start_first_contact(owner, conv, config)

    async def _start_first_contact(self, owner: str, conv: dict,
                                   config: dict) -> Dict[str, Any]:
        greeting = config.get("greeting") or GREETING
        if config.get("form_url"):
            conv["state"] = "awaiting_form"
            conv["greeted_at"] = _iso()
            await self._save_conv(conv)
            text = (f"{greeting}\n\nPara abrir sua ordem de serviço, "
                    f"preencha o formulário: {config['form_url']}\n"
                    "Assim que enviar, nossa equipe confirma por aqui. "
                    "(Para parar as mensagens automáticas, responda PARAR.)")
            sent = await self._send_auto(owner, conv, text, "greeting_form")
            action = "greeting_form_sent"
        else:
            conv["state"] = "collecting"
            conv["question_index"] = 0
            conv["answers"] = {}
            conv["greeted_at"] = _iso()
            await self._save_conv(conv)
            text = (f"{greeting}\n\nPara abrir sua ordem de serviço, "
                    "preciso de algumas informações.\n"
                    f"{QUESTIONS[0][1]}\n"
                    "(Para parar as mensagens automáticas, responda PARAR.)")
            sent = await self._send_auto(owner, conv, text, "greeting")
            action = "greeting_sent"
        await self._audit("first_contact", phone=conv.get("phone"),
                          name=conv.get("name"), action=action)
        await self.notify_users(
            config, owner, title="MI: primeiro contato no WhatsApp",
            body=f"{conv.get('name') or conv.get('phone')} chamou pela "
                 "primeira vez. Enviei a saudação e o formulário de "
                 "ordem de serviço e vou coletando as informações.",
            tag="mi-whatsapp-primeiro-contato")
        return {"action": action, "phone": conv.get("phone"),
                "outbox_id": sent.get("id"), "task_id": sent.get("task_id")}

    async def _collect_answer(self, owner: str, conv: dict, text: str,
                              config: dict) -> Dict[str, Any]:
        index = int(conv.get("question_index") or 0)
        if index >= len(QUESTIONS):
            conv["state"] = "needs_user"
            await self._save_conv(conv)
            return {"action": "needs_user", "phone": conv.get("phone")}
        field, question = QUESTIONS[index]
        ok, value, hint = validate_answer(field, text)
        if not ok:
            conv["invalid_attempts"] = int(
                conv.get("invalid_attempts") or 0) + 1
            if conv["invalid_attempts"] >= 2:
                conv["state"] = "needs_user"
                await self._save_conv(conv)
                await self._audit("ambiguous_answer",
                                  phone=conv.get("phone"), field=field,
                                  answer=text[:200])
                await self._send_auto(
                    owner, conv,
                    "Obrigado! Vou chamar um atendente para continuar "
                    "seu cadastro por aqui, um momento.",
                    "handoff")
                await self.notify_users(
                    config, owner,
                    title="MI: preciso de você no WhatsApp",
                    body=f"Não consegui validar a resposta de "
                         f"{conv.get('name') or conv.get('phone')} para "
                         f"“{question}” (respondeu: {text[:120]}). "
                         "Pausei o automático dessa conversa.",
                    tag="mi-whatsapp-ambiguidade")
                return {"action": "needs_user", "phone": conv.get("phone"),
                        "field": field}
            await self._save_conv(conv)
            await self._send_auto(
                owner, conv,
                f"Desculpe, {hint}. {question}", "reask")
            return {"action": "reask", "phone": conv.get("phone"),
                    "field": field}
        conv.setdefault("answers", {})[field] = value
        conv["invalid_attempts"] = 0
        conv["question_index"] = index + 1
        if conv["question_index"] < len(QUESTIONS):
            await self._save_conv(conv)
            next_question = QUESTIONS[conv["question_index"]][1]
            await self._send_auto(owner, conv, next_question, "question")
            return {"action": "question_sent", "phone": conv.get("phone"),
                    "field": QUESTIONS[conv["question_index"]][0]}
        # Coleta completa: valida o conjunto e cria a OS.
        fields = os_fields_from_answers(conv.get("phone") or "",
                                        conv.get("answers") or {})
        missing = [k for k in ("customer_name", "address", "neighborhood",
                               "city", "cep", "product", "brand",
                               "reported_defect") if not fields.get(k)]
        if missing:
            conv["state"] = "needs_user"
            await self._save_conv(conv)
            await self.notify_users(
                config, owner, title="MI: cadastro incompleto no WhatsApp",
                body=f"Faltam dados de {conv.get('name') or conv.get('phone')}"
                     f" ({', '.join(missing)}); não criei a OS.",
                tag="mi-whatsapp-ambiguidade")
            return {"action": "needs_user", "phone": conv.get("phone"),
                    "missing": missing}
        try:
            created = await self._create_service_order(fields, owner)
        except Exception as exc:
            conv["state"] = "needs_user"
            await self._save_conv(conv)
            await self._audit("os_create_failed", phone=conv.get("phone"),
                              error=str(exc)[:300])
            await self.notify_users(
                config, owner, title="MI: falha ao criar OS do WhatsApp",
                body=f"Coletei os dados de "
                     f"{conv.get('name') or conv.get('phone')}, mas a OS "
                     f"não foi criada: {str(exc)[:200]}",
                tag="mi-whatsapp-erro")
            return {"action": "os_create_failed",
                    "phone": conv.get("phone"), "error": str(exc)[:300]}
        os_number = created.get("os_number")
        conv["state"] = "done"
        conv["os_number"] = os_number
        conv["os_created_at"] = _iso()
        await self._save_conv(conv)
        await self._audit("os_created", phone=conv.get("phone"),
                          os_number=os_number)
        first_name = str(fields["customer_name"]).split()[0]
        await self._send_auto(
            owner, conv,
            f"Obrigado, {first_name}! Sua ordem de serviço foi criada: "
            f"OS {os_number} ({fields['product']} {fields['brand']}). "
            "Nossa equipe entra em contato para agendar o atendimento.",
            "os_confirmation")
        await self.notify_users(
            config, owner, title="MI: OS criada pelo WhatsApp",
            body=f"Primeiro contato de {fields['customer_name']} "
                 f"({conv.get('phone')}) virou a OS {os_number}: "
                 f"{fields['product']} {fields['brand']} — "
                 f"{fields['reported_defect'][:120]}. Confirmei ao cliente.",
            tag="mi-whatsapp-os")
        return {"action": "os_created", "phone": conv.get("phone"),
                "os_number": os_number}

    # -- relatório do agente / fila -----------------------------------------
    async def handle_report(self, owner: str, *, state: str,
                            chats: List[dict],
                            now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or _now()
        config = await self.config()
        previous = await self.mongo[STATE].find_one(
            {"id": "monitor"}, {"_id": 0}) or {}
        baseline = not previous.get("baseline_at")
        summary = {"state": state, "chats": len(chats), "processed": [],
                   "baseline": baseline}
        state_doc = {"id": "monitor", "owner_email": owner,
                     "session_state": state, "last_report_at": _iso(now),
                     "baseline_at": previous.get("baseline_at") or _iso(now),
                     "updated_at": _iso(now)}
        if previous:
            await self.mongo[STATE].update_one(
                {"id": "monitor"}, {"$set": state_doc})
        else:
            await self.mongo[STATE].insert_one(dict(state_doc))
        if state != "connected":
            if previous.get("session_state") != state and \
                    state in ("awaiting_qr", "expired", "disconnected"):
                await self.notify_users(
                    config, owner,
                    title="MI: WhatsApp Web desconectado",
                    body=("A sessão do WhatsApp Web "
                          + ("aguarda o QR code" if state == "awaiting_qr"
                             else "expirou/foi desconectada")
                          + ". Mensagens e envios automáticos ficam na "
                            "fila e retomam ao reconectar; a janela "
                            "continua aberta."),
                    tag="mi-whatsapp-sessao")
            summary["queued_outbox"] = await self._queued_count()
            return summary
        if baseline:
            # Primeira leitura: não saudar backlog antigo; só registra.
            for chat in chats:
                phone = _digits(chat.get("phone") or "")
                if not phone or chat.get("is_group"):
                    continue
                key = phone_key(phone)
                if await self._get_conv(key):
                    continue
                seen = [self._message_key(phone, m)
                        for m in chat.get("messages") or []
                        if not m.get("from_me")]
                await self._save_conv({
                    "id": key, "phone": phone,
                    "name": chat.get("name") or "",
                    "state": "known" if not chat.get("unread") else "new",
                    "answers": {}, "question_index": 0,
                    "invalid_attempts": 0, "seen_message_ids": seen[-80:],
                    "pending_messages": [], "owner_email": owner,
                    "baseline": True})
            await self._audit("baseline", chats=len(chats), owner=owner)
            summary["queued_outbox"] = await self._queued_count()
            return summary
        for chat in chats:
            messages = [m for m in chat.get("messages") or []
                        if not m.get("from_me")]
            if not messages and chat.get("unread") and chat.get("preview"):
                messages = [{"id": "", "text": chat["preview"]}]
            for message in messages:
                outcome = await self.handle_message(
                    owner, chat, message, now=now)
                if outcome.get("action") != "duplicate":
                    summary["processed"].append(outcome)
        summary["flushed"] = await self.flush_pending(now=now)
        summary["queued_outbox"] = await self._queued_count()
        return summary

    async def _queued_count(self) -> int:
        try:
            rows = await self.mongo[OUTBOX].find(
                {"status": "queued"}, {"_id": 0, "id": 1}).to_list(200)
            return len(rows)
        except Exception:
            return 0

    async def flush_pending(self, *, now: Optional[datetime] = None
                            ) -> Dict[str, Any]:
        """Retoma fila: horário abriu, PC voltou, envio falhou."""
        now = now or _now()
        config = await self.config()
        flushed = {"greetings": 0, "answers": 0, "requeued": 0}
        if not config.get("enabled", True) or config.get("paused"):
            return flushed
        if in_window(config, now):
            pending = await self.mongo[CONVERSATIONS].find(
                {"state": {"$in": ["pending_hours", "collecting"]}},
                {"_id": 0}).to_list(100)
            for conv in pending:
                owner = conv.get("owner_email") or ""
                queued = conv.get("pending_messages") or []
                if conv.get("state") == "pending_hours":
                    if await self._has_os_history(conv.get("phone") or ""):
                        conv["state"] = "known"
                        conv["pending_messages"] = []
                        await self._save_conv(conv)
                        continue
                    conv["pending_messages"] = []
                    await self._start_first_contact(owner, conv, config)
                    flushed["greetings"] += 1
                elif queued:
                    conv["pending_messages"] = []
                    await self._save_conv(conv)
                    for item in queued:
                        # Reprocessa sem dedupe: a mensagem já foi vista.
                        outcome = await self._collect_answer(
                            owner, conv, item.get("text") or "", config)
                        flushed["answers"] += 1
                        conv = await self._get_conv(conv["id"]) or conv
                        if conv.get("state") != "collecting":
                            break
        # Outbox cuja tarefa morreu (erro/cancelada): reenfileira 1x.
        try:
            queued_rows = await self.mongo[OUTBOX].find(
                {"status": "queued"}, {"_id": 0}).to_list(100)
        except Exception:
            queued_rows = []
        for row in queued_rows:
            task_id = row.get("task_id")
            if not task_id or int(row.get("attempts") or 1) >= 3:
                continue
            task = await self.mongo["mi_edge_tasks"].find_one(
                {"id": task_id}, {"_id": 0, "status": 1})
            if task and task.get("status") in ("error", "cancelled"):
                conv = {"id": row.get("conversation_key"),
                        "phone": row.get("phone"),
                        "name": row.get("contact")}
                await self.mongo[OUTBOX].update_one(
                    {"id": row["id"]},
                    {"$set": {"status": "failed", "updated_at": _iso()}})
                resent = await self._send_auto(
                    row.get("owner_email") or "", conv,
                    row.get("text") or "", row.get("kind") or "retry")
                await self.mongo[OUTBOX].update_one(
                    {"id": resent["id"]},
                    {"$set": {"attempts": int(row.get("attempts") or 1) + 1}})
                flushed["requeued"] += 1
        return flushed

    async def mark_outbox_sent(self, task_id: str) -> bool:
        row = await self.mongo[OUTBOX].find_one(
            {"task_id": task_id, "status": "queued"}, {"_id": 0})
        if not row:
            return False
        await self.mongo[OUTBOX].update_one(
            {"id": row["id"]},
            {"$set": {"status": "sent", "sent_at": _iso(),
                      "updated_at": _iso()}})
        await self._audit("auto_send_confirmed", phone=row.get("phone"),
                          send_kind=row.get("kind"), task_id=task_id)
        return True

    async def status(self, owner: str = "") -> Dict[str, Any]:
        config = await self.config()
        state = await self.mongo[STATE].find_one(
            {"id": "monitor"}, {"_id": 0}) or {}
        convs = await self.mongo[CONVERSATIONS].find(
            {}, {"_id": 0, "id": 1, "phone": 1, "name": 1, "state": 1,
                 "os_number": 1, "paused": 1, "updated_at": 1,
                 "last_message_at": 1}).sort(
                     "updated_at", -1).to_list(50)
        outbox = await self.mongo[OUTBOX].find(
            {"status": "queued"}, {"_id": 0, "id": 1, "phone": 1,
                                   "kind": 1, "task_id": 1,
                                   "agent_online": 1,
                                   "created_at": 1}).to_list(50)
        import whatsapp_module
        return {
            "channel": "whatsapp_web",
            "api_enabled": whatsapp_module.api_enabled(),
            "config": config,
            "in_window_now": in_window(config),
            "session_state": state.get("session_state") or "unknown",
            "last_report_at": state.get("last_report_at"),
            "owner_email": state.get("owner_email") or owner,
            "conversations": convs,
            "queued_outbox": outbox,
            "hint": ("Monitor lê a sessão do WhatsApp Web no PC pareado "
                     "(agente 2.5.0+). Sem PC/QR, fila + aviso; retoma "
                     "ao reconectar."),
        }


# ---------------------------------------------------------------------------
# Rotas (contrato para a tela + relatório do agente)
# ---------------------------------------------------------------------------

def setup_mi_whatsapp_monitor_routes(api_router, db, mongo_db, require_admin,
                                     *, create_os=None):
    from fastapi import Depends, Header, HTTPException

    def service() -> WhatsAppMonitor:
        return WhatsAppMonitor(db, mongo_db, create_os=create_os)

    async def _device(authorization: Optional[str] = Header(default=None)):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401,
                                detail="Token do agente ausente.")
        token = authorization[7:].strip()
        digest = hashlib.sha256(token.encode()).hexdigest()
        device = await mongo_db["mi_local_devices"].find_one(
            {"token_hash": digest, "active": True}, {"_id": 0})
        if not device:
            raise HTTPException(status_code=401,
                                detail="Agente não pareado ou revogado.")
        await mongo_db["mi_local_devices"].update_one(
            {"id": device["id"]}, {"$set": {"last_seen": _iso()}})
        return device

    @api_router.post("/mi-local-agent/whatsapp/chats")
    async def report_chats(body: dict, device: dict = Depends(_device)):
        """Agente reporta a lista de conversas (sem fechar a janela)."""
        body = body or {}
        state = str(body.get("state") or "unknown")
        if state not in whatsapp.STATUS_LABELS:
            state = "unknown"
        chats = whatsapp.parse_chat_list({"chats": body.get("chats") or []})
        await mongo_db["mi_local_devices"].update_one(
            {"id": device["id"]},
            {"$set": {"whatsapp_state": state,
                      "whatsapp_state_at": _iso(),
                      "whatsapp_monitor_at": _iso()}})
        return await service().handle_report(
            device["user_email"], state=state, chats=chats)

    @api_router.get("/mi/whatsapp/auto/status")
    async def auto_status(payload: dict = Depends(require_admin)):
        return await service().status(payload["email"])

    @api_router.put("/mi/whatsapp/auto/config")
    async def auto_config(body: dict,
                          payload: dict = Depends(require_admin)):
        body = body or {}
        current = await load_config(mongo_db)
        allowed = ("enabled", "paused", "start_hour", "end_hour",
                   "timezone", "form_url", "greeting", "recipients",
                   "poll_seconds")
        saved = {k: body[k] for k in allowed if k in body}
        for key in ("start_hour", "end_hour"):
            if key in saved:
                try:
                    saved[key] = int(saved[key])
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=400, detail=f"{key} inválido")
        merged = {**current, **saved}
        await mongo_db["mi_settings"].update_one(
            {"id": "whatsapp_auto"},
            {"$set": {"id": "whatsapp_auto", **saved,
                      "updated_at": _iso(),
                      "updated_by": payload["email"]}},
            upsert=True)
        return {"ok": True, "config": merged}

    @api_router.post("/mi/whatsapp/auto/pause")
    async def auto_pause(body: dict = None,
                         payload: dict = Depends(require_admin)):
        paused = bool((body or {}).get("paused", True))
        await mongo_db["mi_settings"].update_one(
            {"id": "whatsapp_auto"},
            {"$set": {"id": "whatsapp_auto", "paused": paused,
                      "updated_at": _iso(),
                      "updated_by": payload["email"]}},
            upsert=True)
        return {"ok": True, "paused": paused,
                "message": ("Atendimento automático do WhatsApp pausado; "
                            "mensagens novas só avisam você."
                            if paused else
                            "Atendimento automático do WhatsApp retomado.")}

    @api_router.post("/mi/whatsapp/auto/conversations/{phone}/pause")
    async def pause_conversation(phone: str, body: dict = None,
                                 payload: dict = Depends(require_admin)):
        paused = bool((body or {}).get("paused", True))
        key = phone_key(phone)
        conv = await mongo_db[CONVERSATIONS].find_one(
            {"id": key}, {"_id": 0})
        if not conv:
            raise HTTPException(status_code=404,
                                detail="Conversa não encontrada.")
        await mongo_db[CONVERSATIONS].update_one(
            {"id": key}, {"$set": {"paused": paused, "updated_at": _iso()}})
        return {"ok": True, "phone": key, "paused": paused}

    @api_router.get("/mi/whatsapp/auto/conversations")
    async def list_conversations(payload: dict = Depends(require_admin)):
        rows = await mongo_db[CONVERSATIONS].find(
            {}, {"_id": 0}).sort("updated_at", -1).to_list(100)
        for row in rows:
            row.pop("seen_message_ids", None)
        return {"conversations": rows}

    @api_router.get("/mi/whatsapp/auto/audit")
    async def list_audit(payload: dict = Depends(require_admin)):
        rows = await mongo_db[AUDIT].find(
            {}, {"_id": 0}).sort("at", -1).to_list(100)
        return {"audit": rows}

    @api_router.post("/mi/whatsapp/auto/flush")
    async def flush(payload: dict = Depends(require_admin)):
        return {"ok": True, **await service().flush_pending()}


async def _scheduler_loop(db, mongo_db, *, poll_seconds: float = 60,
                          create_os=None):
    """Flush periódico: abre o horário / PC voltou -> fila anda sozinha."""
    while True:
        try:
            await WhatsAppMonitor(db, mongo_db,
                                  create_os=create_os).flush_pending()
        except Exception:
            logger.exception("[MI WhatsApp] flush do monitor falhou")
        await asyncio.sleep(poll_seconds)


def start_scheduler(db, mongo_db, *, create_os=None) -> asyncio.Task:
    return asyncio.create_task(
        _scheduler_loop(db, mongo_db, create_os=create_os))
