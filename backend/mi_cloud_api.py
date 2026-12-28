"""Worker de nuvem via HTTPS autenticado (opção 2 — sem Mongo direto).

Contexto: o worker roda fora do Emergent (Railway) e o cluster Mongo do
Emergent bloqueia IPs externos, então o worker não alcança o banco. Em
vez de migrar banco (nenhum dado pode sumir), o worker fala com o
backend publicado por HTTPS:

- backend expõe ``/api/mi/cloud-worker/*`` autenticado por segredo
  compartilhado ``MI_CLOUD_WORKER_TOKEN`` (comparação em tempo
  constante; sem token no servidor, tudo é recusado);
- worker com ``MI_CLOUD_BACKEND_URL`` + ``MI_CLOUD_WORKER_TOKEN`` não
  precisa de ``MONGO_URL``/``DB_NAME`` nem de ``MI_VAULT_KEY``: fila,
  heartbeat, checkpoint, aprovações, artefatos, comandos de perfil,
  agendamentos, push e cofre passam pela API. A senha do cofre só é
  decifrada no backend após aprovação registrada e viaja uma vez, por
  HTTPS, direto para o executor que preenche o login — nunca para o
  modelo, log ou chat;
- modo Mongo direto continua existindo para quem tem banco acessível.

A superfície de dados é fechada: coleções em allowlist (nunca a do
cofre), operações find/insert/update com operadores validados, claim
de tarefa atômico (dois workers nunca pegam a mesma run) e
idempotência por ``op_id`` para retry de rede não duplicar efeito.
"""
from __future__ import annotations

import asyncio
import copy
import hmac
import json
import logging
import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request

import mi_cloud
import mi_muse_provider as muse_provider
import mi_orchestrator as orch

logger = logging.getLogger("mi_cloud_api")

TOKEN_ENV = "MI_CLOUD_WORKER_TOKEN"
BACKEND_URL_ENV = "MI_CLOUD_BACKEND_URL"
OPS_COLLECTION = "mi_cloud_worker_ops"

# Coleções que o worker pode tocar pela API. Fora da lista de propósito:
# cofre (envelopes), push subscriptions, memória, usuários e qualquer
# coleção do sistema — o worker só enxerga o estado das próprias tarefas.
ALLOWED_COLLECTIONS = {
    "mi_edge_tasks", "mi_runs", "mi_run_steps", "mi_run_events",
    "mi_approvals", "mi_run_actions", "mi_messages", "mi_conversations",
    "mi_cloud_profiles", "mi_artifacts", "mi_browser_profiles",
}
_QUERY_OPERATORS = {"$in", "$nin", "$or", "$and", "$gt", "$gte", "$lt",
                    "$lte", "$ne", "$exists"}
_UPDATE_OPERATORS = {"$set", "$push", "$inc", "$setOnInsert", "$unset"}
_MAX_PAYLOAD_BYTES = 24 * 1024 * 1024  # artefato de até 10 MiB em base64
_MAX_MODEL_PAYLOAD_BYTES = 12 * 1024 * 1024  # observação + ferramentas

# Proxy do modelo: o worker manda o pedido, o backend chama a Meta com
# a chave/modelo dele (cérebro central). Chave, modelo e URL nunca vêm
# do worker — se vierem, são descartados.
MODEL_REQUEST_KEYS = {
    "instructions", "input", "tools", "tool_choice",
    "parallel_tool_calls", "reasoning", "max_output_tokens",
    "previous_response_id",
}


def model_direct_enabled() -> bool:
    """Modo direto (chave no worker) só com opt-in explícito."""
    return (os.getenv("MI_CLOUD_MODEL_DIRECT") or "").strip().lower() in (
        "1", "true", "yes", "on")


