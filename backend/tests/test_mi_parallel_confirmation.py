"""Frente 1: confirmação antes de executar + chat destravado.

Cobre: confirmação antes de qualquer ferramenta e ausência em pergunta
simples; ambíguo pergunta sem executar; composer liberado com tarefa
rodando (fiação/UI); duas tarefas paralelas independentes; steering na
tarefa certa sem reiniciar; pergunta rápida sem interromper; limite/
fila com posição; pausar/continuar; cancelar uma sem afetar outra;
aprovação ligada à tarefa dona.
"""
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import pytest

import mi_config
import mi_parallel
import mi_module
import mi_muse_provider as muse
import test_mi_streaming_full as base

REPO = pathlib.Path(__file__).resolve().parents[2]
run = base.run


@pytest.fixture(autouse=True)
def _reset_caches():
    import time
    mi_module._os_cache.update(ts=0.0, docs=[], blobs=[], stats="",
                               full_ts=0.0, since="")
    mi_module._routes_cache.update(ts=0.0, docs=[])
    mi_module._index_state.update(running=False,
                                  last_check=time.time())
    mi_config._cache.update(ts=0.0, cfg=None)
    yield
parse_sse = base.parse_sse
completed_event = base.completed_event


# ---------------------------------------------------------------------------
# Classificadores puros
# ---------------------------------------------------------------------------

def test_classify_task_simple_ambiguous():
    task = mi_parallel.classify_request(
        "Gere o relatório das OSs da Hisense",
        {"intent": "arquivo", "complexity": 2})
    assert task["kind"] == "task"
    assert task["confirmation"] == (
        "Entendi. Vou gerar o relatório das OSs da Hisense e te aviso "
        "quando terminar.")
    simple = mi_parallel.classify_request(
        "oi, tudo bem?", {"intent": "saudacao", "complexity": 0},
        is_fast_path=True)
    assert simple["kind"] == "simple" and simple["confirmation"] is None
    general = mi_parallel.classify_request(
        "o que é uma garantia estendida?",
        {"intent": "geral", "complexity": 1}, is_fast_path=True)
    assert general["kind"] == "simple"
    ambiguous = mi_parallel.classify_request(
        "manda mensagem pra ele", {"intent": "whatsapp", "complexity": 2})
    assert ambiguous["kind"] == "ambiguous"
    assert "pra quem" in ambiguous["clarification"]
    queued = mi_parallel.confirmation_text(
        "Gere o relatório", queued_position=2)
    assert "posição 2" in queued


def test_classify_followup_steering_parallel_quick():
    active = [
        {"id": "t1", "title": "Relatório das OSs Hisense",
         "status": "running", "seq": 1},
        {"id": "t2", "title": "Roteiro de Sabará",
         "status": "running", "seq": 2},
    ]
    steering = mi_parallel.classify_followup(
        "inclui também as OSs de Sabará nesse relatório", active)
    assert steering["decision"] == "steering"
    # Cita Sabará (t2) mas também relatório (t1): empate -> mais recente.
    assert steering["task_id"] in ("t1", "t2")
    steering_hisense = mi_parallel.classify_followup(
        "inclui também as Hisense atrasadas", active)
    assert steering_hisense == {"decision": "steering", "task_id": "t1",
                                "reason": steering_hisense["reason"]}
    parallel = mi_parallel.classify_followup(
        "quantas OSs HQ estão abertas?", active,
        {"intent": "consulta_dados", "complexity": 2})
    assert parallel["decision"] == "parallel"
    quick = mi_parallel.classify_followup(
        "como está o andamento?", active)
    assert quick["decision"] == "quick_answer"
    greeting = mi_parallel.classify_followup(
        "obrigado!", active, {"intent": "saudacao", "complexity": 0},
        is_fast_path=True)
    assert greeting["decision"] == "quick_answer"


