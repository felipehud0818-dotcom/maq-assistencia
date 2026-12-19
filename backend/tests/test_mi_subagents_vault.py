"""Offline tests: MI subagents (parallel delegation) + credential vault."""
import asyncio
import base64
import copy
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_capabilities as caps
import mi_orchestrator as orch
import mi_subagents as subs
import mi_tools
import mi_vault as vault


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


# ---------------------------------------------------------------------------
# Fake Mongo (motor-style subset used by vault/orchestrator/tools audit)
# ---------------------------------------------------------------------------

def _get(doc, key):
    value = doc
    for part in key.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _matches(doc, query):
    for key, expected in (query or {}).items():
        if key == "$or":
            if not any(_matches(doc, clause) for clause in expected):
                return False
        elif isinstance(expected, dict) and "$in" in expected:
            if _get(doc, key) not in expected["$in"]:
                return False
        elif _get(doc, key) != expected:
            return False
    return True


class FakeCursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction=1):
        self.docs.sort(key=lambda d: str(_get(d, key) or ""),
                       reverse=direction < 0)
        return self

    async def to_list(self, limit=None):
        return copy.deepcopy(self.docs[:limit] if limit else self.docs)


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
            rows.sort(key=lambda r: str(_get(r, key) or ""), reverse=direction < 0)
        return copy.deepcopy(rows[0]) if rows else None

    def find(self, query=None, projection=None):
        return FakeCursor([copy.deepcopy(d) for d in self.docs
                           if _matches(d, query or {})])

    async def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if _matches(doc, query):
                for key, value in (update.get("$set") or {}).items():
                    doc[key] = copy.deepcopy(value)
                return type("R", (), {"modified_count": 1})()
        if upsert:
            doc = {}
            for key, value in (update.get("$set") or {}).items():
                doc[key] = copy.deepcopy(value)
            self.docs.append(doc)
            return type("R", (), {"modified_count": 1})()
        return type("R", (), {"modified_count": 0})()


class FakeMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


EMAIL = "admin@mastermaq.example"
OTHER = "outro@mastermaq.example"


def make_ctx(mongo=None, email=EMAIL, **kwargs):
    return mi_tools.ToolContext(
        db=None, mongo_db=mongo or FakeMongo(),
        payload={"email": email, "role": "admin"},
        conversation_id="conv-1", **kwargs)


@pytest.fixture
def sub_env(monkeypatch):
    """Orchestrator in-memory compartilhado + executor restaurável."""
    store = orch.InMemoryStore()
    monkeypatch.setattr(subs, "orchestrator_factory",
                        lambda ctx: orch.Orchestrator(store))
    monkeypatch.setattr(subs, "executor_impl", None)
    monkeypatch.delenv("MI_SUBAGENT_MAX_DEPTH", raising=False)
    monkeypatch.delenv("MI_SUBAGENT_MAX_CONCURRENT", raising=False)
    return store


# ---------------------------------------------------------------------------
# Subagentes: seleção, paralelismo, evidências
# ---------------------------------------------------------------------------

def test_select_groups_subagents_by_intent_and_complexity():
    assert "subagentes" in caps.select_groups(
        "Delegue isso para subagentes em paralelo")
    complex_text = (
        "Preciso de um levantamento: quantas OSs atrasadas por tecnico? "
        "como esta o estoque de pecas? e os roteiros de amanha? "
        "Alem disso compare precos de fornecedores e confira o whatsapp "
        "dos clientes com garantia vencendo.")
    assert "subagentes" in caps.select_groups(complex_text)
    assert "subagentes" not in caps.select_groups("Quantas OSs atrasadas?")
    tools = caps.tools_for_groups(["mastermaq", "subagentes"],
                                  mi_tools.MASTERMAQ_TOOLS)
    names = [t["function"]["name"] for t in tools]
    assert "delegar_subagentes" in names and "buscar_manuais" not in names
    assert "SUBAGENTES" in caps.prompt_for_groups(["subagentes"])


