"""Offline tests for the MI orchestrator + hybrid browser executor."""
import asyncio
import copy
import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_browser_tools as bt
import mi_local_agent as local
import mi_muse_provider as muse
import mi_orchestrator as orch


@pytest.fixture(autouse=True)
def _restore_event_loop():
    yield
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed")
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


def run(coro):
    # Own loop per call; restore a fresh loop afterwards so sibling suites
    # that rely on get_event_loop() keep working in the same worker.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def make_orchestrator(**kwargs):
    return orch.Orchestrator(orch.InMemoryStore(), **kwargs)


def test_state_machine_transitions_validated():
    o = make_orchestrator()

    async def scenario():
        created = await o.create_run(objective="Consultar OS", user_email="a@b.c")
        assert created["status"] == "queued"
        with pytest.raises(orch.InvalidTransition):
            await o.transition(created["id"], "completed")
        claimed = await o.claim_next("worker-1")
        assert claimed["status"] == "running"
        assert claimed["attempts"] == 1
        assert claimed["lease_expires_at"]
        done = await o.complete(created["id"], "ok")
        assert done["status"] == "completed"
        with pytest.raises(orch.InvalidTransition):
            await o.transition(created["id"], "running")
    run(scenario())


def test_lease_expiry_resumes_orphan_from_checkpoint():
    clock = {"now": datetime(2026, 12, 18, tzinfo=timezone.utc)}
    o = orch.Orchestrator(orch.InMemoryStore(), lease_seconds=60,
                          clock=lambda: clock["now"])

    async def scenario():
        created = await o.create_run(objective="Tarefa longa", user_email="a@b.c")
        await o.claim_next("worker-1")
        await o.checkpoint(created["id"], {"url": "https://x.example/os",
                                           "results": ["passo 1"]})
        await o.record_step(created["id"], kind="browser", name="click")
        assert await o.resume_orphans() == []
        clock["now"] += timedelta(seconds=120)
        resumed = await o.resume_orphans()
        assert len(resumed) == 1
        assert resumed[0]["status"] == "queued"
        assert resumed[0]["checkpoint"]["results"] == ["passo 1"]
        reclaimed = await o.claim_next("worker-2")
        assert reclaimed["worker_id"] == "worker-2"
        assert reclaimed["checkpoint"]["url"] == "https://x.example/os"
    run(scenario())


def test_idempotency_key_prevents_duplicate_effect():
    o = make_orchestrator()

    async def scenario():
        created = await o.create_run(objective="Enviar aviso", user_email="a@b.c")
        await o.claim_next("w")
        first, _ = await o.begin_action(created["id"], "send:123")
        second, record = await o.begin_action(created["id"], "send:123")
        assert first is True and second is False
        await o.finish_action(created["id"], "send:123", {"sent": True})
        third, record = await o.begin_action(created["id"], "send:123")
        assert third is False and record["result"] == {"sent": True}
    run(scenario())


def test_retry_classification_backoff_and_ambiguous():
    assert orch.classify_error("429 rate limit") == "transient"
    assert orch.classify_error("permission denied") == "permanent"
    assert orch.classify_error("timeout after sending request") == "ambiguous"
    assert orch.backoff_delay(1, rng=lambda: 0) == 1.0
    assert orch.backoff_delay(3, rng=lambda: 1) == 8.0
    o = make_orchestrator()

    async def scenario():
        created = await o.create_run(objective="Sync", user_email="a@b.c")
        await o.claim_next("w")
        retried = await o.fail(created["id"], "503 unavailable", rng=lambda: 0)
        assert retried["status"] == "queued"
        assert retried["next_retry_at"]
        # Not claimable before the retry time.
        assert await o.claim_next("w") is None

        other = await o.create_run(objective="Enviar", user_email="a@b.c")
        await o.claim_next("w")
        waiting = await o.fail(other["id"], "timeout after sending")
        assert waiting["status"] == "waiting_user"
        assert waiting["error_kind"] == "ambiguous"

        third = await o.create_run(objective="X", user_email="a@b.c")
        await o.claim_next("w")
        failed = await o.fail(third["id"], "permission denied")
        assert failed["status"] == "failed"
    run(scenario())