def test_registry_limit_queue_pause_steering_approval():
    async def scenario():
        registry = mi_parallel.TaskRegistry(limit_fn=lambda: 2)
        a = registry.register(task_id="a", user_email="u@x",
                              conversation_id="c", title="A")
        b = registry.register(task_id="b", user_email="u@x",
                              conversation_id="c", title="B")
        c = registry.register(task_id="c", user_email="u@x",
                              conversation_id="c", title="C")
        assert (a["status"], b["status"]) == ("running", "running")
        assert c["status"] == "queued" and c["queue_position"] == 1
        assert c["executor"] is None  # frente 2 preenche cloud/pc
        registry.set_executor("a", "cloud")
        assert registry.get("a")["executor"] == "cloud"
        # Steering consumido uma vez só, na tarefa certa.
        registry.add_steering("a", "inclui Sabará")
        assert await registry.checkpoint("a") == ["inclui Sabará"]
        assert await registry.checkpoint("a") == []
        assert registry.get("b")["steering"] == []
        # Aprovação sempre com o dono.
        registry.add_approval("b", {"id": "ap1", "status": "pending",
                                    "summary": "Enviar WhatsApp"})
        approval = registry.get("b")["approvals"][0]
        assert approval["task_id"] == "b" and approval["run_id"] == "b"
        # Pausar libera vaga (c sobe); continuar volta sem perder nada.
        registry.pause("a")
        assert registry.get("c")["status"] == "running"
        registry.resume("a")
        assert registry.get("a")["status"] == "queued"
        assert registry.get("a")["queue_position"] == 1
        # Finalizar uma não afeta as outras; fila anda.
        registry.finish("b", "cancelled")
        assert registry.get("a")["status"] == "running"
        assert registry.get("c")["status"] == "running"
    run(scenario())
    assert mi_parallel.max_parallel_tasks({}) == 3
    assert mi_parallel.max_parallel_tasks(
        {"MI_MAX_PARALLEL_TASKS": "1"}) == 1
    assert mi_parallel.max_parallel_tasks(
        {"MI_MAX_PARALLEL_TASKS": "x"}) == 3


# ---------------------------------------------------------------------------
# Integração: streaming, paralelismo, steering, fila, aprovação
# ---------------------------------------------------------------------------

def _events(resp):
    assert resp.status_code == 200, resp.text
    return parse_sse(resp.text)


