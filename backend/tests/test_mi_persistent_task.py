"""Regressão do relato do Felipe (19/12/2026):

"O navegador aberto pela MI fica fechando. Ele nunca deve ser fechado.
E a MI nunca consegue concluir a tarefa, fala que a resposta do MUSE
ficou incompleta e pede pra dividir a tarefa em etapas menores. Porém,
sempre reinicia abrindo o navegador novamente, entrando no telecontrol,
logando, e seguindo o mesmo processo de antes."
"""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_local_agent as local
import mi_task_plan as tp
from test_mi_orchestrator_hybrid import (
    build_client, function_call, load_agent_module, run)

EMAIL = "admin@mastermaq.example"
OBS = {
    "url": "https://telecontrol.example/os", "title": "Ordens Hisense",
    "text": "Lista de ordens de serviço da Hisense, página 1 de 3",
    "elements": [
        {"ref": "e1", "role": "button", "name": "Buscar", "type": "submit",
         "enabled": True},
        {"ref": "e9", "role": "link", "name": "Sair", "type": "link",
         "enabled": True},
    ],
    "tables": [], "tabs": [], "dialogs": [],
}


def incomplete(call_id="inc"):
    return {"response_id": "resp_" + call_id, "status": "incomplete",
            "message": "", "commentary": "", "usage": {"total_tokens": 3000},
            "function_calls": [], "computer_calls": []}


def queue(mongo, text="Relatório de todas as OSs da Hisense no Telecontrol"):
    return run(local.queue_task(mongo, {"email": EMAIL}, text,
                                ["telecontrol.example"]))


def claim(client, headers):
    task = client.get("/api/mi-local-agent/next",
                      headers=headers).json()["task"]
    assert task
    return task


def observe(client, headers, task_id, call_id=None):
    body = {"observation": copy.deepcopy(OBS)}
    if call_id:
        body["call_id"] = call_id
    return client.post(
        f"/api/mi-local-agent/tasks/{task_id}/observe-hybrid",
        headers=headers, json=body)


# ---------------------------------------------------------------------------
# Plano em etapas / checkpoint
# ---------------------------------------------------------------------------

def test_plan_splits_report_and_resume_brief_skips_done_stages():
    plan = tp.build_plan(
        "Relatório de todas as OSs da Hisense no Telecontrol no mês",
        ["telecontrol.example"])
    titles = [s["title"] for s in plan["stages"]]
    assert len(titles) >= 5
    assert any("página a página" in t for t in titles)
    plan = tp.advance_stage(plan, "Sessão Hisense já aberta",
                            ["Conta Hisense ativa"])
    plan = tp.advance_stage(plan, "Filtro Hisense aplicado", ["120 OSs"])
    assert tp.progress_label(plan).startswith("Etapa 3 de")
    brief = tp.resume_brief({"task": "Relatório Hisense", "plan": plan,
                             "checkpoint": tp.checkpoint(
                                 {"task": "x", "steps": 4}, plan,
                                 url="https://telecontrol.example/os",
                                 active_account="Telecontrol Hisense")})
    assert "NÃO repita" in brief
    assert "120 OSs" in brief
    assert "não relogue" in brief
    assert tp.detect_restart_loop(["a|login|open"] * 3)
    assert not tp.detect_restart_loop(["a|login|open", "a|os|click"])


def test_queue_task_creates_plan_checkpoint_and_budget(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])
    task_id = queue(mongo)
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["id"] == task_id
    assert doc["plan"]["stages"] and doc["checkpoint"]["progress"]
    assert doc["resumable"] is True and doc["max_steps"] >= 60


# ---------------------------------------------------------------------------
# Incomplete nunca mata a tarefa; etapas avançam na mesma janela
# ---------------------------------------------------------------------------

def test_incomplete_auto_continues_then_stages_progress(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [
        incomplete("i1"), incomplete("i2"),
        function_call("browser_stage_done", "s1",
                      {"summary": "Sessão Hisense confirmada",
                       "evidence": ["Conta Hisense ativa"]}),
        function_call("browser_click", "c1", {"ref": "e1"}),
    ])
    task_id = queue(mongo)
    claim(client, headers)
    step = observe(client, headers, task_id).json()
    # Não encerrou, não pediu para dividir: seguiu para a próxima ação.
    assert step.get("done") is not True
    assert step["action"]["action"] == "click"
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "running"
    assert doc["plan"]["stages"][0]["status"] == "done"
    assert doc["checkpoint"]["collected"]
    logs = " ".join(e["text"] for e in doc["log"])
    assert "continuando automaticamente" in logs
    assert "Divida a tarefa" not in logs