def test_approval_flow_and_expiry():
    o = make_orchestrator()

    async def scenario():
        created = await o.create_run(objective="Pagar", user_email="a@b.c")
        await o.claim_next("w")
        approval = await o.request_approval(created["id"], summary="Pagar boleto")
        assert (await o.get_run(created["id"]))["status"] == "waiting_approval"
        decided = await o.decide_approval(
            created["id"], approval["id"], approved=True, decided_by="admin@b.c")
        assert decided["status"] == "approved"
        assert decided["decided_by"] == "admin@b.c"
        assert (await o.get_run(created["id"]))["status"] == "running"
        with pytest.raises(orch.InvalidTransition):
            await o.decide_approval(created["id"], approval["id"],
                                    approved=True, decided_by="admin@b.c")
    run(scenario())


def test_cancel_budget_and_loop_detection():
    o = make_orchestrator()

    async def scenario():
        created = await o.create_run(objective="Loop", user_email="a@b.c",
                                     budget={"max_steps": 3})
        await o.claim_next("w")
        sig = orch.action_signature({"action": "click", "ref": "e1"}, "state1")
        for _ in range(3):
            await o.record_step(created["id"], kind="browser", name="click",
                                signature=sig)
        assert await o.loop_detected(created["id"]) is True
        assert await o.budget_exceeded(created["id"]) == "steps"
        cancelled = await o.cancel(created["id"], requested_by="a@b.c")
        assert cancelled["status"] == "cancelled"
        assert (await o.cancel(created["id"]))["status"] == "cancelled"
    run(scenario())
    assert orch.detect_loop(["a", "b", "a", "b", "a"]) is True
    assert orch.detect_loop(["a", "b", "c"]) is False


# ---------------------------------------------------------------------------
# Hybrid protocol
# ---------------------------------------------------------------------------

OBS = {
    "url": "https://telecontrol.example/os",
    "title": "Ordens",
    "text": "Lista de ordens " * 50,
    "elements": [
        {"ref": "e1", "role": "button", "name": "Buscar", "type": "submit",
         "enabled": True},
        {"ref": "e2", "role": "button", "name": "Enviar pedido", "type": "button",
         "enabled": True},
        {"ref": "e3", "role": "textbox", "name": "Senha", "type": "password",
         "enabled": True},
    ],
    "tables": [{"ref": "t1", "headers": ["OS", "Status"],
                "rows": [["1", "Aberta"]], "total_rows": 1}],
    "tabs": [{"index": 0, "url": "https://telecontrol.example/os",
              "title": "Ordens", "active": True}],
}


def test_negotiation_and_compact_observation():
    assert bt.negotiate_mode({"hybrid": True, "structured_snapshot": True}) == "hybrid"
    assert bt.negotiate_mode({}) == "visual"
    assert bt.negotiate_mode(None) == "visual"
    compact = bt.compact_observation(OBS)
    assert compact["elements"][0]["ref"] == "e1"
    huge = bt.compact_observation({**OBS, "text": "x" * 100000,
                                   "elements": OBS["elements"] * 200})
    import json
    assert len(json.dumps(huge)) <= bt.MAX_OBSERVATION_CHARS + 2000
    diff = bt.observation_diff(compact, {**compact, "url": "https://telecontrol.example/os/1"})
    assert diff["changed"] is True


def test_validate_action_security_rules():
    compact = bt.compact_observation(OBS)
    domains = ["telecontrol.example"]
    assert bt.validate_action({"action": "click", "ref": "e1"}, domains, compact) is None
    err = bt.validate_action({"action": "open", "url": "https://evil.example/x"},
                             domains, compact)
    assert err["error"]["code"] == "domain_not_allowed"
    err = bt.validate_action(
        {"action": "open", "url": "https://telecontrol.example/manuais/m1"},
        domains, compact)
    assert err["error"]["code"] == "confidential_manual"
    err = bt.validate_action({"action": "type", "ref": "e3", "text": "segredo"},
                             domains, compact)
    assert err["error"]["code"] == "credential_blocked"
    err = bt.validate_action({"action": "click", "ref": "e99"}, domains, compact)
    assert err["error"]["code"] == "element_not_found"
    assert err["error"]["retryable"] is True
    err = bt.validate_action({"action": "upload", "ref": "e1", "file_name": "x.exe"},
                             domains, compact)
    assert err["error"]["code"] == "upload_type_blocked"


