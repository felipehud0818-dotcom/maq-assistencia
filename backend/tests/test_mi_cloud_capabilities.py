"""Offline tests for MI cloud browser + new capabilities."""
import asyncio
import copy
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_artifacts
import mi_browser_driver as driver_mod
import mi_capabilities as caps
import mi_cloud
import mi_cloud_worker as worker_mod
import mi_files
import mi_memory
import mi_muse_provider as muse
import mi_orchestrator as orch
import mi_schedules
from test_mi_orchestrator_hybrid import FakeCollection, _matches, run


class Collection(FakeCollection):
    async def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if _matches(doc, query):
                self._apply(doc, update)
                return type("R", (), {"modified_count": 1})()
        if upsert:
            doc = {}
            self._apply(doc, update)
            self.docs.append(doc)
            return type("R", (), {"modified_count": 1})()
        return type("R", (), {"modified_count": 0})()

    async def delete_one(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _matches(d, query)]
        return type("R", (), {"deleted_count": before - len(self.docs)})()


class FakeMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, Collection())


EMAIL = "admin@mastermaq.example"
OBS = {
    "url": "https://telecontrol.example/os", "title": "OS",
    "text": "Lista de OS",
    "elements": [
        {"ref": "e1", "role": "button", "name": "Consultar", "type": "button",
         "value": "", "enabled": True},
        {"ref": "e2", "role": "button", "name": "Enviar pedido", "type": "button",
         "value": "", "enabled": True},
    ],
    "tables": [], "tabs": [], "dialogs": [],
}


# ---------------------------------------------------------------------------
# Executor choice / profile opt-in / queueing
# ---------------------------------------------------------------------------

def test_choose_executor_matrix():
    assert mi_cloud.choose_executor(
        "auto", local_online=False, cloud_available=True)["executor"] == "cloud"
    # Frente 2: nuvem indisponível NÃO cai para o PC — enfileira p/ a
    # nuvem com aviso do que falta configurar.
    for kwargs in ({"local_online": True}, {"local_online": False}):
        decision = mi_cloud.choose_executor(
            "auto", cloud_available=False, **kwargs)
        assert decision["executor"] == "cloud"
        assert decision["executor_card"] == "cloud"
        assert "MI_CLOUD_BROWSER_ENABLED" in decision["warning"]
    assert mi_cloud.choose_executor(
        "local", local_online=False, cloud_available=True)["executor"] == "local"
    decision = mi_cloud.choose_executor(
        "cloud", local_online=True, cloud_available=False)
    assert decision["executor"] == "cloud" and decision["warning"]
    assert mi_cloud.choose_executor(
        "auto", has_integration=True, cloud_available=True)["executor"] == "integration"
    with pytest.raises(ValueError):
        mi_cloud.choose_executor("moon")


def test_session_opt_in_and_profile_clear(tmp_path):
    mongo = FakeMongo()

    async def scenario():
        assert await mi_cloud.get_session_opt_in(mongo, EMAIL) is False
        await mi_cloud.set_session_opt_in(mongo, EMAIL, True)
        assert await mi_cloud.get_session_opt_in(mongo, EMAIL) is True
    run(scenario())
    profile = mi_cloud.profile_dir_for(EMAIL, tmp_path)
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("x")
    assert mi_cloud.clear_profile(EMAIL, tmp_path) is True
    assert not profile.exists()


def test_queue_browser_task_cloud_and_local(monkeypatch):
    mongo = FakeMongo()
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")

    async def scenario():
        queued = await mi_cloud.queue_browser_task(
            mongo, {"email": EMAIL}, "Consultar OS", ["telecontrol.example"],
            conversation_id="conv1", target="auto")
        assert queued["executor"] == "cloud" and queued["run_id"]
        run_doc = mongo["mi_runs"].docs[0]
        assert run_doc["route"] == "browser_cloud"
        assert mongo["mi_edge_tasks"].docs[0]["source"] == "cloud_agent"
        local = await mi_cloud.queue_browser_task(
            mongo, {"email": EMAIL}, "Consultar OS", ["telecontrol.example"],
            target="local")
        assert local["executor"] == "local"
        assert mongo["mi_edge_tasks"].docs[1]["source"] == "local_agent"
    run(scenario())


