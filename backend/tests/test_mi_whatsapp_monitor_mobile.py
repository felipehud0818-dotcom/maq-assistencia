"""Fatia 2: WhatsApp Web de verdade (API desativada) + celular em 2º plano.

Primeiro contato fake -> saudação+formulário -> coleta -> OS criada ->
usuário informado; sem duplicar saudação; grupo não respondido; fora
de horário; opt-out/pausa; PC offline fila/retomada; tarefa mobile
fecha a aba e conclui com push fake.
"""
import asyncio
import copy
import os
import sys
import types
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_local_agent as local
import mi_notifications
import mi_whatsapp as wa
import mi_whatsapp_monitor as monitor
import whatsapp_module
from test_mi_orchestrator_hybrid import FakeCollection, FakeMongo, run

EMAIL = "admin@mastermaq.example"
PHONE = "5531999990001"
IN_HOURS = datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc)   # 10h SP
OUT_HOURS = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)   # 22h SP


class Collection(FakeCollection):
    async def update_one(self, query, update, upsert=False):
        result = await super().update_one(query, update)
        if upsert and not result.modified_count:
            doc = {}
            self._apply(doc, update)
            self.docs.append(doc)
            return type("R", (), {"modified_count": 1})()
        return result

    def find(self, query=None, projection=None):
        cursor = super().find(query, projection)
        cursor.limit = lambda n: cursor
        return cursor


class Mongo(FakeMongo):
    def __getitem__(self, name):
        return self.collections.setdefault(name, Collection())

    def __getattr__(self, name):
        return self[name]


def make_service(*, online=True, history=None, env=None):
    mongo = Mongo()
    db = Mongo()
    sent, notified, created = [], [], []

    async def sender(owner, spec):
        sent.append(spec)
        return {"task_id": f"task-{len(sent)}", "agent_online": online}

    async def notify(email, *, title, body, tag=""):
        notified.append({"email": email, "title": title, "body": body})
        return {"chat": {}, "push": {"sent": 1}}

    async def create_os(fields, payload):
        created.append(fields)
        return {"os_number": "90001"}

    async def history_lookup(phone):
        return history

    service = monitor.WhatsAppMonitor(
        db, mongo, create_os=create_os, sender=sender, notify=notify,
        history_lookup=history_lookup, env=env or {})
    return service, mongo, sent, notified, created


def chat(text, mid="m1", phone=PHONE, name="+55 31 99999-0001",
         group=False):
    return {"name": name, "phone": phone, "is_group": group, "unread": 1,
            "preview": text,
            "messages": [{"id": mid, "text": text, "from_me": False}]}


def msg(text, mid):
    return {"id": mid, "text": text, "from_me": False}


ANSWERS = ["Maria Silva", "Rua das Flores, 123", "Centro",
           "Belo Horizonte", "30110000", "geladeira", "Hisense",
           "RD-46", "não gela", "sim"]


# ---------------------------------------------------------------------------
# API oficial desativada por padrão
# ---------------------------------------------------------------------------

def test_whatsapp_api_disabled_without_opt_in():
    assert whatsapp_module.api_enabled({}) is False
    assert whatsapp_module.api_enabled(
        {"MI_WHATSAPP_API_ENABLED": "true"}) is False  # sem credenciais
    assert whatsapp_module.api_enabled({
        "MI_WHATSAPP_API_ENABLED": "true",
        "WA_PERMANENT_TOKEN": "x", "WA_PHONE_NUMBER_ID": "1"}) is True
    with pytest.raises(whatsapp_module.WhatsAppApiDisabled):
        run(whatsapp_module.send_text(Mongo(), PHONE, "oi"))
    with pytest.raises(whatsapp_module.WhatsAppApiDisabled):
        run(whatsapp_module.send_route_schedule(Mongo(), {"orders": []}))


def test_whatsapp_api_routes_blocked_and_status_clear(monkeypatch):
    monkeypatch.delenv("MI_WHATSAPP_API_ENABLED", raising=False)
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    mongo = Mongo()

    async def verify_token():
        return {"email": EMAIL}

    app = FastAPI()
    router = APIRouter(prefix="/api")
    whatsapp_module.setup_whatsapp_routes(router, mongo, verify_token)
    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/api/whatsapp/send",
                       json={"to": PHONE, "text": "oi"})
    assert resp.status_code == 403
    assert "WhatsApp Web" in resp.json()["detail"]
    resp = client.post("/api/whatsapp/webhook", json={})
    assert resp.status_code == 403
    status = client.get("/api/whatsapp/webhook-status").json()
    assert status["api_enabled"] is False
    assert status["channel"] == "whatsapp_web"


