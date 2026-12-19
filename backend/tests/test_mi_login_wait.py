"""Offline tests: browser stays open for login/approval + vault fill.

Covers the production bug (window opened and closed before the user could
log in to Telecontrol), the login-session/continue contract, vault fill
only on the right domain with approval, and HQ vs Hisense accounts
sharing the same Telecontrol address.
"""
import asyncio
import base64
import copy
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_browser_tools as bt
import mi_local_agent as local
import mi_muse_provider as muse
import mi_vault as vault
from test_mi_orchestrator_hybrid import (
    build_client, function_call, load_agent_module, run)

EMAIL = "admin@mastermaq.example"
SECRET_HQ = "senha-hq-super-secreta"
SECRET_HISENSE = "senha-hisense-super-secreta"

LOGIN_OBS = {
    "url": "https://telecontrol.example/login", "title": "Telecontrol",
    "text": "Acesse sua conta para continuar",
    "elements": [
        {"ref": "e1", "role": "textbox", "name": "Usuário", "type": "text",
         "value": "", "enabled": True},
        {"ref": "e2", "role": "textbox", "name": "Senha", "type": "password",
         "value": "", "enabled": True},
        {"ref": "e3", "role": "button", "name": "Entrar", "type": "submit",
         "enabled": True},
    ],
    "tables": [], "tabs": [], "dialogs": [],
}
NORMAL_OBS = {
    "url": "https://telecontrol.example/os", "title": "Ordens",
    "text": "Lista de ordens de serviço",
    "elements": [
        {"ref": "e1", "role": "button", "name": "Buscar", "type": "submit",
         "enabled": True},
        {"ref": "e9", "role": "link", "name": "Sair", "type": "link",
         "enabled": True},
    ],
    "tables": [], "tabs": [], "dialogs": [],
}


@pytest.fixture
def vault_key(monkeypatch):
    monkeypatch.setenv("MI_VAULT_KEY",
                       base64.b64encode(bytes(range(32))).decode())


def queue(client_mongo, text="Consultar OS no Telecontrol"):
    mongo = client_mongo
    return run(local.queue_task(mongo, {"email": EMAIL}, text,
                                ["telecontrol.example"]))


def claim(client, headers):
    task = client.get("/api/mi-local-agent/next", headers=headers).json()["task"]
    assert task
    return task


def add_credential(mongo, label, username, password):
    return run(vault.create_credential(
        mongo, {"email": EMAIL}, domain="telecontrol.example",
        username=username, password=password, label=label))


def add_hq_hisense(mongo):
    # Hisense first: a first-by-domain lookup would decrypt the wrong
    # (newest) account, so selection must be by credential_id.
    hisense = add_credential(mongo, "Telecontrol Hisense",
                             "hisense.logistica", SECRET_HISENSE)
    hq = add_credential(mongo, "Telecontrol HQ", "hq.logistica", SECRET_HQ)
    return hq, hisense


def observe(client, headers, task_id, obs, call_id=None):
    body = {"observation": copy.deepcopy(obs)}
    if call_id:
        body["call_id"] = call_id
    return client.post(
        f"/api/mi-local-agent/tasks/{task_id}/observe-hybrid",
        headers=headers, json=body)


def control(client, headers, task_id, event="waiting", **fields):
    return client.post(f"/api/mi-local-agent/tasks/{task_id}/control",
                       headers=headers, json={"event": event, **fields})


# ---------------------------------------------------------------------------
# Selection helpers (HQ / Hisense)
# ---------------------------------------------------------------------------