def test_sensitive_action_requires_approval_and_tool_mapping():
    compact = bt.compact_observation(OBS)
    assert bt.action_requires_approval({"action": "click", "ref": "e1"}, compact) is None
    assert bt.action_requires_approval({"action": "click", "ref": "e2"}, compact)
    action = bt.model_call_to_action({
        "name": "browser_wait_for", "call_id": "c1",
        "arguments": {"text": "Concluído", "timeout_seconds": 10}})
    assert action == {"action": "wait_for", "call_id": "c1",
                      "timeout_seconds": 10, "wait_text": "Concluído"}
    names = {t["function"]["name"] for t in bt.browser_tools()}
    assert {"browser_open", "browser_click", "browser_download",
            "browser_upload", "browser_tabs", "browser_finish"} <= names


# ---------------------------------------------------------------------------
# Local agent driver with a fake page
# ---------------------------------------------------------------------------

def load_agent_module(tmp_path, monkeypatch):
    import importlib.util
    import types
    monkeypatch.setenv("MI_AGENT_DATA_DIR", str(tmp_path))
    for name in ("keyring", "pystray"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    pil = types.ModuleType("PIL")
    pil.Image = types.SimpleNamespace(new=lambda *a, **k: None)
    pil.ImageDraw = types.SimpleNamespace(Draw=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "PIL", pil)
    pw = types.ModuleType("playwright")
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: None
    pw.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", pw)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "local-agent", "mi_local_agent.py")
    spec = importlib.util.spec_from_file_location("mi_agent_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector
        self.first = self

    def count(self):
        return 1 if "e1" in self.selector or "Buscar" in self.selector else 0

    def click(self, timeout=None):
        self.page.clicked.append(self.selector)

    def fill(self, text, timeout=None):
        self.page.filled.append(text)


class FakePage:
    url = "https://telecontrol.example/os"

    def __init__(self):
        self.clicked = []
        self.filled = []
        self.keyboard = type("K", (), {"press": lambda s, k: None,
                                       "insert_text": lambda s, t: None})()
        self.mouse = type("M", (), {"wheel": lambda s, x, y: None,
                                    "move": lambda s, x, y: None,
                                    "click": lambda s, *a, **k: None})()

    def title(self):
        return "Ordens"

    def evaluate(self, script, arg=None):
        if isinstance(arg, list):  # extract_table
            return [["OS", "Status"], ["1", "Aberta"]]
        return copy.deepcopy(OBS)

    def locator(self, selector):
        return FakeLocator(self, selector)

    def get_by_role(self, role, name=None):
        return FakeLocator(self, name or "")

    def get_by_label(self, name):
        return FakeLocator(self, name)

    def get_by_text(self, text):
        return FakeLocator(self, text)

    def wait_for_load_state(self, state, timeout=None):
        pass

    def screenshot(self, type="png", full_page=False):
        return b"\x89PNG"


def test_agent_snapshot_and_hybrid_actions(tmp_path, monkeypatch):
    agent = load_agent_module(tmp_path, monkeypatch)
    driver = agent.BrowserDriver.__new__(agent.BrowserDriver)
    driver.allowed_domains = ["telecontrol.example"]
    driver.page = FakePage()
    driver.context = type("C", (), {"pages": [driver.page]})()
    driver._elements = {}
    driver._dialogs = []
    snapshot = driver.snapshot()
    assert snapshot["elements"][0]["ref"] == "e1"
    assert snapshot["tabs"][0]["active"] is True
    assert driver.execute_hybrid({"action": "click", "ref": "e1"})["ok"] is True
    assert driver.execute_hybrid(
        {"action": "type", "ref": "e1", "text": "28013"})["ok"] is True
    table = driver.execute_hybrid({"action": "extract_table", "ref": "t1"})
    assert table["table"][1] == ["1", "Aberta"]
    missing = driver.execute_hybrid({"action": "click", "ref": "e99"})
    assert missing["error"]["code"] == "element_not_found"
    shot = driver.execute_hybrid({"action": "screenshot"})
    assert shot["screenshot_b64"]
    upload = driver.execute_hybrid(
        {"action": "upload", "ref": "e1", "file_name": "nota.pdf"})
    assert upload["error"]["code"] == "upload_not_authorized"


# ---------------------------------------------------------------------------
# Backend integration with a fake Mongo
# ---------------------------------------------------------------------------

def _matches(doc, query):
    for key, expected in (query or {}).items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in expected):
                return False
            continue
        value = doc.get(key)
        if isinstance(expected, dict):
            for op, operand in expected.items():
                if op == "$gt" and not (value is not None and value > operand):
                    return False
                if op == "$lt" and not (value is not None and value < operand):
                    return False
                if op == "$ne" and value == operand:
                    return False
                if op == "$exists" and (key in doc) != operand:
                    return False
                if op == "$in" and value not in operand:
                    return False
        elif value != expected:
            return False
    return True


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, key, direction=1):
        self.rows.sort(key=lambda r: str(r.get(key) or ""),
                       reverse=direction < 0)
        return self

    async def to_list(self, limit):
        return copy.deepcopy(self.rows[:limit])


