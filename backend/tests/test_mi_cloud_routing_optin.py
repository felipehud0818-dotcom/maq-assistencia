"""Frentes 2 e 3: nuvem como padrão + sessão logada opt-in.

Cobre: roteamento nuvem p/ celular/site público; WhatsApp força local
mesmo com nuvem ligada; Telecontrol local sem opt-in e nuvem só com
opt-in (forçado nuvem pausa pedindo login/autorização); PC offline não
bloqueia nuvem; worker desligado avisa e enfileira sem falhar em
silêncio nem cair p/ PC/celular; opt-in desligado por padrão e perfil
efêmero sem consentimento; encerrar/apagar perfil (comando p/ worker);
executor no cartão/status/confirmação; tela do opt-in.
"""
import asyncio
import copy
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_cloud
import mi_cloud_worker as worker_mod
import mi_parallel
from test_mi_cloud_capabilities import FakeMongo, make_worker
from test_mi_orchestrator_hybrid import run

EMAIL = "admin@mastermaq.example"
REPO = pathlib.Path(__file__).resolve().parents[2]


def cloud_on(monkeypatch, mongo):
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    run(mi_cloud.record_worker_heartbeat(mongo, "cloud-test"))


# ---------------------------------------------------------------------------
# Roteamento (puro)
# ---------------------------------------------------------------------------

def test_mobile_public_site_defaults_to_cloud():
    decision = mi_cloud.decide_route(
        ["example.com"], origin="mobile", cloud_available=True,
        local_online=False)
    assert decision["executor"] == "cloud"
    assert decision["executor_card"] == "cloud"
    assert decision["executor_label"] == "executando no navegador da MI"
    assert decision["warning"] is None


def test_whatsapp_forces_local_even_with_cloud_on():
    for target in ("auto", "cloud"):
        decision = mi_cloud.decide_route(
            ["web.whatsapp.com"], target=target, cloud_available=True,
            session_opt_in=True, local_online=True)
        assert decision["executor"] == "local"
        assert decision["executor_card"] == "pc"
        assert decision["executor_label"] == "executando no seu PC"


def test_telecontrol_nunca_nuvem_primeiro():
    base = dict(domains=["posvenda.telecontrol.com.br"],
                cloud_available=True, local_online=True)
    assert mi_cloud.decide_route(**base)["executor"] == "local"
    # Nem com sessão autorizada: o portal já recusou a nuvem (403).
    decision = mi_cloud.decide_route(**base, session_opt_in=True)
    assert decision["executor"] == "local"
    assert "403" in decision["reason"]
    # Alvo cloud do modelo também não basta.
    assert mi_cloud.decide_route(
        **base, session_opt_in=True, target="cloud")["executor"] == "local"
    # Só pedido explícito do usuário usa a nuvem.
    assert mi_cloud.decide_route(
        **base, session_opt_in=True, target="cloud",
        text="consulta o Telecontrol na nuvem")["executor"] == "cloud"
    # Pedido explícito de PC vence até com opt-in.
    assert mi_cloud.decide_route(
        **base, session_opt_in=True, target="local")["executor"] == "local"
    assert mi_cloud.decide_route(
        ["example.com"], text="consulta isso no meu PC",
        cloud_available=True)["executor"] == "local"
    # Explícito nuvem sem opt-in: nuvem efêmera, pausa pedindo login.
    forced = mi_cloud.decide_route(
        **base, target="cloud", text="consulta o Telecontrol na nuvem")
    assert forced["executor"] == "cloud"
    assert forced["login_pause_expected"] is True
    assert "efêmero" in forced["reason"]


def test_worker_down_queues_for_cloud_with_clear_warning():
    decision = mi_cloud.decide_route(
        ["example.com"], origin="mobile", cloud_available=False,
        local_online=True)  # PC online não vira fallback silencioso
    assert decision["executor"] == "cloud"
    assert "MI_CLOUD_BROWSER_ENABLED" in decision["warning"]
    assert "NÃO foi para o seu PC" in decision["warning"]


def test_predict_executor_for_confirmation():
    assert mi_cloud.predict_executor(
        "resuma as conversas do WhatsApp")["executor"] == "pc"
    assert mi_cloud.predict_executor(
        "consulte a OS no Telecontrol Hisense")["executor"] == "pc"
    assert mi_cloud.predict_executor(
        "consulte a OS no Telecontrol Hisense",
        session_opt_in=True)["executor"] == "pc"
    assert mi_cloud.predict_executor(
        "consulte a OS no Telecontrol Hisense na nuvem",
        session_opt_in=True)["executor"] == "cloud"
    assert mi_cloud.predict_executor(
        "pesquise no site do fabricante", background=True,
        )["executor"] == "cloud"
    assert mi_cloud.predict_executor(
        "gere o relatório das OSs de hoje")["executor"] is None
    assert "navegador da MI" in mi_cloud.executor_confirmation_suffix("cloud")
    assert "seu PC" in mi_cloud.executor_confirmation_suffix("pc")


