"""Regressões 01/01/2027: sync pausável/login do terminal, WhatsApp
abre conversa e confere destinatário, resposta direta sem etapas."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "local-agent"))

import mi_browser_tools as bt
import mi_parallel as par
import mi_sync_progress as sp
import mi_whatsapp as wa

ROOT = Path(__file__).resolve().parents[2]


def test_sync_tela_usa_mesmo_caminho_do_terminal():
    cmd = sp.terminal_command("python3", "01/12/2026", "01/01/2027", "hisense")
    assert cmd == ["python3", "-u", "run_sync_manual.py", "--start",
                   "01/12/2026", "--end", "01/01/2027",
                   "--source", "hisense"]
    env = sp.terminal_env({"TELECONTROL_LOGIN": "velho",
                           "TELECONTROL_PASSWORD": "velha",
                           "TELECONTROL_LOGIN_HQ": "velho",
                           "TELECONTROL_PASSWORD_HQ": "velha",
                           "TELECONTROL_BASE_URL": "https://velho",
                           "PATH": "/usr/bin"})
    assert not any(k.startswith("TELECONTROL_") for k in env)
    assert env["PYTHONUNBUFFERED"] == "1" and env["PATH"] == "/usr/bin"
    run = (ROOT / "backend/run_sync_manual.py").read_text()
    assert "override=True" in run  # .env do terminal vence herdado
    server = (ROOT / "backend/server.py").read_text()
    assert "asyncio.gather(_run" not in server  # sequencial, não paralelo
    assert "terminal_command" in server and "terminal_env" in server


def test_sync_checkpoint_pausa_e_retomada():
    prog = sp.new_progress("s1", "01/12/2026", "01/01/2027")
    sp.apply_line(prog, "hisense",
                  "[Hisense] Concluído: 10 novas, 2 atualizadas, success=True")
    sp.apply_line(prog, "hq", "Page 3: extracted 20 orders (total: 55)")
    ck = sp.checkpoint(prog)
    assert ck["done_sources"] == ["hisense"]
    assert ck["current_source"] == "hq" and ck["page"] == 3
    assert sp.remaining_sources(prog) == ["hq"]  # concluída não repete
    ui = (ROOT / "frontend/src/components/SyncProgress.js").read_text()
    for marker in ("sync-pause-btn", "sync-resume-btn", "sync-cancel-btn",
                   "Pausar", "Continuar", "retoma da fonte"):
        assert marker in ui
    server = (ROOT / "backend/server.py").read_text()
    for route in ("/pause", "/resume", "/cancel"):
        assert f"/telecontrol/sync/{{sync_id}}{route}" in server
    assert "SIGSTOP" in server and "SIGCONT" in server


def test_sync_erro_login_nomeado_por_fonte():
    msg = sp.login_error_message(
        "hq", "Login attempt 2/2 failed: Login ou senha inválidos")
    assert "[HQ]" in msg and "login" in msg
    assert "TELECONTROL_LOGIN_HQ" in msg and "Próxima ação" in msg
    assert "senha inválidos" in msg  # resposta do portal, sem a senha


OBS = {"url": "https://web.whatsapp.com/", "title": "WhatsApp",
       "text": "Digite uma mensagem",
       "current_chat": {"name": "Ana Cliente", "is_group": False},
       "elements": [{"ref": "e1", "role": "textbox",
                     "name": "Digite uma mensagem", "type": "textbox",
                     "value": "", "enabled": True}]}
SPEC = {"action": "enviar", "contact": "Ana Cliente", "text": "Olá"}


def test_whatsapp_nao_digita_na_conversa_errada():
    wrong = {**OBS, "current_chat": {"name": "Bruno", "is_group": False}}
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "Olá", "submit": True},
        wrong, SPEC)
    assert guard["error"]["error"]["code"] == "whatsapp_wrong_conversation"
    ok = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "Olá", "submit": False},
        OBS, SPEC)
    assert ok is None
    # Acento/grafia tolerados na conferência do cabeçalho.
    accented = {**OBS, "current_chat": {"name": "Ána Cliente"}}
    assert wa.recipient_matches_open_chat(accented, SPEC) is True


def test_whatsapp_bloqueio_automacao_nomeado_sem_contorno():
    blocked = {**OBS, "text": "Conta temporariamente restrita por "
                              "atividade de automação"}
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "Olá", "submit": True},
        blocked, SPEC)
    err = guard["error"]["error"]
    assert err["code"] == "whatsapp_automation_blocked"
    assert "Nada foi enviado" in err["message"]
    assert "não contorna" in err["message"]


def test_whatsapp_abrir_conversa_ferramenta_e_agente():
    names = [t["function"]["name"] for t in bt.browser_tools()]
    assert "browser_open_whatsapp_chat" in names
    assert bt.TOOL_TO_ACTION["browser_open_whatsapp_chat"] == \
        "whatsapp_open_chat"
    agent = (ROOT / "local-agent/mi_local_agent.py").read_text()
    for marker in ("def whatsapp_open_chat", "whatsapp_current_chat",
                   "_whatsapp_wait_open", "whatsapp_contact_ambiguous",
                   "whatsapp_chat_not_opened", '"2.6.0"'):
        assert marker in agent
    # Snapshot preserva a conversa aberta p/ a guarda conferir.
    obs = bt.compact_observation(OBS)
    assert obs["current_chat"]["name"] == "Ana Cliente"


def test_resposta_simples_sem_etapas_tarefa_com_etapas():
    simple = par.classify_request("Oi, tudo bem?", {"intent": "saudacao"},
                                  is_fast_path=True)
    assert simple["kind"] == "simple" and simple["confirmation"] is None
    task = par.classify_request("Sincronize as ordens do Telecontrol",
                                {"intent": "acao", "complexity": 2})
    assert task["kind"] == "task"
    assert task["confirmation"].startswith("Entendi.")
    module = (ROOT / "backend/mi_module.py").read_text()
    assert "run.presentation" in module
    assert '_presentation["kind"] != "task"' in module
    page = (ROOT / "frontend/src/pages/MiPage.js").read_text()
    assert "run.kind === 'task'" in page
    assert "kind: 'simple'" in page


def test_navegador_observar_agir_conferir():
    instructions = bt.hybrid_instructions(["web.whatsapp.com"])
    assert "observar (snapshot estruturado) → agir uma vez →" in instructions
    assert "browser_open_whatsapp_chat" in instructions
    for rel in ("backend/mi_browser_driver.py",
                "local-agent/mi_local_agent.py"):
        src = (ROOT / rel).read_text()
        assert "_verify_action" in src and '"verified"' in src