class FakeCollection:
    def __init__(self):
        self.docs = []

    async def insert_one(self, doc):
        self.docs.append(copy.deepcopy(doc))

    async def find_one(self, query, projection=None, sort=None):
        rows = [d for d in self.docs if _matches(d, query)]
        if sort:
            key, direction = sort[0]
            rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction < 0)
        return copy.deepcopy(rows[0]) if rows else None

    def find(self, query=None, projection=None):
        return FakeCursor([copy.deepcopy(d) for d in self.docs
                           if _matches(d, query or {})])

    def _apply(self, doc, update):
        for key, value in (update.get("$set") or {}).items():
            doc[key] = copy.deepcopy(value)
        for key, value in (update.get("$push") or {}).items():
            doc.setdefault(key, []).append(copy.deepcopy(value))
        for key, value in (update.get("$inc") or {}).items():
            doc[key] = (doc.get(key) or 0) + value
        for key in (update.get("$unset") or {}):
            doc.pop(key, None)

    async def update_one(self, query, update):
        for doc in self.docs:
            if _matches(doc, query):
                self._apply(doc, update)
                return type("R", (), {"modified_count": 1})()
        return type("R", (), {"modified_count": 0})()

    async def update_many(self, query, update):
        count = 0
        for doc in self.docs:
            if _matches(doc, query):
                self._apply(doc, update)
                count += 1
        return type("R", (), {"modified_count": count})()

    async def delete_many(self, query):
        self.docs = [d for d in self.docs if not _matches(d, query)]

    async def find_one_and_delete(self, query):
        for i, doc in enumerate(self.docs):
            if _matches(doc, query):
                return copy.deepcopy(self.docs.pop(i))
        return None

    async def find_one_and_update(self, query, update, sort=None,
                                  return_document=None, projection=None):
        rows = [d for d in self.docs if _matches(d, query)]
        if sort:
            key, direction = sort[0]
            rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction < 0)
        if not rows:
            return None
        self._apply(rows[0], update)
        return copy.deepcopy(rows[0])


class FakeMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


def build_client(monkeypatch, model_responses):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    mongo = FakeMongo()
    token = "device-token-123"
    mongo["mi_local_devices"].docs.append({
        "id": "dev1", "user_email": "admin@mastermaq.example",
        "name": "PC", "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "active": True, "last_seen": datetime.now(timezone.utc).isoformat(),
        "capabilities": {"hybrid": True, "structured_snapshot": True},
    })

    async def require_admin():
        return {"email": "admin@mastermaq.example"}

    responses = list(model_responses)

    async def fake_create(messages, instructions, **kwargs):
        assert kwargs.get("tools"), "hybrid loop must offer browser tools"
        return responses.pop(0)

    monkeypatch.setattr(muse, "create_chat_response", fake_create)
    app = FastAPI()
    api_router = APIRouter(prefix="/api")
    local.setup_mi_local_agent_routes(api_router, mongo, require_admin)
    app.include_router(api_router)
    return TestClient(app), mongo, {"Authorization": "Bearer " + token}


