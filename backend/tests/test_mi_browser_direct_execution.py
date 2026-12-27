"""Regressão 27/12: MI não executa na nuvem / proposta órfã.

Exemplo exato do Felipe: pediu verificar Telecontrol Hisense/HQ do
último mês contra as 7342 OS daqui; a MI disse que deixou proposta
aberta aguardando Confirmar, o cartão nunca apareceu, ele confirmou
no texto e ela respondeu que não tinha acesso ao Telecontrol.

Correção: browser_task executa direto (sem cartão prévio; passo
sensível pausa no executor), proposta só narrada vira execução,
“confirmo” executa o pendente/órfão e pendentes são duráveis.
"""
import json
import os
import pathlib
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import mi_agent
import mi_module
import test_mi_streaming_full as base

ROOT = pathlib.Path(__file__).resolve().parents[1]
PEDIDO = ("verificar no Telecontrol Hisense e HQ do último mês até "
          "hoje quais OSs existem lá e não estão nas 7342 daqui")
ORFA = ("Deixei proposta nova aberta para verificar no Telecontrol "
        "Hisense e HQ do último mês até hoje quais OSs existem lá e "
        "não estão nas 7342 daqui. Só falta você clicar em Confirmar "
        "no cartão para eu executar e te trazer o comparativo.")
SEM_ACESSO = ("Aqui nesta conversa eu não tenho o acesso ao "
              "Telecontrol aberto para puxar os dados.")


def test_browser_task_nao_exige_cartao():
    assert "browser_task" not in mi_agent.CONFIRM_TYPES
    assert "browser_task" in mi_agent.DIRECT_TYPES
    # Escrita de dados continua com aprovação.
    assert "update_os" in mi_agent.CONFIRM_TYPES
    assert "delete_os" in mi_agent.CONFIRM_TYPES


def test_guardas_com_exemplo_exato():
    assert mi_agent.is_browser_execution_request(PEDIDO)
    assert mi_agent.browser_domains_for(PEDIDO) == [
        "posvenda.telecontrol.com.br"]
    assert mi_agent.claims_orphan_proposal(ORFA)
    assert mi_agent.claims_no_access(SEM_ACESSO)
    synth = mi_agent.synthesize_browser_task(PEDIDO, ORFA, [])
    assert synth["type"] == "browser_task"
    assert synth["domains"] == ["posvenda.telecontrol.com.br"]
    # Já executando: não sintetiza de novo.
    assert mi_agent.synthesize_browser_task(
        PEDIDO, ORFA, [{"type": "browser_task"}]) is None
    # Pergunta comum sem alegação: não sintetiza.
    assert mi_agent.synthesize_browser_task(
        PEDIDO, "Encontrei 3 OSs.", []) is None
    assert mi_agent.is_text_confirmation("Confirmo")
    assert mi_agent.is_text_confirmation("sim, pode executar")
    assert not mi_agent.is_text_confirmation("confirmo o roteiro de amanhã?")
    assert mi_agent.asks_where_card("Cadê o card?")
    assert "Confirmar" not in mi_agent.strip_orphan_proposal_claims(ORFA)


def test_proposta_orfa_reconstroi_pedido_original():
    history = [
        {"role": "user", "content": PEDIDO},
        {"role": "assistant", "content": ORFA},
        {"role": "user", "content": "Cadê o card?"},
    ]
    task = mi_agent.orphan_proposal_request(history)
    assert task["type"] == "browser_task"
    assert "7342" in task["task"]
    assert task["domains"] == ["posvenda.telecontrol.com.br"]


def _fake_execute(monkeypatch, executed):
    async def fake(db, action, payload=None):
        executed.append(action)
        return {"text": "Tarefa t-1 executando no navegador da MI "
                        "(nuvem); roda em segundo plano mesmo com o "
                        "PC desligado.",
                "task_id": "t-1", "executor": "cloud",
                "executor_label": "Navegador da MI (nuvem)"}
    monkeypatch.setattr(mi_module.mi_agent, "execute", fake)