def sanitize_model_request(body: dict) -> Dict[str, Any]:
    """Valida o pedido do worker; modelo fixo do backend, sem segredo."""
    request = body.get("request") if isinstance(body, dict) else None
    if not isinstance(request, dict) or not request:
        raise ValueError("Pedido de modelo inválido.")
    clean = {k: v for k, v in request.items() if k in MODEL_REQUEST_KEYS}
    if not clean.get("input"):
        raise ValueError("Pedido de modelo sem entrada.")
    if not isinstance(clean["input"], list) or len(clean["input"]) > 200:
        raise ValueError("Entrada do modelo inválida.")
    tools = clean.get("tools")
    if tools is not None and (not isinstance(tools, list)
                              or len(tools) > 64):
        raise ValueError("Ferramentas do modelo inválidas.")
    reasoning = clean.get("reasoning")
    if reasoning is not None:
        effort = reasoning.get("effort") if isinstance(reasoning, dict) \
            else None
        muse_provider.validate_reasoning_effort(effort)
        clean["reasoning"] = {"effort": effort} if effort else {}
        if not clean["reasoning"]:
            clean.pop("reasoning")
    if clean.get("max_output_tokens") is not None:
        clean["max_output_tokens"] = max(
            256, min(int(clean["max_output_tokens"]), 32000))
    if clean.get("previous_response_id") is not None:
        clean["previous_response_id"] = str(
            clean["previous_response_id"])[:200]
    return clean

_claim_lock = asyncio.Lock()
_schedule_lock = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso() -> str:
    return _now().isoformat()


def worker_token() -> str:
    return (os.getenv(TOKEN_ENV) or "").strip()


def backend_url() -> str:
    return (os.getenv(BACKEND_URL_ENV) or "").strip().rstrip("/")


def api_mode_configured() -> bool:
    return bool(backend_url() and worker_token())


def verify_worker_token(provided: Optional[str]) -> bool:
    """True só com token configurado no servidor e conferindo."""
    expected = worker_token()
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(provided).strip(), expected)


# ---------------------------------------------------------------------------
# Backend: operações sobre o Mongo (só o backend acessa o banco)
# ---------------------------------------------------------------------------

def _validate_operators(node: Any, allowed: set, path: str = "") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).startswith("$") and key not in allowed:
                raise ValueError(f"Operador não permitido: {key}")
            _validate_operators(value, allowed, path + "/" + str(key))
    elif isinstance(node, list):
        for item in node:
            _validate_operators(item, allowed, path)


def _clean(doc: Any) -> Any:
    if isinstance(doc, dict):
        return {k: _clean(v) for k, v in doc.items() if k != "_id"}
    if isinstance(doc, list):
        return [_clean(v) for v in doc]
    return doc


async def db_operation(mongo_db, body: dict) -> Dict[str, Any]:
    """find_one/find/insert_one/update_one em coleção da allowlist."""
    collection = str(body.get("collection") or "")
    if collection not in ALLOWED_COLLECTIONS:
        raise ValueError(f"Coleção não permitida para o worker: {collection}")
    op = str(body.get("op") or "")
    query = body.get("query") or {}
    if not isinstance(query, dict):
        raise ValueError("query inválida")
    _validate_operators(query, _QUERY_OPERATORS)
    col = mongo_db[collection]
    if op == "find_one":
        projection = body.get("projection") or {"_id": 0}
        sort = body.get("sort")
        kwargs = {"sort": [(str(sort[0]), int(sort[1]))]} if sort else {}
        doc = await col.find_one(query, projection, **kwargs)
        return {"doc": _clean(doc)}
    if op == "find":
        projection = body.get("projection") or {"_id": 0}
        cursor = col.find(query, projection)
        sort = body.get("sort")
        if sort:
            cursor = cursor.sort(str(sort[0]), int(sort[1]))
        limit = max(1, min(500, int(body.get("limit") or 100)))
        return {"docs": _clean(await cursor.to_list(limit))}
    if op == "insert_one":
        doc = body.get("doc") or {}
        if not isinstance(doc, dict) or not doc:
            raise ValueError("doc inválido")
        _validate_operators(doc, set())
        await col.insert_one(copy.deepcopy(doc))
        return {"ok": True}
    if op == "update_one":
        update = body.get("update") or {}
        if not isinstance(update, dict) or not update:
            raise ValueError("update inválido")
        _validate_operators(update, _UPDATE_OPERATORS)
        result = await col.update_one(
            query, copy.deepcopy(update), upsert=bool(body.get("upsert")))
        return {"ok": True,
                "matched_count": int(getattr(result, "matched_count", 0) or 0),
                "modified_count": int(getattr(result, "modified_count", 0) or 0)}
    raise ValueError(f"Operação não permitida: {op}")