def function_call(name, call_id, arguments):
    return {"response_id": "resp_" + call_id, "status": "completed",
            "message": "", "commentary": "", "usage": {"total_tokens": 100},
            "function_calls": [{"name": name, "call_id": call_id,
                                "arguments": arguments}],
            "computer_calls": []}


def test_hybrid_flow_end_to_end_with_approval(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [
        function_call("browser_click", "c1", {"ref": "e2"}),  # sensitive: Enviar
        function_call("browser_finish", "c2",
                      {"summary": "Pedido enviado e confirmado na tela.",
                       "evidence": ["Status: Enviado"]}),
    ])

    async def queue():
        return await local.queue_task(
            mongo, {"email": "admin@mastermaq.example"},
            "Enviar o pedido da OS 1", ["telecontrol.example"],
            conversation_id="conv1", max_steps=60)
    task_id = run(queue())
    task = mongo["mi_edge_tasks"].docs[0]
    assert task["run_id"] and task["max_steps"] == 60
    assert mongo["mi_runs"].docs[0]["status"] == "queued"

    nxt = client.get("/api/mi-local-agent/next", headers=headers).json()["task"]
    assert nxt["id"] == task_id and nxt["mode"] == "hybrid"
    assert mongo["mi_runs"].docs[0]["status"] == "running"

    step = client.post(f"/api/mi-local-agent/tasks/{task_id}/observe-hybrid",
                       headers=headers, json={"observation": OBS}).json()
    assert step["needs_approval"] is True
    assert step["action"] is None
    assert mongo["mi_runs"].docs[0]["status"] == "waiting_approval"

    decided = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/safety-decision?decision=approve")
    assert decided.status_code == 200
    assert decided.json()["hybrid_action"]["ref"] == "e2"
    assert mongo["mi_runs"].docs[0]["status"] == "running"

    nxt = client.get("/api/mi-local-agent/next", headers=headers).json()["task"]
    assert nxt["resume_approved"] is True
    assert nxt["pending_hybrid_action"]["action"] == "click"

    done = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/observe-hybrid", headers=headers,
        json={"observation": OBS, "call_id": "c1",
              "action_result": {"ok": True, "action": "click"}}).json()
    assert done["done"] is True
    assert "Pedido enviado" in done["message"]
    assert mongo["mi_runs"].docs[0]["status"] == "completed"
    assert mongo["mi_run_steps"].docs, "steps must be recorded"
    assert mongo["mi_run_events"].docs, "events must be recorded"
    assert mongo["mi_messages"].docs, "result must reach the chat"

    run_id = task["run_id"]
    detail = client.get(f"/api/mi-local-agent/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "completed"
    assert detail.json()["approvals"][0]["status"] == "approved"


def test_hybrid_domain_block_and_cancel(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])

    async def queue():
        return await local.queue_task(
            mongo, {"email": "admin@mastermaq.example"}, "Consultar",
            ["telecontrol.example"])
    task_id = run(queue())
    client.get("/api/mi-local-agent/next", headers=headers)
    blocked = client.post(
        f"/api/mi-local-agent/tasks/{task_id}/observe-hybrid", headers=headers,
        json={"observation": {**OBS, "url": "https://evil.example/x"}})
    assert blocked.status_code == 403
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "paused"

    task_id2 = run(queue())
    cancelled = client.post(f"/api/mi-local-agent/tasks/{task_id2}/cancel")
    assert cancelled.json()["status"] == "cancelled"
    run_doc = [r for r in mongo["mi_runs"].docs
               if r["metadata"]["task_id"] == task_id2][0]
    assert run_doc["status"] == "cancelled"
