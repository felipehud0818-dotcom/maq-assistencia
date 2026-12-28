"""403/WAF do Telecontrol na nuvem: perfil realista, reencaminhar ao
PC pareado (online ou enfileirado) e sincronização preferida para
listar/comparar OS Hisense/HQ. Exemplo exato do Felipe: portal
posvenda.telecontrol.com.br retornando 403 em todas as tentativas."""
import copy
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_agent
import mi_browser_driver as driver_mod
import mi_cloud
from test_mi_cloud_capabilities import EMAIL, FakeMongo, make_worker, run

BLOCKED = {
    "url": "https://posvenda.telecontrol.com.br/assist/",
    "title": "403 Forbidden", "text": "403 Forbidden",
    "http_status": 403, "elements": [], "tables": [], "tabs": [],
    "dialogs": [],
}
TASK = ("verificar no Telecontrol Hisense e HQ do último mês até hoje "
        "quais OSs existem lá e não estão nas 7342 daqui")


def queue_telecontrol_cloud(mongo, monkeypatch):
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    run(mi_cloud.set_session_opt_in(mongo, EMAIL, True))
    return run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, TASK + " na nuvem",
        ["posvenda.telecontrol.com.br"],
        conversation_id="conv1", target="cloud"))


def test_cloud_browser_profile_realista():
    options = driver_mod.cloud_context_options()
    assert "Chrome/" in options["user_agent"]
    assert "Headless" not in options["user_agent"]
    assert options["locale"] == "pt-BR"
    assert options["timezone_id"] == "America/Sao_Paulo"
    assert options["viewport"]["width"] >= 1280
    assert "pt-BR" in options["extra_http_headers"]["Accept-Language"]


def test_detect_cloud_block():
    assert "recusou o acesso" in mi_cloud.detect_cloud_block(
        BLOCKED, ["posvenda.telecontrol.com.br"])
    normal = {**BLOCKED, "http_status": 200, "title": "OS",
              "text": "Lista de OS, erro 403 antigo resolvido",
              "elements": [{"ref": f"e{i}"} for i in range(10)]}
    assert mi_cloud.detect_cloud_block(
        normal, ["posvenda.telecontrol.com.br"]) is None


def test_403_telecontrol_reencaminha_ao_pc_online(monkeypatch, tmp_path):
    mongo = FakeMongo()
    queued = queue_telecontrol_cloud(mongo, monkeypatch)
    mongo["mi_local_devices"].docs.append({
        "id": "dev1", "user_email": EMAIL, "active": True,
        "last_seen": datetime.now(timezone.utc).isoformat()})
    worker, _ = make_worker(mongo, tmp_path, [],
                            observation=copy.deepcopy(BLOCKED))
    assert run(worker.run_once()) is True
    tasks = mongo["mi_edge_tasks"].docs
    cloud = next(t for t in tasks if t["id"] == queued["task_id"])
    local = next(t for t in tasks if t.get("rerouted_from") == queued["task_id"])
    assert local["source"] == "local_agent"
    assert local["status"] == "queued"
    assert TASK[:40] in local["task"]
    assert cloud["rerouted_to"] == local["id"]
    summary = cloud["summary"]
    assert "recusou o acesso do navegador em nuvem" in summary
    assert "Reencaminhei a tarefa automaticamente para o seu PC" in summary
    assert "sincronização direta" in summary
    # Idempotente: reencaminhar de novo não duplica.
    again = run(mi_cloud.reroute_to_local(mongo, cloud, "403"))
    assert again["already"] is True
    assert len([t for t in tasks if t.get("rerouted_from")]) == 1


def test_403_pc_offline_enfileira_para_o_pc(monkeypatch, tmp_path):
    mongo = FakeMongo()
    queued = queue_telecontrol_cloud(mongo, monkeypatch)
    worker, _ = make_worker(mongo, tmp_path, [],
                            observation=copy.deepcopy(BLOCKED))
    assert run(worker.run_once()) is True
    cloud = next(t for t in mongo["mi_edge_tasks"].docs
                 if t["id"] == queued["task_id"])
    local = next(t for t in mongo["mi_edge_tasks"].docs
                 if t.get("rerouted_from") == queued["task_id"])
    assert local["status"] == "queued"
    assert "offline" in cloud["summary"]
    assert "enfileirada" in cloud["summary"]


def test_listar_comparar_os_prefere_sincronizacao(monkeypatch):
    assert mi_cloud.telecontrol_os_listing(
        TASK, ["posvenda.telecontrol.com.br"]) is True
    assert mi_cloud.telecontrol_os_listing(
        "abrir a OS 123 no Telecontrol e ler as observações",
        ["posvenda.telecontrol.com.br"]) is False
    calls = []

    async def fake_sync():
        calls.append(True)
        return {"text": "Sincronização Hisense + HQ iniciada (sync abc).",
                "sync_id": "abc"}

    monkeypatch.setattr(mi_agent, "SYNC_ORDERS", fake_sync)
    result = run(mi_agent.execute(None, {
        "type": "browser_task", "task": TASK,
        "domains": ["posvenda.telecontrol.com.br"]}, {"email": EMAIL}))
    assert calls == [True]
    assert result["sync_id"] == "abc"
    assert "ainda não estavam aqui" in result["text"]


def test_telecontrol_sem_pedido_explicito_nao_tenta_nuvem(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    run(mi_cloud.set_session_opt_in(mongo, EMAIL, True))
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "abrir a OS 123 no Telecontrol",
        ["posvenda.telecontrol.com.br"], target="cloud"))
    assert queued["executor"] == "local"
    assert queued["executor_card"] == "pc"
    assert "403" in queued["reason"]
    # PC offline: enfileira para o PC com aviso, não falha nem nuvem.
    assert queued["agent_online"] is False
    assert "enfileirada" in queued["queued_reason"]
    doc = mongo["mi_edge_tasks"].docs[-1]
    assert doc["waiting_for_pc"] is True


def test_mensagem_recusa_diagnostico_claro():
    reason = mi_cloud.detect_cloud_block(
        BLOCKED, ["posvenda.telecontrol.com.br"])
    assert "não é login nem senha" in reason
    msg = mi_cloud._reroute_message(
        reason, False, {"task": "abrir OS no Telecontrol",
                        "domains": ["posvenda.telecontrol.com.br"]})
    assert "enfileirada" in msg and "aviso" in msg
    for proibido in ("VPN", "URL", "manual"):
        assert proibido not in msg