def test_select_credential_hq_hisense_and_ambiguity():
    creds = [
        {"id": "1", "label": "Telecontrol HQ", "domain": "t.example",
         "username": "hq.logistica", "status": "active"},
        {"id": "2", "label": "Telecontrol Hisense", "domain": "t.example",
         "username": "hisense.logistica", "status": "active"},
    ]
    assert bt.select_credential(
        creds, "consultar OS da Hisense")["selected"]["id"] == "2"
    assert bt.select_credential(
        creds, "relatório HQ de hoje")["selected"]["id"] == "1"
    ambiguous = bt.select_credential(creds, "consultar OS no Telecontrol")
    assert ambiguous["ambiguous"] is True
    assert ambiguous["selected"] is None
    assert bt.select_credential(creds[:1], "qualquer")["selected"]["id"] == "1"
    assert bt.mask_username("hisense.logistica") == "hi***a"
    assert bt.mask_username("hq@empresa.example") == "hq***@empresa.example"
    assert bt.logout_ref(NORMAL_OBS) == "e9"
    assert bt.login_fields(LOGIN_OBS)["password_ref"] == "e2"
    # Incidental password field on a listing page is not a login screen.
    listing = {**NORMAL_OBS, "elements": NORMAL_OBS["elements"] + [
        {"ref": "e5", "role": "textbox", "name": "Senha atual",
         "type": "password", "enabled": True}]}
    assert bt.login_fields(listing) is None


def test_login_wait_seconds_env(monkeypatch):
    monkeypatch.delenv("MI_LOGIN_WAIT_SECONDS", raising=False)
    assert local.login_wait_seconds() == 600
    monkeypatch.setenv("MI_LOGIN_WAIT_SECONDS", "123")
    assert local.login_wait_seconds() == 123
    assert local.login_session_seconds() == 1800


# ---------------------------------------------------------------------------
# Backend: waiting_user does not end the task
# ---------------------------------------------------------------------------

def test_ask_user_waits_and_continue_resumes(monkeypatch):
    monkeypatch.setenv("MI_LOGIN_WAIT_SECONDS", "123")
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_ask_user", "c1",
                      {"question": "Faça login no Telecontrol."}),
        function_call("browser_finish", "c2",
                      {"summary": "OS consultada.", "evidence": ["OS 1"]}),
    ])
    task_id = queue(mongo)
    claim(client, headers)
    step = observe(client, headers, task_id, NORMAL_OBS).json()
    assert step["done"] is False
    assert step["needs_user"] is True and step["waiting_user"] is True
    assert step["wait_seconds"] == 123
    assert "Já entrei, continuar" in step["message"]
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "waiting_user"
    assert mongo["mi_runs"].docs[0]["status"] == "waiting_user"
    # Control heartbeat renews the lease: no duplicate claim while waiting.
    assert control(client, headers, task_id).json()["action"] == "wait_user"
    assert client.get("/api/mi-local-agent/next",
                      headers=headers).json()["task"] is None
    # "Já entrei, continuar" -> control tells the agent to resume.
    assert client.post(f"/api/mi-local-agent/tasks/{task_id}/continue",
                       json={}).json() == {"ok": True}
    resumed = control(client, headers, task_id).json()
    assert resumed["action"] == "continue"
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "running"
    done = observe(client, headers, task_id, NORMAL_OBS, call_id="c1").json()
    assert done["done"] is True and "OS consultada" in done["message"]


def test_waiting_lease_expired_reclaims_once(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_ask_user", "c1", {"question": "Login?"}),
    ])
    task_id = queue(mongo)
    claim(client, headers)
    observe(client, headers, task_id, NORMAL_OBS)
    doc = mongo["mi_edge_tasks"].docs[0]
    doc["lease_expires_at"] = (datetime.now(timezone.utc)
                               - timedelta(seconds=10)).isoformat()
    nxt = client.get("/api/mi-local-agent/next", headers=headers).json()["task"]
    assert nxt["id"] == task_id and nxt["resume_waiting"] is True
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "running"