def test_subagents_run_in_parallel_with_evidence(sub_env):
    store = sub_env
    started = []

    async def fake_executor(job):
        started.append(job.objective)
        await asyncio.sleep(0.25)
        return {"resultado": f"feito: {job.objective}",
                "ferramentas_usadas": ["buscar_os"], "tokens": 100}

    async def scenario():
        ctx = make_ctx()
        t0 = time.monotonic()
        result = await subs.delegar_subagentes(ctx, {"objetivos": [
            {"objetivo": "conferir OSs", "grupos": ["mastermaq"]},
            {"objetivo": "pesquisar precos", "grupos": ["web"]},
            {"objetivo": "listar arquivos", "grupos": ["arquivos"]},
        ]}, executor=fake_executor)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.6  # paralelo, nao 3 x 0.25 sequencial
        assert len(started) == 3
        children = result["subagentes"]
        assert [c["status"] for c in children] == ["completed"] * 3
        assert all(c["run_id"] and c["parent_run_id"] == result["parent_run_id"]
                   for c in children)
        assert all(c["ferramentas_usadas"] == ["buscar_os"] for c in children)
        assert "feito: conferir OSs" in result["consolidacao"]
        # Runs filhas persistidas com parent_run_id (campo + metadata),
        # checkpoint com evidencias e pai concluido.
        orchestrator = orch.Orchestrator(store)
        stored = await orchestrator.list_children(result["parent_run_id"])
        assert len(stored) == 3
        assert all(r["parent_run_id"] == result["parent_run_id"] for r in stored)
        assert all(r["metadata"]["parent_run_id"] == result["parent_run_id"]
                   for r in stored)
        assert all(r["checkpoint"]["results"] for r in stored)
        parent = await orchestrator.get_run(result["parent_run_id"])
        assert parent["status"] == "completed"
    run(scenario())


def test_subagent_concurrency_limit_env(sub_env, monkeypatch):
    monkeypatch.setenv("MI_SUBAGENT_MAX_CONCURRENT", "2")
    assert subs.max_concurrent() == 2
    active = {"now": 0, "peak": 0}

    async def fake_executor(job):
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        await asyncio.sleep(0.1)
        active["now"] -= 1
        return {"resultado": "ok"}

    async def scenario():
        result = await subs.delegar_subagentes(make_ctx(), {"objetivos": [
            {"objetivo": f"obj {i}"} for i in range(4)]}, executor=fake_executor)
        assert len(result["subagentes"]) == 4
        assert active["peak"] == 2
    run(scenario())


def test_subagent_rejects_more_than_four_objectives(sub_env):
    async def scenario():
        with pytest.raises(ValueError):
            await subs.delegar_subagentes(make_ctx(), {"objetivos": [
                {"objetivo": f"obj {i}"} for i in range(5)]},
                executor=lambda job: None)
    run(scenario())


# ---------------------------------------------------------------------------
# Subagentes: orcamento, profundidade, acao sensivel, isolamento
# ---------------------------------------------------------------------------

def test_subagent_budget_exceeded_steps_and_tokens(sub_env):
    async def greedy_steps(job):
        job.steps_done = 99
        return {"resultado": "parcial"}

    async def greedy_tokens(job):
        return {"resultado": "parcial", "tokens": 10 ** 9}

    async def scenario():
        ctx = make_ctx()
        result = await subs.delegar_subagentes(ctx, {"objetivos": [
            {"objetivo": "passos", "orcamento": {"max_steps": 2}},
        ]}, executor=greedy_steps)
        child = result["subagentes"][0]
        assert child["status"] == "budget_exceeded"
        assert child["budget_exceeded"] == "steps"
        assert child["resultado"] == "parcial"  # evidencia preservada
        result2 = await subs.delegar_subagentes(ctx, {"objetivos": [
            {"objetivo": "tokens", "orcamento": {"max_tokens": 1000}},
        ]}, executor=greedy_tokens)
        assert result2["subagentes"][0]["budget_exceeded"] == "tokens"
        stored = await orch.Orchestrator(sub_env).get_run(child["run_id"])
        assert stored["status"] == "failed"
        assert "Orçamento" in stored["error"]
    run(scenario())


