"""Secure pairing and task API for the MI Windows local computer agent."""
from __future__ import annotations

import hashlib
import secrets
import uuid
import base64
from datetime import datetime, timezone, timedelta
from typing import Optional
from pathlib import Path
import io
import os
import zipfile

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

import mi_muse_provider as muse

try:
    MAX_STEPS = max(5, min(80, int(os.getenv("MI_LOCAL_AGENT_MAX_STEPS", "30"))))
except ValueError:
    MAX_STEPS = 30
MAX_SCREENSHOT_BYTES = 25 * 1024 * 1024


def _now():
    return datetime.now(timezone.utc)


def _iso(value=None):
    return (value or _now()).isoformat()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _domain(value: str) -> str:
    from urllib.parse import urlparse
    raw = value if "://" in value else "https://" + value
    return (urlparse(raw).hostname or "").lower().removeprefix("www.")


class PairBody(BaseModel):
    code: str = Field(min_length=6, max_length=12)
    device_name: str = Field(default="MI Windows", min_length=1, max_length=80)


class ScreenshotBody(BaseModel):
    screenshot_b64: str = Field(min_length=16)
    mime_type: str = "image/png"
    page_url: str = ""
    page_title: str = ""
    call_id: Optional[str] = None
    acknowledged_safety_checks: list = Field(default_factory=list)


class PairingRoutes:
    pass