def test_login_session_contract_and_expiry(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])
    bad = client.post("/api/mi-local-agent/login-session",
                      json={"url": "http://telecontrol.example/login"})
    assert bad.status_code == 400
    created = client.post("/api/mi-local-agent/login-session",
                          json={"url": "https://telecontrol.example/login"})
    assert created.status_code == 200
    task_id = created.json()["task_id"]
    assert created.json()["ok"] is True
    task = claim(client, headers)
    assert task["kind"] == "login_session"
    assert task["url"] == "https://telecontrol.example/login"
    assert task["wait_seconds"] == 1800
    # Continue also works with no request body at all.
    assert client.post(
        f"/api/mi-local-agent/tasks/{task_id}/continue").json() == {"ok": True}
    assert control(client, headers, task_id).json()["action"] == "continue"
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "done"
    # Expiry pauses resumable; the browser window stays open.
    created2 = client.post("/api/mi-local-agent/login-session",
                           json={"url": "https://telecontrol.example/login"})
    task2 = claim(client, headers)
    expired = control(client, headers, task2["id"], event="expired").json()
    assert expired["action"] == "expired"
    doc = [d for d in mongo["mi_edge_tasks"].docs
           if d["id"] == created2.json()["task_id"]][0]
    assert doc["status"] == "paused" and doc["resumable"] is True
    assert not doc.get("browser_closed_at")
    assert "continua aberta" in doc["summary"]
    assert any("esgotado" in e["text"] for e in doc["log"])


# ---------------------------------------------------------------------------
# Backend: vault selection, approval, fill
# ---------------------------------------------------------------------------

def test_vault_hisense_selected_approved_and_filled(monkeypatch, vault_key):
    client, mongo, headers = build_client(monkeypatch, [])
    hq, hisense = add_hq_hisense(mongo)
    task_id = queue(mongo, "Consultar as OS da Hisense no Telecontrol")
    claim(client, headers)
    step = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step["done"] is False and step["needs_approval"] is True
    check = step["safety_checks"][0]
    assert check["code"] == "vault_fill"
    assert check["label"] == "Telecontrol Hisense"
    assert check["username_masked"] == "hi***a"
    assert check["credential_id"] == hisense["id"]
    assert SECRET_HISENSE not in json.dumps(step)
    status = client.get("/api/mi-local-agent/status").json()
    assert status["pending_approvals"][0]["pending_safety_checks"][0][
        "label"] == "Telecontrol Hisense"
    # No fill before approval.
    early = client.post(f"/api/mi-local-agent/tasks/{task_id}/vault-fill",
                        headers=headers,
                        json={"url": LOGIN_OBS["url"],
                              "credential_id": hisense["id"]})
    assert early.status_code == 403 and SECRET_HISENSE not in early.text
    decided = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/safety-decision?decision=approve")
    assert decided.json()["vault_fill"] is True
    ctrl = control(client, headers, task_id).json()
    assert ctrl["action"] == "vault_fill"
    assert ctrl["vault"]["credential_id"] == hisense["id"]
    assert SECRET_HISENSE not in json.dumps(ctrl)
    # Wrong credential / wrong domain never release a secret.
    wrong_cred = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/vault-fill", headers=headers,
        json={"url": LOGIN_OBS["url"], "credential_id": hq["id"]})
    assert wrong_cred.status_code == 403
    wrong_domain = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/vault-fill", headers=headers,
        json={"url": "https://evil.example/login",
              "credential_id": hisense["id"]})
    assert wrong_domain.status_code == 403
    filled = client.post(f"/api/mi-local-agent/tasks/{task_id}/vault-fill",
                         headers=headers,
                         json={"url": LOGIN_OBS["url"],
                               "credential_id": hisense["id"],
                               "username_ref": "e1", "password_ref": "e2"})
    assert filled.status_code == 200
    body = filled.json()
    assert body["username"] == "hisense.logistica"
    assert body["password"] == SECRET_HISENSE
    assert body["credential_id"] == hisense["id"]
    # One attempt only; still on login screen -> manual wait, no re-offer.
    again = client.post(f"/api/mi-local-agent/tasks/{task_id}/vault-fill",
                        headers=headers,
                        json={"url": LOGIN_OBS["url"],
                              "credential_id": hisense["id"]})
    assert again.status_code in (403, 409)
    step2 = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step2["waiting_user"] is True and step2["needs_user"] is True
    doc = mongo["mi_edge_tasks"].docs[0]
    assert SECRET_HISENSE not in json.dumps(doc)
    assert SECRET_HQ not in json.dumps(doc)
    audit = json.dumps(mongo["mi_vault_audit"].docs)
    assert SECRET_HISENSE not in audit and SECRET_HQ not in audit


