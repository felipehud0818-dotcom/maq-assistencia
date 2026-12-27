"""Proatividade da MI: monitor 8h–19h (America/Sao_Paulo, configurável).

A cada ciclo (agendador no backend reaproveitando ``mi_schedules``)
a MI confere, sem ninguém pedir:

1. Atualizações Telecontrol Hisense/HQ nos dados sincronizados
   (OS nova, mudança de status importante) — agrupadas por origem.
2. Roteiros: ordem não atendida em roteiro passado, lendo as
   observações do roteiro/OS, com recomendação.
3. Sincronização Telecontrol parada há muitas horas: sugere (botão)
   conferir no navegador em etapas; com
   ``MI_PROACTIVITY_AUTO_BROWSER=true`` enfileira a tarefa de
   navegador (somente leitura) pelo orquestrador/fila existente.

Só avisa o novo e importante: cada aviso tem ``dedupe_key`` e fica
registrado em ``mi_proactivity_alerts`` por destinatário; repetir o
ciclo não repete o aviso. Entrega: mensagem espontânea no chat da MI
(conversa "Avisos da MI") com ``suggested_actions`` estruturadas para
a tela renderizar botões + Web Push quando configurado (fallback
chat sempre). Fora da janela, nada é enviado.

Config (env; a tela pode sobrescrever via PUT /api/mi/proactivity/config,
guardado em mi_settings id=proactivity):
- MI_PROACTIVITY_ENABLED=true|false        (default true)
- MI_PROACTIVITY_START_HOUR=8              MI_PROACTIVITY_END_HOUR=19
- MI_PROACTIVITY_TIMEZONE=America/Sao_Paulo
- MI_PROACTIVITY_INTERVAL_MINUTES=30
- MI_PROACTIVITY_RECIPIENTS=a@x,b@y        (além dos admins)
- MI_PROACTIVITY_STALE_SYNC_HOURS=6
- MI_PROACTIVITY_AUTO_BROWSER=false
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import mi_notifications
import mi_schedules

logger = logging.getLogger(__name__)

ALERTS_COLLECTION = "mi_proactivity_alerts"
STATE_COLLECTION = "mi_proactivity_state"
SCHEDULE_USER = "mi-proatividade@mastermaq.local"
TELECONTROL_SOURCES = {"telecontrol": "Hisense",
                       "telecontrol_hisense": "Hisense",
                       "telecontrol_hq": "HQ"}
CLOSED_STATUSES = {"finalizada", "finalizado", "os cancelada",
                   "cancelada", "concluida", "concluido"}
IMPORTANT_STATUS_WORDS = ("cancelad", "finaliz", "peca", "aguardando",
                          "orcamento", "retorno", "reagend")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fold(text: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize(
        "NFKD", str(text or "").lower())
        if unicodedata.category(c) != "Mn")


def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(
            tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:16], fmt).replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def default_config(env: Optional[dict] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env

    def _int(name, fallback):
        try:
            return int(env.get(name) or fallback)
        except (TypeError, ValueError):
            return fallback

    return {
        "enabled": str(env.get("MI_PROACTIVITY_ENABLED") or "true") \
            .strip().lower() not in ("0", "false", "nao", "off"),
        "start_hour": min(23, max(0, _int("MI_PROACTIVITY_START_HOUR", 8))),
        "end_hour": min(24, max(1, _int("MI_PROACTIVITY_END_HOUR", 19))),
        "timezone": (env.get("MI_PROACTIVITY_TIMEZONE")
                     or "America/Sao_Paulo").strip(),
        "interval_minutes": max(5, _int(
            "MI_PROACTIVITY_INTERVAL_MINUTES", 30)),
        "recipients": [r.strip().lower() for r in str(
            env.get("MI_PROACTIVITY_RECIPIENTS") or "").split(",")
            if r.strip()],
        "stale_sync_hours": max(1, _int(
            "MI_PROACTIVITY_STALE_SYNC_HOURS", 6)),
        "auto_browser": str(env.get("MI_PROACTIVITY_AUTO_BROWSER")
                            or "false").strip().lower()
        in ("1", "true", "sim", "on"),
        "lookback_hours": max(1, _int("MI_PROACTIVITY_LOOKBACK_HOURS", 3)),
    }


async def load_config(mongo_db, env: Optional[dict] = None) -> Dict[str, Any]:
    config = default_config(env)
    try:
        saved = await mongo_db["mi_settings"].find_one(
            {"id": "proactivity"}, {"_id": 0}) or {}
    except Exception:
        saved = {}
    for key in config:
        if saved.get(key) is not None:
            config[key] = saved[key]
    return config


def local_now(config: dict, now: Optional[datetime] = None) -> datetime:
    try:
        tz = ZoneInfo(config.get("timezone") or "America/Sao_Paulo")
    except Exception:
        tz = ZoneInfo("America/Sao_Paulo")
    return (now or _now()).astimezone(tz)


def in_window(config: dict, now: Optional[datetime] = None) -> bool:
    if not config.get("enabled", True):
        return False
    local = local_now(config, now)
    start = int(config.get("start_hour", 8))
    end = int(config.get("end_hour", 19))
    minutes = local.hour * 60 + local.minute
    if start <= end:
        return start * 60 <= minutes < end * 60
    return minutes >= start * 60 or minutes < end * 60  # janela virando a noite


def _dedupe_key(*parts: Any) -> str:
    return hashlib.sha256(
        "|".join(str(p) for p in parts).encode()).hexdigest()[:32]


def _action(action_id: str, label: str, kind: str,
            payload: Optional[dict] = None) -> Dict[str, Any]:
    """Botão de ação sugerida (contrato para a tela)."""
    return {"id": action_id, "label": label, "kind": kind,
            "payload": payload or {}}


def _chat_action(action_id: str, label: str, prompt: str) -> dict:
    return _action(action_id, label, "chat_prompt", {"prompt": prompt})


# ---------------------------------------------------------------------------
# Detectores puros (dados já sincronizados)
# ---------------------------------------------------------------------------

def detect_telecontrol_updates(orders: List[dict],
                               since: datetime) -> List[dict]:
    """OS nova / status importante mudado desde ``since``, agrupado."""
    grouped: Dict[str, Dict[str, list]] = {}
    for order in orders or []:
        label = TELECONTROL_SOURCES.get(str(order.get("source") or ""))
        if not label:
            continue
        created = _parse_dt(order.get("created_at"))
        updated = _parse_dt(order.get("updated_at"))
        bucket = grouped.setdefault(label, {"new": [], "changed": []})
        if created and created > since:
            bucket["new"].append(order)
        elif updated and updated > since and any(
                word in _fold(order.get("status"))
                for word in IMPORTANT_STATUS_WORDS):
            bucket["changed"].append(order)
    alerts = []
    for label, bucket in grouped.items():
        new, changed = bucket["new"], bucket["changed"]
        if not new and not changed:
            continue
        lines, numbers = [], []
        for order in new[:10]:
            numbers.append(str(order.get("os_number")))
            lines.append(
                f"- Nova OS {order.get('os_number')} — "
                f"{order.get('customer_name') or 'cliente'} "
                f"({order.get('status') or 'sem status'})")
        for order in changed[:10]:
            numbers.append(str(order.get("os_number")))
            lines.append(
                f"- OS {order.get('os_number')} mudou para "
                f"**{order.get('status')}** — "
                f"{order.get('customer_name') or 'cliente'}")
        extra = len(new) + len(changed) - len(lines)
        if extra > 0:
            lines.append(f"- …e mais {extra} atualização(ões).")
        title = f"Telecontrol {label}: {len(new)} nova(s), " \
                f"{len(changed)} mudança(s) importante(s)"
        alerts.append({
            "type": "telecontrol_updates",
            "severity": "alta" if new else "media",
            "title": title,
            "body": "\n".join(lines),
            "recommendation": (
                "Confira as OSs novas e já monte/ajuste o roteiro do "
                "dia; mudanças de status podem exigir contato com o "
                "cliente ou peça."),
            "dedupe_key": _dedupe_key(
                "telecontrol", label,
                ",".join(sorted(numbers)),
                ",".join(sorted(str(o.get("status")) for o in changed))),
            "suggested_actions": [
                _chat_action(
                    "ver_oss", "Ver essas OSs",
                    f"Mostre os detalhes das OSs {', '.join(numbers[:10])} "
                    f"do Telecontrol {label} e o que precisa de ação."),
                _chat_action(
                    "montar_roteiro", "Montar roteiro",
                    f"Monte uma sugestão de roteiro com as OSs novas do "
                    f"Telecontrol {label}: {', '.join(numbers[:10])}."),
            ],
            "data": {"source_label": label, "os_numbers": numbers,
                     "new": len(new), "changed": len(changed)},
        })
    return alerts


def detect_route_unattended(routes: List[dict],
                            orders_by_number: Dict[str, dict],
                            today: str,
                            *, max_age_days: int = 7) -> List[dict]:
    """Ordem em roteiro passado sem atendimento, lendo observações."""
    alerts = []
    today_dt = _parse_dt(today)
    for route in routes or []:
        date = str(route.get("date") or "")[:10]
        route_dt = _parse_dt(date)
        if not route_dt or not today_dt or date >= today:
            continue
        if (today_dt - route_dt).days > max_age_days:
            continue
        if _fold(route.get("status")) in ("cancelado", "cancelada"):
            continue
        pending = []
        for stop in route.get("orders") or []:
            if not isinstance(stop, dict):
                continue
            done = stop.get("stop_status") == "completed" or bool(
                str(stop.get("conclusion") or "").strip())
            if done:
                continue
            number = str(stop.get("os_number") or "")
            order = orders_by_number.get(number) or {}
            if _fold(order.get("status")) in CLOSED_STATUSES:
                continue
            observation = str(
                stop.get("observations") or stop.get("observation")
                or stop.get("notes") or order.get("observations")
                or "").strip()
            pending.append((number, stop, order, observation))
        if not pending:
            continue
        lines, numbers = [], []
        for number, stop, order, observation in pending[:10]:
            numbers.append(number)
            line = (f"- OS {number} — "
                    f"{order.get('customer_name') or stop.get('customer_name') or 'cliente'}"
                    f" (status: {order.get('status') or 'sem status'})")
            if observation:
                line += f"\n  Observação: {observation[:240]}"
            lines.append(line)
        technician = route.get("technician") or "técnico não informado"
        alerts.append({
            "type": "route_unattended",
            "severity": "alta",
            "title": (f"Roteiro de {date} ({technician}): "
                      f"{len(pending)} ordem(ns) não atendida(s)"),
            "body": "\n".join(lines),
            "recommendation": (
                "Reagende essas OSs para o próximo roteiro e avise os "
                "clientes; confira a observação de cada parada antes "
                "de remarcar (pode ser ausência, peça ou retorno)."),
            "dedupe_key": _dedupe_key(
                "route_unattended", route.get("id") or route.get("name"),
                date, ",".join(sorted(numbers))),
            "suggested_actions": [
                _chat_action(
                    "reagendar", "Reagendar no próximo roteiro",
                    f"Reagende as OSs {', '.join(numbers)} do roteiro "
                    f"de {date} ({technician}) para o próximo roteiro "
                    "disponível, respeitando as observações."),
                _chat_action(
                    "detalhes", "Ver detalhes e observações",
                    f"Mostre os detalhes e observações das OSs "
                    f"{', '.join(numbers)} e recomende o próximo passo "
                    "de cada uma."),
            ],
            "data": {"route_id": route.get("id"),
                     "route_name": route.get("name"),
                     "route_date": date, "technician": technician,
                     "os_numbers": numbers},
            "responsible_name": technician,
        })
    return alerts


def detect_stale_sync(orders: List[dict], now: datetime,
                      stale_hours: int) -> Optional[dict]:
    """Sem atualização Telecontrol há X horas dentro da janela."""
    latest = None
    for order in orders or []:
        if str(order.get("source") or "") not in TELECONTROL_SOURCES:
            continue
        updated = _parse_dt(order.get("updated_at")) \
            or _parse_dt(order.get("created_at"))
        if updated and (latest is None or updated > latest):
            latest = updated
    if latest is None:
        return None
    age_hours = (now - latest).total_seconds() / 3600
    if age_hours < stale_hours:
        return None
    day = now.date().isoformat()
    return {
        "type": "telecontrol_stale_sync",
        "severity": "media",
        "title": "Telecontrol sem atualização recente",
        "body": (f"A última OS Hisense/HQ sincronizada é de "
                 f"{latest.isoformat()[:16].replace('T', ' ')} UTC "
                 f"(há {age_hours:.0f}h). Pode haver ordem nova ou "
                 "mudança de status ainda não trazida."),
        "recommendation": (
            "Sincronize as ordens ou peça para eu conferir o "
            "Telecontrol Hisense/HQ no navegador, em etapas e somente "
            "leitura, sem alterar nada por lá."),
        "dedupe_key": _dedupe_key("stale_sync", day, stale_hours),
        "suggested_actions": [
            _action("sincronizar", "Sincronizar ordens", "mi_action",
                    {"action": {"type": "sync_orders"}}),
            _action("conferir_navegador", "Conferir no Telecontrol",
                    "mi_action",
                    {"action": {
                        "type": "browser_task",
                        "task": browser_check_task(),
                        "domains": ["posvenda.telecontrol.com.br"]}}),
        ],
        "data": {"last_sync_at": latest.isoformat(),
                 "age_hours": round(age_hours, 1)},
    }


def browser_check_task() -> str:
    """Tarefa de navegador em etapas (somente leitura)."""
    return (
        "Confira as atualizações do Telecontrol em etapas, somente "
        "leitura, sem alterar, salvar ou enviar nada: "
        "1) Abra o Telecontrol Hisense (credencial pelo nome, se "
        "houver; se pedir login/MFA, pause com a janela aberta). "
        "2) Liste ordens novas ou com status alterado hoje: número, "
        "cliente, status. 3) Repita no Telecontrol HQ. "
        "4) Volte com um resumo do que mudou e o que exige ação. "
        "Se uma etapa falhar, registre o checkpoint e continue da "
        "próxima sem repetir as concluídas.")


# ---------------------------------------------------------------------------
# Alert store (dedupe + registro do já avisado)
# ---------------------------------------------------------------------------

class InMemoryAlertStore:
    def __init__(self):
        self.items: Dict[str, dict] = {}

    async def exists(self, dedupe_key: str, recipient: str) -> bool:
        return any(d.get("dedupe_key") == dedupe_key
                   and d.get("recipient") == recipient
                   for d in self.items.values())

    async def insert(self, doc: dict) -> dict:
        self.items[doc["id"]] = copy.deepcopy(doc)
        return copy.deepcopy(doc)

    async def update(self, alert_id: str, fields: dict) -> Optional[dict]:
        doc = self.items.get(alert_id)
        if doc:
            doc.update(copy.deepcopy(fields))
        return copy.deepcopy(doc) if doc else None

    async def list_for_recipient(self, recipient: str,
                                 limit: int = 50) -> List[dict]:
        rows = [d for d in self.items.values()
                if d.get("recipient") == recipient]
        rows.sort(key=lambda d: d.get("created_at") or "", reverse=True)
        return copy.deepcopy(rows[:limit])


class MongoAlertStore:
    def __init__(self, mongo_db):
        self.col = mongo_db[ALERTS_COLLECTION]

    async def exists(self, dedupe_key: str, recipient: str) -> bool:
        found = await self.col.find_one(
            {"dedupe_key": dedupe_key, "recipient": recipient},
            {"_id": 0, "id": 1})
        return bool(found)

    async def insert(self, doc: dict) -> dict:
        await self.col.insert_one(copy.deepcopy(doc))
        return doc

    async def update(self, alert_id: str, fields: dict) -> Optional[dict]:
        await self.col.update_one({"id": alert_id}, {"$set": fields})
        return await self.col.find_one({"id": alert_id}, {"_id": 0})

    async def list_for_recipient(self, recipient: str,
                                 limit: int = 50) -> List[dict]:
        return await self.col.find({"recipient": recipient},
                                   {"_id": 0}).sort(
            "created_at", -1).to_list(limit)


def format_alert_message(alert: dict) -> str:
    lines = [f"**MI — aviso proativo**\n\n**{alert['title']}**",
             alert.get("body") or ""]
    if alert.get("recommendation"):
        lines.append(f"\n**Recomendação:** {alert['recommendation']}")
    return "\n".join(x for x in lines if x)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class ProactivityService:
    def __init__(self, db, mongo_db, *, alert_store=None,
                 push_service=None, browser_queue=None,
                 env: Optional[dict] = None):
        self.db = db
        self.mongo_db = mongo_db
        self.alerts = alert_store or MongoAlertStore(mongo_db)
        self.push_service = push_service
        self.browser_queue = browser_queue  # async (email, task) -> dict
        self.env = env

    async def config(self) -> Dict[str, Any]:
        return await load_config(self.mongo_db, self.env)

    async def recipients(self, config: dict,
                         alert: Optional[dict] = None) -> List[str]:
        """Admins + configurados + responsável (técnico do roteiro)."""
        emails: List[str] = []
        try:
            users = await self.mongo_db["users"].find(
                {"active": {"$ne": False}},
                {"_id": 0, "email": 1, "role": 1, "name": 1}).to_list(500)
        except Exception:
            users = []
        for user in users:
            email = str(user.get("email") or "").strip().lower()
            if email and user.get("role") == "admin":
                emails.append(email)
        responsible = _fold((alert or {}).get("responsible_name") or "")
        if responsible:
            for user in users:
                if _fold(user.get("name")) == responsible:
                    email = str(user.get("email") or "").strip().lower()
                    if email:
                        emails.append(email)
        emails += config.get("recipients") or []
        if not emails:
            fallback = (os.environ.get("APP_LOGIN_EMAIL") or "").strip().lower()
            if fallback:
                emails.append(fallback)
        return list(dict.fromkeys(emails))

    async def _load_orders(self, since: datetime) -> List[dict]:
        fields = {k: 1 for k in (
            "os_number", "customer_name", "status", "source",
            "technician", "observations", "created_at", "updated_at")}
        try:
            return await self.db.service_orders.find(
                {"source": {"$in": list(TELECONTROL_SOURCES)}},
                {**fields, "_id": 0}).sort(
                "updated_at", -1).limit(1000).to_list(1000)
        except Exception as exc:
            logger.warning("[MI proatividade] OSs ilegíveis: %s", exc)
            return []

    async def _load_routes(self, today: str) -> List[dict]:
        since = (_parse_dt(today) - timedelta(days=8)).date().isoformat()
        try:
            return await self.db.routes.find(
                {"date": {"$gte": since, "$lt": today}},
                {"_id": 0}).sort("date", -1).limit(200).to_list(200)
        except Exception as exc:
            logger.warning("[MI proatividade] roteiros ilegíveis: %s", exc)
            return []

    async def _orders_by_number(self, numbers: List[str]) -> Dict[str, dict]:
        if not numbers:
            return {}
        try:
            rows = await self.db.service_orders.find(
                {"os_number": {"$in": numbers}},
                {"_id": 0, "os_number": 1, "customer_name": 1,
                 "status": 1, "observations": 1}).to_list(len(numbers))
        except Exception:
            rows = []
        return {str(r.get("os_number")): r for r in rows}

    async def _state_since(self, config: dict,
                           now: datetime) -> datetime:
        try:
            state = await self.mongo_db[STATE_COLLECTION].find_one(
                {"id": "monitor"}, {"_id": 0}) or {}
        except Exception:
            state = {}
        last = _parse_dt(state.get("last_checked_at"))
        floor = now - timedelta(hours=int(config["lookback_hours"]))
        return max(last, floor) if last else floor

    async def _save_state(self, now: datetime, summary: dict) -> None:
        try:
            await self.mongo_db[STATE_COLLECTION].update_one(
                {"id": "monitor"},
                {"$set": {"last_checked_at": now.isoformat(),
                          "last_summary": summary,
                          "updated_at": now.isoformat()}},
                upsert=True)
        except Exception as exc:
            logger.warning("[MI proatividade] estado não salvo: %s", exc)

    async def collect_alerts(self, config: dict,
                             now: datetime) -> List[dict]:
        since = await self._state_since(config, now)
        orders = await self._load_orders(since)
        alerts = detect_telecontrol_updates(orders, since)
        today = local_now(config, now).date().isoformat()
        routes = await self._load_routes(today)
        numbers = list({str(stop.get("os_number"))
                        for route in routes
                        for stop in (route.get("orders") or [])
                        if isinstance(stop, dict) and stop.get("os_number")})
        alerts += detect_route_unattended(
            routes, await self._orders_by_number(numbers), today)
        stale = detect_stale_sync(
            orders, now, int(config["stale_sync_hours"]))
        if stale:
            alerts.append(stale)
        severity_rank = {"alta": 0, "media": 1, "baixa": 2}
        alerts.sort(key=lambda a: severity_rank.get(a["severity"], 3))
        return alerts[:20]  # agrupado e limitado: só novo-importante

    async def run_once(self, *, now: Optional[datetime] = None,
                       force: bool = False) -> Dict[str, Any]:
        now = now or _now()
        config = await self.config()
        if not config.get("enabled", True) and not force:
            return {"skipped": "desativado", "alerts": 0, "delivered": 0}
        if not in_window(config, now) and not force:
            local = local_now(config, now)
            return {"skipped": "fora_da_janela",
                    "local_time": local.isoformat(),
                    "window": f"{config['start_hour']}h–"
                              f"{config['end_hour']}h "
                              f"{config['timezone']}",
                    "alerts": 0, "delivered": 0}
        alerts = await self.collect_alerts(config, now)
        delivered = deduped = 0
        for alert in alerts:
            for recipient in await self.recipients(config, alert):
                if await self.alerts.exists(alert["dedupe_key"],
                                            recipient):
                    deduped += 1
                    continue
                doc = {
                    "id": str(uuid.uuid4()),
                    "dedupe_key": alert["dedupe_key"],
                    "recipient": recipient,
                    "type": alert["type"],
                    "severity": alert["severity"],
                    "title": alert["title"], "body": alert["body"],
                    "recommendation": alert.get("recommendation"),
                    "suggested_actions": alert.get("suggested_actions")
                    or [],
                    "data": alert.get("data") or {},
                    "status": "new",
                    "created_at": now.isoformat(),
                    "delivered_channels": [],
                }
                await self.alerts.insert(doc)
                delivery = await mi_notifications.notify_user(
                    self.mongo_db, recipient,
                    title=f"MI: {alert['title']}",
                    body=(alert["body"].replace("**", "")[:220]),
                    chat_content=format_alert_message(alert),
                    url="/mi", tag=f"mi-{alert['type']}",
                    suggested_actions=doc["suggested_actions"],
                    alert_id=doc["id"],
                    severity=alert.get("severity"),
                    push_service=self.push_service)
                channels = ["chat"]
                if (delivery.get("push") or {}).get("sent"):
                    channels.append("push")
                await self.alerts.update(doc["id"], {
                    "delivered_channels": channels,
                    "conversation_id":
                        delivery["chat"]["conversation_id"],
                    "message_id": delivery["chat"]["message_id"],
                    "push_result": delivery.get("push")})
                delivered += 1
            if alert["type"] == "telecontrol_stale_sync" \
                    and config.get("auto_browser") \
                    and self.browser_queue is not None:
                recipients = await self.recipients(config, alert)
                if recipients:
                    try:
                        await self.browser_queue(
                            recipients[0], browser_check_task())
                    except Exception as exc:
                        logger.warning(
                            "[MI proatividade] navegador não enfileirado: %s",
                            exc)
        summary = {"skipped": None, "alerts": len(alerts),
                   "delivered": delivered, "deduped": deduped,
                   "checked_at": now.isoformat()}
        await self._save_state(now, summary)
        return summary

    async def status(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        config = await self.config()
        now = now or _now()
        try:
            state = await self.mongo_db[STATE_COLLECTION].find_one(
                {"id": "monitor"}, {"_id": 0}) or {}
        except Exception:
            state = {}
        return {
            "config": config,
            "in_window_now": in_window(config, now),
            "local_time": local_now(config, now).isoformat(),
            "last_checked_at": state.get("last_checked_at"),
            "last_summary": state.get("last_summary"),
            "recipients": await self.recipients(config),
            "push": mi_notifications.vapid_config(),
        }


# ---------------------------------------------------------------------------
# Agendador no backend (reaproveita mi_schedules)
# ---------------------------------------------------------------------------

async def ensure_schedule(mongo_db, config: dict) -> dict:
    """Um agendamento do sistema dispara o monitor; janela filtra."""
    service = mi_schedules.ScheduleService(
        mi_schedules.MongoScheduleStore(mongo_db))
    existing = await service.list_for_user(SCHEDULE_USER)
    active = [s for s in existing if s.get("active")]
    expression = f"every {int(config['interval_minutes'])}m"
    if active and active[0].get("expression") == expression:
        return active[0]
    for schedule in active:
        await service.cancel(schedule["id"], SCHEDULE_USER)
    return await service.create(
        user_email=SCHEDULE_USER,
        objective="MI proatividade: monitor Telecontrol/roteiros "
                  "(janela configurável, dedupe, avisos no chat+push)",
        expression=expression, domains=[], target="auto")


async def scheduler_loop(db, mongo_db, *, poll_seconds: float = 60,
                         browser_queue=None) -> None:
    """Loop do backend: mi_schedules decide quando; run_once decide se
    está na janela e o que é novo-importante."""
    while True:
        try:
            service = ProactivityService(db, mongo_db,
                                         browser_queue=browser_queue)
            config = await service.config()
            if config.get("enabled", True):
                await ensure_schedule(mongo_db, config)
                schedules = mi_schedules.ScheduleService(
                    mi_schedules.MongoScheduleStore(mongo_db))
                for schedule in await schedules.due():
                    if schedule.get("user_email") != SCHEDULE_USER:
                        continue
                    summary = await service.run_once()
                    await schedules.mark_fired(schedule, None)
                    logger.info("[MI proatividade] ciclo: %s", summary)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[MI proatividade] ciclo falhou")
        await asyncio.sleep(poll_seconds)


_scheduler_task: Optional[asyncio.Task] = None


def start_scheduler(db, mongo_db, *, browser_queue=None) -> asyncio.Task:
    global _scheduler_task
    if _scheduler_task is None or _scheduler_task.done():
        if browser_queue is None:
            async def _queue(email, task):
                import mi_cloud
                return await mi_cloud.queue_browser_task(
                    mongo_db, {"email": email}, task,
                    ["posvenda.telecontrol.com.br"], target="auto")
            browser_queue = _queue
        _scheduler_task = asyncio.create_task(
            scheduler_loop(db, mongo_db, browser_queue=browser_queue))
    return _scheduler_task


# ---------------------------------------------------------------------------
# Routes (contrato para a tela)
# ---------------------------------------------------------------------------

def setup_mi_proactivity_routes(api_router, db, mongo_db, require_admin):
    from fastapi import Depends, HTTPException

    def service() -> ProactivityService:
        return ProactivityService(db, mongo_db)

    @api_router.get("/mi/proactivity/status")
    async def proactivity_status(_: dict = Depends(require_admin)):
        return await service().status()

    @api_router.put("/mi/proactivity/config")
    async def proactivity_config(body: dict,
                                 payload: dict = Depends(require_admin)):
        if payload.get("role") not in (None, "admin"):
            raise HTTPException(status_code=403,
                                detail="Só admin altera a proatividade.")
        allowed = set(default_config())
        updates = {k: v for k, v in (body or {}).items() if k in allowed}
        for hour in ("start_hour", "end_hour"):
            if hour in updates and not 0 <= int(updates[hour]) <= 24:
                raise HTTPException(status_code=400,
                                    detail=f"{hour} fora de 0–24.")
        await mongo_db["mi_settings"].update_one(
            {"id": "proactivity"},
            {"$set": {**updates, "updated_by": payload["email"],
                      "updated_at": _now().isoformat()}},
            upsert=True)
        return await service().status()

    @api_router.post("/mi/proactivity/run")
    async def proactivity_run(body: dict = None,
                              _: dict = Depends(require_admin)):
        return await service().run_once(
            force=bool((body or {}).get("force")))

    @api_router.get("/mi/proactivity/alerts")
    async def proactivity_alerts(payload: dict = Depends(require_admin)):
        store = MongoAlertStore(mongo_db)
        return {"alerts": await store.list_for_recipient(
            payload["email"])}

    @api_router.post("/mi/proactivity/alerts/{alert_id}/read")
    async def proactivity_read(alert_id: str,
                               payload: dict = Depends(require_admin)):
        store = MongoAlertStore(mongo_db)
        for alert in await store.list_for_recipient(payload["email"],
                                                    limit=200):
            if alert["id"] == alert_id:
                return await store.update(
                    alert_id, {"status": "read",
                               "read_at": _now().isoformat()})
        raise HTTPException(status_code=404, detail="Aviso não encontrado")
