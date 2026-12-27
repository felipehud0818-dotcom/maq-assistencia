"""WhatsApp Web humano (Frente 2): edição antes de aprovar, resumo
estruturado, desambiguação de contato, conversas recentes e grupo.

Só backend: o cartão de aprovação no frontend integra depois usando o
contrato ``POST /tasks/{id}/safety-decision?decision=approve`` com
corpo opcional ``{"edited_text": "..."}``.
"""
import copy
import hashlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_browser_tools as bt
import mi_capabilities as caps
import mi_local_agent as local
import mi_whatsapp as wa
from test_mi_orchestrator_hybrid import build_client, function_call, run

EMAIL = "admin@mastermaq.example"

CHAT_OBS = {
    "url": "https://web.whatsapp.com/", "title": "WhatsApp",
    "text": ("Ana Cliente. Oi, meu ar-condicionado parou de gelar. "
             "Digite uma mensagem"),
    "elements": [
        {"ref": "e1", "role": "textbox", "name": "Digite uma mensagem",
         "type": "div", "enabled": True, "value": ""},
        {"ref": "e2", "role": "button", "name": "Anexar",
         "type": "button", "enabled": True},
        {"ref": "e3", "role": "button", "name": "Enviar",
         "type": "button", "enabled": True},
    ],
    "tables": [], "tabs": [], "dialogs": [],
}

GROUP_OBS = {**copy.deepcopy(CHAT_OBS), "is_group": True,
             "current_chat": {"name": "Equipe Mastermaq",
                              "is_group": True}}


def queue(mongo, spec):
    return run(local.queue_whatsapp_task(mongo, {"email": EMAIL}, spec))


def claim(client, headers):
    task = client.get("/api/mi-local-agent/next",
                      headers=headers).json()["task"]
    assert task
    return task


def observe(client, headers, task_id, obs, call_id=None):
    body = {"observation": copy.deepcopy(obs)}
    if call_id:
        body["call_id"] = call_id
    return client.post(
        f"/api/mi-local-agent/tasks/{task_id}/observe-hybrid",
        headers=headers, json=body)


def chat_obs_with_value(value):
    obs = copy.deepcopy(CHAT_OBS)
    obs["elements"][0]["value"] = value
    return obs


# ---------------------------------------------------------------------------
# 1. Editar o texto antes de aprovar
# ---------------------------------------------------------------------------

def test_validate_spec_never_preserves_forged_approved_hash():
    forged = hashlib.sha256("oi".encode()).hexdigest()
    spec = wa.validate_spec({
        "action": "enviar", "contact": "Ana", "text": "oi",
        "approved_text_sha256": forged, "approved_text_edited": True})
    # Campo interno do backend: modelo/usuário não forja aprovação.
    assert spec["approved_text_sha256"] == ""
    assert spec["approved_text_edited"] is False
    # Sem hash, o envio continua pedindo aprovação como hoje.
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "oi", "submit": True},
        CHAT_OBS, spec)
    assert guard["approval"]["code"] == "whatsapp_send"
    assert guard["approval"]["whatsapp"]["editable"] is True


def test_edited_hash_guard_type_enter_and_button():
    spec = wa.validate_spec({"action": "enviar", "contact": "Ana",
                             "text": "texto original"})
    edited = wa.apply_approved_edit(spec, "texto editado pelo usuário")
    assert edited["text"] == "texto editado pelo usuário"
    assert edited["approved_text_sha256"] == hashlib.sha256(
        "texto editado pelo usuário".encode()).hexdigest()
    assert edited["approved_text_edited"] is True
    # type+submit conferindo com o hash: envia sem novo cartão.
    assert wa.action_guard(
        {"action": "type", "ref": "e1",
         "text": "texto editado pelo usuário", "submit": True},
        CHAT_OBS, edited) is None
    # Texto antigo/divergente: bloqueia, nunca envia.
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "texto original",
         "submit": True}, CHAT_OBS, edited)
    assert guard["error"]["error"]["code"] == \
        "whatsapp_approved_text_mismatch"
    # Enter e botão Enviar conferem o texto que está na caixa.
    ok_obs = chat_obs_with_value("texto editado pelo usuário")
    assert wa.action_guard({"action": "press", "key": "Enter"},
                           ok_obs, edited) is None
    assert wa.action_guard({"action": "click", "ref": "e3"},
                           ok_obs, edited) is None
    bad_obs = chat_obs_with_value("texto original")
    for action in ({"action": "press", "key": "Enter"},
                   {"action": "click", "ref": "e3"}):
        guard = wa.action_guard(action, bad_obs, edited)
        assert guard["error"]["error"]["code"] == \
            "whatsapp_approved_text_mismatch"
    # Caixa vazia/não conferível no Enter: bloqueia e manda digitar o
    # texto exato aprovado com submit numa ação só.
    guard = wa.action_guard({"action": "press", "key": "Enter"},
                            CHAT_OBS, edited)
    assert guard["error"]["error"]["code"] == \
        "whatsapp_approved_text_mismatch"
    # Edição inválida: erro claro.
    with pytest.raises(ValueError, match="vazio"):
        wa.apply_approved_edit(spec, "   ")
    with pytest.raises(ValueError, match="4000"):
        wa.apply_approved_edit(spec, "x" * 4001)