def test_vault_ambiguity_asks_without_filling(monkeypatch, vault_key):
    client, mongo, headers = build_client(monkeypatch, [])
    hq, hisense = add_hq_hisense(mongo)
    task_id = queue(mongo, "Consultar OS no Telecontrol")
    claim(client, headers)
    step = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step["waiting_user"] is True
    assert step["reason"] == "credential_choice"
    labels = {o["label"] for o in step["options"]}
    assert labels == {"Telecontrol HQ", "Telecontrol Hisense"}
    doc = mongo["mi_edge_tasks"].docs[0]
    assert doc["status"] == "waiting_user"
    assert not doc.get("pending_safety_checks")
    # Continue without choosing asks again; choosing HQ offers HQ approval.
    client.post(f"/api/mi-local-agent/tasks/{task_id}/continue", json={})
    assert control(client, headers, task_id).json()["action"] == "continue"
    step2 = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step2["reason"] == "credential_choice"
    client.post(f"/api/mi-local-agent/tasks/{task_id}/continue",
                json={"credential_label": "Telecontrol HQ"})
    assert control(client, headers, task_id).json()["action"] == "continue"
    step3 = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step3["needs_approval"] is True
    assert step3["safety_checks"][0]["label"] == "Telecontrol HQ"
    assert step3["safety_checks"][0]["credential_id"] == hq["id"]
    assert step3["safety_checks"][0]["username_masked"] == "hq***a"


def test_vault_deny_falls_back_to_manual_login(monkeypatch, vault_key):
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_finish", "c1", {"summary": "Pronto."}),
    ])
    add_credential(mongo, "Telecontrol", "usuario.teste", SECRET_HQ)
    task_id = queue(mongo)
    claim(client, headers)
    step = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step["needs_approval"] is True
    denied = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/safety-decision?decision=deny")
    assert denied.json()["status"] == "waiting_user"
    ctrl = control(client, headers, task_id).json()
    assert ctrl["action"] == "wait_user" and ctrl["vault_denied"] is True
    assert "Já entrei, continuar" in ctrl["message"]
    client.post(f"/api/mi-local-agent/tasks/{task_id}/continue", json={})
    assert control(client, headers, task_id).json()["action"] == "continue"
    done = observe(client, headers, task_id, NORMAL_OBS).json()
    assert done["done"] is True


def test_account_switch_logs_out_before_filling(monkeypatch, vault_key):
    client, mongo, headers = build_client(monkeypatch, [])
    hq, hisense = add_hq_hisense(mongo)
    mongo["mi_browser_profiles"].docs.append({
        "user_email": EMAIL, "device_id": "dev1", "executor": "local",
        "domain": "telecontrol.example", "credential_id": hq["id"],
        "label": "Telecontrol HQ", "username_masked": "hq***a"})
    task_id = queue(mongo, "Baixar relatório da Hisense")
    claim(client, headers)
    step = observe(client, headers, task_id, NORMAL_OBS).json()
    # Deterministic logout click (Sair = e9), no model, no fill on top of
    # the HQ session.
    assert step["action"] == {"action": "click", "ref": "e9",
                              "call_id": None}
    doc = mongo["mi_edge_tasks"].docs[0]
    assert any("saindo da conta atual" in e["text"] for e in doc["log"])
    step2 = observe(client, headers, task_id, LOGIN_OBS).json()
    assert step2["needs_approval"] is True
    assert step2["safety_checks"][0]["label"] == "Telecontrol Hisense"


def test_account_switch_without_logout_waits(monkeypatch, vault_key):
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_finish", "c1", {"summary": "Ok."}),
    ])
    hq, hisense = add_hq_hisense(mongo)
    mongo["mi_browser_profiles"].docs.append({
        "user_email": EMAIL, "device_id": "dev1", "executor": "local",
        "domain": "telecontrol.example", "credential_id": hq["id"],
        "label": "Telecontrol HQ", "username_masked": "hq***a"})
    task_id = queue(mongo, "Consultar OS da Hisense")
    claim(client, headers)
    obs = {**NORMAL_OBS, "elements": NORMAL_OBS["elements"][:1]}
    step = observe(client, headers, task_id, obs).json()
    assert step["waiting_user"] is True
    assert step["reason"] == "account_switch"
    assert "Telecontrol Hisense" in step["message"]
    client.post(f"/api/mi-local-agent/tasks/{task_id}/continue", json={})
    assert control(client, headers, task_id).json()["action"] == "continue"
    done = observe(client, headers, task_id, obs).json()
    assert done["done"] is True