def setup_mi_local_agent_routes(api_router: APIRouter, mongo_db, require_admin):
    router = APIRouter(prefix="/mi-local-agent", tags=["mi-local-agent"])
    devices = mongo_db["mi_local_devices"]
    pairings = mongo_db["mi_local_pairings"]
    tasks = mongo_db["mi_edge_tasks"]

    async def _device(authorization: Optional[str] = Header(default=None)):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Token do agente ausente.")
        token = authorization[7:].strip()
        device = await devices.find_one({"token_hash": _hash(token), "active": True}, {"_id": 0})
        if not device:
            raise HTTPException(status_code=401, detail="Agente não pareado ou token revogado.")
        await devices.update_one({"id": device["id"]}, {"$set": {"last_seen": _iso()}})
        return device

    @router.post("/pairing-code")
    async def create_pairing_code(payload: dict = Depends(require_admin)):
        code = f"{secrets.randbelow(90000000) + 10000000}"
        await pairings.delete_many({"user_email": payload["email"]})
        await pairings.insert_one({
            "code_hash": _hash(code), "user_email": payload["email"],
            "expires_at": _now() + timedelta(minutes=5), "created_at": _iso(),
        })
        return {"code": code, "expires_in_seconds": 300}

    @router.post("/pair")
    async def pair_agent(body: PairBody):
        pairing = await pairings.find_one_and_delete({
            "code_hash": _hash(body.code.strip()), "expires_at": {"$gt": _now()},
        })
        if not pairing:
            raise HTTPException(status_code=400, detail="Código inválido, expirado ou já utilizado.")
        token = secrets.token_urlsafe(48)
        device_id = str(uuid.uuid4())
        await devices.insert_one({
            "id": device_id, "user_email": pairing["user_email"],
            "name": body.device_name.strip(), "token_hash": _hash(token),
            "active": True, "created_at": _iso(), "last_seen": _iso(),
        })
        return {"device_id": device_id, "device_name": body.device_name.strip(), "token": token}

    @router.get("/package.zip")
    async def download_agent_package(_: dict = Depends(require_admin)):
        root = Path(__file__).resolve().parent.parent / "local-agent"
        required = ["mi_local_agent.py", "requirements.txt", "setup.bat", "start.bat", "login.bat", "README.md"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in required:
                path = root / name
                if not path.is_file():
                    raise HTTPException(status_code=500, detail=f"Arquivo ausente: {name}")
                archive.write(path, f"mi-local-agent/{name}")
        from fastapi.responses import Response
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="mi-local-agent-windows.zip"'})

    @router.get("/status")
    async def agent_status(payload: dict = Depends(require_admin)):
        rows = await devices.find({"user_email": payload["email"], "active": True},
                                  {"_id": 0, "token_hash": 0}).sort("last_seen", -1).to_list(20)
        pending = await tasks.find(
            {"user_email": payload["email"], "source": "local_agent", "status": "awaiting_safety_approval"},
            {"_id": 0, "id": 1, "task": 1, "pending_safety_checks": 1, "created_at": 1},
        ).sort("created_at", 1).to_list(10)
        return {"connected": any(
            d.get("last_seen") and (_now() - datetime.fromisoformat(d["last_seen"])).total_seconds() < 45
            for d in rows
        ), "devices": rows, "pending_approvals": pending}

    @router.post("/revoke/{device_id}")
    async def revoke_device(device_id: str, payload: dict = Depends(require_admin)):
        res = await devices.update_one({"id": device_id, "user_email": payload["email"]},
                                       {"$set": {"active": False, "revoked_at": _iso()}})
        if not res.modified_count:
            raise HTTPException(status_code=404, detail="Dispositivo não encontrado.")
        return {"ok": True}

    @router.get("/next")
    async def next_task(device: dict = Depends(_device)):
        approved = await tasks.find_one_and_update(
            {"user_email": device["user_email"], "device_id": device["id"],
             "source": "local_agent", "status": "running", "safety_approved": True},
            {"$set": {"resume_approved": True, "updated_at": _iso()}, "$unset": {"safety_approved": ""}},
            sort=[("updated_at", 1)], return_document=ReturnDocument.AFTER,
            projection={"_id": 0, "page": 0, "log": 0},
        )
        if approved:
            await tasks.update_one({"id": approved["id"]}, {"$push": {"log": {
                "text": "Agente Windows reconectado e retomando a etapa previamente aprovada.",
                "kind": "step", "at": _iso(),
            }}})
            return {"task": approved}
        task = await tasks.find_one_and_update(
            {"user_email": device["user_email"], "source": "local_agent", "status": "queued",
             "$or": [{"device_id": None}, {"device_id": device["id"]}]},
            {"$set": {"status": "running", "device_id": device["id"], "claimed_at": _iso(),
                      "updated_at": _iso()}},
            sort=[("created_at", 1)], return_document=ReturnDocument.AFTER,
            projection={"_id": 0, "page": 0, "log": 0},
        )
        if task:
            await tasks.update_one({"id": task["id"]}, {"$push": {"log": {
                "text": "Computador Windows conectado: o agente assumiu a tarefa da fila.",
                "kind": "step", "at": _iso(),
            }}})
        return {"task": task}

    @router.post("/tasks/{task_id}/observe")
    async def observe(task_id: str, body: ScreenshotBody, device: dict = Depends(_device)):
        task = await tasks.find_one({"id": task_id, "device_id": device["id"],
                                     "user_email": device["user_email"], "status": "running"}, {"_id": 0})
        if not task:
            raise HTTPException(status_code=404, detail="Tarefa não encontrada ou não pertence a este agente.")
        page_url = (body.page_url or "").strip()
        if not page_url:
            raise HTTPException(status_code=400, detail="URL atual obrigatória para validar o domínio.")
        if page_url != "about:blank":
            from urllib.parse import urlparse
            parsed = urlparse(page_url)
            host = (parsed.hostname or "").lower().removeprefix("www.")
            allowed = task.get("domains") or []
            if not host or not any(host == d or host.endswith("." + d) for d in allowed):
                await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "A tarefa foi pausada porque a página abriu fora dos domínios autorizados.",
                "kind": "approval", "at": _iso(),
            }}, "$set": {"status": "paused", "pause_reason": "domain_not_allowed"}})
                raise HTTPException(status_code=403, detail="Domínio fora da lista autorizada. Tarefa pausada.")
            manual_page_text = (parsed.netloc + parsed.path + parsed.query + " " + body.page_title).lower()
            if "manual" in manual_page_text or "manuais" in manual_page_text:
                await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "A tarefa foi pausada: a tela foi identificada como manual técnico confidencial e não será enviada à Meta.",
                "kind": "approval", "at": _iso(),
            }}, "$set": {"status": "paused", "pause_reason": "confidential_manual"}})
                raise HTTPException(status_code=403, detail="Tela de manual técnico bloqueada; captura não enviada à Meta.")
        try:
            raw = base64.b64decode(body.screenshot_b64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="Screenshot base64 inválido.")
        if len(raw) > MAX_SCREENSHOT_BYTES:
            raise HTTPException(status_code=413, detail="Screenshot excede 25 MiB.")
        await tasks.update_one({"id": task_id}, {"$push": {"log": {
            "text": "Captura de tela recebida pelo agente Windows; verificando a próxima etapa com Meta Muse.",
            "kind": "step", "at": _iso(),
        }}, "$set": {"updated_at": _iso()}})
        try:
            if not task.get("muse_response_id"):
                result = await muse.start_computer_use(
                    task["task"], raw, muse.computer_use_instructions(
                        "Domínios autorizados: " + ", ".join(task.get("domains") or [])
                    ), mime_type=body.mime_type,
                )
            else:
                if not body.call_id:
                    raise HTTPException(status_code=400, detail="call_id é obrigatório para continuar.")
                result = await muse.continue_computer_use(
                    task["muse_response_id"], body.call_id, raw,
                    acknowledged_safety_checks=body.acknowledged_safety_checks,
                    mime_type=body.mime_type,
                )
        except muse.MuseConfigurationError as exc:
            message = str(exc)
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "Execução interrompida: a configuração do Meta Muse não está disponível.",
                "kind": "error", "at": _iso(),
            }}, "$set": {
                "status": "error", "summary": message, "finished_at": _iso(), "updated_at": _iso(),
            }})
            await _report_result(mongo_db, task, message)
            raise HTTPException(status_code=424, detail=message)
        except muse.MuseAPIError as exc:
            message = str(exc)
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "Execução interrompida: o Meta Muse retornou uma falha. A tarefa não foi declarada como concluída.",
                "kind": "error", "at": _iso(),
            }}, "$set": {
                "status": "error", "summary": message, "finished_at": _iso(), "updated_at": _iso(),
            }})
            await _report_result(mongo_db, task, message)
            raise HTTPException(status_code=502, detail=message)
        await tasks.update_one({"id": task_id}, {"$set": {
            "muse_response_id": result.get("response_id"), "muse_last_message": result.get("message", ""),
            "muse_updated_at": _iso(), "updated_at": _iso(),
        }, "$inc": {"steps": 1}})
        if (task.get("steps") or 0) + 1 >= MAX_STEPS:
            final = "Limite de passos atingido. Divida a tarefa em etapas menores."
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "Limite de etapas atingido. A tarefa foi interrompida e não foi marcada como concluída.",
                "kind": "error", "at": _iso(),
            }}, "$set": {"status": "error", "summary": final, "finished_at": _iso()}})
            await _report_result(mongo_db, task, final)
            return {"done": True, "message": final, "computer_calls": []}
        calls = result.get("computer_calls") or []
        if not calls:
            final = result.get("message") or "O Muse encerrou sem confirmar visualmente a conclusão."
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "Meta Muse encerrou a análise visual. O backend está verificando o resultado final.",
                "kind": "step", "at": _iso(),
            }}})
            incomplete = result.get("status") == "incomplete"
            status = "error" if incomplete or not result.get("message") else "done"
            if incomplete:
                final = "A resposta do Muse ficou incompleta. Divida a tarefa em etapas menores e tente novamente."
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "Tarefa encerrada pelo Meta Muse. Status registrado pelo backend: " + status + ".",
                "kind": "error" if status == "error" else "step", "at": _iso(),
            }}, "$set": {
                "status": status, "summary": final, "finished_at": _iso(), "updated_at": _iso(),
            }})
            await _report_result(mongo_db, task, final)
            return {"done": True, "message": final, "computer_calls": []}
        call = calls[0]
        if call.get("pending_safety_checks"):
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "Meta Muse solicitou uma aprovação de segurança. A execução está aguardando decisão humana.",
                "kind": "approval", "at": _iso(),
            }}})
            await tasks.update_one({"id": task_id}, {"$set": {
                "status": "awaiting_safety_approval", "pending_safety_checks": call["pending_safety_checks"],
                "pending_call_id": call.get("call_id"), "pending_actions": call.get("actions"),
            }})
            return {"done": False, "needs_approval": True, "safety_checks": call["pending_safety_checks"],
                    "call_id": call.get("call_id"), "computer_calls": []}
        await tasks.update_one({"id": task_id}, {"$push": {"log": {
            "text": "Meta Muse definiu a próxima etapa visual. O agente Windows está executando e enviará uma nova captura para verificação.",
            "kind": "step", "at": _iso(),
        }}, "$set": {
            "pending_call_id": call.get("call_id"), "pending_actions": call.get("actions"),
        }})
        return {"done": False, "needs_approval": False, "call_id": call.get("call_id"),
                "computer_calls": call.get("actions") or []}

    @router.post("/tasks/{task_id}/safety-decision")
    async def safety_decision(task_id: str, decision: str, payload: dict = Depends(require_admin)):
        task = await tasks.find_one({"id": task_id, "user_email": payload["email"],
                                     "status": "awaiting_safety_approval"}, {"_id": 0})
        if not task:
            raise HTTPException(status_code=404, detail="Tarefa sem aprovação pendente.")
        if decision == "deny":
            await tasks.update_one({"id": task_id}, {"$push": {"log": {
                "text": "A aprovação foi negada pelo administrador. A tarefa foi pausada sem executar essa etapa.",
                "kind": "approval", "at": _iso(),
            }}, "$set": {"status": "paused", "safety_denied": True}})
            await _report_result(mongo_db, task, "A etapa foi negada pelo administrador. A tarefa foi pausada sem executar essa ação.")
            return {"ok": True, "status": "paused"}
        if decision != "approve":
            raise HTTPException(status_code=400, detail="Decisão inválida.")
        await tasks.update_one({"id": task_id}, {"$push": {"log": {
            "text": "A etapa de segurança foi aprovada pelo administrador. O agente poderá retomá-la.",
            "kind": "approval", "at": _iso(),
        }}, "$set": {
            "status": "running", "approved_safety_checks": task.get("pending_safety_checks") or [],
            "pending_safety_checks": [], "safety_approved": True,
        }})
        return {"ok": True, "status": "approved", "call_id": task.get("pending_call_id"),
                "actions": task.get("pending_actions") or []}

    @router.get("/tasks/{task_id}")
    async def get_task_progress(task_id: str, payload: dict = Depends(require_admin)):
        task = await tasks.find_one(
            {"id": task_id, "user_email": payload["email"], "source": "local_agent"},
            {"_id": 0, "id": 1, "status": 1, "summary": 1, "steps": 1, "log": 1,
             "updated_at": 1, "pending_safety_checks": 1},
        )
        if not task:
            raise HTTPException(status_code=404, detail="Tarefa local não encontrada.")
        log = task.get("log") or []
        return {
            "id": task["id"], "status": task.get("status"), "summary": task.get("summary"),
            "steps": task.get("steps") or 0, "events": log[-40:],
            "results_count": task.get("results_count") or 0,
            "pending_safety_checks": task.get("pending_safety_checks") or [],
            "updated_at": task.get("updated_at"),
        }

    @router.get("/task-approval/{task_id}")
    async def task_approval(task_id: str, payload: dict = Depends(require_admin)):
        task = await tasks.find_one({"id": task_id, "user_email": payload["email"]},
                                    {"_id": 0, "id": 1, "status": 1, "pending_safety_checks": 1,
                                     "pending_actions": 1, "summary": 1})
        if not task:
            raise HTTPException(status_code=404, detail="Tarefa não encontrada.")
        return task

    @router.post("/tasks/{task_id}/result")
    async def task_result(task_id: str, body: dict, device: dict = Depends(_device)):
        task = await tasks.find_one({"id": task_id, "device_id": device["id"],
                                     "user_email": device["user_email"]}, {"_id": 0})
        if not task:
            raise HTTPException(status_code=404, detail="Tarefa não encontrada.")
        expected_call = task.get("pending_call_id")
        if expected_call and body.get("call_id") != expected_call:
            raise HTTPException(status_code=409, detail="Resultado não corresponde à ação pendente.")
        if body.get("error"):
            status, summary = "error", str(body["error"])[:2000]
        else:
            status, summary = "running", "Ação executada; aguardando nova observação."
        await tasks.update_one({"id": task_id}, {"$push": {"log": {
            "text": ("O agente Windows reportou uma falha na etapa: " if status == "error" else "A ação foi enviada ao navegador; aguardando nova captura para confirmar o resultado."),
            "kind": "error" if status == "error" else "step", "at": _iso(),
        }}, "$set": {
            "status": status, "last_driver_result": summary, "updated_at": _iso(),
            "pending_call_id": None, "pending_actions": None,
            "approved_safety_checks": [],
        }})
        if status == "error":
            await _report_result(mongo_db, task, "A execução foi interrompida: " + summary)
        return {"ok": True, "status": status, "summary": summary}

    api_router.include_router(router)


