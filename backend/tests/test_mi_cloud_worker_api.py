"""Opção 2: worker de nuvem via HTTPS autenticado, sem Mongo direto.

Cobre: sem token no servidor tudo é recusado; token errado recusado;
heartbeat via API alimenta o mesmo "Worker online"; claim atômico sem
duplicar entre workers; tarefa completa de ponta a ponta no modo API
(download vira artefato, resultado chega no chat); coleção fora da
allowlist recusada; retry do cliente com backoff e idempotência.
"""
import asyncio
import copy
import os
import sys

import httpx
import pytest
from fastapi import APIRouter, FastAPI

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_cloud
import mi_cloud_api
import mi_cloud_worker as worker_mod
from test_mi_cloud_capabilities import FakeMongo, make_worker
from test_mi_orchestrator_hybrid import run

EMAIL = "admin@mastermaq.example"
TOKEN = "token-de-teste-do-worker"


def make_app(mongo):
    app = FastAPI()
    router = APIRouter(prefix="/api")
    mi_cloud_api.setup_cloud_worker_routes(router, mongo)
    app.include_router(router)
    return app


def make_client(app, token=TOKEN):
    return mi_cloud_api.CloudWorkerApiClient(
        "http://backend.test", token,
        transport=httpx.ASGITransport(app=app),
        sleep=lambda delay: asyncio.sleep(0))


def queue_cloud(mongo, monkeypatch):
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    return run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site público",
        ["telecontrol.example"], conversation_id="conv1", target="cloud"))


def test_sem_token_no_servidor_recusa_tudo(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.delenv("MI_CLOUD_WORKER_TOKEN", raising=False)
    client = make_client(make_app(mongo))
    with pytest.raises(mi_cloud_api.CloudWorkerApiError) as exc:
        run(client.post("/mi/cloud-worker/heartbeat",
                        {"worker_id": "w1"}, idempotent=False))
    assert exc.value.status == 503
    assert mongo["mi_cloud_worker_status"].docs == []


def test_token_errado_recusado(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    client = make_client(make_app(mongo), token="errado")
    with pytest.raises(mi_cloud_api.CloudWorkerApiError) as exc:
        run(client.post("/mi/cloud-worker/heartbeat",
                        {"worker_id": "w1"}, idempotent=False))
    assert exc.value.status == 401


def test_heartbeat_via_api_worker_online(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    client = make_client(make_app(mongo))
    run(client.post("/mi/cloud-worker/heartbeat",
                    {"worker_id": "cloud-railway"}, idempotent=False))
    status = run(mi_cloud.worker_status(mongo))
    assert status["worker_online"] is True
    assert status["available"] is True


def test_claim_sem_duplicar_entre_workers(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    queue_cloud(mongo, monkeypatch)
    app = make_app(mongo)
    first = run(make_client(app).post(
        "/mi/cloud-worker/claim", {"worker_id": "w1"}))
    second = run(make_client(app).post(
        "/mi/cloud-worker/claim", {"worker_id": "w2"}))
    assert first["run"]["status"] == "running"
    assert first["run"]["worker_id"] == "w1"
    assert second["run"] is None


def test_db_fora_da_allowlist_recusado(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    client = make_client(make_app(mongo))
    with pytest.raises(mi_cloud_api.CloudWorkerApiError) as exc:
        run(client.post("/mi/cloud-worker/db",
                        {"collection": "mi_vault_credentials",
                         "op": "find", "query": {}}, idempotent=False))
    assert exc.value.status == 400
    with pytest.raises(mi_cloud_api.CloudWorkerApiError):
        run(client.post("/mi/cloud-worker/db",
                        {"collection": "mi_edge_tasks", "op": "find",
                         "query": {"$where": "1"}}, idempotent=False))


def test_worker_modo_api_completa_tarefa(monkeypatch, tmp_path):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    queue_cloud(mongo, monkeypatch)
    client = make_client(make_app(mongo))
    worker, holder = make_worker(
        mi_cloud_api.RemoteDB(client), tmp_path, [
            {"action": "download", "ref": "e1", "call_id": "c1"},
            {"action": "finish", "summary": "Relatório baixado.",
             "evidence": ["relatorio.csv"], "call_id": "c2"},
        ])
    worker.api_client = client
    assert run(worker.run_once()) is True
    assert mongo["mi_runs"].docs[0]["status"] == "completed"
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "done"
    assert mongo["mi_artifacts"].docs[0]["file_name"] == "relatorio.csv"
    assert mongo["mi_messages"].docs, "resultado chega no chat via API"
    # Segunda passada: nada duplicado na fila.
    assert run(worker.run_once()) is False


def test_cliente_retry_com_backoff_e_idempotencia(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    app = make_app(mongo)
    attempts = {"count": 0}
    inner = httpx.ASGITransport(app=app)

    class FlakyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            attempts["count"] += 1
            if attempts["count"] < 3:
                return httpx.Response(503, json={"detail": "ocupado"})
            return await inner.handle_async_request(request)

    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    client = mi_cloud_api.CloudWorkerApiClient(
        "http://backend.test", TOKEN, transport=FlakyTransport(),
        sleep=fake_sleep)
    result = run(client.post(
        "/mi/cloud-worker/db",
        {"collection": "mi_messages", "op": "insert_one",
         "doc": {"id": "m1", "conversation_id": "c1", "role": "assistant",
                 "content": "oi", "actions": [], "created_at": "2026-01-01"}}))
    assert result["ok"] is True
    assert attempts["count"] == 3
    assert len(delays) == 2
    # Mesmo op_id de novo não duplica o efeito.
    again = run(client.post(
        "/mi/cloud-worker/db",
        {"collection": "mi_messages", "op": "insert_one",
         "doc": {"id": "m1", "conversation_id": "c1", "role": "assistant",
                 "content": "oi", "actions": [], "created_at": "2026-01-01"},
         "op_id": "fixo"}))
    run(client.post(
        "/mi/cloud-worker/db",
        {"collection": "mi_messages", "op": "insert_one",
         "doc": {"id": "m2", "conversation_id": "c1", "role": "assistant",
                 "content": "oi", "actions": [], "created_at": "2026-01-01"},
         "op_id": "fixo"}))
    assert again["ok"] is True
    assert [d["id"] for d in mongo["mi_messages"].docs] == ["m1", "m1"]


def test_modo_api_exige_url_e_token_juntos(monkeypatch):
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    monkeypatch.setenv("MI_CLOUD_BACKEND_URL", "https://example.com")
    monkeypatch.delenv("MI_CLOUD_WORKER_TOKEN", raising=False)
    assert worker_mod.main() == 2