def test_visual_approval_and_login_wait(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])
    responses = [
        {"response_id": "r1", "message": "", "status": "completed",
         "computer_calls": [{"call_id": "v1", "actions": [{"type": "click",
                                                           "x": 1, "y": 1}],
                             "pending_safety_checks": [{"code": "x"}]}]},
        {"response_id": "r2", "message": "Faça login para continuar.",
         "status": "completed", "computer_calls": []},
        {"response_id": "r3", "message": "Concluído.",
         "status": "completed", "computer_calls": []},
    ]

    async def fake_start(task, shot, instructions, mime_type=None):
        return responses.pop(0)

    monkeypatch.setattr(muse, "start_computer_use", fake_start)
    shot = base64.b64encode(b"\x89PNG" + b"0" * 64).decode()
    task_id = queue(mongo)
    claim(client, headers)
    step = client.post(f"/api/mi-local-agent/tasks/{task_id}/observe",
                       headers=headers,
                       json={"screenshot_b64": shot,
                             "page_url": "https://telecontrol.example/os",
                             "page_title": "OS"}).json()
    assert step["done"] is False and step["needs_approval"] is True
    assert step["waiting_approval"] is True and step["wait_seconds"] == 600
    client.post(f"/api/mi-local-agent/tasks/{task_id}/safety-decision"
                "?decision=approve")
    ctrl = control(client, headers, task_id).json()
    assert ctrl["action"] == "resume_approved" and ctrl["actions"]
    # Login message in visual mode waits instead of ending/closing.
    task2 = queue(mongo)
    claim(client, headers)
    step2 = client.post(f"/api/mi-local-agent/tasks/{task2}/observe",
                        headers=headers,
                        json={"screenshot_b64": shot,
                              "page_url": "https://telecontrol.example/login",
                              "page_title": "Login"}).json()
    assert step2["done"] is False and step2["waiting_user"] is True
    assert "Já entrei, continuar" in step2["message"]


# ---------------------------------------------------------------------------
# Local agent: window stays open, resumes, expiry records reason
# ---------------------------------------------------------------------------

class FakeWaitDriver:
    def __init__(self, observations=None, login_states=None):
        self.observations = list(observations or [copy.deepcopy(NORMAL_OBS)])
        self.login_states = list(login_states or [])
        self.current_url = self.observations[0]["url"]
        self.executed = []
        self.bring_front_calls = 0
        self.close_calls = 0
        self.filled = None

    def snapshot(self):
        obs = self.observations.pop(0) if len(self.observations) > 1 \
            else self.observations[0]
        self.current_url = obs["url"]
        return copy.deepcopy(obs)

    def login_state(self):
        if self.login_states:
            state = self.login_states.pop(0) if len(self.login_states) > 1 \
                else self.login_states[0]
            return dict(state)
        return {"url": self.current_url, "has_password": False,
                "closed": False}

    def bring_to_front(self):
        self.bring_front_calls += 1

    def is_closed(self):
        return False

    def execute_hybrid(self, action):
        self.executed.append(action)
        return {"ok": True, "action": action["action"]}

    def fill_credential(self, username, password, **kwargs):
        self.filled = (username, password, kwargs)
        return {"ok": True, "action": "vault_fill", "submitted": True}

    def close(self, reason="completed"):
        self.close_calls += 1


def fake_api_factory(steps, controls):
    calls = []

    def fake_api(client, method, path, timeout=30, **kwargs):
        calls.append((path, kwargs.get("json") or {}))
        if path.endswith("/observe-hybrid") or path.endswith("/observe"):
            return steps.pop(0)
        if path.endswith("/control"):
            return controls.pop(0) if controls else {"action": "wait"}
        return {"ok": True}

    return fake_api, calls