def test_subagent_budget_time(sub_env):
    async def slow(job):
        await asyncio.sleep(30)
        return {"resultado": "tarde"}

    async def scenario():
        # max_seconds tem piso de 10s no orcamento normalizado; encurta o
        # deadline do job via executor que estoura o relogio logico.
        async def slow_and_late(job):
            job.deadline = time.monotonic() - 1
            return {"resultado": "parcial"}
        result = await subs.delegar_subagentes(make_ctx(), {"objetivos": [
            {"objetivo": "lento"}]}, executor=slow_and_late)
        assert result["subagentes"][0]["budget_exceeded"] == "time"
    run(scenario())


def test_subagent_depth_limit(sub_env, monkeypatch):
    assert subs.max_depth() == 1
    monkeypatch.setenv("MI_SUBAGENT_MAX_DEPTH", "99")
    assert subs.max_depth() == 2  # teto rigido
    monkeypatch.delenv("MI_SUBAGENT_MAX_DEPTH")

    async def scenario():
        # Filho (profundidade 1) com teto 1 nao delega de novo.
        child_ctx = make_ctx(subagent_depth=1, parent_run_id="run-x",
                             allowed_groups=["mastermaq", "subagentes"])
        result = await subs.delegar_subagentes(
            child_ctx, {"objetivos": [{"objetivo": "neto"}]},
            executor=lambda job: None)
        assert "Profundidade máxima" in result["erro"]
        assert result["subagentes"] == []
        # Grupo subagentes nao e oferecido a quem ja esta no teto.
        assert "subagentes" not in subs.allowed_groups_for(
            make_ctx(), ["mastermaq", "subagentes"])
    run(scenario())


def test_subagent_sensitive_action_becomes_approval_never_executed(sub_env):
    executed = []

    async def fake_executor(job):
        # Tenta propor acao, criar arquivo e ler manual: nada executa.
        out1 = json.loads(await subs.dispatch_restricted(
            job, "propor_acao",
            {"acao": {"type": "delete_os", "os_number": "123"}}))
        out2 = json.loads(await subs.dispatch_restricted(
            job, "criar_arquivo", {"formato": "csv", "nome": "x"}))
        out3 = json.loads(await subs.dispatch_restricted(
            job, "buscar_manuais", {"texto": "codigo de erro"}))
        executed.append((out1, out2, out3))
        return {"resultado": "preciso de aprovacao"}

    async def scenario():
        ctx = make_ctx()
        result = await subs.delegar_subagentes(ctx, {"objetivos": [
            {"objetivo": "apagar OS 123 e gerar planilha",
             "grupos": ["mastermaq", "arquivos"]}]}, executor=fake_executor)
        out1, out2, out3 = executed[0]
        assert out1["data"]["executado"] is False
        assert out1["data"]["pedido_aprovacao_registrado"] is True
        assert out2["data"]["executado"] is False
        assert out3["ok"] is False  # manual fora dos grupos/leitura
        approvals = result["pedidos_aprovacao"]
        assert {a["ferramenta"] for a in approvals} == {
            "propor_acao", "criar_arquivo"}
        # Sobe ao pai como proposta aguardando usuario, sem executar.
        assert len(ctx.proposed) == 2
        assert all(p["type"] == "subagent_approval_request"
                   for p in ctx.proposed)
        assert "NÃO foram executadas" in result["aviso"]
    run(scenario())