def test_send_whatsapp_action_routed_to_web(monkeypatch):
    monkeypatch.delenv("MI_WHATSAPP_API_ENABLED", raising=False)
    monkeypatch.setenv("JWT_SECRET", "test-secret-for-offline-tests")
    import mi_agent
    mongo = Mongo()
    db = Mongo()
    fake_server = types.ModuleType("server")
    fake_server.mongo_db = mongo
    monkeypatch.setitem(sys.modules, "server", fake_server)
    result = run(mi_agent.execute(
        db, {"type": "send_whatsapp", "phone": PHONE,
             "text": "Sua OS ficou pronta."}, {"email": EMAIL}))
    assert "WhatsApp Web" in result["text"]
    task = mongo["mi_edge_tasks"].docs[0]
    assert task["kind"] == "whatsapp"
    assert task["whatsapp"]["action"] == "enviar"
    assert task["whatsapp"]["auto_approved"] is False  # aprovação normal
    assert task["status"] == "queued"


def test_auto_send_guard_only_for_authorized_flow():
    obs = {"url": "https://web.whatsapp.com/", "text": "Digite uma mensagem",
           "elements": [
               {"ref": "e1", "role": "textbox",
                "name": "Digite uma mensagem", "enabled": True, "value": ""},
               {"ref": "e2", "role": "button", "name": "Enviar",
                "enabled": True}]}
    auto = wa.validate_spec({"action": "enviar", "phone": PHONE,
                             "text": "Olá! Como posso te ajudar?",
                             "auto_approved": True,
                             "auto_kind": "greeting", "outbox_id": "o1"})
    assert wa.action_guard(
        {"action": "type", "ref": "e1", "text": auto["text"],
         "submit": True}, obs, auto) is None
    # Texto diferente do exato continua bloqueado mesmo no automático.
    guard = wa.action_guard(
        {"action": "type", "ref": "e1", "text": "outra coisa",
         "submit": True}, obs, auto)
    assert guard["error"]["error"]["code"] == "whatsapp_text_mismatch"
    normal = wa.validate_spec({"action": "enviar", "phone": PHONE,
                               "text": "oi"})
    assert wa.action_guard({"action": "click", "ref": "e2"}, obs,
                           normal)["approval"]["code"] == "whatsapp_send"
    # Chat/modelo não liga o automático sozinho na fila.
    mongo = Mongo()
    tid = run(local.queue_whatsapp_task(mongo, {"email": EMAIL}, auto))
    task = mongo["mi_edge_tasks"].docs[0]
    assert task["id"] == tid
    assert task["whatsapp"]["auto_approved"] is False


# ---------------------------------------------------------------------------
# Primeiro contato -> coleta -> OS
# ---------------------------------------------------------------------------

def test_first_contact_greeting_form_collection_os_and_notify():
    service, mongo, sent, notified, created = make_service()

    async def scenario():
        # Baseline: primeira leitura não saúda backlog.
        base = await service.handle_report(
            EMAIL, state="connected", chats=[], now=IN_HOURS)
        assert base["baseline"] is True and not sent
        first = chat("Oi, minha geladeira parou", "m1")
        report = await service.handle_report(
            EMAIL, state="connected", chats=[first], now=IN_HOURS)
        assert report["processed"][0]["action"] == "greeting_sent"
        assert sent[0]["text"].startswith("Olá! Como posso te ajudar?")
        assert "nome completo" in sent[0]["text"]
        assert sent[0]["auto_approved"] is True
        # Mesma mensagem de novo: sem duplicar saudação.
        again = await service.handle_report(
            EMAIL, state="connected", chats=[first], now=IN_HOURS)
        assert again["processed"] == []
        assert len([s for s in sent
                    if s["auto_kind"] == "greeting"]) == 1
        outcome = None
        for i, answer in enumerate(ANSWERS):
            outcome = await service.handle_message(
                EMAIL, first, msg(answer, f"a{i}"), now=IN_HOURS)
        return outcome

    outcome = run(scenario())
    assert outcome["action"] == "os_created"
    assert outcome["os_number"] == "90001"
    assert created[0]["customer_name"] == "Maria Silva"
    assert created[0]["phone1"] == "31999990001"
    assert created[0]["address"] == "Rua das Flores"
    assert created[0]["number"] == "123"
    assert created[0]["cep"] == "30110-000"
    assert created[0]["service_type"] == "Garantia Hisense"
    assert "OS 90001" in sent[-1]["text"]  # confirmação ao cliente
    titles = [n["title"] for n in notified]
    assert any("primeiro contato" in t for t in titles)
    assert any("OS criada pelo WhatsApp" in t for t in titles)
    conv = mongo[monitor.CONVERSATIONS].docs[0]
    assert conv["state"] == "done" and conv["os_number"] == "90001"
    kinds = [d["kind"] for d in mongo[monitor.AUDIT].docs]
    assert "first_contact" in kinds and "os_created" in kinds