def test_claim_next_route_filter_and_claim_run():
    o = orch.Orchestrator(orch.InMemoryStore())

    async def scenario():
        local = await o.create_run(objective="local", user_email=EMAIL,
                                   route="browser")
        cloud = await o.create_run(objective="cloud", user_email=EMAIL,
                                   route="browser_cloud")
        claimed = await o.claim_next("cloud-w", routes=["browser_cloud"])
        assert claimed["id"] == cloud["id"]
        assert await o.claim_next("cloud-w", routes=["browser_cloud"]) is None
        specific = await o.claim_run(local["id"], "pc")
        assert specific["status"] == "running"
        assert await o.claim_run(local["id"], "pc") is None
    run(scenario())


# ---------------------------------------------------------------------------
# Cloud worker with fake driver/model
# ---------------------------------------------------------------------------

class FakeDriver:
    def __init__(self, download_dir, observation=None):
        self.download_dir = Path(download_dir)
        self.observation = observation or copy.deepcopy(OBS)
        self.actions = []
        self.closed = False

    def snapshot(self):
        return copy.deepcopy(self.observation)

    def execute_hybrid(self, action):
        self.actions.append(action)
        if action["action"] == "download":
            self.download_dir.mkdir(parents=True, exist_ok=True)
            target = self.download_dir / "relatorio.csv"
            target.write_text("os;status\n1;aberta\n")
            return {"ok": True, "action": "download",
                    "download": {"file_name": "relatorio.csv",
                                 "size_bytes": target.stat().st_size,
                                 "path": str(target)}}
        return {"ok": True, "action": action["action"],
                "url": self.observation["url"]}

    def close(self):
        self.closed = True


def make_worker(mongo, tmp_path, actions, observation=None):
    decisions = list(actions)

    async def decide(state, tool_output):
        state["tokens"] = 10
        return decisions.pop(0)

    holder = {}

    def factory(*, domains, profile_dir, download_dir, upload_dir):
        holder["driver"] = FakeDriver(download_dir, observation)
        holder["profile_dir"] = profile_dir
        return holder["driver"]

    worker = worker_mod.CloudWorker(
        mongo, driver_factory=factory, decide=decide,
        profile_base=tmp_path / "profiles", work_base=tmp_path / "work",
        approval_poll_seconds=0.01, approval_timeout_seconds=5)
    return worker, holder


def queue_cloud(mongo, monkeypatch):
    monkeypatch.setenv("MI_CLOUD_BROWSER_ENABLED", "true")
    return run(mi_cloud.queue_browser_task(
        mongo, {"email": EMAIL}, "Baixar relatório", ["telecontrol.example"],
        conversation_id="conv1", target="cloud"))


def test_cloud_worker_completes_and_registers_download(monkeypatch, tmp_path):
    mongo = FakeMongo()
    queued = queue_cloud(mongo, monkeypatch)
    worker, holder = make_worker(mongo, tmp_path, [
        {"action": "download", "ref": "e1", "call_id": "c1"},
        {"action": "finish", "summary": "Relatório baixado.",
         "evidence": ["relatorio.csv"], "call_id": "c2"},
    ])
    assert run(worker.run_once()) is True
    run_doc = mongo["mi_runs"].docs[0]
    assert run_doc["status"] == "completed"
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "done"
    assert mongo["mi_artifacts"].docs[0]["file_name"] == "relatorio.csv"
    assert mongo["mi_artifacts"].docs[0]["source"] == "cloud_download"
    assert mongo["mi_messages"].docs, "result must reach the chat"
    assert holder["driver"].closed is True
    # No opt-in: ephemeral profile inside the (deleted) work dir.
    assert "profiles" not in str(holder["profile_dir"])


