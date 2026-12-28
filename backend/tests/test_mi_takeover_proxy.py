"""Takeover do navegador em nuvem (estilo Manus) + proxy de saída.

Login/MFA/CAPTCHA: dono assume a janela ao vivo com token curto,
digita sem conteúdo em log/modelo e a MI retoma na mesma janela.
403 de borda/WAF continua reencaminhando (takeover não resolve IP);
proxy de saída só nos domínios configurados, credencial fora de log.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_cloud
import mi_takeover as takeover
import mi_cloud_worker as worker_mod
from test_mi_cloud_capabilities import EMAIL, FakeMongo, run


def test_token_curto_expira_e_so_hash_guardado():
    issued = takeover.issue_token(ttl_seconds=60)
    task = {"takeover_token_hash": issued["token_hash"],
            "takeover_expires_at": issued["expires_at"]}
    assert issued["token"] not in str(task)
    assert takeover.token_valid(task, issued["token"])
    assert not takeover.token_valid(task, "errado")
    assert not takeover.token_valid(task, None)
    later = datetime.now(timezone.utc) + timedelta(seconds=120)
    assert not takeover.token_valid(task, issued["token"], now=later)


def test_eventos_saneados_e_auditoria_sem_conteudo():
    assert takeover.validate_event({"type": "click", "x": 0.5, "y": 0.2})
    assert takeover.validate_event({"type": "click", "x": 2, "y": 0}) is None
    assert takeover.validate_event({"type": "key", "key": "Enter"})
    assert takeover.validate_event({"type": "key", "key": "F12"}) is None
    assert takeover.validate_event({"type": "eval", "code": "x"}) is None
    typed = takeover.validate_event({"type": "type", "text": "segredo"})
    record = takeover.audit_record("t1", EMAIL, "event", typed["type"])
    assert "segredo" not in str(record)
    assert record["event_type"] == "type"


def test_proxy_so_nos_dominios_configurados_sem_credencial_no_log(monkeypatch):
    monkeypatch.setenv(
        "MI_CLOUD_PROXY_URL",
        "http://usuario-exemplo:senha-exemplo@proxy.example:8080")
    monkeypatch.delenv("MI_CLOUD_PROXY_DOMAINS", raising=False)
    config = takeover.proxy_config(["posvenda.telecontrol.com.br"])
    assert config["server"] == "http://proxy.example:8080"
    assert config["username"] == "usuario-exemplo"
    assert takeover.proxy_config(["example.com"]) is None
    described = takeover.proxy_describe(["posvenda.telecontrol.com.br"])
    assert "senha-exemplo" not in described
    assert "usuario-exemplo" not in described
    monkeypatch.setenv("MI_CLOUD_PROXY_DOMAINS", "example.com")
    assert takeover.proxy_config(["posvenda.telecontrol.com.br"]) is None
    assert takeover.proxy_config(["example.com"]) is not None
    monkeypatch.setenv("MI_CLOUD_PROXY_URL", "ftp://proxy.example:21")
    assert takeover.proxy_config(["example.com"]) is None
    assert takeover.is_proxy_failure("net::ERR_PROXY_CONNECTION_FAILED")
    assert not takeover.is_proxy_failure("403 Forbidden")


class LoginDriver:
    """Janela em login; takeover digita e a página 'entra'."""

    def __init__(self):
        self.logged_in = False
        self.events = []
        self.current_url = "https://portal.example/login"

    def snapshot(self):
        if not self.logged_in:
            return {"url": self.current_url, "title": "Login",
                    "text": "Usuário Senha Entrar", "http_status": 200,
                    "elements": [
                        {"ref": "e1", "role": "textbox", "name": "Usuário",
                         "type": "text", "value": "", "enabled": True},
                        {"ref": "e2", "role": "textbox", "name": "Senha",
                         "type": "password", "value": "", "enabled": True},
                        {"ref": "e3", "role": "button", "name": "Entrar",
                         "type": "submit", "value": "", "enabled": True}],
                    "tables": [], "tabs": [], "dialogs": []}
        return {"url": "https://portal.example/os", "title": "OS",
                "text": "Lista de OS", "http_status": 200,
                "elements": [], "tables": [], "tabs": [], "dialogs": []}

    def takeover_frame(self):
        return {"image_b64": "ZmFrZQ==", "url": self.current_url,
                "title": "Login", "viewport": {"width": 1440, "height": 900}}

    def apply_takeover_event(self, event):
        self.events.append(event["type"])
        if event["type"] == "key" and event.get("key") == "Enter":
            self.logged_in = True
        return True

    def execute_hybrid(self, action):
        return {"ok": True, "action": action.get("action"),
                "url": self.current_url}

    def close(self):
        pass


def test_takeover_login_retoma_na_mesma_janela(monkeypatch, tmp_path):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    run(mi_cloud.set_session_opt_in(mongo, EMAIL, True))
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "consultar OS no portal na nuvem",
        ["portal.example"], conversation_id="conv1", target="cloud"))
    driver = LoginDriver()

    async def decide(state, tool_output):
        return {"action": "finish", "summary": "OS consultadas.",
                "call_id": None}

    worker = worker_mod.CloudWorker(
        mongo, driver_factory=lambda **kw: driver, decide=decide,
        profile_base=tmp_path / "profiles", work_base=tmp_path / "work",
        approval_poll_seconds=0.01, approval_timeout_seconds=30)

    async def scenario():
        task = asyncio.create_task(worker.run_once())
        # Espera o worker pausar oferecendo takeover.
        for _ in range(200):
            await asyncio.sleep(0.02)
            doc = mongo["mi_edge_tasks"].docs[0]
            if doc.get("takeover_available"):
                break
        doc = mongo["mi_edge_tasks"].docs[0]
        assert doc["status"] == "waiting_user"
        assert doc["takeover_available"] is True
        assert doc["takeover_session_saved"] is True
        # Dono assume: token emitido pelo backend, eventos digitados.
        issued = takeover.issue_token()
        doc.update({"takeover_active": True,
                    "takeover_token_hash": issued["token_hash"],
                    "takeover_expires_at": issued["expires_at"],
                    "takeover_events": [
                        {"type": "click", "x": 0.5, "y": 0.4},
                        {"type": "type", "text": "nao-registrar"},
                        {"type": "key", "key": "Enter"}]})
        for _ in range(200):
            await asyncio.sleep(0.02)
            if doc.get("takeover_frame"):
                break
        assert doc["takeover_frame"]["image_b64"]
        assert doc["takeover_events"] == []  # apagado ao aplicar
        doc["resume_requested"] = True
        await asyncio.wait_for(task, timeout=10)

    run(scenario())
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "done"
    assert "nao-registrar" not in str(doc.get("log"))
    assert doc["takeover_available"] is False
    assert doc["takeover_frame"] is None
    assert driver.events == ["click", "type", "key"]