def test_group_not_answered_and_known_customer_not_greeted():
    service, mongo, sent, notified, _ = make_service(
        history={"os_number": "12345"})
    group = chat("alguém pode ajudar?", "g1", phone="",
                 name="Família", group=True)
    outcome = run(service.handle_message(
        EMAIL, group, msg("alguém pode ajudar?", "g1"), now=IN_HOURS))
    assert outcome["action"] == "group_notified" and not sent
    known = chat("e aí, alguma novidade?", "k1")
    outcome = run(service.handle_message(
        EMAIL, known, msg("e aí, alguma novidade?", "k1"), now=IN_HOURS))
    assert outcome["action"] == "known_notified" and not sent
    assert any("grupo" in n["title"] for n in notified)


def test_outside_hours_queues_and_flush_greets_on_opening():
    service, mongo, sent, notified, _ = make_service()
    first = chat("Oi", "m1")
    outcome = run(service.handle_message(
        EMAIL, first, msg("Oi", "m1"), now=OUT_HOURS))
    assert outcome["action"] == "queued_outside_hours" and not sent
    assert any("fora do horário" in n["title"] for n in notified)
    flushed = run(service.flush_pending(now=IN_HOURS))
    assert flushed["greetings"] == 1
    assert sent[0]["text"].startswith("Olá! Como posso te ajudar?")


def test_opt_out_and_pause():
    service, mongo, sent, notified, _ = make_service()
    first = chat("Oi", "m1")
    run(service.handle_message(EMAIL, first, msg("Oi", "m1"),
                               now=IN_HOURS))
    assert len(sent) == 1
    outcome = run(service.handle_message(
        EMAIL, first, msg("parar", "m2"), now=IN_HOURS))
    assert outcome["action"] == "opted_out"
    outcome = run(service.handle_message(
        EMAIL, first, msg("Maria Silva", "m3"), now=IN_HOURS))
    assert outcome["action"] == "opted_out_silent"

    # Pausa da empresa: mensagem nova só avisa, não responde.
    service2, mongo2, sent2, notified2, _ = make_service()
    mongo2["mi_settings"].docs.append(
        {"id": "whatsapp_auto", "paused": True})
    outcome = run(service2.handle_message(
        EMAIL, chat("Oi", "p1", phone="5531888880002"),
        msg("Oi", "p1"), now=IN_HOURS))
    assert outcome["action"] == "paused_notified" and not sent2


def test_invalid_answer_reasks_then_hands_to_user():
    service, mongo, sent, notified, created = make_service()
    first = chat("Oi", "m1")
    run(service.handle_message(EMAIL, first, msg("Oi", "m1"),
                               now=IN_HOURS))
    out = run(service.handle_message(EMAIL, first, msg("x", "a1"),
                                     now=IN_HOURS))
    assert out["action"] == "reask"
    out = run(service.handle_message(EMAIL, first, msg("1", "a2"),
                                     now=IN_HOURS))
    assert out["action"] == "needs_user" and not created
    assert any("preciso de você" in n["title"] for n in notified)