def test_cloud_worker_sensitive_action_waits_approval(monkeypatch, tmp_path):
    mongo = FakeMongo()
    queue_cloud(mongo, monkeypatch)
    worker, holder = make_worker(mongo, tmp_path, [
        {"action": "click", "ref": "e2", "call_id": "c1"},  # Enviar = sensitive
        {"action": "finish", "summary": "Enviado.", "call_id": "c2"},
    ])

    async def scenario():
        task = asyncio.create_task(worker.run_once())
        for _ in range(200):
            await asyncio.sleep(0.01)
            doc = mongo["mi_edge_tasks"].docs[0]
            if doc.get("status") == "awaiting_safety_approval":
                assert holder["driver"].actions == [], "must not act before approval"
                doc["safety_approved"] = True
                doc["status"] = "running"
                break
        assert await task is True
    run(scenario())
    assert mongo["mi_runs"].docs[0]["status"] == "completed"
    assert mongo["mi_approvals"].docs[0]["status"] == "approved"


def test_cloud_worker_human_gate_pauses(monkeypatch, tmp_path):
    mongo = FakeMongo()
    queue_cloud(mongo, monkeypatch)
    login_obs = {**copy.deepcopy(OBS), "url": "https://telecontrol.example/login",
                 "text": "Informe o código de verificação",
                 "elements": [{"ref": "e1", "role": "textbox", "name": "Senha",
                               "type": "password", "value": "", "enabled": True}]}
    worker, _ = make_worker(mongo, tmp_path, [], observation=login_obs)
    assert run(worker.run_once()) is True
    assert mongo["mi_runs"].docs[0]["status"] == "waiting_user"
    assert mongo["mi_edge_tasks"].docs[0]["status"] == "paused"


def test_cloud_worker_cancel(monkeypatch, tmp_path):
    mongo = FakeMongo()
    queue_cloud(mongo, monkeypatch)
    mongo["mi_edge_tasks"].docs[0]["cancel_requested"] = True
    worker, holder = make_worker(mongo, tmp_path, [])
    assert run(worker.run_once()) is True
    assert mongo["mi_runs"].docs[0]["status"] == "cancelled"
    assert holder["driver"].actions == []


def test_detect_human_gate():
    assert driver_mod.detect_human_gate(OBS) is None
    gate = driver_mod.detect_human_gate({**OBS, "text": "Complete o CAPTCHA"})
    assert "MFA/CAPTCHA" in gate


# ---------------------------------------------------------------------------
# Capability registry / web
# ---------------------------------------------------------------------------

def test_select_groups():
    assert "arquivos" in caps.select_groups("Gere uma planilha com as OSs")
    assert "web" in caps.select_groups("Pesquise na internet o preço atual")
    assert "agendamento" in caps.select_groups("Todo dia às 8h me avise")
    assert "codigo" in caps.select_groups("Calcule a média com python")
    groups = caps.select_groups("Quantas OSs atrasadas?")
    assert groups[0] == "mastermaq" and "arquivos" not in groups
    tools = caps.tools_for_groups(groups, [{"type": "function", "function":
                                            {"name": "buscar_os"}},
                                           {"type": "function", "function":
                                            {"name": "buscar_manuais"}}])
    names = [t["function"]["name"] for t in tools]
    assert "buscar_os" in names and "buscar_manuais" not in names
    assert "criar_arquivo" not in names


def test_web_search_fake_and_parallel(monkeypatch):
    async def fake_search(query):
        return {"answer": f"resposta {query}",
                "citations": [{"url": "https://example.com", "title": "Ex"}]}
    monkeypatch.setattr(caps, "web_search_impl", fake_search)

    async def scenario():
        one = await caps.buscar_web(None, {"consulta": "hisense"})
        assert one["fontes"][0]["url"] == "https://example.com"
        many = await caps.pesquisar_em_paralelo(
            None, {"consultas": ["a", "b", "c"]})
        assert len(many["pesquisas"]) == 3
    run(scenario())


