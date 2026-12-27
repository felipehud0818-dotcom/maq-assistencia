"""Offline tests for full MI streaming (provider + /mi/chat/stream).

No network: the Meta provider is replaced by scripted fakes and Mongo/Supabase
by in-memory fakes in the same style as test_mi_orchestrator_hybrid.py.
"""
import asyncio
import copy
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_config
import mi_module
import mi_muse_provider as muse

EMAIL = "admin@mastermaq.example"
COMMENTARY = "Vou consultar o sistema agora."


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


# ---------------------------------------------------------------------------
# Provider: phase tracking, tools, continuation inputs
# ---------------------------------------------------------------------------

class FakeStream:
    def __init__(self, events):
        self._events = iter(events)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._events)
        except StopIteration:
            raise StopAsyncIteration

    async def close(self):
        self.closed = True


def fake_client(monkeypatch, events, captured):
    stream = FakeStream(events)

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return stream

    class FakeClient:
        responses = FakeResponses()

    monkeypatch.setattr(muse, "_client", lambda: FakeClient())
    return stream


def test_provider_stream_separates_commentary_and_emits_tool_call(monkeypatch):
    captured = {}
    events = [
        {"type": "response.output_item.added",
         "item": {"id": "msg_c", "type": "message", "phase": "commentary"}},
        {"type": "response.output_text.delta", "item_id": "msg_c",
         "delta": COMMENTARY},
        {"type": "response.output_text.delta", "delta": " (sem item_id)"},
        {"type": "response.output_item.added",
         "item": {"id": "fc_1", "type": "function_call"}},
        {"type": "response.output_item.done",
         "item": {"id": "fc_1", "type": "function_call", "call_id": "call_1",
                  "name": "buscar_os", "arguments": '{"texto": "cliente"}',
                  "status": "completed"}},
        {"type": "response.completed",
         "response": {"id": "resp_1", "status": "completed",
                      "usage": {"input_tokens": 5, "output_tokens": 7},
                      "output": [
                          {"type": "message", "phase": "commentary",
                           "content": [{"type": "output_text", "text": COMMENTARY}]},
                          {"type": "function_call", "id": "fc_1",
                           "call_id": "call_1", "name": "buscar_os",
                           "arguments": '{"texto": "cliente"}'}]}},
    ]
    stream = fake_client(monkeypatch, events, captured)
    tools = [{"type": "function",
              "function": {"name": "buscar_os",
                           "parameters": {"type": "object", "properties": {}}}}]

    async def collect():
        return [e async for e in muse.stream_chat_response(
            [{"role": "user", "content": "quantas OSs?"}], "Instruções",
            tools=tools, reasoning_effort="low")]

    got = run(collect())
    assert [e["text"] for e in got if e["type"] == "commentary"] == [
        COMMENTARY, " (sem item_id)"]
    assert [e for e in got if e["type"] == "delta"] == []
    tool_calls = [e for e in got if e["type"] == "tool_call"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["name"] == "buscar_os"
    assert tool_calls[0]["arguments"] == {"texto": "cliente"}
    completed = got[-1]
    assert completed["type"] == "completed"
    assert completed["response_id"] == "resp_1"
    assert completed["usage"]["output_tokens"] == 7
    assert completed["response"]["message"] == ""
    assert captured["stream"] is True
    assert captured["tools"][0]["name"] == "buscar_os"
    assert captured["parallel_tool_calls"] is True
    assert stream.closed is True


def test_provider_stream_final_delta_and_continuation_inputs(monkeypatch):
    captured = {}
    events = [
        {"type": "response.output_item.added",
         "item": {"id": "msg_f", "type": "message", "phase": "final_answer"}},
        {"type": "response.output_text.delta", "item_id": "msg_f", "delta": "São "},
        {"type": "response.output_text.delta", "item_id": "msg_f", "delta": "3 OSs."},
        {"type": "response.completed",
         "response": {"id": "resp_2", "status": "completed",
                      "output": [{"type": "message", "phase": "final_answer",
                                  "content": [{"type": "output_text",
                                               "text": "São 3 OSs."}]}],
                      "usage": {"output_tokens": 4}}},
    ]
    fake_client(monkeypatch, events, captured)

    async def collect():
        return [e async for e in muse.stream_continue_chat_response(
            "resp_1", [{"call_id": "call_1", "output": {"ok": True, "total": 3}}],
            instructions="Continue", reasoning_effort="low")]

    got = run(collect())
    assert "".join(e["text"] for e in got if e["type"] == "delta") == "São 3 OSs."
    assert got[-1]["response"]["message"] == "São 3 OSs."
    assert captured["previous_response_id"] == "resp_1"
    assert captured["input"][0]["type"] == "function_call_output"
    assert captured["input"][0]["call_id"] == "call_1"
    assert '"total": 3' in captured["input"][0]["output"]


def test_provider_stream_cancellation_closes_stream(monkeypatch):
    captured = {}
    started = {}

    class HangingStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started["waiting"] = True
            await asyncio.sleep(3600)
            raise StopAsyncIteration

        async def close(self):
            started["closed"] = True

    stream = HangingStream()

    class FakeResponses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return stream

    monkeypatch.setattr(muse, "_client",
                        lambda: type("C", (), {"responses": FakeResponses()})())

    async def scenario():
        async def consume():
            return [e async for e in muse.stream_chat_response(
                [{"role": "user", "content": "oi"}], "Instruções")]

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert started.get("closed") is True


# ---------------------------------------------------------------------------
# Fake Mongo / db (same pattern as test_mi_orchestrator_hybrid.py)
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
                if op == "$nin" and value in operand:
                    return False
                if op == "$in" and value not in operand:
                    return False
                if op == "$ne" and value == operand:
                    return False
        elif value != expected:
            return False
    return True


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, key, direction=1):
        self.rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction < 0)
        return self

    def skip(self, n):
        self.rows = self.rows[n:]
        return self

    def limit(self, n):
        self.rows = self.rows[:n]
        return self

    async def to_list(self, limit):
        return copy.deepcopy(self.rows[:limit])

    def __aiter__(self):
        self._iter = iter(copy.deepcopy(self.rows))
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class FakeCollection:
    def __init__(self):
        self.docs = []

    async def insert_one(self, doc):
        self.docs.append(copy.deepcopy(doc))
        return type("R", (), {"inserted_id": doc.get("id")})()

    async def find_one(self, query, projection=None, sort=None):
        rows = [d for d in self.docs if _matches(d, query)]
        if sort:
            key, direction = sort[0]
            rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction < 0)
        return copy.deepcopy(rows[0]) if rows else None

    def find(self, query=None, projection=None):
        return FakeCursor([copy.deepcopy(d) for d in self.docs
                           if _matches(d, query or {})])

    def _apply(self, doc, update, inserting=False):
        if inserting:
            for key, value in (update.get("$setOnInsert") or {}).items():
                doc[key] = copy.deepcopy(value)
        for key, value in (update.get("$set") or {}).items():
            doc[key] = copy.deepcopy(value)
        for key, value in (update.get("$push") or {}).items():
            bucket = doc.setdefault(key, [])
            if isinstance(value, dict) and "$each" in value:
                bucket.extend(copy.deepcopy(value["$each"]))
                if value.get("$slice"):
                    doc[key] = bucket[value["$slice"]:]
            else:
                bucket.append(copy.deepcopy(value))
        for key, value in (update.get("$inc") or {}).items():
            doc[key] = (doc.get(key) or 0) + value

    async def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if _matches(doc, query):
                self._apply(doc, update)
                return type("R", (), {"modified_count": 1})()
        if upsert:
            doc = {k: v for k, v in (query or {}).items()
                   if not isinstance(v, dict)}
            self._apply(doc, update, inserting=True)
            self.docs.append(doc)
            return type("R", (), {"modified_count": 0, "upserted_id": doc.get("id")})()
        return type("R", (), {"modified_count": 0})()

    async def update_many(self, query, update):
        count = 0
        for doc in self.docs:
            if _matches(doc, query):
                self._apply(doc, update)
                count += 1
        return type("R", (), {"modified_count": count})()

    async def delete_one(self, query):
        for i, doc in enumerate(self.docs):
            if _matches(doc, query):
                self.docs.pop(i)
                return type("R", (), {"deleted_count": 1})()
        return type("R", (), {"deleted_count": 0})()

    async def delete_many(self, query):
        self.docs = [d for d in self.docs if not _matches(d, query)]

    async def count_documents(self, query):
        return len([d for d in self.docs if _matches(d, query)])


class FakeMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())

    def __getattr__(self, name):
        return self[name]


@pytest.fixture(autouse=True)
def _reset_caches():
    mi_module._os_cache.update(ts=0.0, docs=[], blobs=[], stats="", full_ts=0.0, since="")
    mi_module._routes_cache.update(ts=0.0, docs=[])
    mi_module._index_state.update(running=False, last_check=time.time())
    mi_config._cache.update(ts=0.0, cfg=None)
    yield


def build_app(monkeypatch):
    from fastapi import APIRouter, FastAPI, Request
    from fastapi.testclient import TestClient

    mongo = FakeMongo()
    db = FakeMongo()  # service_orders / routes / whatsapp_messages via __getattr__

    async def require_admin(request: Request):
        return {"email": request.headers.get("x-email") or EMAIL}

    async def unlocked(request, email, payload):
        return False

    monkeypatch.setattr(mi_module, "_finance_unlocked", unlocked)
    app = FastAPI()
    router = APIRouter(prefix="/api")
    mi_module.setup_mi_routes(router, db, mongo, require_admin)
    app.include_router(router)
    return TestClient(app), mongo, db


def parse_sse(text):
    events = []
    for chunk in text.split("\n\n"):
        lines = [line for line in chunk.splitlines() if line]
        if not lines:
            continue
        event = next((l[6:].strip() for l in lines if l.startswith("event:")), "")
        data = next((l[5:].strip() for l in lines if l.startswith("data:")), "{}")
        events.append((event, json.loads(data)))
    return events