# ---------------------------------------------------------------------------
# Fila (queue_browser_task)
# ---------------------------------------------------------------------------

def test_queue_mobile_public_pc_offline_goes_cloud(monkeypatch):
    mongo = FakeMongo()  # nenhum PC pareado/online
    cloud_on(monkeypatch, mongo)
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site público",
        ["example.com"], conversation_id="c1", origin="mobile"))
    assert queued["executor"] == "cloud"
    assert queued["executor_card"] == "cloud"
    assert queued["agent_online"] is False  # PC offline não bloqueia
    assert queued["warning"] is None
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["source"] == "cloud_agent" and doc["origin"] == "mobile"
    assert doc["executor_label"] == "executando no navegador da MI"


def test_queue_worker_disabled_warns_and_enqueues_cloud(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.delenv("MI_CLOUD_BROWSER_ENABLED", raising=False)
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site público",
        ["example.com"], conversation_id="c1", origin="mobile"))
    assert queued["executor"] == "cloud"  # nunca PC/celular em silêncio
    assert "MI_CLOUD_BROWSER_ENABLED" in queued["warning"]
    assert "MI_NUVEM_DEPLOY.md" in queued["warning"]
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "queued" and doc["source"] == "cloud_agent"
    assert doc["warning"] == queued["warning"]
    assert any("enfileirada" in entry["text"] for entry in doc["log"])


def test_queue_worker_silent_warns_heartbeat(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")  # sem heartbeat
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site", ["example.com"]))
    assert queued["executor"] == "cloud"
    assert "não deu sinal de vida" in queued["warning"]


def test_queue_whatsapp_forces_local_with_cloud_on(monkeypatch):
    mongo = FakeMongo()
    cloud_on(monkeypatch, mongo)
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "ler conversas", ["web.whatsapp.com"],
        target="cloud"))
    assert queued["executor"] == "local"
    assert queued["executor_card"] == "pc"
    assert mongo["mi_edge_tasks"].docs[0]["kind"] == "whatsapp"


def test_queue_telecontrol_optin_gate(monkeypatch):
    mongo = FakeMongo()
    cloud_on(monkeypatch, mongo)
    local = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar OS Hisense",
        ["posvenda.telecontrol.com.br"]))
    assert local["executor"] == "local" and local["executor_card"] == "pc"
    run(mi_cloud.set_session_opt_in(mongo, EMAIL, True))
    still_local = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar OS Hisense",
        ["posvenda.telecontrol.com.br"]))
    assert still_local["executor"] == "local"  # opt-in não muda: 403
    cloud = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar OS Hisense na nuvem",
        ["posvenda.telecontrol.com.br"], target="cloud"))
    assert cloud["executor"] == "cloud"
    assert mongo["mi_edge_tasks"].docs[-1]["session_opt_in"] is True


def test_queue_cloud_cap_per_user(monkeypatch):
    mongo = FakeMongo()
    cloud_on(monkeypatch, mongo)
    monkeypatch.setenv("MI_CLOUD_MAX_QUEUED_PER_USER", "1")
    run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site", ["example.com"]))
    with pytest.raises(ValueError, match="MI_CLOUD_MAX_QUEUED_PER_USER"):
        run(mi_cloud.queue_browser_task(
            mongo, {"email": EMAIL}, "Outra", ["example.com"]))


# ---------------------------------------------------------------------------
# Opt-in / perfil (frente 3)
# ---------------------------------------------------------------------------

def test_optin_off_by_default_and_status(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.delenv("MI_CLOUD_BROWSER_ENABLED", raising=False)

    async def scenario():
        status = await mi_cloud.profile_status(mongo, EMAIL)
        assert status["session_opt_in"] is False
        assert status["profile_mode"] == "ephemeral"
        assert status["cloud_enabled"] is False
        assert status["worker_online"] is False
        assert "MI_CLOUD_BROWSER_ENABLED" in status["warning"]
        await mi_cloud.set_session_opt_in(mongo, EMAIL, True)
        status = await mi_cloud.profile_status(mongo, EMAIL)
        assert status["session_opt_in"] is True
        assert status["profile_mode"] == "persistent"
        assert status["consent_at"]
    run(scenario())


def test_clear_profile_command_processed_by_worker_side(tmp_path, monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_PROFILE_DIR", str(tmp_path / "profiles"))
    profile = mi_cloud.profile_dir_for(EMAIL, tmp_path / "profiles")
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("sessao")

    async def scenario():
        await mi_cloud.set_session_opt_in(mongo, EMAIL, True)
        cleared = await mi_cloud.request_profile_clear(mongo, EMAIL)
        assert cleared["status"] == "pending"
        status = await mi_cloud.profile_status(mongo, EMAIL)
        assert status["session_opt_in"] is True  # encerrar != revogar
        assert status["profile_clear_pending"] is True
        done = await mi_cloud.process_profile_clear_commands(
            mongo, tmp_path / "profiles")
        assert done == 1
        status = await mi_cloud.profile_status(mongo, EMAIL)
        assert status["profile_clear_pending"] is False
        # Revogar também apaga e desliga o opt-in.
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "Cookies").write_text("sessao2")
        await mi_cloud.set_session_opt_in(mongo, EMAIL, False)
        assert await mi_cloud.get_session_opt_in(mongo, EMAIL) is False
        await mi_cloud.process_profile_clear_commands(
            mongo, tmp_path / "profiles")
        assert not profile.exists()
    run(scenario())


def test_worker_ephemeral_profile_without_optin(monkeypatch, tmp_path):
    mongo = FakeMongo()
    cloud_on(monkeypatch, mongo)
    run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site", ["example.com"],
        target="cloud"))
    worker, holder = make_worker(mongo, tmp_path, [
        {"action": "finish", "summary": "Ok.", "call_id": "c1"}])
    assert run(worker.run_once()) is True
    assert "profiles" not in str(holder["profile_dir"])
    assert not holder["profile_dir"].exists()  # efêmero apagado ao fim
    assert mongo["mi_edge_tasks"].docs[0]["profile_mode"] == "ephemeral"