async def _atomic_claim(mongo_db, run: dict, worker_id: str) -> Optional[dict]:
    """queued -> running de forma atômica; None se outro worker pegou."""
    now = _now()
    fields = {
        "status": "running", "worker_id": worker_id,
        "attempts": int(run.get("attempts") or 0) + 1,
        "heartbeat_at": _iso(),
        "lease_expires_at": (now + timedelta(seconds=360)).isoformat(),
        "next_retry_at": None, "updated_at": _iso(),
    }
    col = mongo_db["mi_runs"]
    find_one_and_update = getattr(col, "find_one_and_update", None)
    if find_one_and_update is not None:
        try:
            from pymongo import ReturnDocument
            updated = await find_one_and_update(
                {"id": run["id"], "status": "queued"},
                {"$set": fields}, projection={"_id": 0},
                return_document=ReturnDocument.AFTER)
            return _clean(updated)
        except Exception:
            pass  # cai para o caminho com trava (processo único)
    async with _claim_lock:
        fresh = await col.find_one({"id": run["id"]}, {"_id": 0})
        if not fresh or fresh.get("status") != "queued":
            return None
        await col.update_one({"id": run["id"]}, {"$set": fields})
        return {**fresh, **fields}


async def claim_next_run(mongo_db, worker_id: str) -> Optional[dict]:
    """Retoma órfãs e reivindica a próxima run browser_cloud (sem duplicar)."""
    orchestrator = orch.Orchestrator(orch.MongoStore(mongo_db),
                                     lease_seconds=360)
    await orchestrator.resume_orphans()
    candidates = await orchestrator.store.list_runs(
        statuses=["queued"], routes=["browser_cloud"], limit=50)
    now = _now()
    for run in candidates:
        retry_at = orch._parse(run.get("next_retry_at"))
        if retry_at and retry_at > now:
            continue
        if run.get("cancel_requested"):
            try:
                await orchestrator.transition(run["id"], "cancelled")
            except Exception:
                pass
            continue
        claimed = await _atomic_claim(mongo_db, run, worker_id)
        if claimed:
            await orchestrator._event(claimed["id"], "run.running",
                                      {"worker_id": worker_id,
                                       "via": "cloud_worker_api"})
            return claimed
    return None


async def claim_profile_commands(mongo_db, worker_id: str) -> List[dict]:
    """Comandos de apagar perfil pendentes, reivindicados por este worker."""
    col = mongo_db[mi_cloud.PROFILE_COMMANDS_COLLECTION]
    stale_before = (_now() - timedelta(minutes=10)).isoformat()
    rows = await col.find(
        {"action": "clear_profile", "status": {"$in": ["pending", "processing"]}},
        {"_id": 0}).to_list(50)
    claimed = []
    for row in rows:
        if row.get("status") == "processing" and \
                str(row.get("claimed_at") or "") > stale_before and \
                row.get("claimed_by") != worker_id:
            continue
        await col.update_one({"id": row["id"]}, {"$set": {
            "status": "processing", "claimed_by": worker_id,
            "claimed_at": _iso()}})
        claimed.append({**row, "status": "processing",
                        "claimed_by": worker_id})
    return claimed


async def ack_profile_command(mongo_db, command_id: str,
                              profile_existed: bool) -> Dict[str, Any]:
    await mongo_db[mi_cloud.PROFILE_COMMANDS_COLLECTION].update_one(
        {"id": command_id},
        {"$set": {"status": "done", "profile_existed": bool(profile_existed),
                  "done_at": _iso()}})
    return {"ok": True}