def test_subagent_dispatch_guard_in_mi_tools(sub_env):
    async def scenario():
        child_ctx = make_ctx(subagent_depth=1, allowed_groups=["mastermaq"])
        res = json.loads(await mi_tools.dispatch(
            child_ctx, "propor_acao",
            {"acao": {"type": "delete_os", "os_number": "1"}}))
        assert res["ok"] is False and child_ctx.proposed == []
        res = json.loads(await mi_tools.dispatch(
            child_ctx, "buscar_manuais", {"texto": "x"}))
        assert res["ok"] is False
    run(scenario())


def test_subagent_user_isolation_and_group_intersection(sub_env):
    seen = []

    async def fake_executor(job):
        seen.append((job.ctx.payload.get("email"), job.ctx.finance_unlocked,
                     job.ctx.subagent_depth, list(job.groups),
                     job.ctx.parent_run_id == job.run_id))
        return {"resultado": "ok"}

    async def scenario():
        ctx = make_ctx(email=OTHER, finance_unlocked=True,
                       allowed_groups=["web"])
        result = await subs.delegar_subagentes(ctx, {"objetivos": [
            {"objetivo": "pesquisar", "grupos": ["web", "mastermaq", "codigo"]},
        ]}, executor=fake_executor)
        email, finance, depth, groups, parent_is_self = seen[0]
        assert email == OTHER            # mesmo dono do pai, nunca outro
        assert finance is False          # financeiro nao desbloqueia
        assert depth == 1
        assert groups == ["web"]         # intersecao com grupos do pai
        assert parent_is_self is True
        stored = await orch.Orchestrator(sub_env).get_run(
            result["subagentes"][0]["run_id"])
        assert stored["user_email"] == OTHER
    run(scenario())


def test_subagent_cascade_cancel(sub_env):
    store = sub_env

    async def scenario():
        orchestrator = orch.Orchestrator(store)
        parent = await orchestrator.create_run(
            objective="pai", user_email=EMAIL, route="subagent_parent")
        await orchestrator.claim_run(parent["id"], "mi-main")
        children = []
        for i in range(3):
            child = await orchestrator.create_run(
                objective=f"filha {i}", user_email=EMAIL, route="subagent",
                parent_run_id=parent["id"],
                metadata={"parent_run_id": parent["id"]})
            children.append(child)
        await orchestrator.claim_run(children[0]["id"], "w1")
        await orchestrator.complete(children[0]["id"], "pronta")
        cancelled = await orchestrator.cancel_cascade(
            parent["id"], requested_by=EMAIL)
        cancelled_ids = {r["id"] for r in cancelled
                         if r["status"] == "cancelled"}
        assert parent["id"] in cancelled_ids
        assert children[1]["id"] in cancelled_ids
        assert children[2]["id"] in cancelled_ids
        # Filha ja concluida e preservada como evidencia.
        done = await orchestrator.get_run(children[0]["id"])
        assert done["status"] == "completed"
    run(scenario())


def test_subagent_cancel_parent_cancels_running_children(sub_env):
    async def scenario():
        started = asyncio.Event()

        async def blocking(job):
            started.set()
            await asyncio.sleep(30)
            return {"resultado": "nunca"}

        ctx = make_ctx()
        task = asyncio.create_task(subs.delegar_subagentes(
            ctx, {"objetivos": [{"objetivo": "longo"}]}, executor=blocking))
        await asyncio.wait_for(started.wait(), timeout=5)
        parent_id = next(iter(subs._active))
        await subs.cancel_parent(ctx, parent_id, requested_by=EMAIL)
        result = await asyncio.wait_for(task, timeout=5)
        assert result["subagentes"][0]["status"] == "cancelled"
        stored = await orch.Orchestrator(sub_env).get_run(parent_id)
        assert stored["status"] == "cancelled"
    run(scenario())


# ---------------------------------------------------------------------------
# Cofre de credenciais
# ---------------------------------------------------------------------------