def test_worker_persistent_profile_only_with_optin(monkeypatch, tmp_path):
    mongo = FakeMongo()
    cloud_on(monkeypatch, mongo)
    run(mi_cloud.set_session_opt_in(mongo, EMAIL, True))
    run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar Telecontrol na nuvem",
        ["posvenda.telecontrol.com.br"], target="cloud"))
    worker, holder = make_worker(mongo, tmp_path, [
        {"action": "finish", "summary": "Ok.", "call_id": "c1"}])
    assert run(worker.run_once()) is True
    assert str(holder["profile_dir"]).startswith(
        str(tmp_path / "profiles"))
    assert mongo["mi_edge_tasks"].docs[0]["profile_mode"] == "persistent"


def test_worker_telecontrol_without_optin_pauses(monkeypatch, tmp_path):
    mongo = FakeMongo()
    cloud_on(monkeypatch, mongo)
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar Telecontrol na nuvem",
        ["posvenda.telecontrol.com.br"], target="cloud"))
    assert queued["executor"] == "cloud"
    worker, holder = make_worker(mongo, tmp_path, [])
    assert run(worker.run_once()) is True
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "paused"
    assert "autorização" in doc["summary"]
    assert "driver" not in holder  # nem abriu navegador/guardou sessão


# ---------------------------------------------------------------------------
# Cartão/status/confirmação + tela
# ---------------------------------------------------------------------------

def test_executor_on_card_and_status_answer():
    registry = mi_parallel.TaskRegistry(limit_fn=lambda: 3)
    snap = registry.register(
        task_id="t1", user_email=EMAIL, conversation_id="c1",
        title="Consultar site", executor="cloud")
    assert snap["executor"] == "cloud"
    answer = mi_parallel.status_answer([snap])
    assert "executando no navegador da MI" in answer
    registry.set_executor("t1", "pc")
    assert "executando no seu PC" in mi_parallel.status_answer(
        [registry.get("t1")])


def test_frontend_cloud_section_and_labels():
    page = (REPO / "frontend/src/pages/MiPage.js").read_text(
        encoding="utf-8")
    for marker in ("mi-tools-section-cloud", "mi-cloud-authorize-btn",
                   "mi-cloud-clear-btn", "mi-cloud-revoke-btn",
                   "mi-cloud-worker-status", "mi-task-warning-",
                   "/mi/cloud-profile", "/mi/cloud-profile/session"):
        assert marker in page, marker
    if not shutil.which("node"):
        pytest.skip("node não disponível")
    screen = (REPO / "frontend/src/lib/miScreen.js").as_uri()
    script = f"""
import {{ executorLabel, cloudSessionState, taskCardMeta }} from {json.dumps(screen)};
const out = {{
  cloud: executorLabel({{executor: 'cloud'}}),
  pc: executorLabel({{executor: 'pc'}}),
  meta: taskCardMeta({{status: 'running', executor: 'cloud', label: 'Executando'}}),
  off: cloudSessionState({{cloud_enabled: false}}).mode,
  ephemeral: cloudSessionState({{cloud_enabled: true, worker_online: true,
    session_opt_in: false}}),
  optin: cloudSessionState({{cloud_enabled: true, worker_online: true,
    session_opt_in: true}}).mode,
}};
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["cloud"] == "executando no navegador da MI"
    assert out["pc"] == "executando no seu PC"
    assert "executando no navegador da MI" in out["meta"]
    assert out["off"] == "disabled"
    assert out["ephemeral"]["mode"] == "ephemeral"
    assert out["ephemeral"]["canAuthorize"] is True
    assert out["optin"] == "opt_in"