async def fire_due_schedules(mongo_db) -> Dict[str, Any]:
    """Dispara agendamentos devidos no backend (janela consumida 1 vez)."""
    import mi_schedules
    fired = 0
    async with _schedule_lock:
        service = mi_schedules.ScheduleService(
            mi_schedules.MongoScheduleStore(mongo_db))
        for schedule in await service.due():
            # Consome a janela antes de disparar: retry/outro worker não
            # duplica o disparo (no pior caso, um disparo se perde e fica
            # registrado no log, nunca sai duas vezes).
            await service.mark_fired(schedule, None)
            run_id = None
            try:
                if schedule.get("domains"):
                    queued = await mi_cloud.queue_browser_task(
                        mongo_db, {"email": schedule["user_email"]},
                        schedule["objective"], schedule["domains"],
                        schedule.get("conversation_id"),
                        target=schedule.get("target") or "auto")
                    run_id = queued.get("run_id")
                elif schedule.get("conversation_id"):
                    await mongo_db["mi_messages"].insert_one({
                        "id": str(uuid.uuid4()),
                        "conversation_id": schedule["conversation_id"],
                        "role": "assistant",
                        "content": "**MI — lembrete agendado**\n\n"
                                   + schedule["objective"][:2000],
                        "actions": [], "created_at": _iso()})
                fired += 1
            except Exception:
                logger.exception("Falha ao disparar agendamento %s",
                                 schedule.get("id"))
            if run_id:
                await mongo_db["mi_schedules"].update_one(
                    {"id": schedule["id"]}, {"$set": {"last_run_id": run_id}})
    return {"ok": True, "fired": fired}


async def _dedupe(mongo_db, op_id: Optional[str], execute) -> Any:
    """Retry de rede com o mesmo op_id devolve a resposta já produzida."""
    if not op_id:
        return await execute()
    col = mongo_db[OPS_COLLECTION]
    existing = await col.find_one({"id": op_id}, {"_id": 0})
    if existing is not None:
        return existing.get("response")
    response = await execute()
    try:
        await col.insert_one({"id": op_id, "response": copy.deepcopy(response),
                              "created_at": _iso()})
    except Exception:
        pass  # corrida de dedupe: a outra resposta vale
    return response