async def queue_task(mongo_db, payload: dict, task: str, domains: list, conversation_id: str = None) -> str:
    if not task or not task.strip():
        raise ValueError("Tarefa vazia.")
    user_email = (payload or {}).get("email")
    normalized_domains = sorted({_domain(str(d)) for d in domains or [] if str(d).strip()})
    if not normalized_domains:
        raise ValueError("A tarefa do navegador precisa informar pelo menos um domínio autorizado.")
    device = await mongo_db["mi_local_devices"].find_one(
        {"user_email": user_email, "active": True}, {"_id": 0, "id": 1, "last_seen": 1},
        sort=[("last_seen", -1)],
    )
    if device:
        try:
            online = (_now() - datetime.fromisoformat(device.get("last_seen") or "")).total_seconds() < 45
        except Exception:
            online = False
        if not online:
            device = None
    tid = str(uuid.uuid4())
    await mongo_db["mi_edge_tasks"].insert_one({
        "id": tid, "user_email": user_email, "task": task.strip()[:4000],
        "status": "queued", "domains": normalized_domains,
        "log": [{"text": "Tarefa recebida e adicionada à fila do agente Windows.", "kind": "user", "at": _iso()}],
        "results": [], "proposed_actions": [], "steps": 0, "page": {},
        "created_at": _iso(), "updated_at": _iso(), "source": "local_agent",
        "conversation_id": conversation_id, "device_id": device.get("id") if device else None,
    })
    return tid


async def _report_result(mongo_db, task: dict, result: str):
    conversation_id = task.get("conversation_id")
    if not conversation_id:
        return
    now = _iso()
    await mongo_db["mi_messages"].insert_one({
        "id": str(uuid.uuid4()), "conversation_id": conversation_id, "role": "assistant",
        "content": "**MI — resultado da execução no computador local**\n\n" + result[:8000],
        "actions": [], "created_at": now,
    })
    await mongo_db["mi_conversations"].update_one(
        {"id": conversation_id}, {"$set": {"updated_at": now}},
    )
