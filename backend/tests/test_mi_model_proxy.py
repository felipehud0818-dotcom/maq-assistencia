"""Proxy do modelo pelo backend: cérebro central, worker só executor.

Provado em 27/12/2026: mesma chave/modelo/URL no Railway retornava 404
model_not_found (chave restrita ao Emergent) e o chat funcionava. No
modo API o worker pede ao backend, sem chave da Meta no Railway.

Cobre: proxy autenticado devolve chamada de ferramenta e descarta
modelo/chave/URL do worker; sem token recusa; erro da Meta propagado
nomeado sem segredo; worker sem chave usa proxy; direto só com opt-in.
"""
import asyncio
import os
import sys

import httpx
import pytest
from fastapi import APIRouter, FastAPI

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_cloud_api
import mi_cloud_worker as worker_mod
import mi_muse_provider as muse
from test_mi_cloud_capabilities import FakeMongo
from test_mi_orchestrator_hybrid import run

TOKEN = "token-teste-proxy"


@pytest.fixture(autouse=True)
def _reset_proxy():
    muse.set_model_proxy(None)
    yield
    muse.set_model_proxy(None)


def make_app(mongo=None):
    app = FastAPI()
    router = APIRouter(prefix="/api")
    mi_cloud_api.setup_cloud_worker_routes(router, mongo or FakeMongo())
    app.include_router(router)
    return app


def make_client(app, token=TOKEN):
    return mi_cloud_api.CloudWorkerApiClient(
        "http://backend.test", token,
        transport=httpx.ASGITransport(app=app),
        sleep=lambda delay: asyncio.sleep(0))


def test_proxy_autenticado_devolve_ferramenta_sem_chave_no_worker(
        monkeypatch):
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    monkeypatch.delenv("META_MUSE_API_KEY", raising=False)
    captured = {}

    async def fake_create_raw(request):
        captured.update(request)
        return {
            "id": "resp_proxy", "status": "completed",
            "usage": {"total_tokens": 42},
            "output": [{
                "type": "function_call", "id": "fc_1", "call_id": "c1",
                "name": "browser_click",
                "arguments": '{"ref": "e1"}', "status": "completed",
            }],
        }

    monkeypatch.setattr(muse, "create_response_raw", fake_create_raw)
    client = make_client(make_app())
    muse.set_model_proxy(client.post_model)
    result = run(muse.create_chat_response(
        [{"role": "user", "content": "Observação da página"}],
        "Instruções do navegador",
        tools=[{"type": "function", "function": {
            "name": "browser_click",
            "parameters": {"type": "object", "properties": {}}}}],
        reasoning_effort="medium", max_output_tokens=900,
        model="modelo-do-worker-nao-vale"))
    assert result["response_id"] == "resp_proxy"
    assert result["function_calls"][0]["name"] == "browser_click"
    assert result["function_calls"][0]["arguments"] == {"ref": "e1"}
    assert result["usage"]["total_tokens"] == 42
    # Modelo/chave/URL do worker nunca chegam ao backend.
    assert "model" not in captured
    assert "api_key" not in captured and "base_url" not in captured
    assert captured["reasoning"] == {"effort": "medium"}


def test_proxy_sem_token_no_servidor_recusa(monkeypatch):
    monkeypatch.delenv("MI_CLOUD_WORKER_TOKEN", raising=False)
    client = make_client(make_app())
    with pytest.raises(muse.MuseAPIError) as exc:
        run(client.post_model({"input": [{"role": "user",
                                           "content": "oi"}]}))
    assert exc.value.status_code == 503


def test_proxy_token_errado_recusa(monkeypatch):
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    client = make_client(make_app(), token="errado")
    with pytest.raises(muse.MuseAPIError) as exc:
        run(client.post_model({"input": [{"role": "user",
                                           "content": "oi"}]}))
    assert exc.value.status_code == 401


def test_erro_da_meta_propagado_nomeado_sem_segredo(monkeypatch):
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)

    async def fake_create_raw(request):
        raise muse.MuseAPIError(
            "Formas tentadas: original. Falha na Meta Model API "
            "(HTTP 404, código model_not_found): modelo não encontrado "
            "para esta chave.",
            status_code=404, code="model_not_found",
            error_type="invalid_request_error", kind="model_not_found")

    monkeypatch.setattr(muse, "create_response_raw", fake_create_raw)
    client = make_client(make_app())
    with pytest.raises(muse.MuseAPIError) as exc:
        run(client.post_model({"input": [{"role": "user",
                                           "content": "oi"}]}))
    assert exc.value.status_code == 404
    assert exc.value.code == "model_not_found"
    assert exc.value.kind == "model_not_found"
    assert "Formas tentadas" in str(exc.value)


def test_worker_modo_api_sem_chave_usa_proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    monkeypatch.delenv("META_MUSE_API_KEY", raising=False)
    monkeypatch.delenv("MI_CLOUD_MODEL_DIRECT", raising=False)
    client = make_client(make_app())
    worker = worker_mod.CloudWorker(
        mi_cloud_api.RemoteDB(client), api_client=client,
        profile_base=tmp_path / "profiles", work_base=tmp_path / "work")
    assert worker.model_mode == "proxy"
    assert muse.model_proxy_configured() is True


def test_modo_direto_so_com_opt_in_explicito(monkeypatch, tmp_path):
    monkeypatch.setenv("MI_CLOUD_WORKER_TOKEN", TOKEN)
    monkeypatch.setenv("MI_CLOUD_MODEL_DIRECT", "true")
    client = make_client(make_app())
    worker = worker_mod.CloudWorker(
        mi_cloud_api.RemoteDB(client), api_client=client,
        profile_base=tmp_path / "profiles", work_base=tmp_path / "work")
    assert worker.model_mode == "direct"
    assert muse.model_proxy_configured() is False


def test_sanitize_descarta_modelo_chave_e_url():
    clean = mi_cloud_api.sanitize_model_request({"request": {
        "model": "outro", "api_key": "segredo", "base_url": "https://x",
        "stream": True, "input": [{"role": "user", "content": "oi"}],
        "max_output_tokens": 999999, "reasoning": {"effort": "medium"},
    }})
    assert "model" not in clean and "api_key" not in clean
    assert "base_url" not in clean and "stream" not in clean
    assert clean["max_output_tokens"] == 32000
    with pytest.raises(ValueError):
        mi_cloud_api.sanitize_model_request({"request": {"input": []}})