KEY_B64 = base64.b64encode(bytes(range(32))).decode()
PASSWORD = "senha-super-secreta-123"


@pytest.fixture
def vault_env(monkeypatch):
    monkeypatch.setenv("MI_VAULT_KEY", KEY_B64)
    return FakeMongo()


def _payload(email=EMAIL, **extra):
    return {"email": email, "role": "admin", **extra}


def test_vault_encrypt_decrypt_roundtrip_and_listing_without_secret(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), domain="https://www.Portal.Exemplo.com/login",
            username="felipe", password=PASSWORD, label="Portal")
        assert created["domain"] == "portal.exemplo.com"
        assert PASSWORD not in json.dumps(created)
        assert "envelope" not in created and "password" not in created
        # Banco guarda so envelope cifrado.
        doc = mongo[vault.CREDENTIALS_COLLECTION].docs[0]
        assert PASSWORD not in json.dumps(doc)
        assert doc["envelope"]["alg"] == "AES-256-GCM"
        assert doc["envelope"]["nonce"] and doc["envelope"]["tag"]
        listed = await vault.list_credentials(mongo, _payload())
        assert len(listed) == 1 and PASSWORD not in json.dumps(listed)
        # Executor com aprovacao registrada decifra (subdominio ok).
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="os.portal.exemplo.com",
            approved_by=EMAIL, run_id="run-1")
        assert secret["username"] == "felipe"
        assert secret["password"] == PASSWORD
    run(scenario())


def test_vault_hex_key_and_wrong_key_fails(vault_env, monkeypatch):
    mongo = vault_env

    async def scenario():
        await vault.create_credential(
            mongo, _payload(), domain="portal.exemplo.com",
            username="u", password=PASSWORD)
        monkeypatch.setenv("MI_VAULT_KEY", (b"\xff" * 32).hex())
        with pytest.raises(vault.VaultError):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com",
                approved_by=EMAIL)
    run(scenario())


def test_vault_disabled_without_key(monkeypatch):
    monkeypatch.delenv("MI_VAULT_KEY", raising=False)
    mongo = FakeMongo()
    assert vault.vault_enabled() is False
    assert vault.vault_status()["enabled"] is False
    assert "MI_VAULT_KEY" in vault.vault_status()["message"]

    async def scenario():
        with pytest.raises(vault.VaultDisabled):
            await vault.create_credential(
                mongo, _payload(), domain="portal.exemplo.com",
                username="u", password=PASSWORD)
        with pytest.raises(vault.VaultDisabled):
            await vault.list_credentials(mongo, _payload())
        # Adapter compativel com NoVault: fill sempre False.
        filler = vault.get_vault(mongo)
        assert await filler.fill(user_email=EMAIL,
                                 domain="portal.exemplo.com",
                                 driver=object()) is False
    run(scenario())


def test_vault_requires_registered_approval_and_audits_without_secret(vault_env):
    mongo = vault_env

    async def scenario():
        await vault.create_credential(
            mongo, _payload(), domain="portal.exemplo.com",
            username="felipe", password=PASSWORD)
        # Sem aprovacao: negado.
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com")
        # approval_id inexistente/nao aprovado: negado.
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com",
                approval_id="nao-existe")
        # Aprovacao registrada e aprovada: libera.
        await mongo[vault.APPROVALS_COLLECTION].insert_one({
            "id": "appr-1", "run_id": "run-9", "status": "approved",
            "decided_by": EMAIL})
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="portal.exemplo.com",
            approval_id="appr-1", run_id="run-9")
        assert secret["password"] == PASSWORD
        # Aprovacao de outra run nao serve.
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com",
                approval_id="appr-1", run_id="outra-run")
        audit = mongo[vault.AUDIT_COLLECTION].docs
        events = [a["event"] for a in audit]
        assert "created" in events and "access_granted" in events
        assert events.count("access_denied") == 3
        assert PASSWORD not in json.dumps(audit)
        assert "felipe" not in json.dumps(audit)  # nem username na auditoria
    run(scenario())