def types_of(events):
    return [event for event, _ in events]


def scripted_provider(monkeypatch, rounds, calls):
    """rounds: list of provider event lists, one per model round."""
    remaining = list(rounds)

    async def fake_stream(messages, instructions, **kwargs):
        calls.append({"messages": messages, "instructions": instructions, **kwargs})
        for event in remaining.pop(0):
            yield event

    monkeypatch.setattr(muse, "stream_chat_response", fake_stream)


def completed_event(response_id, message="", function_calls=None, usage=None):
    return {"type": "completed",
            "response": {"response_id": response_id, "status": "completed",
                         "message": message, "commentary": COMMENTARY,
                         "function_calls": function_calls or [],
                         "computer_calls": [], "citations": [],
                         "usage": usage or {"input_tokens": 10, "output_tokens": 5}}}


# ---------------------------------------------------------------------------
# /mi/chat/stream routes
# ---------------------------------------------------------------------------

def test_stream_data_route_with_tool(monkeypatch):
    client, mongo, _db = build_app(monkeypatch)
    calls = []
    scripted_provider(monkeypatch, [
        [{"type": "commentary", "text": COMMENTARY},
         {"type": "tool_call", "name": "buscar_os", "call_id": "call_1",
          "arguments": {"texto": "cliente"}, "call": {}},
         completed_event("resp_1", function_calls=[
             {"id": "fc_1", "call_id": "call_1", "name": "buscar_os",
              "arguments": {"texto": "cliente"}}])],
        [{"type": "commentary", "text": "Encontrei, organizando."},
         {"type": "delta", "text": "Encontrei "},
         {"type": "delta", "text": "1 OS aberta."},
         completed_event("resp_2", message="Encontrei 1 OS aberta.",
                         usage={"input_tokens": 20, "output_tokens": 8})],
    ], calls)
    dispatched = []

    async def fake_dispatch(ctx, name, args):
        dispatched.append((name, args))
        ctx.artifacts.append({"id": "art_1", "file_name": "relatorio.csv",
                              "download_url": "/api/mi/artifacts/art_1/download"})
        return json.dumps({"ok": True, "data": {"total_encontrado": 1}})

    monkeypatch.setattr(mi_module.mi_tools, "dispatch", fake_dispatch)

    resp = client.post("/api/mi/chat/stream", json={
        "message": "quantas OSs abertas do cliente teste?",
        "request_id": "run-data-1"})
    assert resp.status_code == 200, resp.text
    events = parse_sse(resp.text)
    kinds = types_of(events)
    assert kinds[0] == "run.started"
    assert events[0][1]["run_id"] == "run-data-1"
    assert "tool.started" in kinds and "tool.finished" in kinds
    assert kinds.index("tool.started") < kinds.index("tool.finished")
    finished = [d for e, d in events if e == "tool.finished"][0]
    assert finished["tool"] == "buscar_os" and finished["ok"] is True
    assert "artifact.created" in kinds
    # Commentary is status-only: never in text.delta / legacy delta / message.
    deltas = "".join(d["text"] for e, d in events if e == "text.delta")
    legacy = "".join(d["text"] for e, d in events if e == "delta")
    assert deltas == legacy == "Encontrei 1 OS aberta."
    assert COMMENTARY not in deltas
    statuses = [d for e, d in events if e == "status"]
    assert any(COMMENTARY in (d.get("detail") or "") for d in statuses)
    completed = [d for e, d in events if e == "run.completed"][0]
    assert completed["conversation_id"]
    assert completed["message"]["content"] == "Encontrei 1 OS aberta."
    assert COMMENTARY not in completed["message"]["content"]
    assert completed["usage"]["output_tokens"] == 13  # summed across rounds
    assert any(card["type"] == "artifact"
               for card in completed["message"]["actions"])
    legacy_completed = [d for e, d in events if e == "completed"][0]
    assert legacy_completed["message"]["id"] == completed["message"]["id"]
    # Second round continued with previous_response_id + function_call_output.
    assert calls[1]["previous_response_id"] == "resp_1"
    assert calls[1]["messages"][0]["type"] == "function_call_output"
    assert calls[1]["messages"][0]["call_id"] == "call_1"
    assert dispatched == [("buscar_os", {"texto": "cliente"})]
    assert mongo["mi_messages"].docs[-1]["content"] == "Encontrei 1 OS aberta."