def test_ler_url_blocks_internal():
    with pytest.raises(ValueError):
        caps._assert_public_url("http://localhost:8000/admin")
    with pytest.raises(ValueError):
        caps._assert_public_url("file:///etc/passwd")


def test_provider_citations_parsed():
    parsed = muse.parse_response({"id": "r1", "output": [{
        "type": "message", "phase": "final_answer",
        "content": [{"type": "output_text", "text": "Resposta",
                     "annotations": [{"type": "url_citation",
                                      "url": "https://example.com/x",
                                      "title": "Fonte"}]}]}]})
    assert parsed["citations"] == [{"url": "https://example.com/x",
                                     "title": "Fonte"}]
    assert muse.responses_tools([{"type": "web_search"}]) == [{"type": "web_search"}]


# ---------------------------------------------------------------------------
# Arquivos / artefatos
# ---------------------------------------------------------------------------

def test_files_create_read_edit():
    pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    pytest.importorskip("reportlab")
    rows = [["OS", "Status"], ["1", "Aberta"], ["2", "Fechada"]]
    csv_data = mi_files.create_file("csv", rows=rows)
    assert mi_files.read_file("csv", csv_data)["rows"][1] == ["1", "Aberta"]
    edited = mi_files.edit_file("csv", csv_data,
                                [{"find": "Aberta", "replace": "Concluída"}])
    assert "Concluída" in mi_files.read_file("csv", edited)["text"]

    xlsx = mi_files.create_file("xlsx", title="OSs", rows=rows)
    assert mi_files.read_file("xlsx", xlsx)["rows"][2][1] == "Fechada"
    xlsx2 = mi_files.edit_file("xlsx", xlsx,
                               [{"find": "Fechada", "replace": "Entregue"}])
    assert mi_files.read_file("xlsx", xlsx2)["rows"][2][1] == "Entregue"

    docx_data = mi_files.create_file("docx", title="Laudo",
                                     content="Cliente: Maria", rows=rows)
    read = mi_files.read_file("docx", docx_data)
    assert "Maria" in read["text"] and read["tables"]
    docx2 = mi_files.edit_file("docx", docx_data,
                               [{"find": "Maria", "replace": "João"}])
    assert "João" in mi_files.read_file("docx", docx2)["text"]

    pdf = mi_files.create_file("pdf", title="Relatório", content="Texto",
                               rows=rows)
    assert pdf.startswith(b"%PDF")


def test_artifacts_owner_isolation_and_safe_name():
    service = mi_artifacts.ArtifactService(mi_artifacts.InMemoryArtifactStore())

    async def scenario():
        meta = await service.create(user_email=EMAIL,
                                    file_name="../../etc/relatorio.csv",
                                    data=b"a;b\n1;2\n")
        assert meta["file_name"] == "relatorio.csv"
        assert await service.get_owned(meta["id"], "outro@x.example") is None
        found = await service.get_owned(meta["id"], EMAIL)
        assert found[1].startswith(b"a;b")
        assert await service.delete(meta["id"], "outro@x.example") is False
        assert await service.delete(meta["id"], EMAIL) is True
    run(scenario())


def test_criar_arquivo_handler_registers_artifact():
    mongo = FakeMongo()

    class Ctx:
        mongo_db = mongo
        payload = {"email": EMAIL}
        conversation_id = "conv1"
        proposed = []
        artifacts = []
    ctx = Ctx()
    result = run(caps.criar_arquivo(ctx, {
        "formato": "csv", "nome": "os-abertas", "linhas": [["OS"], ["1"]]}))
    assert result["arquivo"]["file_name"] == "os-abertas.csv"
    assert ctx.artifacts and mongo["mi_artifacts"].docs


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------

