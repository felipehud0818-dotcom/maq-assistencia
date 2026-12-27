"""Regressões: sync_orders executa direto e timeout compatível httpx/httpx2."""
import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import mi_agent  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_sync_orders_nao_exige_cartao_de_confirmacao():
    assert "sync_orders" not in mi_agent.CONFIRM_TYPES


def test_sync_orders_executa_direto_e_devolve_sync_id():
    async def fake_sync():
        return {"text": "Sincronização iniciada (sync abc)", "sync_id": "abc"}

    import types
    stub = types.ModuleType("routes_module")
    for n in ("create_route", "update_route", "RouteCreate", "RouteUpdate"):
        setattr(stub, n, object)
    sys.modules.setdefault("routes_module", stub)
    old = mi_agent.SYNC_ORDERS
    mi_agent.SYNC_ORDERS = fake_sync
    try:
        res = asyncio.run(mi_agent.execute(None, {"type": "sync_orders"}))
    finally:
        mi_agent.SYNC_ORDERS = old
    assert res["sync_id"] == "abc"


def test_provider_usa_timeout_numerico_compativel():
    src = (ROOT / "mi_muse_provider.py").read_text()
    assert "httpx.Timeout(" not in src
    assert "timeout=90.0" in src


def test_worker_fixa_versoes_httpx_e_openai():
    docker = (ROOT / "Dockerfile.mi-cloud-worker").read_text()
    assert "httpx==0.28.1" in docker
    assert "openai==1.99.9" in docker


def test_mi_module_executa_sync_e_registra_resultado():
    src = (ROOT / "mi_module.py").read_text()
    assert 'elif a["type"] in mi_agent.DIRECT_TYPES:' in src
    assert '"sync_orders"' in src and '"browser_task"' in src
    assert '"status": "done"' in src