def setup_cloud_worker_routes(api_router, mongo_db) -> None:
    """Rotas internas do worker. Token nunca vai para o frontend."""

    def _auth(request: Request) -> None:
        if not worker_token():
            raise HTTPException(
                status_code=503,
                detail="API do worker desligada: defina "
                       "MI_CLOUD_WORKER_TOKEN no backend e reinicie.")
        provided = request.headers.get("x-mi-cloud-worker-token") or ""
        if not provided:
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                provided = auth[7:]
        if not verify_worker_token(provided):
            raise HTTPException(status_code=401,
                                detail="Token do worker inválido.")

    async def _body(request: Request,
                    max_bytes: int = _MAX_PAYLOAD_BYTES) -> dict:
        raw = await request.body()
        if len(raw) > max_bytes:
            raise HTTPException(status_code=413, detail="Payload grande demais.")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(status_code=400, detail="JSON inválido.")
        return body if isinstance(body, dict) else {}

    @api_router.post("/mi/cloud-worker/heartbeat")
    async def worker_heartbeat(request: Request):
        _auth(request)
        body = await _body(request)
        await mi_cloud.record_worker_heartbeat(
            mongo_db, str(body.get("worker_id") or "cloud-api")[:80])
        return {"ok": True, "worker_online": True}

    @api_router.post("/mi/cloud-worker/model")
    async def worker_model(request: Request):
        """Proxy do modelo: backend chama a Meta, worker só executa.

        Sem dedupe: chamada de modelo não é idempotente e a resposta
        não fica gravada. Erro da Meta volta nomeado (status/código/
        tipo), sem chave nem conteúdo do pedido no log.
        """
        _auth(request)
        body = await _body(request, _MAX_MODEL_PAYLOAD_BYTES)
        try:
            model_request = sanitize_model_request(body)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail={
                "kind": "invalid_request", "message": str(exc)[:300]})
        logger.info(
            "Proxy do modelo: ferramentas=%s reasoning=%s "
            "previous_response_id=%s max_output_tokens=%s",
            len(model_request.get("tools") or []),
            (model_request.get("reasoning") or {}).get("effort"),
            bool(model_request.get("previous_response_id")),
            model_request.get("max_output_tokens"))
        try:
            response = await muse_provider.create_response_raw(model_request)
        except muse_provider.MuseConfigurationError as exc:
            raise HTTPException(status_code=503, detail={
                "kind": "configuration", "message": str(exc)[:300]})
        except muse_provider.MuseAPIError as exc:
            status = exc.status_code if exc.status_code and \
                400 <= exc.status_code <= 599 else 502
            raise HTTPException(status_code=status, detail={
                "kind": exc.kind, "code": exc.code,
                "error_type": exc.error_type,
                "status_code": exc.status_code,
                "message": str(exc)[:600]})
        return {"response": response}

    @api_router.post("/mi/cloud-worker/claim")
    async def worker_claim(request: Request):
        _auth(request)
        body = await _body(request)

        async def execute():
            run = await claim_next_run(
                mongo_db, str(body.get("worker_id") or "cloud-api")[:80])
            return {"run": run}
        return await _dedupe(mongo_db, body.get("op_id"), execute)

    @api_router.post("/mi/cloud-worker/db")
    async def worker_db(request: Request):
        _auth(request)
        body = await _body(request)

        async def execute():
            try:
                return await db_operation(mongo_db, body)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        return await _dedupe(mongo_db, body.get("op_id"), execute)

    @api_router.post("/mi/cloud-worker/profile-commands")
    async def worker_profile_commands(request: Request):
        _auth(request)
        body = await _body(request)
        commands = await claim_profile_commands(
            mongo_db, str(body.get("worker_id") or "cloud-api")[:80])
        return {"commands": commands}

    @api_router.post("/mi/cloud-worker/profile-commands/{command_id}/done")
    async def worker_profile_command_done(command_id: str, request: Request):
        _auth(request)
        body = await _body(request)
        return await ack_profile_command(
            mongo_db, command_id, bool(body.get("profile_existed")))

    @api_router.post("/mi/cloud-worker/schedules/fire-due")
    async def worker_fire_schedules(request: Request):
        _auth(request)
        await _body(request)
        return await fire_due_schedules(mongo_db)

    @api_router.post("/mi/cloud-worker/vault/credentials")
    async def worker_vault_list(request: Request):
        _auth(request)
        body = await _body(request)
        import mi_vault as vault
        if not vault.vault_enabled():
            return {"vault_enabled": False, "credentials": []}
        try:
            rows = await vault.list_credentials(
                mongo_db, body.get("payload") or {})
        except Exception:
            return {"vault_enabled": False, "credentials": []}
        return {"vault_enabled": True, "credentials": rows}

    @api_router.post("/mi/cloud-worker/vault/decrypt")
    async def worker_vault_decrypt(request: Request):
        """Decifra UMA credencial aprovada para o executor preencher.

        Sem dedupe de propósito: a resposta contém a senha e nunca é
        gravada. Retry decifra de novo (auditoria registra cada acesso).
        """
        _auth(request)
        body = await _body(request)
        import mi_local_agent as local_agent
        import mi_vault as vault
        try:
            secret = await local_agent.get_selected_credential_for_executor(
                mongo_db, body.get("payload") or {},
                credential_id=str(body.get("credential_id") or ""),
                host=str(body.get("host") or ""),
                approval_id=body.get("approval_id"),
                approved_by=body.get("approved_by"),
                run_id=body.get("run_id"))
        except vault.VaultError as exc:
            raise HTTPException(status_code=403, detail=str(exc)[:300])
        return {"secret": secret}

    @api_router.post("/mi/cloud-worker/active-credential")
    async def worker_active_credential(request: Request):
        _auth(request)
        body = await _body(request)
        import mi_local_agent as local_agent
        if body.get("action") == "record":
            info = await local_agent.record_active_credential(
                mongo_db, body.get("task") or {}, body.get("info") or {},
                "cloud")
            return {"active": info}
        active = await local_agent.active_credential(
            mongo_db, body.get("task") or {}, str(body.get("domain") or ""),
            "cloud")
        return {"active": active}

    @api_router.post("/mi/cloud-worker/probe-url")
    async def worker_probe_url(request: Request):
        """Comparação do 403: backend sonda a mesma URL sem credencial.

        Só status/cabeçalhos da allowlist, sem cookie nem login, e só
        para domínio autorizado da tarefa (anti-SSRF): diz se o portal
        recusa só o endereço da nuvem ou qualquer servidor.
        """
        _auth(request)
        body = await _body(request)
        import mi_block_diagnosis as block_diag
        from urllib.parse import urlparse
        url = block_diag.sanitize_url(body.get("url"))
        host = (urlparse(url).hostname or "").lower()
        domains = [str(d).lower().removeprefix("www.")
                   for d in (body.get("domains") or [])]
        allowed = host.endswith("." + mi_cloud.TELECONTROL_SUFFIX) or \
            host == mi_cloud.TELECONTROL_SUFFIX or any(
                host == d or host.endswith("." + d) for d in domains if d)
        if not url.startswith("https://") or not allowed:
            raise HTTPException(
                status_code=400,
                detail="Sonda recusada: URL fora dos domínios autorizados.")
        return {"probe": await block_diag.probe_url(url)}

    @api_router.post("/mi/cloud-worker/reroute-local")
    async def worker_reroute_local(request: Request):
        """403/WAF na nuvem: backend reencaminha a tarefa ao PC pareado."""
        _auth(request)
        body = await _body(request)

        async def execute():
            task = await mongo_db["mi_edge_tasks"].find_one(
                {"id": str(body.get("task_id") or "")}, {"_id": 0})
            if not task:
                raise HTTPException(status_code=404,
                                    detail="Tarefa não encontrada.")
            diagnosis = body.get("diagnosis")
            return await mi_cloud.reroute_to_local(
                mongo_db, task, str(body.get("reason") or "")[:2000],
                diagnosis if isinstance(diagnosis, dict) else None)
        return await _dedupe(
            mongo_db, body.get("op_id") or
            f"reroute:{body.get('task_id')}", execute)

    @api_router.post("/mi/cloud-worker/push-task-event")
    async def worker_push_task_event(request: Request):
        _auth(request)
        body = await _body(request)

        async def execute():
            import mi_local_agent as local_agent
            await local_agent._push_task_event(
                mongo_db, body.get("task") or {},
                kind=str(body.get("kind") or "result"),
                title=str(body.get("title") or "MI")[:120],
                body=str(body.get("body") or "")[:220])
            return {"ok": True}
        return await _dedupe(mongo_db, body.get("op_id"), execute)


