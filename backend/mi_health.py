"""Painel de saúde e observabilidade da MI/sistema.

Agrega somente fontes reais já registradas (heartbeat do worker,
dispositivos pareados, progresso de sincronização, runs do
orquestrador, status de voz/modelo). Sem fonte, o campo volta como
"sem registro ainda" — nunca um número inventado.

Alertas internos viram aviso fixado da MI (mi_notices), idempotentes
por condição/dia: checar de novo não duplica.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("America/Sao_Paulo")
except Exception:  # pragma: no cover
    LOCAL_TZ = timezone(timedelta(hours=-3))

PROCESS_STARTED_AT = datetime.now(timezone.utc)
NO_RECORD = "sem registro ainda"
COMMIT_ENV_NAMES = (
    "MI_BUILD_COMMIT", "APP_COMMIT_SHA", "GIT_COMMIT_SHA",
    "RAILWAY_GIT_COMMIT_SHA", "VERCEL_GIT_COMMIT_SHA",
    "RENDER_GIT_COMMIT", "SOURCE_COMMIT", "COMMIT_SHA",
)
BRANCH_ENV_NAMES = (
    "MI_BUILD_BRANCH", "APP_BRANCH", "GIT_BRANCH",
    "RAILWAY_GIT_BRANCH", "VERCEL_GIT_COMMIT_REF", "RENDER_GIT_BRANCH",
)
BUILD_INSTRUCTION = (
    "Defina MI_BUILD_COMMIT com o SHA do commit publicado e "
    "MI_BUILD_BRANCH com a branch nos Secrets/variáveis do backend "
    "e republique; ou grave backend/build_info.json com "
    '{"commit": "<sha>", "branch": "<branch>"} no build. '
    "Não é segredo: é só o marcador da versão publicada."
)
AGENT_OFFLINE_ALERT_SECONDS = 4 * 3600
WORKER_SILENT_ALERT_SECONDS = 10 * 60


def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> Optional[str]:
    parsed = _parse_dt(value)
    return parsed.astimezone(timezone.utc).isoformat() if parsed else None


def _age_seconds(value: Any, now: datetime) -> Optional[float]:
    parsed = _parse_dt(value)
    return max(0.0, (now - parsed).total_seconds()) if parsed else None


def _clean_sha(value: Any) -> str:
    text = str(value or "").strip().strip('"').strip("'")
    if len(text) >= 7 and all(c in "0123456789abcdefABCDEF" for c in text):
        return text.lower()
    return ""


def build_marker(env: Optional[dict] = None,
                 root: Optional[Path] = None) -> Dict[str, Any]:
    """Marcador de build/commit com a fonte que o provou.

    Ordem: variáveis de build do ambiente, arquivo build_info.json
    gravado no build, .git local. Sem nenhuma fonte, commit volta
    None (nunca "unknown" disfarçado) com a instrução exata.
    """
    env = os.environ if env is None else env
    root = root or Path(__file__).resolve().parent.parent
    commit = branch = source = ""
    for name in COMMIT_ENV_NAMES:
        commit = _clean_sha(env.get(name))
        if commit:
            source = f"variável {name}"
            break
    for name in BRANCH_ENV_NAMES:
        branch = str(env.get(name) or "").strip()
        if branch:
            break
    if not commit:
        for candidate in (root / "backend" / "build_info.json",
                          root / "build_info.json"):
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                continue
            commit = _clean_sha(data.get("commit") or data.get("sha"))
            branch = branch or str(data.get("branch") or "").strip()
            if commit:
                source = f"arquivo {candidate.name} do build"
                break
    if not commit:
        try:
            git_dir = root / ".git"
            head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
            if head.startswith("ref:"):
                ref = head[4:].strip()
                branch = branch or ref.removeprefix("refs/heads/")
                ref_file = git_dir / ref
                if ref_file.is_file():
                    commit = _clean_sha(ref_file.read_text(encoding="utf-8"))
                if not commit:
                    packed = git_dir / "packed-refs"
                    if packed.is_file():
                        for line in packed.read_text(
                                encoding="utf-8").splitlines():
                            if line.endswith(" " + ref):
                                commit = _clean_sha(line.split(" ")[0])
                                break
            else:
                commit = _clean_sha(head)
            if commit:
                source = "diretório .git do ambiente"
        except Exception:
            pass
    return {
        "commit": commit or None,
        "commit_short": commit[:7] if commit else None,
        "branch": branch or None,
        "source": source or None,
        "proven": bool(commit),
        "instruction": None if commit else BUILD_INSTRUCTION,
    }


def _item(key: str, label: str, state: str, detail: str,
          last_at: Any = None, last_error: Optional[str] = None,
          next_action: Optional[str] = None) -> Dict[str, Any]:
    return {"key": key, "label": label, "state": state,
            "state_label": {"ok": "OK", "attention": "Atenção",
                            "down": "Fora"}.get(state, state),
            "detail": detail, "last_at": _iso(last_at),
            "last_error": last_error, "next_action": next_action}


def _sync_counts(sync: Optional[dict]) -> Dict[str, int]:
    totals = {"found": 0, "new": 0, "updated": 0}
    for entry in ((sync or {}).get("sources") or {}).values():
        for key in totals:
            try:
                totals[key] += int(entry.get(key) or 0)
            except (TypeError, ValueError):
                pass
    return totals


def metrics_from_runs(runs: List[dict], now: datetime) -> Dict[str, Any]:
    """Tarefas de hoje (fuso local), sucesso, latência e tokens."""
    local_day = now.astimezone(LOCAL_TZ).date()
    today = [r for r in runs
             if (_parse_dt(r.get("created_at")) or now)
             .astimezone(LOCAL_TZ).date() == local_day
             and _parse_dt(r.get("created_at"))]
    terminal = [r for r in today if r.get("status") in
                ("completed", "failed", "cancelled")]
    completed = [r for r in today if r.get("status") == "completed"]
    latencies = []
    for run in terminal:
        value = run.get("duration_ms") or run.get("latency_ms")
        if isinstance(value, (int, float)) and value >= 0:
            latencies.append(float(value))
            continue
        started = _parse_dt(run.get("created_at"))
        finished = _parse_dt(run.get("finished_at")
                             or run.get("updated_at"))
        if started and finished and finished >= started:
            latencies.append((finished - started).total_seconds() * 1000)
    tokens = sum(int(r.get("tokens_used") or 0) for r in today
                 if isinstance(r.get("tokens_used"), (int, float)))
    # Custo só com preço configurado pelo admin; sem preço, sem inventar.
    price_raw = os.environ.get("MI_MODEL_PRICE_PER_1K_TOKENS_BRL", "")
    try:
        price = float(price_raw.replace(",", ".")) if price_raw else None
    except ValueError:
        price = None
    cost = (round(tokens / 1000.0 * price, 2)
            if price is not None and tokens else None)
    return {
        "tasks_today": len(today) if today else None,
        "tasks_today_label": str(len(today)) if today else NO_RECORD,
        "success_rate": (round(len(completed) / len(terminal) * 100)
                         if terminal else None),
        "avg_response_ms": (round(sum(latencies) / len(latencies))
                            if latencies else None),
        "tokens_today": tokens or None,
        "estimated_cost_brl_today": cost,
        "cost_label": (f"R$ {cost:.2f}".replace(".", ",")
                       if cost is not None else
                       "sem registro ainda (defina "
                       "MI_MODEL_PRICE_PER_1K_TOKENS_BRL para estimar)"
                       if tokens else NO_RECORD),
    }


def aggregate(*, now: datetime, marker: dict, worker: dict,
              devices: List[dict], syncs: List[dict], runs: List[dict],
              voice: dict, model: dict) -> Dict[str, Any]:
    items: List[Dict[str, Any]] = []
    uptime = max(0, int((now - PROCESS_STARTED_AT).total_seconds()))
    items.append(_item(
        "backend", "Backend",
        "ok" if marker.get("proven") else "attention",
        (f"commit {marker.get('commit_short')} "
         f"({marker.get('branch') or 'branch sem registro'}) · "
         f"no ar há {uptime // 60} min"
         if marker.get("proven") else
         f"no ar há {uptime // 60} min · commit publicado sem prova"),
        last_at=PROCESS_STARTED_AT,
        next_action=None if marker.get("proven")
        else marker.get("instruction")))

    if not worker.get("cloud_enabled"):
        items.append(_item(
            "cloud_worker", "Worker em nuvem", "attention",
            "desligado no servidor",
            last_at=worker.get("last_seen"),
            next_action="Defina MI_CLOUD_BROWSER_ENABLED=true no "
                        "backend e republique."))
    elif worker.get("worker_online"):
        items.append(_item(
            "cloud_worker", "Worker em nuvem", "ok",
            "online, heartbeat recente",
            last_at=worker.get("last_seen")))
    else:
        items.append(_item(
            "cloud_worker", "Worker em nuvem", "down",
            "sem sinal do worker",
            last_at=worker.get("last_seen"),
            last_error="Worker em nuvem sem heartbeat recente.",
            next_action="Confira o deploy e os logs do worker no "
                        "Railway e se MI_CLOUD_BACKEND_URL e "
                        "MI_CLOUD_WORKER_TOKEN conferem com o backend."))

    newest = devices[0] if devices else {}
    agent_age = _age_seconds(newest.get("last_seen"), now)
    agent_online = agent_age is not None and agent_age < 45
    if not devices:
        items.append(_item(
            "local_agent", "Agente do PC", "attention",
            "nenhum agente pareado", next_action=(
                "Baixe o pacote na MI e execute setup.bat sem "
                "administrador.")))
    elif agent_online:
        items.append(_item(
            "local_agent", "Agente do PC", "ok",
            f"online · v{newest.get('agent_version') or '?'}",
            last_at=newest.get("last_seen")))
    else:
        items.append(_item(
            "local_agent", "Agente do PC", "down",
            f"offline · v{newest.get('agent_version') or '?'}",
            last_at=newest.get("last_seen"),
            last_error="Agente do PC sem sinal recente.",
            next_action="Abra o PC pareado e confira se o agente "
                        "subiu no logon; se não, execute setup.bat "
                        "sem administrador."))

    latest_sync = syncs[0] if syncs else None
    recent_failures = 0
    for sync in syncs:
        if sync.get("status") in ("failed", "completed_with_errors"):
            recent_failures += 1
        else:
            break
    if not latest_sync:
        items.append(_item(
            "telecontrol_sync", "Sincronização Telecontrol",
            "attention", NO_RECORD,
            next_action="Clique em Sincronizar em Ordens de Serviço "
                        "para gerar o primeiro registro."))
    elif latest_sync.get("status") == "running":
        counts = _sync_counts(latest_sync)
        items.append(_item(
            "telecontrol_sync", "Sincronização Telecontrol", "ok",
            f"rodando · {counts['found']} encontradas até agora",
            last_at=latest_sync.get("updated_at")
            or latest_sync.get("started_at")))
    elif latest_sync.get("status") in ("failed",
                                       "completed_with_errors"):
        errors = latest_sync.get("errors") or []
        items.append(_item(
            "telecontrol_sync", "Sincronização Telecontrol",
            "down" if recent_failures >= 2 else "attention",
            f"última terminou com erro · {recent_failures} falha(s) "
            "seguida(s)",
            last_at=latest_sync.get("completed_at")
            or latest_sync.get("updated_at"),
            last_error=str(errors[0])[:300] if errors else
            "Sincronização terminou com erro sem detalhe registrado.",
            next_action="Abra Ordens de Serviço, veja os Detalhes da "
                        "sincronização e rode de novo; persistindo, "
                        "confira login HQ/Hisense."))
    else:
        counts = _sync_counts(latest_sync)
        items.append(_item(
            "telecontrol_sync", "Sincronização Telecontrol", "ok",
            f"última OK · {counts['found']} encontradas, "
            f"{counts['new']} novas, {counts['updated']} atualizadas",
            last_at=latest_sync.get("completed_at")
            or latest_sync.get("updated_at")))

    voice_error = (voice.get("last_error") or {}).get("message") \
        if isinstance(voice.get("last_error"), dict) else None
    if voice.get("elevenlabs_configured") and not voice.get("reason_code"):
        items.append(_item("voice", "Voz ElevenLabs", "ok",
                           "configurada, sem erro recente registrado"))
    elif voice.get("elevenlabs_configured"):
        items.append(_item(
            "voice", "Voz ElevenLabs", "attention",
            voice.get("reason") or "erro recente na voz",
            last_error=voice_error or voice.get("reason"),
            next_action="Confira crédito e voice ID na ElevenLabs; "
                        "a chamada pausa nomeando o motivo, sem "
                        "trocar de voz."))
    else:
        items.append(_item(
            "voice", "Voz ElevenLabs", "down",
            voice.get("reason") or "não configurada",
            last_error=voice.get("reason"),
            next_action="Defina ELEVENLABS_API_KEY nos Secrets do "
                        "backend e republique."))

    wa_state = ""
    wa_at = None
    for device in devices:
        session = device.get("browser_session") or {}
        candidate = (session.get("whatsapp") or {}).get("state") \
            or device.get("whatsapp_state") or ""
        if candidate and candidate != "unknown":
            wa_state = candidate
            wa_at = device.get("whatsapp_state_at") \
                or device.get("browser_session_at")
            break
    wa_labels = {"connected": ("ok", "conectado no PC pareado"),
                 "awaiting_qr": ("attention", "aguardando QR code"),
                 "expired": ("attention", "sessão expirada"),
                 "disconnected": ("attention", "desconectado")}
    if not agent_online:
        items.append(_item(
            "whatsapp", "WhatsApp Web", "attention",
            "depende do agente do PC, que está offline",
            last_at=wa_at,
            next_action="Ligue o PC pareado; o WhatsApp Web só abre "
                        "nele."))
    elif wa_state in wa_labels:
        state, detail = wa_labels[wa_state]
        items.append(_item(
            "whatsapp", "WhatsApp Web", state, detail, last_at=wa_at,
            next_action=None if state == "ok" else
            "Peça à MI para entrar no WhatsApp e escaneie o QR "
            "uma vez na janela que abrir."))
    else:
        items.append(_item(
            "whatsapp", "WhatsApp Web", "attention", NO_RECORD,
            next_action="Peça à MI para entrar no WhatsApp para "
                        "verificar a sessão."))

    if model.get("api_key_configured"):
        proxy = " · proxy pelo backend ativo" \
            if model.get("model_proxy") else ""
        items.append(_item(
            "model", "Modelo/proxy", "ok",
            f"{model.get('model') or 'modelo sem registro'}{proxy}"))
    else:
        items.append(_item(
            "model", "Modelo/proxy", "down",
            "chave do modelo não configurada no backend",
            last_error="META_MUSE_API_KEY ausente no backend.",
            next_action="Defina META_MUSE_API_KEY nos Secrets do "
                        "backend e republique."))

    metrics = metrics_from_runs(runs, now)
    metrics["syncs_recent"] = len(syncs) or None
    metrics["syncs_recent_label"] = str(len(syncs)) if syncs else NO_RECORD
    if latest_sync:
        metrics["last_sync_counts"] = _sync_counts(latest_sync)
    else:
        metrics["last_sync_counts"] = None
    overall = ("down" if any(i["state"] == "down" for i in items)
               else "attention" if any(i["state"] == "attention"
                                       for i in items) else "ok")
    return {"generated_at": now.astimezone(timezone.utc).isoformat(),
            "overall": overall, "build": marker, "items": items,
            "metrics": metrics,
            "_alert_context": {
                "recent_sync_failures": recent_failures,
                "worker_age_seconds": worker.get("heartbeat_age_seconds"),
                "agent_age_seconds": agent_age,
                "agent_paired": bool(devices),
                "voice_reason_code": voice.get("reason_code"),
            }}


def alert_candidates(panel: dict, now: datetime) -> List[dict]:
    """Condições que viram aviso fixado, uma por condição/dia."""
    ctx = panel.get("_alert_context") or {}
    items = {i["key"]: i for i in panel.get("items") or []}
    day = now.astimezone(LOCAL_TZ).date().isoformat()
    out = []

    def add(key, title, body, action_label, prompt):
        out.append({"key": key, "alert_id": f"health:{key}:{day}",
                    "title": title, "body": body, "severity": "alta",
                    "tag": "mi-saude",
                    "suggested_actions": [{"label": action_label,
                                           "prompt": prompt}]})

    if (ctx.get("recent_sync_failures") or 0) >= 2:
        add("sync_failures", "Sincronização Telecontrol falhando",
            items.get("telecontrol_sync", {}).get("last_error")
            or "Duas ou mais sincronizações seguidas terminaram "
               "com erro.",
            "Sincronizar agora",
            "Sincroniza as ordens do Telecontrol Hisense e HQ do "
            "mês passado até hoje e me mostra o progresso.")
    worker_age = ctx.get("worker_age_seconds")
    if items.get("cloud_worker", {}).get("state") == "down" and \
            (worker_age is None
             or worker_age >= WORKER_SILENT_ALERT_SECONDS):
        add("worker_silent", "Worker em nuvem sem sinal",
            "O navegador da MI em nuvem não manda heartbeat. "
            "Tarefas pelo celular ficam na fila até ele voltar.",
            "Verificar de novo",
            "Verifica se o navegador da MI em nuvem está online.")
    agent_age = ctx.get("agent_age_seconds")
    if ctx.get("agent_paired") and agent_age is not None and \
            agent_age >= AGENT_OFFLINE_ALERT_SECONDS:
        add("agent_offline", "Agente do PC offline há muito tempo",
            "Sem o agente, WhatsApp Web e Telecontrol no PC ficam "
            "na fila. Confira se o PC pareado está ligado e o "
            "agente subiu no logon.",
            "Verificar agente",
            "Verifica se o agente do meu PC está online.")
    if ctx.get("voice_reason_code"):
        add("voice_error", "Voz da MI com erro",
            items.get("voice", {}).get("last_error")
            or items.get("voice", {}).get("detail")
            or "A ElevenLabs retornou erro.",
            "Testar voz", "Testa sua voz e me diz se está normal.")
    return out


async def _rows(collection, query, sort_key, limit):
    try:
        return await collection.find(query, {"_id": 0}).sort(
            sort_key, -1).to_list(limit)
    except Exception:
        return []


async def collect_panel(mongo_db, user_email: str,
                        now: Optional[datetime] = None) -> dict:
    import mi_cloud
    import mi_muse_provider
    import mi_voice_tts
    now = now or datetime.now(timezone.utc)
    worker = await mi_cloud.worker_status(mongo_db)
    devices = await _rows(
        mongo_db["mi_local_devices"],
        {"user_email": str(user_email or "").strip().lower(),
         "active": True}, "last_seen", 20)
    syncs = await _rows(mongo_db["mi_sync_progress"], {},
                        "started_at", 10)
    runs = await _rows(mongo_db["mi_runs"], {}, "created_at", 500)
    panel = aggregate(
        now=now, marker=build_marker(), worker=worker,
        devices=devices, syncs=syncs, runs=runs,
        voice=mi_voice_tts.voice_status(),
        model=mi_muse_provider.provider_config())
    panel["alerts"] = alert_candidates(panel, now)
    panel.pop("_alert_context", None)
    return panel


async def record_health_alerts(mongo_db, user_email: str,
                               panel: dict,
                               now: Optional[datetime] = None) -> int:
    """Grava avisos fixados sem duplicar (idempotente por alerta/dia)."""
    import mi_notices
    created = 0
    for alert in panel.get("alerts") or []:
        existing = None
        try:
            existing = await mongo_db[mi_notices.COLLECTION].find_one(
                {"user_email": str(user_email or "").strip().lower(),
                 "alert_id": alert["alert_id"]}, {"_id": 0, "id": 1})
        except Exception:
            existing = None
        if existing:
            continue
        notice = await mi_notices.record_notice(
            mongo_db, user_email, title=alert["title"],
            body=alert["body"], suggested_actions=alert["suggested_actions"],
            alert_id=alert["alert_id"], tag=alert["tag"],
            severity=alert["severity"])
        if notice:
            created += 1
    return created