def test_modelo_so_narra_proposta_e_sistema_executa_direto(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    executed = []
    _fake_execute(monkeypatch, executed)
    calls = []
    base.scripted_provider(monkeypatch, [
        [{"type": "delta", "text": ORFA},
         base.completed_event("r1", message=ORFA)],
    ], calls)
    resp = client.post("/api/mi/chat/stream", json={
        "message": PEDIDO, "request_id": "run-orfa-1",
        "conversation_id": "conv-orfa"})
    assert resp.status_code == 200, resp.text
    events = base.parse_sse(resp.text)
    assert not [d for e, d in events if e == "approval.required"]
    completed = [d for e, d in events if e == "run.completed"][0]
    content = completed["message"]["content"]
    assert "executando no navegador da MI" in content
    assert "Confirmar no cartão" not in content
    assert executed and executed[0]["type"] == "browser_task"
    assert executed[0]["domains"] == ["posvenda.telecontrol.com.br"]
    cards = completed["message"]["actions"]
    assert cards[0]["type"] == "browser_task"
    assert cards[0]["status"] == "done"
    assert cards[0]["task_id"] == "t-1"
    assert mongo["mi_actions"].docs[0]["status"] == "done"


def test_confirmo_no_texto_executa_proposta_orfa(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    executed = []
    _fake_execute(monkeypatch, executed)
    mongo["mi_conversations"].docs.append({
        "id": "conv-x", "user_email": base.EMAIL, "title": "t",
        "created_at": "2026-12-27T20:00:00+00:00",
        "updated_at": "2026-12-27T20:00:00+00:00"})
    mongo["mi_messages"].docs.extend([
        {"id": "m1", "conversation_id": "conv-x", "role": "user",
         "content": PEDIDO, "created_at": "2026-12-27T20:01:00+00:00"},
        {"id": "m2", "conversation_id": "conv-x", "role": "assistant",
         "content": ORFA, "created_at": "2026-12-27T20:02:00+00:00"},
    ])
    resp = client.post("/api/mi/chat", json={
        "message": "Confirmo", "conversation_id": "conv-x"})
    assert resp.status_code == 200, resp.text
    msg = resp.json()["message"]
    assert "executando no navegador da MI" in msg["content"]
    assert "não tenho" not in msg["content"]
    assert executed and "7342" in executed[0]["task"]


def test_confirmo_executa_pendente_e_pendentes_sao_duraveis(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    executed = []
    _fake_execute(monkeypatch, executed)
    mongo["mi_actions"].docs.append({
        "id": "act-1", "user_email": base.EMAIL,
        "conversation_id": "conv-y",
        "action": {"type": "browser_task", "task": PEDIDO,
                   "domains": ["posvenda.telecontrol.com.br"]},
        "status": "pending",
        "created_at": "2026-12-27T20:00:00+00:00",
        "run_id": "run-y", "task_id": "run-y", "task_title": "Telecontrol"})
    pend = client.get("/api/mi/actions/pending")
    assert pend.status_code == 200, pend.text
    assert [a["id"] for a in pend.json()["actions"]] == ["act-1"]
    assert pend.json()["actions"][0]["status"] == "pending"

    resp = client.post("/api/mi/chat", json={
        "message": "Confirmo", "conversation_id": "conv-y"})
    assert resp.status_code == 200, resp.text
    assert "executando no navegador da MI" in \
        resp.json()["message"]["content"]
    assert executed and executed[0]["type"] == "browser_task"
    assert mongo["mi_actions"].docs[0]["status"] == "done"
    assert client.get("/api/mi/actions/pending").json()["actions"] == []


def test_cade_o_card_remostra_pendente(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    mongo["mi_actions"].docs.append({
        "id": "act-2", "user_email": base.EMAIL,
        "conversation_id": "conv-z",
        "action": {"type": "update_os", "os_number": "28013",
                   "fields": {"status": "Concluído"}},
        "status": "pending",
        "created_at": "2026-12-27T20:00:00+00:00"})
    resp = client.post("/api/mi/chat", json={
        "message": "Cadê o card?", "conversation_id": "conv-z"})
    assert resp.status_code == 200, resp.text
    cards = resp.json()["message"]["actions"]
    assert cards[0]["id"] == "act-2"
    assert cards[0]["status"] == "pending"


def test_prompts_nao_mandam_confirmar_cartao_nem_negar_acesso():
    module_src = (ROOT / "mi_module.py").read_text()
    caps_src = (ROOT / "mi_capabilities.py").read_text()
    assert "ao confirmar o cartão, ela executa" not in module_src
    assert "tarefa em site externo (navegador" not in caps_src
    assert "executa DIRETO" in module_src
    frontend = (ROOT.parent / "frontend" / "src" / "pages"
                / "MiPage.js").read_text()
    assert "mi-pending-actions" in frontend
    assert "/mi/actions/pending" in frontend