def test_stream_approval_required(monkeypatch):
    client, mongo, _db = build_app(monkeypatch)
    calls = []
    action = {"type": "browser_task", "task": "Consultar a OS no Telecontrol",
              "domains": ["posvenda.telecontrol.com.br"]}
    scripted_provider(monkeypatch, [
        [{"type": "commentary", "text": COMMENTARY},
         completed_event("resp_1", function_calls=[
             {"id": "fc_1", "call_id": "call_1", "name": "propor_acao",
              "arguments": {"acao": action}}])],
        [{"type": "delta", "text": "Preparei a tarefa. Confirme no cartão."},
         completed_event("resp_2",
                         message="Preparei a tarefa. Confirme no cartão.")],
    ], calls)

    async def fake_dispatch(ctx, name, args):
        assert name == "propor_acao"
        ctx.proposed.append(args["acao"])
        return json.dumps({"ok": True, "data": {"proposta_registrada": True}})

    monkeypatch.setattr(mi_module.mi_tools, "dispatch", fake_dispatch)
    resp = client.post("/api/mi/chat/stream", json={
        "message": "abra o Telecontrol e consulte a OS 28013",
        "request_id": "run-approval-1"})
    assert resp.status_code == 200, resp.text
    events = parse_sse(resp.text)
    approvals = [d for e, d in events if e == "approval.required"]
    assert len(approvals) == 1
    assert approvals[0]["action"]["status"] == "pending"
    assert approvals[0]["action_type"] == "browser_task"
    completed = [d for e, d in events if e == "run.completed"][0]
    cards = [c for c in completed["message"]["actions"]
             if c["status"] == "pending"]
    assert len(cards) == 1 and cards[0]["id"] == approvals[0]["action_id"]
    assert mongo["mi_actions"].docs[0]["status"] == "pending"
    assert mongo["mi_actions"].docs[0]["action"]["type"] == "browser_task"