def test_edited_approval_flow_end_to_end(monkeypatch):
    original = "Oi Ana, o técnico passa amanhã."
    edited_text = "Oi Ana, o técnico passa amanhã às 9h. Pode ser?"
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_type", "s1",
                      {"ref": "e1", "text": original, "submit": True}),
        # Após a edição o modelo tenta o texto antigo: a guarda barra
        # e devolve para corrigir, sem executar nada na página.
        function_call("browser_type", "s2",
                      {"ref": "e1", "text": original, "submit": True}),
        function_call("browser_type", "s3",
                      {"ref": "e1", "text": edited_text, "submit": True}),
    ])
    task_id = queue(mongo, {"action": "enviar", "contact": "Ana Cliente",
                            "text": original})
    claim(client, headers)
    step = observe(client, headers, task_id, CHAT_OBS).json()
    assert step["needs_approval"] is True
    assert step["safety_checks"][0]["whatsapp"]["editable"] is True
    # Texto editado vazio ou longo demais: 400 claro, sem aprovar e
    # sem consumir o cartão (continua aguardando decisão).
    for bad in ("", "   ", "x" * 4001):
        res = client.post(
            f"/api/mi-local-agent/tasks/{task_id}/safety-decision"
            "?decision=approve", json={"edited_text": bad})
        assert res.status_code == 400
        assert mongo["mi_edge_tasks"].docs[0]["status"] == \
            "awaiting_safety_approval"
    # Aprovar com edição: spec atualizado, hash registrado, ação
    # pendente com o texto antigo limpa, nada enviado ainda.
    approved = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/safety-decision"
        "?decision=approve", json={"edited_text": edited_text}).json()
    assert approved["ok"] is True
    assert approved["hybrid_action"] is None
    assert approved["text_edited"] is True
    assert approved["edited_text_applied"] is True
    assert approved["sent"] is False
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["whatsapp"]["text"] == edited_text
    assert doc["whatsapp"]["approved_text_sha256"] == hashlib.sha256(
        edited_text.encode()).hexdigest()
    assert doc["pending_hybrid_action"] is None
    assert not doc.get("whatsapp_sends")  # conta só no despacho
    audit = doc["whatsapp_audit"][0]
    assert audit["edited_by_user"] is True
    assert edited_text not in str(doc["whatsapp_audit"])
    assert original not in str(doc["whatsapp_audit"])
    # A MI digita o texto aprovado: divergente é barrado no caminho,
    # o exato é despachado sem novo cartão e o hash é consumido.
    claim(client, headers)
    step = observe(client, headers, task_id, CHAT_OBS,
                   call_id="s1").json()
    assert step["needs_approval"] is False
    assert step["action"]["action"] == "type"
    assert step["action"]["text"] == edited_text
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["whatsapp_sends"] == 1
    assert doc["whatsapp"]["approved_text_sha256"] == ""
    # Hash consumido: repetir o mesmo texto pede aprovação de novo.
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": edited_text,
         "submit": True}, CHAT_OBS, doc["whatsapp"])
    assert guard["approval"]["code"] == "whatsapp_send"
    # Confirmação na tela encerra a tarefa.
    sent_obs = copy.deepcopy(CHAT_OBS)
    sent_obs["text"] += " " + edited_text
    step = observe(client, headers, task_id, sent_obs,
                   call_id="s3").json()
    assert step["done"] is True
    assert "confirmada na tela" in step["message"]


def test_deny_with_edited_text_sends_nothing(monkeypatch):
    text = "Oi Ana, tudo bem?"
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_type", "s1",
                      {"ref": "e1", "text": text, "submit": True}),
    ])
    task_id = queue(mongo, {"action": "enviar", "contact": "Ana",
                            "text": text})
    claim(client, headers)
    step = observe(client, headers, task_id, CHAT_OBS).json()
    assert step["needs_approval"] is True
    denied = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/safety-decision"
        "?decision=deny", json={"edited_text": "não enviar isto"}).json()
    assert denied["sent"] is False and denied["status"] == "paused"
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["whatsapp"]["text"] == text  # edição ignorada na recusa
    assert doc["whatsapp"]["approved_text_sha256"] == ""
    assert not doc.get("whatsapp_sends")


