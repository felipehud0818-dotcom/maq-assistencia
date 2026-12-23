"""Cloud browser routing, session opt-in and task queueing for MI.

Executor preference: API/integration > cloud browser > local PC > user.
A task targets ``auto`` (default), ``cloud`` or ``local``. With the PC off,
``auto`` falls back to the cloud when the cloud worker is enabled.

Logged-in cloud sessions are opt-in per user (decision still open with the
owner): without opt-in every cloud run uses an ephemeral profile that is
deleted afterwards. With opt-in the profile persists in an isolated
directory and can be wiped at any time ("encerrar sessões").

Credentials never pass through the model and are never stored here. The
vault interface below is a documented stub: a real implementation must use
envelope encryption with the key outside the database and fill credentials
inside the executor only.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

import mi_orchestrator as orch

TARGETS = {"auto", "cloud", "local"}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "sim")


def cloud_enabled() -> bool:
    return _env_bool("MI_CLOUD_BROWSER_ENABLED", False)


def profile_base_dir() -> Path:
    return Path(os.getenv("MI_CLOUD_PROFILE_DIR", "/data/mi-cloud-profiles"))


def work_base_dir() -> Path:
    return Path(os.getenv("MI_CLOUD_WORK_DIR", "/data/mi-cloud-work"))


def max_concurrent() -> int:
    try:
        return max(1, min(8, int(os.getenv("MI_CLOUD_MAX_CONCURRENT", "2"))))
    except ValueError:
        return 2


def session_timeout_seconds() -> int:
    try:
        return max(60, min(7200, int(os.getenv("MI_CLOUD_SESSION_TIMEOUT", "1800"))))
    except ValueError:
        return 1800


def choose_executor(target: str = "auto", *, local_online: bool = False,
                    cloud_available: Optional[bool] = None,
                    has_integration: bool = False) -> Dict[str, Any]:
    """Decide where a browser task runs. Pure function, unit-tested."""
    target = str(target or "auto").lower()
    if target not in TARGETS:
        raise ValueError("Alvo inválido: use auto, cloud ou local.")
    if cloud_available is None:
        cloud_available = cloud_enabled()
    if has_integration and target == "auto":
        return {"executor": "integration",
                "reason": "Existe integração/API para esta tarefa; tela é o último recurso."}
    if target == "local":
        return {"executor": "local",
                "reason": "Usuário pediu o computador local." if local_online
                else "Usuário pediu o computador local; aguardará o PC conectar."}
    if target == "cloud":
        if cloud_available:
            return {"executor": "cloud", "reason": "Usuário pediu o navegador em nuvem."}
        return {"executor": "local",
                "reason": "Navegador em nuvem desativado; usando o computador local."}
    # auto: cloud first (works with PC off), local as fallback.
    if cloud_available:
        return {"executor": "cloud",
                "reason": "Navegador em nuvem disponível; roda em segundo plano."}
    if local_online:
        return {"executor": "local",
                "reason": "Nuvem desativada; computador local conectado."}
    return {"executor": "local",
            "reason": "Nuvem desativada e PC desconectado; tarefa aguardará na fila."}


def profile_dir_for(user_email: str, base: Optional[Path] = None) -> Path:
    digest = hashlib.sha256(str(user_email or "").lower().encode()).hexdigest()[:32]
    return (base or profile_base_dir()) / digest


async def get_session_opt_in(mongo_db, user_email: str) -> bool:
    doc = await mongo_db["mi_cloud_profiles"].find_one(
        {"user_email": user_email}, {"_id": 0})
    return bool(doc and doc.get("session_opt_in"))


async def set_session_opt_in(mongo_db, user_email: str, opt_in: bool) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    await mongo_db["mi_cloud_profiles"].update_one(
        {"user_email": user_email},
        {"$set": {"user_email": user_email, "session_opt_in": bool(opt_in),
                  "updated_at": now}},
        upsert=True)
    if not opt_in:
        clear_profile(user_email)
    return {"session_opt_in": bool(opt_in), "updated_at": now}


def clear_profile(user_email: str, base: Optional[Path] = None) -> bool:
    """Wipe the persistent cloud profile (encerrar sessões)."""
    path = profile_dir_for(user_email, base)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
        return True
    return False


class CredentialVault(Protocol):
    """Interface for a future credential vault. No implementation ships yet.

    A real vault must: encrypt with envelope encryption (key outside the
    database), scope credentials per user/company/domain, fill them inside
    the executor only, never expose values to the model or logs, and support
    revocation. Until then, login/MFA pauses for the user.
    """

    async def fill(self, *, user_email: str, domain: str, driver: Any) -> bool:
        ...


class NoVault:
    async def fill(self, *, user_email: str, domain: str, driver: Any) -> bool:
        return False


async def local_online(mongo_db, user_email: str) -> bool:
    device = await mongo_db["mi_local_devices"].find_one(
        {"user_email": user_email, "active": True},
        {"_id": 0, "id": 1, "last_seen": 1}, sort=[("last_seen", -1)])
    if not device:
        return False
    try:
        seen = datetime.fromisoformat(device.get("last_seen") or "")
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - seen).total_seconds() < 45


async def queue_browser_task(mongo_db, payload: dict, task: str, domains: list,
                             conversation_id: str = None, max_steps: int = None,
                             target: str = "auto",
                             upload_artifact_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """Queue a browser task on the chosen executor.

    Returns {"task_id", "run_id", "executor", "reason"}. Local tasks keep the
    legacy document the Windows agent polls; cloud tasks create an
    orchestrator run (route browser_cloud) plus a mirror task document the
    cloud worker and the progress UI share.
    """
    import mi_local_agent
    if not task or not task.strip():
        raise ValueError("Tarefa vazia.")
    user_email = (payload or {}).get("email")
    normalized = sorted({mi_local_agent._domain(str(d))
                         for d in domains or [] if str(d).strip()})
    if not normalized:
        raise ValueError("A tarefa do navegador precisa informar pelo menos um domínio autorizado.")
    if normalized == ["web.whatsapp.com"]:
        # WhatsApp Web é só no PC local: QR code precisa da janela
        # visível e a sessão fica no perfil do computador do usuário.
        import mi_local_agent as _local
        tid = await _local.queue_whatsapp_task(
            mongo_db, payload, {"action": "ler", "term": task.strip()[:200]},
            conversation_id=conversation_id)
        doc = await mongo_db["mi_edge_tasks"].find_one(
            {"id": tid}, {"_id": 0, "run_id": 1})
        return {"task_id": tid, "run_id": (doc or {}).get("run_id"),
                "executor": "local",
                "reason": "WhatsApp Web roda só no PC local (QR code e "
                          "sessão no computador do usuário)."}
    decision = choose_executor(target, local_online=await local_online(mongo_db, user_email))
    executor = decision["executor"]
    if executor == "local":
        tid = await mi_local_agent.queue_task(
            mongo_db, payload, task, normalized, conversation_id,
            max_steps=max_steps, target=target, executor="local")
        doc = await mongo_db["mi_edge_tasks"].find_one({"id": tid}, {"_id": 0, "run_id": 1})
        online = await local_online(mongo_db, user_email)
        return {"task_id": tid, "run_id": (doc or {}).get("run_id"),
                "executor": "local", "reason": decision["reason"],
                "background": True, "agent_online": online,
                "queued_reason": None if online else
                "PC pareado offline; a tarefa fica na fila e retoma "
                "sozinha quando ele conectar (nuvem indisponível para "
                "esta tarefa)."}
    budget_steps = max(5, min(200, int(max_steps or 60)))
    tid = str(uuid.uuid4())
    orchestrator = orch.Orchestrator(
        orch.MongoStore(mongo_db), lease_seconds=360)
    run = await orchestrator.create_run(
        objective=task.strip(), user_email=user_email,
        conversation_id=conversation_id, route="browser_cloud",
        budget={"max_steps": budget_steps,
                "max_seconds": session_timeout_seconds()},
        metadata={"task_id": tid, "domains": normalized, "source": "cloud_agent",
                  "target": target, "executor": "cloud",
                  "upload_artifact_ids": list(upload_artifact_ids or [])[:10]})
    now = datetime.now(timezone.utc).isoformat()
    await mongo_db["mi_edge_tasks"].insert_one({
        "id": tid, "user_email": user_email, "task": task.strip()[:4000],
        "status": "queued", "domains": normalized,
        "log": [{"text": "Tarefa recebida e adicionada à fila do navegador em nuvem.",
                 "kind": "user", "at": now}],
        "results": [], "proposed_actions": [], "steps": 0, "page": {},
        "created_at": now, "updated_at": now, "source": "cloud_agent",
        "conversation_id": conversation_id, "device_id": None,
        "run_id": run["id"], "max_steps": budget_steps,
        "action_signatures": [], "cancel_requested": False,
        "target": target, "executor": "cloud", "mode": "hybrid",
    })
    return {"task_id": tid, "run_id": run["id"], "executor": "cloud",
            "reason": decision["reason"], "background": True,
            "agent_online": await local_online(mongo_db, user_email),
            "queued_reason": None}