def test_pc_offline_queue_and_requeue_on_reconnect():
    service, mongo, sent, notified, _ = make_service(online=False)
    first = chat("Oi", "m1")
    outcome = run(service.handle_message(
        EMAIL, first, msg("Oi", "m1"), now=IN_HOURS))
    assert outcome["action"] == "greeting_sent"  # enfileirado, não perdido
    outbox = mongo[monitor.OUTBOX].docs[0]
    assert outbox["status"] == "queued" and outbox["agent_online"] is False
    assert any("aguardando o PC" in n["title"] for n in notified)
    # Sessão desconectada/QR: aviso uma vez, fila preservada.
    report = run(service.handle_report(
        EMAIL, state="awaiting_qr", chats=[], now=IN_HOURS))
    assert report["queued_outbox"] == 1
    assert any("desconectado" in n["title"] for n in notified)
    # Tarefa morreu (PC caiu): flush reenfileira.
    mongo["mi_edge_tasks"].docs.append(
        {"id": outbox["task_id"], "status": "error"})
    flushed = run(service.flush_pending(now=IN_HOURS))
    assert flushed["requeued"] == 1
    assert len(sent) == 2
    # Confirmação de envio fecha o outbox.
    new_task = mongo[monitor.OUTBOX].docs[-1]["task_id"]
    assert run(service.mark_outbox_sent(new_task)) is True
    assert mongo[monitor.OUTBOX].docs[-1]["status"] == "sent"


def test_monitor_routes_status_pause_config():
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    mongo = Mongo()
    db = Mongo()

    async def require_admin():
        return {"email": EMAIL}

    app = FastAPI()
    router = APIRouter(prefix="/api")
    monitor.setup_mi_whatsapp_monitor_routes(
        router, db, mongo, require_admin)
    app.include_router(router)
    client = TestClient(app)
    status = client.get("/api/mi/whatsapp/auto/status").json()
    assert status["channel"] == "whatsapp_web"
    assert status["config"]["start_hour"] == 8
    assert status["config"]["end_hour"] == 19
    paused = client.post("/api/mi/whatsapp/auto/pause",
                         json={"paused": True}).json()
    assert paused["paused"] is True
    assert client.get("/api/mi/whatsapp/auto/status").json(
    )["config"]["paused"] is True
    cfg = client.put("/api/mi/whatsapp/auto/config",
                     json={"form_url": "https://example.com/os"}).json()
    assert cfg["config"]["form_url"] == "https://example.com/os"


# ---------------------------------------------------------------------------
# Celular em segundo plano
# ---------------------------------------------------------------------------

def test_task_status_list_and_push_dedupe(monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    mongo = Mongo()
    mongo["mi_edge_tasks"].docs.append({
        "id": "t1", "user_email": EMAIL, "source": "local_agent",
        "kind": "browser", "status": "awaiting_safety_approval",
        "task": "Consultar OS", "executor": "local", "target": "auto",
        "summary": "Aguardando aprovação", "log": [], "resumable": True,
        "pending_safety_checks": [{"code": "x", "message": "Enviar?"}],
        "created_at": "2026-12-22T13:00:00+00:00",
        "updated_at": "2026-12-22T13:01:00+00:00"})

    async def require_admin():
        return {"email": EMAIL}

    app = FastAPI()
    router = APIRouter(prefix="/api")
    local.setup_mi_local_agent_routes(router, mongo, require_admin)
    app.include_router(router)
    client = TestClient(app)
    status = client.get("/api/mi-local-agent/tasks/t1").json()
    assert status["needs_approval"] is True
    assert status["background"] is True
    listing = client.get("/api/mi-local-agent/tasks").json()
    assert listing["tasks"][0]["id"] == "t1"
    assert listing["tasks"][0]["needs_approval"] is True

    pushes = []

    class FakePush:
        def __init__(self, store):
            pass

        async def send_to_user(self, email, payload):
            pushes.append((email, payload))
            return {"sent": 1}

    monkeypatch.setattr(mi_notifications, "PushService", FakePush)
    task = {"id": "t1", "user_email": EMAIL, "conversation_id": "c1"}
    run(local._report_result(mongo, task, "Tarefa concluída: OS consultada."))
    run(local._report_result(mongo, task, "Tarefa concluída: OS consultada."))
    assert len(pushes) == 1  # dedupe: fechar/reabrir não duplica push
    assert mongo["mi_messages"].docs  # resultado também no chat


def test_pc_offline_task_queues_and_cloud_fallback(monkeypatch):
    import mi_cloud
    mongo = Mongo()
    # Frente 2: worker desligado e PC offline — enfileira para a nuvem
    # com aviso do que falta configurar; nunca cai p/ PC/celular.
    monkeypatch.delenv("MI_CLOUD_BROWSER_ENABLED", raising=False)
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site",
        ["example.com"], conversation_id="c1", origin="mobile"))
    assert queued["executor"] == "cloud"
    assert queued["executor_card"] == "cloud"
    assert queued["background"] is True
    assert "MI_CLOUD_BROWSER_ENABLED" in queued["queued_reason"]
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "queued"
    assert mongo["mi_edge_tasks"].docs[0]["source"] == "cloud_agent"
    # Com nuvem ligada e worker vivo: nuvem mesmo com PC desligado.
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    run(mi_cloud.record_worker_heartbeat(mongo, "cloud-test"))
    queued = run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Consultar site",
        ["example.com"], conversation_id="c1", origin="mobile"))
    assert queued["executor"] == "cloud"
    assert queued["queued_reason"] is None