def test_incomplete_exhausted_pauses_resumable_and_continue_resumes(monkeypatch):
    responses = [incomplete(f"i{n}") for n in range(8)]
    client, mongo, headers = build_client(monkeypatch, responses)
    task_id = queue(mongo)
    claim(client, headers)
    step = observe(client, headers, task_id).json()
    assert step["waiting_user"] is True
    assert "Continuar de onde parou" in step["message"]
    assert "Divida" not in step["message"]
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "waiting_user" and doc["resumable"] is True
    assert doc["plan"] and doc["checkpoint"]
    # Expira a espera: pausa retomável, janela continua aberta.
    expired = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/control", headers=headers,
        json={"event": "expired", "reason": "login"}).json()
    assert expired["status"] == "paused"
    assert "continua aberta" in expired["message"]
    # Botão continuar: mesma tarefa é reivindicada, sem nova tarefa.
    cont = client.post(f"/api/mi-local-agent/tasks/{task_id}/continue",
                       json={}).json()
    assert cont["ok"] is True
    resumed = claim(client, headers)
    assert resumed["id"] == task_id
    assert resumed["plan"]["stages"]
    assert len(mongo["mi_edge_tasks"].docs) == 1


def test_released_event_keeps_browser_open_and_status_shows_session(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])
    task_id = queue(mongo)
    claim(client, headers)
    out = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/control", headers=headers,
        json={"event": "released", "reason": "completed",
              "url": "https://telecontrol.example/os",
              "browser_session": {"open": True,
                                  "url": "https://telecontrol.example/os",
                                  "persistent": True}}).json()
    assert out["browser_open"] is True
    doc = mongo["mi_edge_tasks"].docs[0]
    assert not doc.get("browser_closed_at")
    status = client.get("/api/mi-local-agent/status").json()
    assert status["devices"][0]["browser_session"]["open"] is True
    # Agente antigo (sem persistent_browser) é sinalizado.
    assert status["devices"][0]["agent_outdated"] is True
    assert status["min_agent_version"] == "2.3.0"


def test_heartbeat_browser_session_and_new_agent_not_outdated(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])
    out = client.post("/api/mi-local-agent/heartbeat", headers=headers,
                      json={"capabilities": {"hybrid": True,
                                             "structured_snapshot": True,
                                             "persistent_browser": True},
                            "agent_version": "2.3.0",
                            "browser_session": {"open": True,
                                                "url": "https://t.example/os"}})
    assert out.status_code == 200
    status = client.get("/api/mi-local-agent/status").json()
    assert status["devices"][0]["agent_outdated"] is False
    assert status["devices"][0]["browser_session"]["open"] is True


# ---------------------------------------------------------------------------
# Agente local: sessão persistente nunca fecha por tarefa
# ---------------------------------------------------------------------------

class FakeDriver:
    instances = []

    def __init__(self, domains=None):
        self.allowed_domains = list(domains or [])
        self.current_url = "https://telecontrol.example/os"
        self.closed = False
        self.close_reasons = []
        FakeDriver.instances.append(self)

    def is_closed(self):
        return self.closed

    def set_domains(self, domains):
        self.allowed_domains = list(domains or [])

    def reset_task_state(self):
        pass

    def ensure_page(self):
        return None

    def close(self, reason="completed"):
        self.closed = True
        self.close_reasons.append(reason)


def test_persistent_session_reused_and_never_closed_by_task(tmp_path,
                                                            monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    FakeDriver.instances = []
    session = agent.PersistentBrowserSession(driver_factory=FakeDriver)
    first = session.ensure(["telecontrol.example"], task_id="t1")
    # Concluir / errar / cancelar / expirar só desanexa: sem close.
    for _reason in ("completed", "error", "cancelled", "expired",
                    "denied"):
        again = session.ensure(["telecontrol.example"], task_id="t2")
        assert again is first
        assert first.close_reasons == []
    assert len(FakeDriver.instances) == 1
    assert session.status()["open"] is True
    # Usuário fecha manualmente: próxima tarefa reabre no perfil.
    first.closed = True
    reopened = session.ensure(["telecontrol.example"], task_id="t3")
    assert reopened is not first
    assert session.last_close_reason == "closed_by_user"
    # Fechamento explícito (bandeja) fecha de verdade.
    session.close_explicit()
    assert reopened.close_reasons == ["closed_by_user_request"]
    assert session.status()["open"] is False
    assert agent.AGENT_VERSION == "2.3.0"
    assert agent.CAPABILITIES["persistent_browser"] is True


def test_compact_observation_hard_cap_dense_table():
    import json as _json
    import mi_browser_tools as bt
    raw = {"url": "https://telecontrol.example/os", "title": "OSs",
           "text": "x" * 6000,
           "elements": [{"ref": f"e{i}", "role": "button",
                         "name": "n" * 160, "type": "submit",
                         "enabled": True} for i in range(120)],
           "tables": [{"ref": f"t{i}", "caption": "c" * 160,
                       "headers": ["h" * 80] * 12,
                       "rows": [["v" * 120] * 12 for _ in range(20)],
                       "total_rows": 500} for i in range(6)],
           "tabs": [], "dialogs": []}
    obs = bt.compact_observation(raw)
    assert len(_json.dumps(obs, ensure_ascii=False)) <= bt.MAX_OBSERVATION_CHARS