# ---------------------------------------------------------------------------
# 2. Resumo estruturado
# ---------------------------------------------------------------------------

def test_structured_summary_in_instructions_plan_and_task_text():
    for action in ("ler", "resumir"):
        spec = wa.validate_spec({"action": action, "contact": "Ana"})
        instructions = wa.hybrid_instructions(spec)
        for marker in ("Quem é", "O que pede", "Pendências",
                       "OS relacionada", "Próxima ação sugerida",
                       "Rascunho de resposta sugerido",
                       "NÃO enviado", "nunca invente"):
            assert marker in instructions, (action, marker)
        text = wa.task_text(spec)
        for marker in ("quem é", "o que pede", "pendências",
                       "OS relacionada", "próxima ação sugerida",
                       "rascunho de resposta sugerido",
                       "nunca enviado sem aprovação"):
            assert marker in text, (action, marker)
        plan = wa.build_plan(spec)
        consolidate = next(s for s in plan["stages"]
                           if s["key"] == "consolidate")
        assert "rascunho de resposta sugerido" in consolidate["goal"]
        assert "nunca enviado sem aprovação" in consolidate["goal"]


# ---------------------------------------------------------------------------
# 3. Desambiguação
# ---------------------------------------------------------------------------

def test_match_contacts_unique_ambiguous_none():
    candidates = [{"name": "Ana Cliente", "phone": "5531999998888"},
                  {"name": "Ana Paula", "phone": "5531988887777"},
                  {"name": "José Silva", "phone": "5531977776666"}]
    # Acento/caixa não atrapalham; grafia aproximada também casa.
    result = wa.match_contacts(candidates, "jose silva")
    assert result["status"] == "unique"
    assert result["match"]["name"] == "José Silva"
    result = wa.match_contacts(candidates, "ana clente")
    assert result["status"] == "unique"
    assert result["match"]["name"] == "Ana Cliente"
    # Telefone casa pelo sufixo, com ou sem DDI.
    result = wa.match_contacts(candidates, "31999998888")
    assert result["status"] == "unique"
    assert result["match"]["name"] == "Ana Cliente"
    # Duas Anas: ambíguo, lista candidatos e não escolhe ninguém.
    result = wa.match_contacts(candidates, "Ana")
    assert result["status"] == "ambiguous"
    assert result["match"] is None
    assert [c["name"] for c in result["candidates"]] == \
        ["Ana Cliente", "Ana Paula"]
    # Nada parecido: nenhum.
    result = wa.match_contacts(candidates, "Carlos Eduardo")
    assert result["status"] == "none" and result["candidates"] == []
    # Mesmo contato repetido não vira ambiguidade.
    result = wa.match_contacts(candidates + [candidates[0]],
                               "Ana Cliente")
    assert result["status"] == "unique"
    # Instruções mandam perguntar listando candidatos, nunca adivinhar.
    instructions = wa.hybrid_instructions(
        wa.validate_spec({"action": "enviar", "contact": "Ana",
                          "text": "oi"}))
    assert "NUNCA adivinhe" in instructions
    assert "listando os candidatos" in instructions
    plan = wa.build_plan(wa.validate_spec(
        {"action": "enviar", "contact": "Ana", "text": "oi"}))
    locate = next(s for s in plan["stages"] if s["key"] == "locate")
    assert "listando os candidatos" in locate["goal"]


# ---------------------------------------------------------------------------
# 4. Conversas recentes
# ---------------------------------------------------------------------------

def test_recentes_action_plan_and_instructions():
    spec = wa.validate_spec({"action": "recentes", "limit": 15})
    assert spec["action"] == "recentes"
    assert "recentes" in wa.READ_ACTIONS
    assert wa.validate_spec({"action": "conversas_recentes"})["action"] \
        == "recentes"
    text = wa.task_text(spec)
    for marker in ("conversas recentes", "não lidas", "pendências",
                   "próxima ação sugerida", "grupo"):
        assert marker in text, marker
    plan = wa.build_plan(spec)
    titles = [s["title"] for s in plan["stages"]]
    assert "Listar conversas recentes e não lidas" in titles
    assert "Destacar não lidas e pendências" in titles
    # Plano próprio, diferente do de nao_lidas.
    unread_titles = [s["title"] for s in wa.build_plan(
        wa.validate_spec({"action": "nao_lidas"}))["stages"]]
    assert titles != unread_titles
    instructions = wa.hybrid_instructions(spec)
    assert "conversas recentes" in instructions
    assert "não lidas" in instructions
    # A ferramenta do chat expõe a ação e a confirmação de grupo.
    tools = caps.tools_for_groups(["whatsapp"], [])
    fn = tools[0]["function"]
    assert "recentes" in fn["parameters"]["properties"]["acao"]["enum"]
    assert "confirmar_grupo" in fn["parameters"]["properties"]
    # Leitura (recentes) nunca digita na caixa de mensagem.
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "oi", "submit": True},
        CHAT_OBS, spec)
    assert guard["error"]["error"]["code"] == "whatsapp_read_only"