def test_mobile_background_chat_completes_with_push(monkeypatch):
    from test_mi_streaming_full import build_app, completed_event, \
        scripted_provider
    client, mongo, _db = build_app(monkeypatch)
    pushes = []

    class FakePush:
        def __init__(self, store):
            pass

        async def send_to_user(self, email, payload):
            pushes.append(payload)
            return {"sent": 1}

    monkeypatch.setattr(mi_notifications, "PushService", FakePush)
    scripted_provider(monkeypatch, [
        [{"type": "delta", "text": "Pronto, fiz em segundo plano."},
         completed_event("resp_bg",
                         message="Pronto, fiz em segundo plano.")],
    ], [])
    resp = client.post("/api/mi/chat/background", json={
        "message": "oi, faz aí em segundo plano",
        "request_id": "run-mobile-1"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["background"] is True and body["run_id"] == "run-mobile-1"
    # "Fecha o app": só consulta o status depois, sem manter conexão.
    status = {}
    for _ in range(50):
        status = client.get("/api/mi/tasks/run-mobile-1").json()
        if status.get("status") == "completed":
            break
    assert status["status"] == "completed", status
    assert mongo["mi_messages"].docs[-1]["content"] == \
        "Pronto, fiz em segundo plano."
    assert pushes and pushes[0]["title"] == "MI: tarefa concluída"
    listing = client.get("/api/mi/tasks").json()
    assert "tasks" in listing


def test_agent_250_whatsapp_monitor_extraction(tmp_path, monkeypatch):
    from test_mi_orchestrator_hybrid import load_agent_module
    agent = load_agent_module(tmp_path, monkeypatch)
    assert agent.AGENT_VERSION == "2.5.0"
    assert agent.CAPABILITIES["whatsapp_monitor"] is True

    class FakeRow:
        first = None

        def __init__(self, page):
            self.page = page
            self.first = self

        def click(self, timeout=None):
            self.page.clicked = True

    class FakePage:
        url = "https://web.whatsapp.com/"
        clicked = False

        def evaluate(self, script, arg=None):
            if "pane-side" in script:
                return [{"name": "+55 31 99999-0001", "unread": 1,
                         "preview": "Oi", "is_group": False,
                         "messages": []},
                        {"name": "Família", "unread": 2,
                         "preview": "oi", "is_group": True,
                         "messages": []}]
            if "message-in" in script:
                return [{"id": "w1", "text": "Oi", "from_me": False}]
            if "header" in script:
                return "+55 31 99999-0001"
            return "Pesquisar ou começar uma nova conversa. Digite uma mensagem"

        def locator(self, selector):
            page = self

            class _Loc:
                def filter(self, has_text=None):
                    return FakeRow(page)
            return _Loc()

        def wait_for_timeout(self, ms):
            pass

    driver = agent.BrowserDriver.__new__(agent.BrowserDriver)
    driver.allowed_domains = ["web.whatsapp.com"]
    driver.page = FakePage()
    driver.context = type("C", (), {"pages": [driver.page]})()
    driver._elements = {}
    driver._dialogs = []
    report = driver.whatsapp_chats()
    assert report["state"] == "connected"
    assert report["chats"][0]["messages"][0]["text"] == "Oi"
    parsed = wa.parse_chat_list({"chats": report["chats"]})
    assert parsed[0]["phone"] == "5531999990001"
    assert parsed[1]["is_group"] is True