def test_confirmation_before_any_tool_and_absent_on_simple(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    calls = []
    base.scripted_provider(monkeypatch, [
        [{"type": "tool_call", "name": "buscar_os", "call_id": "c1",
          "arguments": {}, "call": {}},
         completed_event("r1", function_calls=[
             {"id": "fc1", "call_id": "c1", "name": "buscar_os",
              "arguments": {}}])],
        [{"type": "delta", "text": "São 2 OSs."},
         completed_event("r2", message="São 2 OSs.")],
    ], calls)

    async def fake_dispatch(ctx, name, args):
        return json.dumps({"ok": True, "data": {}})

    monkeypatch.setattr(mi_module.mi_tools, "dispatch", fake_dispatch)
    events = _events(client.post("/api/mi/chat/stream", json={
        "message": "Gere o relatório das OSs da Hisense",
        "request_id": "run-conf-1"}))
    kinds = [e for e, _ in events]
    confirmation = [d for e, d in events if e == "task.confirmation"]
    assert len(confirmation) == 1
    assert confirmation[0]["text"] == (
        "Entendi. Vou gerar o relatório das OSs da Hisense e te aviso "
        "quando terminar.")
    assert confirmation[0]["task_id"] == "run-conf-1"
    # Primeiro texto visível, antes de ferramenta e de qualquer delta.
    assert kinds.index("task.confirmation") < kinds.index("tool.started")
    assert kinds.index("task.confirmation") < kinds.index("text.delta")
    completed = [d for e, d in events if e == "run.completed"][0]
    assert completed["message"]["task_id"] == "run-conf-1"
    assert completed["task"]["status"] == "completed"
    assert "executor" in completed["task"]  # campo p/ frente 2
    tasks = client.get("/api/mi/tasks").json()
    card = [t for t in tasks["tasks"] if t["id"] == "run-conf-1"][0]
    assert card["kind"] == "chat" and card["status"] == "completed"
    assert card["title"].startswith("Gere o relatório")

    # Pergunta simples: direto, sem confirmação nem cartão de tarefa.
    calls.clear()
    base.scripted_provider(monkeypatch, [
        [{"type": "delta", "text": "Oi! Tudo bem."},
         completed_event("r3", message="Oi! Tudo bem.")],
    ], calls)
    events = _events(client.post("/api/mi/chat/stream", json={
        "message": "oi, tudo bem?", "request_id": "run-simple-x",
        "conversation_id": completed["conversation_id"]}))
    assert "task.confirmation" not in [e for e, _ in events]
    assert not [t for t in client.get("/api/mi/tasks").json()["tasks"]
                if t["id"] == "run-simple-x"]


def test_ambiguous_asks_without_executing(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    calls = []
    base.scripted_provider(monkeypatch, [], calls)
    events = _events(client.post("/api/mi/chat/stream", json={
        "message": "manda mensagem pra ele", "request_id": "run-amb-1"}))
    completed = [d for e, d in events if e == "run.completed"][0]
    assert "pra quem" in completed["message"]["content"]
    assert calls == []  # nenhum modelo/ferramenta executou
    assert mongo["mi_chat_tasks"].docs == []


def _async_app(monkeypatch):
    import httpx
    from fastapi import APIRouter, FastAPI, Request
    mongo = base.FakeMongo()
    db = base.FakeMongo()

    async def require_admin(request: Request):
        return {"email": base.EMAIL, "role": "admin"}

    async def unlocked(request, email, payload):
        return False

    monkeypatch.setattr(mi_module, "_finance_unlocked", unlocked)
    app = FastAPI()
    router = APIRouter(prefix="/api")
    mi_module.setup_mi_routes(router, db, mongo, require_admin)
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport,
                             base_url="http://test"), mongo


def test_parallel_steering_and_quick_answer(monkeypatch):
    http_client, mongo = _async_app(monkeypatch)
    state = {"dispatch_started": False, "instructions": [],
             "prompts": []}
    release = {}

    async def fake_stream(messages, instructions, **kwargs):
        state["instructions"].append(instructions)
        state["prompts"].append(str(messages))
        prompt = str(messages[0].get("content") or "") if messages else ""
        if (messages and messages[0].get("type")
                == "function_call_output") or \
                "Complemento do usuário" in prompt:
            yield {"type": "delta", "text": "Relatório com Sabará pronto."}
            yield completed_event("r-final",
                                  message="Relatório com Sabará pronto.")
        elif "## Pergunta\nGere o relatório das OSs da Hisense" in prompt:
            yield {"type": "tool_call", "name": "buscar_os",
                   "call_id": "c1", "arguments": {}, "call": {}}
            yield completed_event("r1", function_calls=[
                {"id": "fc1", "call_id": "c1", "name": "buscar_os",
                 "arguments": {}}])
        else:
            yield {"type": "delta", "text": "São 5 OSs HQ abertas."}
            yield completed_event("r-hq",
                                  message="São 5 OSs HQ abertas.")

    async def fake_dispatch(ctx, name, args):
        state["dispatch_started"] = True
        await release["event"].wait()
        return json.dumps({"ok": True, "data": {}})

    monkeypatch.setattr(muse, "stream_chat_response", fake_stream)
    monkeypatch.setattr(mi_module.mi_tools, "dispatch", fake_dispatch)

    async def scenario():
        release["event"] = asyncio.Event()
        async with http_client as http:
            async def consume(payload):
                async with http.stream("POST", "/api/mi/chat/stream",
                                       json=payload) as resp:
                    return "".join([chunk async for chunk
                                    in resp.aiter_text()])
            first = asyncio.create_task(consume({
                "message": "Gere o relatório das OSs da Hisense",
                "request_id": "run-par-1",
                "conversation_id": "conv-par"}))
            for _ in range(100):
                if state["dispatch_started"]:
                    break
                await asyncio.sleep(0.02)
            assert state["dispatch_started"]
            # Assunto novo: tarefa paralela conclui sem esperar a 1ª.
            second = await consume({
                "message": "quantas OSs HQ estão abertas?",
                "request_id": "run-par-2",
                "conversation_id": "conv-par"})
            assert "São 5 OSs HQ abertas." in second
            assert not first.done()
            # Pergunta rápida de andamento: responde sem interromper.
            status = await consume({
                "message": "como está o andamento?",
                "request_id": "run-par-status",
                "conversation_id": "conv-par"})
            assert "relatório das OSs da Hisense" in status and "rodando" in status
            assert not first.done()
            # Complemento: steering na tarefa certa, sem reiniciar.
            steering = await consume({
                "message": "inclui também as OSs de Sabará nesse relatório",
                "request_id": "run-par-steer",
                "conversation_id": "conv-par"})
            assert "incluí na tarefa" in steering
            assert not first.done()
            release["event"].set()
            return await asyncio.wait_for(first, timeout=10)

    text = run(scenario())
    events = parse_sse(text)
    kinds = [e for e, _ in events]
    assert kinds.index("task.confirmation") < kinds.index("tool.started")
    completed = [d for e, d in events if e == "run.completed"][0]
    assert completed["message"]["content"] == \
        "Relatório com Sabará pronto."
    # O steering entrou na rodada seguinte da MESMA tarefa.
    assert any("Sabará" in text for text in
               state["instructions"] + state["prompts"])
    cards = {d["id"]: d for d in mongo["mi_chat_tasks"].docs}
    assert cards["run-par-1"]["status"] == "completed"
    assert cards["run-par-2"]["status"] == "completed"
    assert cards["run-par-1"]["steering"][0]["consumed"] is True


def test_limit_queue_position_pause_resume_and_cancel_isolated(
        monkeypatch):
    monkeypatch.setenv("MI_MAX_PARALLEL_TASKS", "1")
    http_client, mongo = _async_app(monkeypatch)
    gates = {}
    state = {"provider_started": []}

    async def fake_stream(messages, instructions, **kwargs):
        prompt = str(messages[0].get("content") or "") if messages else ""
        tag = ("um" if "## Pergunta\nGere o relatório um" in prompt else
               "dois" if "## Pergunta\nGere o relatório dois" in prompt
               else "tres")
        state["provider_started"].append(tag)
        await gates[tag].wait()
        yield {"type": "delta", "text": f"Relatório {tag} pronto."}
        yield completed_event(f"r-{tag}",
                              message=f"Relatório {tag} pronto.")

    monkeypatch.setattr(muse, "stream_chat_response", fake_stream)

    async def scenario():
        for tag in ("um", "dois", "tres"):
            gates[tag] = asyncio.Event()
        async with http_client as http:
            async def consume(payload):
                async with http.stream("POST", "/api/mi/chat/stream",
                                       json=payload) as resp:
                    return "".join([chunk async for chunk
                                    in resp.aiter_text()])
            first = asyncio.create_task(consume({
                "message": "Gere o relatório um das OSs",
                "request_id": "run-q-1", "conversation_id": "conv-q"}))
            for _ in range(100):
                if state["provider_started"]:
                    break
                await asyncio.sleep(0.02)
            second = asyncio.create_task(consume({
                "message": "Gere o relatório dois das OSs",
                "request_id": "run-q-2", "conversation_id": "conv-q"}))
            await asyncio.sleep(0.3)
            tasks = (await http.get("/api/mi/tasks")).json()
            assert tasks["limit"] == 1
            cards = {t["id"]: t for t in tasks["tasks"]}
            assert cards["run-q-1"]["status"] == "running"
            assert cards["run-q-2"]["status"] == "queued"
            assert cards["run-q-2"]["queue_position"] == 1
            assert "posição 1" in cards["run-q-2"]["confirmation"]
            # Pausar a 1ª libera a vaga: a 2ª começa.
            paused = await http.post("/api/mi/tasks/run-q-1/pause")
            assert paused.json()["task"]["status"] == "paused"
            for _ in range(100):
                if "dois" in state["provider_started"]:
                    break
                await asyncio.sleep(0.02)
            assert "dois" in state["provider_started"]
            # Cancelar/finalizar a 2ª não afeta a 1ª (pausada).
            finished = await http.post("/api/mi/tasks/run-q-2/finish")
            assert finished.json()["task"]["status"] == "cancelled"
            await asyncio.sleep(0.2)
            # Continuar a 1ª de onde parou e concluir.
            resumed = await http.post("/api/mi/tasks/run-q-1/resume")
            assert resumed.json()["task"]["status"] == "running"
            gates["um"].set()
            first_text = await asyncio.wait_for(first, timeout=10)
            second_text = await asyncio.wait_for(second, timeout=10)
            return first_text, second_text

    first_text, _second_text = run(scenario())
    assert "Relatório um pronto." in first_text
    cards = {d["id"]: d for d in mongo["mi_chat_tasks"].docs}
    assert cards["run-q-1"]["status"] == "completed"
    assert cards["run-q-2"]["status"] == "cancelled"


def test_approval_bound_to_its_task(monkeypatch):
    client, mongo, _db = base.build_app(monkeypatch)
    calls = []

    def action_rounds(task_text):
        action = {"type": "update_os",
                  "os_number": task_text.rsplit(" ", 1)[-1],
                  "fields": {"status": "Concluído"}}
        return [
            [completed_event("r1", function_calls=[
                {"id": "fc1", "call_id": "c1", "name": "propor_acao",
                 "arguments": {"acao": action}}])],
            [{"type": "delta", "text": "Preparei. Confirme no cartão."},
             completed_event("r2",
                             message="Preparei. Confirme no cartão.")],
        ]

    async def fake_dispatch(ctx, name, args):
        ctx.proposed.append(args["acao"])
        return json.dumps({"ok": True, "data": {}})

    monkeypatch.setattr(mi_module.mi_tools, "dispatch", fake_dispatch)
    approvals = {}
    for run_id, message in (
            ("run-ap-1", "abra o Telecontrol e consulte a OS 28013"),
            ("run-ap-2", "abra o Telecontrol e consulte a OS 28014")):
        base.scripted_provider(monkeypatch, action_rounds(message), calls)
        events = _events(client.post("/api/mi/chat/stream", json={
            "message": message, "request_id": run_id,
            "conversation_id": "conv-ap"}))
        approval = [d for e, d in events
                    if e == "approval.required"][0]
        assert approval["task_id"] == run_id
        assert approval["action"]["task_id"] == run_id
        assert approval["task_title"]
        approvals[run_id] = approval["action_id"]
    tasks = {t["id"]: t for t in client.get("/api/mi/tasks").json()["tasks"]}
    for run_id, action_id in approvals.items():
        card = tasks[run_id]
        assert card["status"] == "awaiting_approval"
        assert card["approvals"][0]["id"] == action_id
        assert card["approvals"][0]["task_id"] == run_id
    # Cancelar a aprovação de uma não mistura com a outra.
    decided = client.post(
        f"/api/mi/actions/{approvals['run-ap-1']}/cancel").json()
    assert decided["task_id"] == "run-ap-1"
    stored = {d["id"]: d for d in mongo["mi_actions"].docs}
    assert stored[approvals["run-ap-1"]]["status"] == "canceled"
    assert stored[approvals["run-ap-2"]]["status"] == "pending"
    assert stored[approvals["run-ap-2"]]["run_id"] == "run-ap-2"


# ---------------------------------------------------------------------------
# Fiação da UI: composer liberado, cartões, voz sem travar
# ---------------------------------------------------------------------------

def test_frontend_wiring_composer_and_cards():
    page = (REPO / "frontend/src/pages/MiPage.js").read_text(
        encoding="utf-8")
    context = (REPO / "frontend/src/context/MiCallContext.js").read_text(
        encoding="utf-8")
    # Composer nunca desabilita por tarefa rodando.
    assert "disabled={!composerEnabled()" in page
    assert "disabled={sending" not in page
    assert "|| sending ||" not in page
    # Cartão por execução + confirmação como primeiro texto.
    assert "mi-run-card-" in page
    assert "task.confirmation" in page
    assert "mi-task-card-" in page
    assert "mi-task-pause-" in page and "mi-task-resume-" in page
    assert "mi-background-finish-" in page
    assert "mi-task-approval-" in page
    # Voz: confirmação falada, sem esperar envio digitado/anterior.
    assert "onConfirmation" in context
    assert "typedBusyRef.current); i += 1" not in context
    assert "task.confirmation" in context


def test_frontend_helpers_node():
    if not shutil.which("node"):
        return
    screen = (REPO / "frontend/src/lib/miScreen.js").as_uri()
    script = """
import { composerEnabled, executorLabel, taskCardButtons, taskCardMeta,
         taskApprovals } from %s;
const out = {
  composer: composerEnabled(),
  cloud: executorLabel({executor: 'cloud'}),
  pc: executorLabel({executor: 'pc'}),
  pending: executorLabel({executor: null}),
  running: taskCardButtons({kind: 'chat', status: 'running'}),
  paused: taskCardButtons({kind: 'chat', status: 'paused'}),
  queuedMeta: taskCardMeta({kind: 'chat', status: 'queued',
    queue_position: 2, executor: null}),
  approvals: taskApprovals({id: 't1', title: 'Relatório',
    approvals: [{id: 'a1', status: 'pending', summary: 'Enviar'}]}),
};
console.log(JSON.stringify(out));
""" % json.dumps(screen)
    proc = subprocess.run(["node", "--input-type=module", "-e", script],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["composer"] is True
    assert out["cloud"] == "executando no navegador da MI" and out["pc"] == "executando no seu PC"
    assert out["running"]["pause"] and out["running"]["finish"]
    assert out["paused"]["resume"]
    assert "posição 2" in out["queuedMeta"]
    assert out["approvals"][0]["task_id"] == "t1"