def test_sandbox_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MI_CODE_SANDBOX_ENABLED", raising=False)
    result = run(caps.executar_python(None, {"codigo": "print(1)"}))
    assert result["desligado"] is True


def test_sandbox_runs_without_network_or_secrets(monkeypatch):
    monkeypatch.setenv("MI_CODE_SANDBOX_ENABLED", "true")
    monkeypatch.setenv("META_MUSE_API_KEY", "segredo-nao-vazar")
    result = run(caps.executar_python(None, {
        "codigo": "import os\ntotal = sum(range(101))\n"
                  "print('chave' in os.environ, 'META_MUSE_API_KEY' in os.environ)"}))
    assert result["ok"] is True
    assert result["variaveis"]["total"] == 5050
    assert "False False" in result["stdout"]
    net = run(caps.executar_python(None, {
        "codigo": "import socket\nsocket.create_connection(('example.com', 80))"}))
    assert net["ok"] is False


def test_sandbox_timeout(monkeypatch):
    monkeypatch.setenv("MI_CODE_SANDBOX_ENABLED", "true")
    result = caps._run_sandbox("while True:\n    pass", timeout=2)
    assert result["ok"] is False and "Tempo esgotado" in result["erro"]


# ---------------------------------------------------------------------------
# Memória / agendamento / navegador
# ---------------------------------------------------------------------------

def test_memory_scope_secret_relevance_forget():
    service = mi_memory.MemoryService(mi_memory.InMemoryMemoryStore())

    async def scenario():
        await service.remember(user_email=EMAIL, fact="Prefere roteiros de manhã")
        await service.remember(user_email="outro@x.example",
                               fact="Empresa atende Sabará", scope="empresa")
        with pytest.raises(ValueError):
            await service.remember(user_email=EMAIL, fact="minha senha é 1234")
        relevant = await service.relevant(EMAIL, "roteiros")
        assert relevant[0]["fact"].startswith("Prefere roteiros")
        visible = await service.list_visible(EMAIL)
        assert len(visible) == 2  # own + company, not the other user's private
        removed = await service.forget_matching(EMAIL, "roteiros manhã")
        assert removed == 1
    run(scenario())


def test_schedules_next_run_and_idempotent_fire():
    base = datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)  # Friday
    assert mi_schedules.next_run("daily 08:00", after=base) == \
        datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
    assert mi_schedules.next_run("every 2h", after=base) == base + timedelta(hours=2)
    weekly = mi_schedules.next_run("weekly mon 08:00", after=base)
    assert weekly.weekday() == 0 and weekly.hour == 8
    cron = mi_schedules.next_run("*/15 * * * *", after=base)
    assert cron == datetime(2026, 12, 18, 7, 15, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        mi_schedules.parse_expression("quando der")

    service = mi_schedules.ScheduleService(
        mi_schedules.InMemoryScheduleStore(), clock=lambda: base)

    async def scenario():
        doc = await service.create(user_email=EMAIL, objective="Resumo",
                                   expression="daily 08:00")
        assert await service.due(now=base) == []
        due = await service.due(now=base + timedelta(hours=2))
        assert len(due) == 1
        await service.mark_fired(due[0], "run1", now=base + timedelta(hours=2))
        # Same window never fires twice; next is tomorrow.
        assert await service.due(now=base + timedelta(hours=3)) == []
        assert await service.cancel(doc["id"], EMAIL) is True
    run(scenario())


def test_executar_no_navegador_executa_direto_sem_cartao():
    class Ctx:
        proposed = []
    ctx = Ctx()
    result = run(caps.executar_no_navegador(ctx, {
        "tarefa": "Consultar OS", "dominios": ["telecontrol.example"],
        "alvo": "cloud"}))
    assert result["aguarda_confirmacao"] is False
    assert result["executa_direto"] is True
    assert ctx.proposed[0]["type"] == "browser_task"
    assert ctx.proposed[0]["target"] == "cloud"