def test_stream_simple_route_and_legacy_chat_unchanged(monkeypatch):
    client, mongo, _db = build_app(monkeypatch)
    calls = []
    scripted_provider(monkeypatch, [
        [{"type": "delta", "text": "Oi! "},
         {"type": "delta", "text": "Tudo bem."},
         completed_event("resp_fast", message="Oi! Tudo bem.")],
    ], calls)
    resp = client.post("/api/mi/chat/stream", json={
        "message": "oi, tudo bem?", "request_id": "run-simple-1"})
    assert resp.status_code == 200, resp.text
    events = parse_sse(resp.text)
    kinds = types_of(events)
    assert kinds[0] == "run.started" and "run.completed" in kinds
    assert "tool.started" not in kinds
    assert "".join(d["text"] for e, d in events if e == "text.delta") == "Oi! Tudo bem."
    assert "".join(d["text"] for e, d in events if e == "delta") == "Oi! Tudo bem."

    # POST /mi/chat keeps the exact legacy payload (no usage key leaks).
    async def fake_create(messages, instructions, **kwargs):
        return {"response_id": "resp_x", "status": "completed",
                "message": "Oi! Tudo bem.", "commentary": "",
                "function_calls": [], "computer_calls": [],
                "usage": {"output_tokens": 3}}

    monkeypatch.setattr(muse, "create_chat_response", fake_create)
    resp = client.post("/api/mi/chat", json={"message": "oi, tudo bem?"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"conversation_id", "title", "message"}
    assert body["message"]["content"] == "Oi! Tudo bem."


def test_stream_cancel_interrupts_model(monkeypatch):
    import httpx
    from fastapi import APIRouter, FastAPI, Request

    mongo = FakeMongo()
    db = FakeMongo()

    async def require_admin(request: Request):
        return {"email": request.headers.get("x-email") or EMAIL}

    async def unlocked(request, email, payload):
        return False

    monkeypatch.setattr(mi_module, "_finance_unlocked", unlocked)
    app = FastAPI()
    router = APIRouter(prefix="/api")
    mi_module.setup_mi_routes(router, db, mongo, require_admin)
    app.include_router(router)

    state = {"cancelled": False, "started": False}

    async def hanging_stream(messages, instructions, **kwargs):
        state["started"] = True
        try:
            yield {"type": "commentary", "text": COMMENTARY}
            await asyncio.sleep(3600)
            yield completed_event("resp_never", message="nunca")
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    monkeypatch.setattr(muse, "stream_chat_response", hanging_stream)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as http:
            chunks = []

            async def consume():
                async with http.stream(
                        "POST", "/api/mi/chat/stream",
                        json={"message": "quantas OSs abertas?",
                              "request_id": "run-cancel-1"}) as resp:
                    assert resp.status_code == 200
                    async for chunk in resp.aiter_text():
                        chunks.append(chunk)

            task = asyncio.create_task(consume())
            for _ in range(100):
                if state["started"]:
                    break
                await asyncio.sleep(0.02)
            assert state["started"]
            # Only the owner can cancel.
            other = await http.post(
                "/api/mi/chat/stream/run-cancel-1/cancel",
                headers={"x-email": "outro@mastermaq.example"})
            assert other.status_code == 404
            cancelled = await http.post("/api/mi/chat/stream/run-cancel-1/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelling"
            await asyncio.wait_for(task, timeout=10)
            return "".join(chunks)

    text = run(scenario())
    events = parse_sse(text)
    failed = [d for e, d in events if e == "run.failed"]
    assert failed and failed[0]["cancelled"] is True
    assert "error" in types_of(events)
    assert state["cancelled"] is True
    # Frente 1: a confirmação prévia fica no histórico (o usuário a
    # viu), mas nenhuma resposta final da execução cancelada é gravada.
    assistant = [m for m in mongo["mi_messages"].docs
                 if m.get("role") == "assistant"]
    assert [m.get("kind") for m in assistant] == ["confirmation"]
    assert assistant[0]["content"].startswith("Entendi.")
    progress = mongo["mi_progress"].docs[0]
    assert progress["status"] == "cancelled"


def test_stream_client_disconnect_keeps_running_in_background(monkeypatch):
    """Fatia 2 (pedido do Felipe): fechar aba/app NÃO cancela.

    A execução continua no servidor, grava a resposta no chat e avisa
    por push. Cancelar só pelo endpoint explícito.
    """
    import httpx
    from fastapi import APIRouter, FastAPI, Request
    from starlette.requests import Request as StarletteRequest

    mongo = FakeMongo()
    db = FakeMongo()

    async def require_admin(request: Request):
        return {"email": EMAIL}

    async def unlocked(request, email, payload):
        return False

    monkeypatch.setattr(mi_module, "_finance_unlocked", unlocked)
    pushes = []

    class FakePush:
        def __init__(self, store):
            pass

        async def send_to_user(self, email, payload):
            pushes.append(payload)
            return {"sent": 1}

    monkeypatch.setattr(mi_module.mi_notifications, "PushService", FakePush)
    app = FastAPI()
    router = APIRouter(prefix="/api")
    mi_module.setup_mi_routes(router, db, mongo, require_admin)
    app.include_router(router)

    state = {"cancelled": False, "started": False}

    async def slow_stream(messages, instructions, **kwargs):
        state["started"] = True
        try:
            yield {"type": "commentary", "text": COMMENTARY}
            await asyncio.sleep(1.2)
            yield {"type": "delta", "text": "Terminei em segundo plano."}
            yield completed_event(
                "resp_bg", message="Terminei em segundo plano.")
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    monkeypatch.setattr(muse, "stream_chat_response", slow_stream)

    async def disconnected(self):
        return state["started"]

    monkeypatch.setattr(StarletteRequest, "is_disconnected", disconnected)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as http:
            async with http.stream(
                    "POST", "/api/mi/chat/stream",
                    json={"message": "quantas OSs abertas?",
                          "request_id": "run-disconnect-1"}) as resp:
                assert resp.status_code == 200
                async for _chunk in resp.aiter_text():
                    pass  # cliente "fechou a aba"
            for _ in range(100):
                # Frente 1: a confirmação entra antes; espera a
                # resposta final (kind != confirmation).
                if any(m.get("role") == "assistant"
                       and m.get("kind") != "confirmation"
                       for m in mongo["mi_messages"].docs):
                    break
                await asyncio.sleep(0.05)

    run(scenario())
    assert state["cancelled"] is False
    assert mongo["mi_messages"].docs[-1]["content"] == \
        "Terminei em segundo plano."
    assert pushes and pushes[0]["title"] == "MI: tarefa concluída"