# ---------------------------------------------------------------------------
# 5. Grupo
# ---------------------------------------------------------------------------

def test_group_blocked_and_released_with_confirmation():
    spec = wa.validate_spec({"action": "enviar", "contact": "Equipe",
                             "text": "oi equipe"})
    assert spec["confirm_group"] is False
    assert wa.open_chat_is_group(GROUP_OBS) is True
    assert wa.open_chat_is_group(CHAT_OBS) is False
    # Sem confirmação explícita: digitar, Enter, botão e anexo barram.
    for action in ({"action": "type", "ref": "e1", "text": "oi equipe",
                    "submit": True},
                   {"action": "press", "key": "Enter"},
                   {"action": "click", "ref": "e3"}):
        guard = wa.action_guard(action, GROUP_OBS, spec)
        assert guard["error"]["error"]["code"] == \
            "whatsapp_group_blocked", action
    attach_spec = wa.validate_spec({
        "action": "enviar", "contact": "Equipe", "text": "segue",
        "attachment_name": "relatorio.xlsx"})
    guard = wa.action_guard(
        {"action": "upload", "ref": "e2",
         "file_name": "relatorio.xlsx"}, GROUP_OBS, attach_spec)
    assert guard["error"]["error"]["code"] == "whatsapp_group_blocked"
    # Com confirmação explícita do usuário no spec: volta ao fluxo
    # normal de aprovação, com aviso de grupo no cartão.
    confirmed = wa.validate_spec({
        "action": "enviar", "contact": "Equipe Mastermaq",
        "text": "oi equipe", "confirm_group": True})
    assert confirmed["confirm_group"] is True
    guard = wa.action_guard({"action": "click", "ref": "e3"},
                            GROUP_OBS, confirmed)
    assert guard["approval"]["code"] == "whatsapp_send"
    assert guard["approval"]["whatsapp"]["is_group"] is True
    assert "GRUPO" in guard["approval"]["message"]
    # Automático (primeiro contato) nunca envia em grupo, nem com
    # confirm_group forçado no spec de entrada.
    auto = wa.validate_spec({
        "action": "enviar", "phone": "5531999998888",
        "text": "Olá! Como posso te ajudar?", "auto_approved": True,
        "auto_kind": "greeting", "confirm_group": True})
    assert auto["confirm_group"] is False
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": auto["text"],
         "submit": True}, GROUP_OBS, auto)
    assert guard["error"]["error"]["code"] == "whatsapp_group_blocked"
    assert guard["error"]["error"]["retryable"] is False
    # A observação compactada preserva o indicador de grupo para a
    # guarda enxergar no fluxo real.
    compact = bt.compact_observation(GROUP_OBS)
    assert wa.open_chat_is_group(compact) is True


# --- Frente 1: chamada global + cartão editável (contrato de fonte) ----------
def _frontend(rel):
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    with open(os.path.join(root, "frontend", "src", rel),
              encoding="utf-8") as fh:
        return fh.read()


def test_global_call_mounted_outside_routes_and_fab_anywhere():
    app = _frontend("App.js")
    assert "MiCallProvider" in app
    fab = _frontend("components/mi/MiCallFab.js")
    assert "mi-call-fab" in fab
    ctx = _frontend("context/MiCallContext.js")
    assert "/login" in ctx  # nunca em login/públicas
    # Vínculo é a conversa aberta registrada pela tela da MI (chat novo
    # começa contexto novo); nada de última conversa persistida.
    assert "registeredIdRef" in ctx
    assert "mi:lastConversationId" not in ctx
    assert "DEACTIVATE" in ctx  # logout/troca de usuário encerra
    page = _frontend("pages/MiPage.js")
    assert "useMiCall" in page  # MiPage usa o provedor, sem motor próprio
    assert "getRecognitionConstructor" not in page  # microfone unico no provedor


def test_whatsapp_approval_card_editable_before_approve():
    page = _frontend("pages/MiPage.js")
    assert "mi-whatsapp-approval-text-" in page
    assert "edited_text" in page
    assert "GRUPO" in page