def test_agent_waits_for_login_and_resumes_same_window(tmp_path, monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    driver = FakeWaitDriver(
        observations=[LOGIN_OBS, NORMAL_OBS],
        login_states=[
            {"url": LOGIN_OBS["url"], "has_password": True},
            {"url": NORMAL_OBS["url"], "has_password": False},
            {"url": NORMAL_OBS["url"], "has_password": False},
        ])
    steps = [{"done": False, "needs_user": True, "waiting_user": True,
              "wait_seconds": 600, "reason": "login", "call_id": None,
              "message": agent.LOGIN_WAIT_MESSAGE},
             {"done": True, "message": "Pronto."}]
    controls = [{"action": "wait_user"}, {"action": "wait_user"},
                {"action": "wait_user"}, {"action": "continue"}]
    fake_api, calls = fake_api_factory(steps, controls)
    monkeypatch.setattr(agent, "api", fake_api)
    monkeypatch.setattr(agent, "POLL_SECONDS", 0)
    # Poll fast in tests.
    original_wait = agent.wait_for_user
    monkeypatch.setattr(agent, "wait_for_user",
                        lambda *a, **k: original_wait(
                            *a, poll_seconds=0.001,
                            sleep=lambda s: None, **k))
    reason = agent.run_hybrid_task(None, driver, {"id": "t1"}, None)
    assert reason == "completed"
    assert driver.bring_front_calls >= 1
    assert driver.close_calls == 0  # caller closes only after return
    assert any(c[1].get("event") == "login_done" for c in calls)


def test_agent_approval_keeps_window_and_executes_pending(tmp_path,
                                                          monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    driver = FakeWaitDriver()
    steps = [{"done": False, "needs_approval": True,
              "waiting_approval": True, "wait_seconds": 600,
              "call_id": "c1", "action": None},
             {"done": True, "message": "Enviado."}]
    controls = [{"action": "wait_approval"},
                {"action": "resume_approved", "call_id": "c1",
                 "hybrid_action": {"action": "click", "ref": "e1",
                                   "call_id": "c1"}}]
    fake_api, _calls = fake_api_factory(steps, controls)
    monkeypatch.setattr(agent, "api", fake_api)
    original_wait = agent.wait_for_user
    monkeypatch.setattr(agent, "wait_for_user",
                        lambda *a, **k: original_wait(
                            *a, poll_seconds=0.001,
                            sleep=lambda s: None, **k))
    reason = agent.run_hybrid_task(None, driver, {"id": "t1"}, None)
    assert reason == "completed"
    assert driver.executed == [{"action": "click", "ref": "e1",
                                "call_id": "c1"}]
    assert driver.close_calls == 0


def test_agent_wait_expiry_reports_reason(tmp_path, monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    driver = FakeWaitDriver(
        observations=[LOGIN_OBS],
        login_states=[{"url": LOGIN_OBS["url"], "has_password": True}])
    controls = [{"action": "wait_user"}] * 10
    fake_api, calls = fake_api_factory([], controls)
    monkeypatch.setattr(agent, "api", fake_api)
    clock = {"now": 0.0}

    def sleep(seconds):
        clock["now"] += seconds

    result = agent.wait_for_user(
        None, driver, "t1", wait_seconds=5, reason="login",
        initial_url=LOGIN_OBS["url"], initial_has_password=True,
        poll_seconds=2, sleep=sleep, clock=lambda: clock["now"])
    assert result["outcome"] == "expired"
    assert any(c[1].get("event") == "expired" for c in calls)
    assert driver.close_calls == 0


def test_agent_vault_fill_only_selected_credential(tmp_path, monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    driver = FakeWaitDriver(observations=[LOGIN_OBS])
    info = {"domain": "telecontrol.example", "credential_id": "hisense-id",
            "label": "Telecontrol Hisense", "username_ref": "e1",
            "password_ref": "e2", "submit_ref": "e3"}
    calls = []

    def fake_api(client, method, path, timeout=30, **kwargs):
        calls.append((path, kwargs.get("json") or {}))
        if path.endswith("/vault-fill"):
            assert kwargs["json"]["credential_id"] == "hisense-id"
            return {"ok": True, "credential_id": "hisense-id",
                    "domain": "telecontrol.example",
                    "username": "hisense.logistica",
                    "password": SECRET_HISENSE,
                    "username_ref": "e1", "password_ref": "e2",
                    "submit_ref": "e3"}
        return {"ok": True}

    monkeypatch.setattr(agent, "api", fake_api)
    result = agent.do_vault_fill(None, driver, "t1", info)
    assert result["ok"] is True
    assert driver.filled[0] == "hisense.logistica"
    assert SECRET_HISENSE not in json.dumps(result)
    assert any(c[1].get("event") == "vault_filled" for c in calls)
    # Wrong domain: never even asks the backend for the secret.
    driver.current_url = "https://evil.example/login"
    calls.clear()
    refused = agent.do_vault_fill(None, driver, "t1", info)
    assert refused["ok"] is False
    assert not any(c[0].endswith("/vault-fill") for c in calls)


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector
        self.first = self

    def count(self):
        return 1

    def click(self, timeout=None):
        self.page.clicked.append(self.selector)

    def fill(self, text, timeout=None):
        self.page.filled.append((self.selector, text))


class FakePage:
    def __init__(self, url):
        self.url = url
        self.clicked = []
        self.filled = []

    def locator(self, selector):
        return FakeLocator(self, selector)

    def wait_for_load_state(self, state, timeout=None):
        pass

    def bring_to_front(self):
        pass

    def title(self):
        return "Login"


def test_local_driver_fill_credential_domain_check(tmp_path, monkeypatch,
                                                   caplog):
    agent = load_agent_module(tmp_path, monkeypatch)
    driver = agent.BrowserDriver.__new__(agent.BrowserDriver)
    driver.allowed_domains = ["telecontrol.example"]
    driver._elements = {e["ref"]: e for e in LOGIN_OBS["elements"]}
    driver._dialogs = []
    driver.page = FakePage("https://evil.example/login")
    driver.context = type("C", (), {"pages": [driver.page]})()
    with pytest.raises(PermissionError):
        driver.fill_credential("u", SECRET_HQ, username_ref="e1",
                               password_ref="e2",
                               expected_domain="telecontrol.example",
                               submit_ref="e3")
    assert driver.page.filled == []
    driver.page = FakePage(LOGIN_OBS["url"])
    driver.context = type("C", (), {"pages": [driver.page]})()
    result = driver.fill_credential(
        "hisense.logistica", SECRET_HISENSE, username_ref="e1",
        password_ref="e2", expected_domain="telecontrol.example",
        submit_ref="e3")
    assert result["submitted"] is True
    assert SECRET_HISENSE not in json.dumps(result)
    assert SECRET_HISENSE not in caplog.text
    assert [v for _s, v in driver.page.filled] == ["hisense.logistica",
                                                   SECRET_HISENSE]


def test_tray_has_login_item(tmp_path, monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    labels = []

    class MenuItem:
        def __init__(self, label, action=None, **kwargs):
            labels.append(label if isinstance(label, str) else "status")

    class Menu:
        SEPARATOR = object()

        def __init__(self, *items):
            self.items = items

    class Icon:
        def __init__(self, *args):
            pass

        def run_detached(self):
            pass

    agent.pystray = type("P", (), {"Menu": Menu, "MenuItem": MenuItem,
                                   "Icon": Icon})
    monkeypatch.setattr(agent, "_tray_image", lambda: None)
    agent.start_tray()
    assert "Abrir navegador para login" in labels


# ---------------------------------------------------------------------------
# Cloud driver/worker
# ---------------------------------------------------------------------------

def test_cloud_driver_fill_credential_domain_check(caplog):
    import mi_browser_driver as driver_mod
    driver = driver_mod.CloudBrowserDriver.__new__(
        driver_mod.CloudBrowserDriver)
    driver.allowed_domains = ["telecontrol.example"]
    driver._elements = {e["ref"]: e for e in LOGIN_OBS["elements"]}
    driver._dialogs = []
    driver.page = FakePage("https://evil.example/login")
    driver.context = type("C", (), {"pages": [driver.page]})()
    with pytest.raises(PermissionError):
        driver.fill_credential("u", SECRET_HQ, username_ref="e1",
                               password_ref="e2",
                               expected_domain="telecontrol.example")
    assert driver.page.filled == []
    driver.page = FakePage(LOGIN_OBS["url"])
    driver.context = type("C", (), {"pages": [driver.page]})()
    result = driver.fill_credential(
        "hq.logistica", SECRET_HQ, username_ref="e1", password_ref="e2",
        expected_domain="telecontrol.example", submit_ref="e3")
    assert result["ok"] is True and result["submitted"] is True
    assert SECRET_HQ not in json.dumps(result)
    assert SECRET_HQ not in caplog.text


def test_cloud_worker_vault_hisense_with_approval(monkeypatch, tmp_path,
                                                  vault_key):
    import mi_cloud
    import mi_cloud_worker as worker_mod
    from test_mi_cloud_capabilities import FakeMongo

    mongo = FakeMongo()
    hq, hisense = add_hq_hisense(mongo)
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL},
        "Consultar OS da Hisense no Telecontrol",
        ["telecontrol.example"], conversation_id="conv1", target="cloud"))

    class CloudFakeDriver:
        def __init__(self):
            self.logged_in = False
            self.filled = None
            self.closed = False
            self.current_url = LOGIN_OBS["url"]
            self.actions = []

        def snapshot(self):
            obs = NORMAL_OBS if self.logged_in else LOGIN_OBS
            self.current_url = obs["url"]
            return copy.deepcopy(obs)

        def fill_credential(self, username, password, **kwargs):
            assert kwargs["expected_domain"] == "telecontrol.example"
            self.filled = (username, password)
            self.logged_in = True
            return {"ok": True, "action": "vault_fill", "submitted": True}

        def execute_hybrid(self, action):
            self.actions.append(action)
            return {"ok": True, "action": action["action"]}

        def close(self, reason="completed"):
            self.closed = True

    holder = {}

    def factory(*, domains, profile_dir, download_dir, upload_dir):
        holder["driver"] = CloudFakeDriver()
        return holder["driver"]

    async def decide(state, tool_output):
        state["tokens"] = 10
        return {"action": "finish", "summary": "OS da Hisense consultada.",
                "evidence": ["OS 1"], "call_id": "c9"}

    worker = worker_mod.CloudWorker(
        mongo, driver_factory=factory, decide=decide,
        profile_base=tmp_path / "profiles", work_base=tmp_path / "work",
        approval_poll_seconds=0.01, approval_timeout_seconds=5)

    async def scenario():
        task = asyncio.create_task(worker.run_once())
        for _ in range(300):
            await asyncio.sleep(0.01)
            doc = mongo["mi_edge_tasks"].docs[0]
            if doc.get("status") == "awaiting_safety_approval":
                check = doc["pending_safety_checks"][0]
                assert check["code"] == "vault_fill"
                assert check["label"] == "Telecontrol Hisense"
                assert check["username_masked"] == "hi***a"
                assert check["credential_id"] == hisense["id"]
                assert holder["driver"].filled is None
                doc["safety_approved"] = True
                doc["vault_fill_approved"] = True
                doc["vault_approved_by"] = EMAIL
                doc["status"] = "running"
                break
        assert await task is True

    run(scenario())
    assert holder["driver"].filled == ("hisense.logistica", SECRET_HISENSE)
    assert mongo["mi_runs"].docs[0]["status"] == "completed"
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "done"
    assert mongo["mi_browser_profiles"].docs[0]["label"] == \
        "Telecontrol Hisense"
    everything = json.dumps({
        k: v.docs for k, v in mongo.collections.items()
        if k != vault.CREDENTIALS_COLLECTION})
    assert SECRET_HISENSE not in everything
    assert SECRET_HQ not in everything