def test_vault_owner_isolation_and_revocation(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), domain="portal.exemplo.com",
            username="felipe", password=PASSWORD)
        # Outro usuario nao lista, nao usa, nao revoga.
        assert await vault.list_credentials(mongo, _payload(OTHER)) == []
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(OTHER), domain="portal.exemplo.com",
                approved_by=OTHER)
        assert await vault.revoke_credential(
            mongo, _payload(OTHER), created["id"]) is False
        # Dominio parecido nao casa.
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com.evil.com",
                approved_by=EMAIL)
        # Dono revoga: envelope apagado, uso negado depois.
        assert await vault.revoke_credential(
            mongo, _payload(), created["id"]) is True
        doc = mongo[vault.CREDENTIALS_COLLECTION].docs[0]
        assert doc["status"] == "revoked" and doc["envelope"] is None
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com",
                approved_by=EMAIL)
        listed = await vault.list_credentials(mongo, _payload())
        assert listed[0]["status"] == "revoked"
        assert PASSWORD not in json.dumps(listed)
    run(scenario())


def test_vault_company_scope(vault_env):
    mongo = vault_env

    async def scenario():
        await vault.create_credential(
            mongo, _payload(company_id="empresa-1"),
            domain="portal.exemplo.com", username="equipe",
            password=PASSWORD, scope="company")
        # Colega da mesma empresa lista e usa; outra empresa nao.
        colleague = _payload(OTHER, company_id="empresa-1")
        assert len(await vault.list_credentials(mongo, colleague)) == 1
        secret = await vault.get_for_executor(
            mongo, colleague, domain="portal.exemplo.com", approved_by=OTHER)
        assert secret["password"] == PASSWORD
        outsider = _payload(OTHER, company_id="empresa-2")
        assert await vault.list_credentials(mongo, outsider) == []
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, outsider, domain="portal.exemplo.com",
                approved_by=OTHER)
    run(scenario())


def test_vault_fill_credential_only_inside_executor(vault_env):
    mongo = vault_env
    filled = {}

    class Driver:
        async def fill_credential(self, username, password):
            filled["username"] = username
            filled["password"] = password

    async def scenario():
        await vault.create_credential(
            mongo, _payload(), domain="portal.exemplo.com",
            username="felipe", password=PASSWORD)
        ok = await vault.fill_credential(
            mongo, _payload(), domain="portal.exemplo.com", driver=Driver(),
            approved_by=EMAIL, run_id="run-1")
        assert ok is True
        assert filled == {"username": "felipe", "password": PASSWORD}
        audit = mongo[vault.AUDIT_COLLECTION].docs
        assert any(a["event"] == "filled" for a in audit)
        assert PASSWORD not in json.dumps(audit)
        # Adapter compativel com CredentialVault de mi_cloud.
        filler = vault.get_vault(mongo, approved_by=EMAIL, run_id="run-2")
        assert await filler.fill(user_email=EMAIL,
                                 domain="portal.exemplo.com",
                                 driver=Driver()) is True
        # Sem aprovacao o adapter nao preenche.
        filler2 = vault.get_vault(mongo)
        assert await filler2.fill(user_email=EMAIL,
                                  domain="portal.exemplo.com",
                                  driver=Driver()) is False
    run(scenario())