# ---------------------------------------------------------------------------
# Worker: cliente HTTPS + coleções remotas (mesma interface do motor)
# ---------------------------------------------------------------------------

class CloudWorkerApiError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None,
                 detail: Any = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class CloudWorkerApiClient:
    """Cliente do worker para o backend, com retry/backoff e idempotência."""

    def __init__(self, base_url: str, token: str, *, transport=None,
                 retries: int = 3, timeout: float = 30.0,
                 sleep=None):
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            raise ValueError("MI_CLOUD_BACKEND_URL vazio.")
        if not base.endswith("/api"):
            base += "/api"
        self.base_url = base
        self._token = str(token or "").strip()
        if not self._token:
            raise ValueError("MI_CLOUD_WORKER_TOKEN vazio.")
        self._transport = transport
        self.retries = max(1, int(retries))
        self.timeout = timeout
        self._sleep = sleep or asyncio.sleep
        self._client = None

    def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout,
                transport=self._transport,
                headers={"x-mi-cloud-worker-token": self._token})
        return self._client

    async def post(self, path: str, payload: Optional[dict] = None,
                   *, idempotent: bool = True,
                   timeout: Optional[float] = None,
                   retries: Optional[int] = None) -> dict:
        body = dict(payload or {})
        if idempotent and "op_id" not in body:
            body["op_id"] = str(uuid.uuid4())
        attempts = max(1, int(retries)) if retries else self.retries
        last_error: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                response = await self._http().post(
                    path, json=body,
                    timeout=timeout if timeout else self.timeout)
            except Exception as exc:  # rede/timeout: tenta de novo
                last_error = exc
            else:
                if response.status_code < 400:
                    return response.json()
                detail: Any = ""
                try:
                    detail = response.json().get("detail") or ""
                except Exception:
                    detail = response.text[:200]
                detail_text = detail.get("message") \
                    if isinstance(detail, dict) else str(detail)
                if response.status_code not in (408, 425, 429) and \
                        response.status_code < 500:
                    raise CloudWorkerApiError(
                        f"Backend recusou ({response.status_code}): "
                        f"{detail_text}",
                        status=response.status_code, detail=detail)
                last_error = CloudWorkerApiError(
                    f"Backend indisponível ({response.status_code}): "
                    f"{detail_text}",
                    status=response.status_code, detail=detail)
            if attempt + 1 < attempts:
                delay = min(8.0, 0.5 * (2 ** attempt)) * (0.5 + random.random())
                await self._sleep(delay)
        raise CloudWorkerApiError(
            f"Falha ao falar com o backend após {attempts} tentativas: "
            f"{type(last_error).__name__}: {last_error}",
            status=getattr(last_error, "status", None),
            detail=getattr(last_error, "detail", None))

    async def post_model(self, request: dict) -> dict:
        """Proxy do modelo: pedido ao backend, resposta crua de volta.

        Sem retry automático (chamada de modelo não é idempotente e
        repetir duplicaria custo/efeito) e timeout longo, compatível
        com tarefa demorada e com o fallback de formas no backend.
        Erro da Meta volta como MuseAPIError nomeado, igual ao direto.
        """
        payload = {k: v for k, v in dict(request or {}).items()
                   if k not in ("model", "api_key", "base_url", "stream")}
        try:
            result = await self.post(
                "/mi/cloud-worker/model", {"request": payload},
                idempotent=False, timeout=300.0, retries=1)
        except CloudWorkerApiError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            raise muse_provider.MuseAPIError(
                str(detail.get("message") or exc)[:600],
                status_code=detail.get("status_code") or exc.status,
                code=detail.get("code"),
                error_type=detail.get("error_type"),
                kind=detail.get("kind") or "proxy_error") from exc
        response = result.get("response")
        if not isinstance(response, dict):
            raise muse_provider.MuseAPIError(
                "Proxy do modelo devolveu resposta inválida.",
                kind="proxy_error")
        return response


class _RemoteCursor:
    def __init__(self, collection: "RemoteCollection", query: dict,
                 projection: Optional[dict]):
        self._collection = collection
        self._query = query
        self._projection = projection
        self._sort = None

    def sort(self, field: str, direction: int = 1):
        self._sort = [field, int(direction)]
        return self

    async def to_list(self, limit: int = 100) -> List[dict]:
        result = await self._collection._client.post(
            "/mi/cloud-worker/db",
            {"collection": self._collection.name, "op": "find",
             "query": self._query, "projection": self._projection,
             "sort": self._sort, "limit": int(limit)},
            idempotent=False)
        return result.get("docs") or []


class RemoteCollection:
    """Coleção remota com a interface que o worker/orquestrador já usa."""

    def __init__(self, client: CloudWorkerApiClient, name: str):
        self._client = client
        self.name = name

    async def find_one(self, query: dict, projection: Optional[dict] = None,
                       sort=None) -> Optional[dict]:
        result = await self._client.post(
            "/mi/cloud-worker/db",
            {"collection": self.name, "op": "find_one", "query": query,
             "projection": projection,
             "sort": list(sort[0]) if sort else None},
            idempotent=False)
        return result.get("doc")

    def find(self, query: Optional[dict] = None,
             projection: Optional[dict] = None) -> _RemoteCursor:
        return _RemoteCursor(self, query or {}, projection)

    async def insert_one(self, doc: dict):
        await self._client.post(
            "/mi/cloud-worker/db",
            {"collection": self.name, "op": "insert_one", "doc": doc})
        return type("R", (), {"inserted_id": doc.get("id")})()

    async def update_one(self, query: dict, update: dict, upsert: bool = False):
        result = await self._client.post(
            "/mi/cloud-worker/db",
            {"collection": self.name, "op": "update_one", "query": query,
             "update": update, "upsert": bool(upsert)})
        return type("R", (), {
            "matched_count": result.get("matched_count", 0),
            "modified_count": result.get("modified_count", 0)})()


class RemoteDB:
    """Banco remoto: ``db["colecao"]`` igual ao motor, via HTTPS."""

    def __init__(self, client: CloudWorkerApiClient):
        self._client = client
        self._collections: Dict[str, RemoteCollection] = {}

    def __getitem__(self, name: str) -> RemoteCollection:
        if name not in self._collections:
            self._collections[name] = RemoteCollection(self._client, name)
        return self._collections[name]