def test_vault_routes_registered_and_secret_never_returned(vault_env):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    mongo = vault_env
    app = FastAPI()
    router = APIRouter(prefix="/api")
    vault.setup_mi_vault_routes(router, mongo, lambda: _payload())
    subs.setup_mi_subagent_routes(router, mongo, lambda: _payload())
    app.include_router(router)
    client = TestClient(app)

    assert client.get("/api/mi-vault/status").json()["enabled"] is True
    created = client.post("/api/mi-vault/credentials", json={
        "domain": "portal.exemplo.com", "username": "felipe",
        "password": PASSWORD})
    assert created.status_code == 200, created.text
    assert PASSWORD not in created.text
    cred_id = created.json()["credential"]["id"]
    listed = client.get("/api/mi-vault/credentials")
    assert listed.status_code == 200 and PASSWORD not in listed.text
    revoked = client.post(f"/api/mi-vault/credentials/{cred_id}/revoke")
    assert revoked.json() == {"ok": True, "revoked": True}
    assert client.post("/api/mi-vault/credentials/inexistente/revoke"
                       ).status_code == 404
    assert client.get("/api/mi-subagents/runs/inexistente").status_code == 404


def test_default_executor_uses_muse_and_restricted_dispatch(sub_env, monkeypatch):
    import mi_muse_provider as muse
    calls = {"create": 0, "continue": 0, "tools": None}

    async def fake_create(messages, instructions, **kwargs):
        calls["create"] += 1
        calls["tools"] = [t["function"]["name"] for t in kwargs["tools"]]
        return {"response_id": "resp-1", "message": "",
                "usage": {"total_tokens": 50},
                "function_calls": [
                    {"call_id": "c1", "name": "propor_acao",
                     "arguments": {"acao": {"type": "delete_os",
                                            "os_number": "9"}}},
                    {"call_id": "c2", "name": "buscar_manuais",
                     "arguments": {"texto": "erro"}}]}

    async def fake_continue(response_id, outputs, **kwargs):
        calls["continue"] += 1
        assert response_id == "resp-1" and len(outputs) == 2
        return {"response_id": "resp-2", "message": "Consolidado.",
                "usage": {"total_tokens": 30}, "function_calls": []}

    monkeypatch.setattr(muse, "create_chat_response", fake_create)
    monkeypatch.setattr(muse, "continue_chat_response", fake_continue)

    async def scenario():
        ctx = make_ctx()
        # Via dispatch de ferramenta, como a MI principal chama.
        raw = await mi_tools.dispatch(ctx, "delegar_subagentes", {"objetivos": [
            {"objetivo": "conferir e propor", "grupos": ["mastermaq"]}]})
        result = json.loads(raw)["data"]
        child = result["subagentes"][0]
        assert child["status"] == "completed"
        assert child["resultado"] == "Consolidado."
        assert "buscar_manuais" not in calls["tools"]
        assert "resumo_financeiro" not in calls["tools"]
        assert [a["ferramenta"] for a in result["pedidos_aprovacao"]] == [
            "propor_acao"]
        assert len(ctx.proposed) == 1  # proposta, nunca execucao
    run(scenario())


def test_nested_delegation_depth_two(sub_env, monkeypatch):
    monkeypatch.setenv("MI_SUBAGENT_MAX_DEPTH", "2")

    async def inner(job):
        assert job.ctx.subagent_depth == 2
        return {"resultado": "neto pronto"}

    async def outer(job):
        assert job.ctx.subagent_depth == 1
        nested = await subs.delegar_subagentes(
            job.ctx, {"objetivos": [{"objetivo": "neto",
                                     "grupos": ["mastermaq"]}]},
            executor=inner)
        assert nested["parent_run_id"] == job.run_id
        assert nested["subagentes"][0]["status"] == "completed"
        return {"resultado": "filho pronto"}

    async def scenario():
        result = await subs.delegar_subagentes(make_ctx(), {"objetivos": [
            {"objetivo": "filho", "grupos": ["mastermaq", "subagentes"]}]},
            executor=outer)
        assert result["subagentes"][0]["status"] == "completed"
        orchestrator = orch.Orchestrator(sub_env)
        children = await orchestrator.list_children(result["parent_run_id"])
        grandchildren = await orchestrator.list_children(children[0]["id"])
        assert len(grandchildren) == 1
        assert grandchildren[0]["metadata"]["depth"] == 2
    run(scenario())
