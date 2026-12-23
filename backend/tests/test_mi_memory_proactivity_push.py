"""Fatia 1: memória persistente, entendimento, proatividade e push.

Regressão central: a MI negava memória e não listava regras/observações
porque (1) o fast-path não injetava memória nenhuma e a pergunta caía
nele, (2) no caminho completo só entravam até 3 fatos por coincidência
de palavras e o prompt nunca afirmava a memória.
"""
import asyncio
import base64
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET", "test-secret-mi")

import mi_fast_path  # noqa: E402
import mi_intent  # noqa: E402
import mi_memory  # noqa: E402
import mi_notifications  # noqa: E402
import mi_proactivity  # noqa: E402


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


# ---------------------------------------------------------------------------
# Fakes mínimos de Mongo/Supabase (find/sort/limit/skip/to_list etc.)
# ---------------------------------------------------------------------------

def _matches(doc, query):
    for key, cond in (query or {}).items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
        elif isinstance(cond, dict):
            value = doc.get(key)
            for op, target in cond.items():
                if op == "$in" and value not in target:
                    return False
                if op == "$gte" and not (value is not None
                                         and str(value) >= str(target)):
                    return False
                if op == "$lt" and not (value is not None
                                        and str(value) < str(target)):
                    return False
                if op == "$gt" and not (value is not None
                                        and str(value) > str(target)):
                    return False
                if op == "$ne" and value == target:
                    return False
                if op == "$exists" and (key in doc) != bool(target):
                    return False
        elif doc.get(key) != cond:
            return False
    return True


class _Cursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def sort(self, key, direction=1):
        if isinstance(key, list):
            key, direction = key[0]
        self.docs.sort(key=lambda d: str(d.get(key) or ""),
                       reverse=direction < 0)
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def skip(self, n):
        self.docs = self.docs[n:]
        return self

    async def to_list(self, n=None):
        return [dict(d) for d in self.docs[:n]]

    def __aiter__(self):
        self._iter = iter([dict(d) for d in self.docs])
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class _Result:
    def __init__(self, modified=0, deleted=0):
        self.modified_count = modified
        self.deleted_count = deleted


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]

    def find(self, query=None, projection=None):
        return _Cursor([d for d in self.docs if _matches(d, query)])

    async def find_one(self, query=None, projection=None, sort=None):
        rows = [d for d in self.docs if _matches(d, query)]
        if sort:
            key, direction = sort[0]
            rows.sort(key=lambda d: str(d.get(key) or ""),
                      reverse=direction < 0)
        return dict(rows[0]) if rows else None

    async def insert_one(self, doc):
        self.docs.append(dict(doc))
        return _Result(modified=1)

    async def insert_many(self, docs):
        self.docs += [dict(d) for d in docs]
        return _Result(modified=len(docs))

    async def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if _matches(doc, query):
                for key, value in (update.get("$set") or {}).items():
                    if "." not in key:
                        doc[key] = value
                for key, value in (update.get("$push") or {}).items():
                    doc.setdefault(key, []).append(
                        value.get("$each", [value])[0]
                        if isinstance(value, dict) else value)
                return _Result(modified=1)
        if upsert:
            doc = {k: v for k, v in (query or {}).items()
                   if not isinstance(v, dict)}
            doc.update(update.get("$set") or {})
            self.docs.append(doc)
            return _Result(modified=1)
        return _Result()

    async def delete_one(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _matches(d, query)]
        return _Result(deleted=before - len(self.docs))

    async def delete_many(self, query):
        return await self.delete_one(query)

    async def count_documents(self, query=None):
        return len([d for d in self.docs if _matches(d, query)])


class FakeDB:
    def __init__(self, collections=None):
        self._cols = {}
        for name, docs in (collections or {}).items():
            self._cols[name] = FakeCollection(docs)

    def __getitem__(self, name):
        return self._cols.setdefault(name, FakeCollection())

    def __getattr__(self, name):
        return self[name]


# ---------------------------------------------------------------------------
# Memória: relevância, orçamento, listar, aprendizado
# ---------------------------------------------------------------------------

def _service():
    return mi_memory.MemoryService(mi_memory.InMemoryMemoryStore())


def test_regras_e_preferencias_sempre_entram_no_contexto():
    async def scenario():
        svc = _service()
        await svc.remember(user_email="a@x", kind="regra",
                           fact="Sempre confira o roteiro antes de "
                                "confirmar visita")
        await svc.remember(user_email="a@x", kind="preferencia",
                           fact="Prefiro respostas curtas e diretas")
        await svc.remember(user_email="a@x", kind="fato",
                           fact="A loja fecha aos domingos")
        rows = await svc.relevant("a@x", "bom dia, tudo bem?")
        facts = [r["fact"] for r in rows]
        assert any("roteiro" in f for f in facts)
        assert any("curtas" in f for f in facts)
        block = mi_memory.render_memory_block(rows)
        assert "Memória persistente" in block and "Regras:" in block
    _run(scenario())


def test_orcamento_de_memoria_respeitado():
    async def scenario():
        svc = _service()
        for i in range(30):
            await svc.remember(user_email="a@x", kind="regra",
                               fact=f"Regra numero {i} " + "x" * 120)
        rows = await svc.relevant("a@x", "regra", budget_chars=600,
                                  limit=24)
        assert sum(len(r["fact"]) for r in rows) <= 700
        assert len(mi_memory.render_memory_block(rows, 600)) <= 900
    _run(scenario())


def test_listar_regras_e_observacoes_dos_usuarios():
    async def scenario():
        svc = _service()
        await svc.remember(user_email="felipe@x", kind="regra",
                           fact="Nunca prometa prazo sem conferir a peça")
        await svc.remember(user_email="outro@x", kind="observacao",
                           fact="Cliente do bairro X só atende de manhã")
        # Admin lista tudo, inclusive o que outro usuário passou.
        rows = await svc.list_visible("felipe@x", include_all=True)
        listing = mi_memory.format_memory_listing(rows)
        assert "Nunca prometa prazo" in listing
        assert "só atende de manhã" in listing
        assert "**Regras**" in listing and "**Observações**" in listing
        # Usuário comum vê empresa (regra/observação) e as suas.
        rows_b = await svc.list_visible("terceiro@x")
        assert len(rows_b) == 2
    _run(scenario())


def test_memoria_vazia_nao_nega_memoria():
    listing = mi_memory.format_memory_listing([])
    assert "Tenho memória persistente" in listing
    assert "ainda está vazia" in listing
    assert "NUNCA diga" in mi_memory.MEMORY_AFFIRMATION


def test_aprendizado_automatico_sem_pedir_duas_vezes():
    casos = [
        ("anota aí: sempre confira o estoque antes de prometer peça",
         "regra"),
        ("Não faça mais isso de enviar WhatsApp sem me mostrar o texto",
         "correcao"),
        ("prefiro receber o resumo do dia em lista curta", "preferencia"),
        ("observação: a Hisense demora a responder de sexta",
         "observacao"),
        ("a partir de agora, priorize OSs de garantia no roteiro",
         "regra"),
    ]
    for text, kind in casos:
        learned = mi_memory.detect_learning(text)
        assert learned and learned["kind"] == kind, text
        assert learned["standalone"]
    # Pergunta/listagem não vira memória; segredo nunca.
    assert mi_memory.detect_learning(
        "lista as regras e observações que os usuários passaram") is None
    assert mi_memory.detect_learning(
        "anota aí: a senha do portal é abc123") is None
    assert mi_memory.detect_learning("bom dia, tudo bem?") is None


def test_aprendizado_dedupe_e_edicao_dono_admin():
    async def scenario():
        svc = _service()
        doc = await svc.remember(user_email="a@x", kind="regra",
                                 fact="Sempre ligue antes de sair")
        again = await svc.remember(user_email="a@x", kind="regra",
                                   fact="Sempre ligue antes de sair")
        assert again["deduplicated"] and again["id"] == doc["id"]
        # Outro usuário não edita/apaga; admin sim.
        assert await svc.update(doc["id"], "b@x", fact="x" * 20) is None
        assert not await svc.forget(doc["id"], "b@x")
        edited = await svc.update(doc["id"], "admin@x",
                                  fact="Sempre ligue 30 min antes",
                                  is_admin=True)
        assert edited["fact"].endswith("30 min antes")
        assert await svc.forget(doc["id"], "admin@x", is_admin=True)
    _run(scenario())


def test_fast_path_injeta_memoria_e_nao_pega_pergunta_de_memoria():
    block = mi_memory.render_memory_block([{
        "id": "abc12345", "kind": "regra", "scope": "company",
        "fact": "Responda sempre de forma curta",
        "user_email": "a@x", "created_at": "2026-12-01"}])
    instructions = mi_fast_path.build_fast_instructions(block)
    assert "Responda sempre de forma curta" in instructions
    assert "TEM memória permanente" in instructions
    assert mi_fast_path.is_fast_path_message("bom dia, tudo bem?")
    assert not mi_fast_path.is_fast_path_message(
        "lista as regras e observações que os usuários passaram")
    assert not mi_fast_path.is_fast_path_message("você tem memória?")
    assert not mi_fast_path.is_fast_path_message(
        "anota aí: sempre confira o roteiro")


def test_intencao_e_reasoning_por_complexidade():
    greeting = mi_intent.classify("bom dia!")
    assert greeting["intent"] == "saudacao"
    assert greeting["reasoning_effort"] == "minimal"
    listing = mi_intent.classify(
        "lista as regras e observações que os usuários passaram")
    assert listing["intent"] == "memoria_listar"
    data = mi_intent.classify("quantas OSs Hisense estão pendentes hoje?")
    assert data["intent"] == "consulta_dados"
    assert data["reasoning_effort"] == "medium"
    complex_task = mi_intent.classify(
        "Faça um levantamento completo: confira as OSs pendentes, o "
        "estoque de peças e o financeiro da semana; compare com os "
        "roteiros dos técnicos e também verifique o WhatsApp dos "
        "clientes aguardando retorno, além disso monte a recomendação "
        "final para a equipe inteira amanhã cedo?")
    assert complex_task["complexity"] == 3
    assert complex_task["reasoning_effort"] == "high"
    assert "subagentes" in complex_task["groups"]
    vague = mi_intent.classify("faz isso aí")
    assert vague["ambiguous"] and vague["clarification"]
    with_context = mi_intent.classify(
        "faz isso aí", ["crie um roteiro com as OSs de Sabará"])
    assert not with_context["ambiguous"]


# ---------------------------------------------------------------------------
# Integração no chat (mi_module): fast-path e caminho completo com memória
# ---------------------------------------------------------------------------

def _chat_setup(monkeypatch, memories):
    import mi_module
    mongo = FakeDB({"mi_memories": memories})
    db = FakeDB({"service_orders": [], "routes": [],
                 "whatsapp_messages": []})
    mi_module._index_state["last_check"] = 9999999999
    mi_module._os_cache.update(ts=9999999999, docs=[], blobs=[],
                               stats="Total de OSs: 0")
    mi_module._routes_cache.update(ts=9999999999, docs=[])
    captured = {}

    async def fake_model(messages, instructions, **kwargs):
        captured["messages"] = messages
        captured["instructions"] = instructions
        captured["kwargs"] = kwargs
        return {"message": "Resposta da MI.", "usage": {},
                "function_calls": [], "status": "completed",
                "response_id": "r1"}

    monkeypatch.setattr(mi_module, "_model_response", fake_model)
    from fastapi import APIRouter
    router = APIRouter(prefix="/api")

    async def require_admin():
        return {"email": "felipe@x", "role": "admin"}

    mi_module.setup_mi_routes(router, db, mongo, require_admin)
    return mi_module, router, mongo, captured


def _post_chat(router, message):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.post("/api/mi/chat",
                               json={"message": message})
    assert response.status_code == 200, response.text
    return response.json()


_MEMORY_DOCS = [
    {"id": "m1", "user_email": "felipe@x", "scope": "company",
     "kind": "regra", "fact": "Sempre responda de forma curta e direta",
     "created_at": "2026-12-01T10:00:00+00:00"},
    {"id": "m2", "user_email": "outro@x", "scope": "company",
     "kind": "observacao",
     "fact": "A Hisense responde mais rápido pela manhã",
     "created_at": "2026-12-02T10:00:00+00:00"},
]


def test_chat_fast_path_recebe_memoria(monkeypatch):
    _mod, router, _mongo, captured = _chat_setup(
        monkeypatch, list(_MEMORY_DOCS))
    result = _post_chat(router, "bom dia, tudo bem?")
    assert result["message"]["content"] == "Resposta da MI."
    assert "Sempre responda de forma curta" in captured["instructions"]
    assert "TEM memória permanente" in captured["instructions"]


def test_chat_completo_recebe_memoria_e_reasoning(monkeypatch):
    _mod, router, _mongo, captured = _chat_setup(
        monkeypatch, list(_MEMORY_DOCS))
    _post_chat(router, "quantas OSs Hisense estão pendentes?")
    prompt = captured["messages"][0]["content"]
    assert "Memória persistente da MI" in prompt
    assert "Sempre responda de forma curta" in prompt
    assert "TEM memória permanente" in captured["instructions"]
    assert captured["kwargs"]["reasoning_effort"] == "medium"


def test_chat_lista_regras_de_verdade_sem_modelo(monkeypatch):
    _mod, router, _mongo, captured = _chat_setup(
        monkeypatch, list(_MEMORY_DOCS))
    result = _post_chat(
        router, "lista as regras e observações que os usuários passaram")
    content = result["message"]["content"]
    assert "Sempre responda de forma curta" in content
    assert "Hisense responde mais rápido" in content
    assert "instructions" not in captured  # determinístico, sem modelo


def test_chat_aprende_e_confirma_curto(monkeypatch):
    _mod, router, mongo, captured = _chat_setup(monkeypatch, [])
    result = _post_chat(
        router, "anota aí: sempre confira o roteiro antes de confirmar")
    content = result["message"]["content"]
    assert content.startswith("Regra guardada")
    assert result["message"]["actions"][0]["type"] == "remember"
    saved = mongo["mi_memories"].docs
    assert len(saved) == 1 and saved[0]["kind"] == "regra"
    assert saved[0]["scope"] == "company"
    assert "instructions" not in captured


def test_api_memoria_crud_e_push_status(monkeypatch):
    _mod, router, _mongo, _captured = _chat_setup(
        monkeypatch, list(_MEMORY_DOCS))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        rows = client.get("/api/mi/memories").json()
        assert len(rows) == 2
        summary = client.get("/api/mi/memories/summary").json()
        assert summary["by_kind"]["regra"] == 1
        created = client.post("/api/mi/memories", json={
            "fact": "Prefiro relatório às 8h", "kind": "preferencia"})
        assert created.status_code == 200, created.text
        mid = created.json()["id"]
        edited = client.put(f"/api/mi/memories/{mid}", json={
            "fact": "Prefiro relatório às 7h30"})
        assert edited.json()["fact"].endswith("7h30")
        assert client.delete(f"/api/mi/memories/{mid}").json()["ok"]
        status = client.get("/api/mi-notifications/status").json()
        assert "configured" in status and status["chat_fallback"] is True
        pro = client.get("/api/mi/proactivity/status").json()
        assert pro["config"]["start_hour"] == 8
        assert pro["config"]["end_hour"] == 19
        assert pro["config"]["timezone"] == "America/Sao_Paulo"


# ---------------------------------------------------------------------------
# Proatividade: janela, dedupe, agrupamento, roteiro não atendido
# ---------------------------------------------------------------------------

def _proactivity_fixture(now):
    orders = [
        {"os_number": "1001", "customer_name": "Maria",
         "source": "telecontrol_hisense", "status": "Pendente",
         "created_at": (now - timedelta(minutes=20)).isoformat(),
         "updated_at": (now - timedelta(minutes=20)).isoformat(),
         "observations": ""},
        {"os_number": "1002", "customer_name": "João",
         "source": "telecontrol_hq", "status": "Aguardando Peças",
         "created_at": (now - timedelta(days=3)).isoformat(),
         "updated_at": (now - timedelta(minutes=10)).isoformat(),
         "observations": ""},
        {"os_number": "2001", "customer_name": "Ana",
         "source": "local", "status": "Pendente",
         "created_at": (now - timedelta(days=2)).isoformat(),
         "updated_at": (now - timedelta(days=2)).isoformat(),
         "observations": "Cliente pediu retorno depois das 14h"},
    ]
    yesterday = (now - timedelta(days=1)).date().isoformat()
    routes = [{
        "id": "r1", "name": "Roteiro seg", "date": yesterday,
        "technician": "Carlos", "status": "Concluído",
        "orders": [
            {"os_number": "2001", "stop_status": "pending",
             "observations": "Cliente ausente, reagendar"},
            {"os_number": "2002", "stop_status": "completed",
             "conclusion": "Atendido"},
        ]}]
    mongo = FakeDB({"users": [
        {"email": "admin@x", "role": "admin", "name": "Felipe",
         "active": True},
        {"email": "carlos@x", "role": "technician", "name": "Carlos",
         "active": True}]})
    db = FakeDB({"service_orders": orders, "routes": routes})
    return db, mongo


def test_proatividade_dentro_da_janela_com_dedupe_e_acoes():
    # 2026-12-22 13:00 UTC = 10:00 America/Sao_Paulo (dentro de 8-19h)
    now = datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc)
    db, mongo = _proactivity_fixture(now)
    push_calls = []

    async def fake_sender(subscription, payload, config):
        push_calls.append(payload)
        return 201

    push = mi_notifications.PushService(
        mi_notifications.InMemoryPushStore(), sender=fake_sender, env={})
    service = mi_proactivity.ProactivityService(
        db, mongo, alert_store=mi_proactivity.InMemoryAlertStore(),
        push_service=push, env={})
    summary = _run(service.run_once(now=now))
    assert summary["skipped"] is None
    assert summary["alerts"] >= 3  # Hisense, HQ, roteiro não atendido
    assert summary["delivered"] >= 3
    # Avisos no chat com ações sugeridas estruturadas.
    messages = mongo["mi_messages"].docs
    assert messages and all(m["suggested_actions"] for m in messages)
    kinds = {a["kind"] for m in messages for a in m["suggested_actions"]}
    assert "chat_prompt" in kinds
    contents = "\n".join(m["content"] for m in messages)
    assert "Nova OS 1001" in contents
    assert "Cliente ausente, reagendar" in contents  # observação lida
    assert "Recomendação:" in contents
    # Técnico responsável também recebe o aviso do roteiro.
    recipients = {a["recipient"]
                  for a in service.alerts.items.values()}
    assert "admin@x" in recipients and "carlos@x" in recipients
    # Segundo ciclo: dedupe — nada de novo entregue.
    again = _run(service.run_once(now=now + timedelta(minutes=30)))
    assert again["delivered"] == 0 and again["deduped"] >= 1


def test_proatividade_fora_da_janela_nao_avisa():
    # 2026-12-22 02:00 UTC = 23:00 do dia anterior em São Paulo.
    now = datetime(2026, 12, 22, 2, 0, tzinfo=timezone.utc)
    db, mongo = _proactivity_fixture(now)
    service = mi_proactivity.ProactivityService(
        db, mongo, alert_store=mi_proactivity.InMemoryAlertStore(),
        env={})
    summary = _run(service.run_once(now=now))
    assert summary["skipped"] == "fora_da_janela"
    assert summary["delivered"] == 0
    assert mongo["mi_messages"].docs == []
    config = mi_proactivity.default_config({})
    assert mi_proactivity.in_window(
        config, datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc))
    assert not mi_proactivity.in_window(
        config, datetime(2026, 12, 22, 22, 30, tzinfo=timezone.utc))


def test_proatividade_sync_parado_sugere_navegador_em_etapas():
    now = datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc)
    orders = [{"os_number": "1", "source": "telecontrol_hq",
               "status": "Pendente",
               "created_at": (now - timedelta(days=2)).isoformat(),
               "updated_at": (now - timedelta(hours=10)).isoformat()}]
    alert = mi_proactivity.detect_stale_sync(orders, now, 6)
    assert alert and alert["type"] == "telecontrol_stale_sync"
    actions = {a["id"]: a for a in alert["suggested_actions"]}
    assert actions["sincronizar"]["payload"]["action"]["type"] \
        == "sync_orders"
    browser = actions["conferir_navegador"]["payload"]["action"]
    assert browser["type"] == "browser_task"
    assert "em etapas" in browser["task"]
    assert "somente" in browser["task"]


# ---------------------------------------------------------------------------
# Push: subscribe, envio fake, limpeza, status sem VAPID, cripto real
# ---------------------------------------------------------------------------

def _subscription(endpoint="https://push.example.com/abc"):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    encode = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return key, {"endpoint": endpoint,
                 "keys": {"p256dh": encode(public),
                          "auth": encode(os.urandom(16))}}


def _vapid_env():
    keys = mi_notifications.generate_vapid_keys()
    return {"MI_VAPID_PUBLIC_KEY": keys["public_key"],
            "MI_VAPID_PRIVATE_KEY": keys["private_key"],
            "MI_VAPID_SUBJECT": "mailto:mi@mastermaq.example"}


def test_push_status_sem_vapid_degrada_com_clareza():
    status = mi_notifications.vapid_config({})
    assert status["configured"] is False
    assert status["public_key"] is None
    assert status["chat_fallback"] is True
    assert any("MI_VAPID_PUBLIC_KEY" in p for p in status["problems"])
    ok = mi_notifications.vapid_config(_vapid_env())
    assert ok["configured"] is True and ok["public_key"]


def test_push_subscribe_envio_fake_e_limpeza_de_mortas():
    async def scenario():
        env = _vapid_env()
        store = mi_notifications.InMemoryPushStore()
        sent = []

        async def sender(subscription, payload, config):
            sent.append((subscription["endpoint"], payload))
            return 410 if subscription["endpoint"].endswith("/morta") \
                else 201

        service = mi_notifications.PushService(
            store, sender=sender, env=env)
        _key, sub = _subscription()
        result = await service.subscribe("a@x", {"subscription": sub})
        assert result["ok"] and result["push_configured"]
        _key2, dead = _subscription("https://push.example.com/morta")
        await service.subscribe("a@x", dead)
        payload = mi_notifications.build_payload(
            title="MI: nova OS", body="OS 1001 chegou", tag="mi-tc",
            actions=[{"id": "ver", "label": "Ver OSs"}])
        outcome = await service.send_to_user("a@x", payload)
        assert outcome["sent"] == 1 and outcome["removed"] == 1
        assert sent[0][1]["title"] == "MI: nova OS"
        assert sent[0][1]["actions"][0]["action"] == "ver"
        assert await store.count_for_user("a@x") == 1
        removed = await service.unsubscribe(
            "a@x", endpoint=sub["endpoint"])
        assert removed["removed"]
        assert await store.count_for_user("a@x") == 0
    _run(scenario())


def test_push_sem_vapid_nao_envia_mas_chat_fallback():
    async def scenario():
        store = mi_notifications.InMemoryPushStore()
        service = mi_notifications.PushService(store, env={})
        _key, sub = _subscription()
        await service.subscribe("a@x", sub)
        outcome = await service.send_to_user(
            "a@x", mi_notifications.build_payload(title="t", body="b"))
        assert outcome["sent"] == 0
        assert outcome["skipped"] == "vapid_nao_configurado"
        assert outcome["chat_fallback"] is True
        mongo = FakeDB()
        delivery = await mi_notifications.notify_user(
            mongo, "a@x", title="Aviso", body="corpo",
            push_service=service)
        assert delivery["chat"]["message_id"]
        assert mongo["mi_messages"].docs[0]["content"].startswith(
            "**Aviso**")
    _run(scenario())


def test_push_cripto_rfc8291_e_vapid_jwt():
    """Round-trip real: cifra como o backend, decifra como o navegador."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    ua_key, sub = _subscription()
    body = mi_notifications.encrypt_payload(sub, b'{"title":"oi"}')
    salt, record_size = body[:16], int.from_bytes(body[16:20], "big")
    id_len = body[20]
    server_public_raw = body[21:21 + id_len]
    ciphertext = body[21 + id_len:]
    assert record_size == 4096 and id_len == 65
    server_public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), server_public_raw)
    shared = ua_key.exchange(ec.ECDH(), server_public)
    decode = lambda v: base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
    ua_public_raw = decode(sub["keys"]["p256dh"])
    ikm = HKDF(algorithm=hashes.SHA256(), length=32,
               salt=decode(sub["keys"]["auth"]),
               info=b"WebPush: info\x00" + ua_public_raw
               + server_public_raw).derive(shared)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt,
               info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt,
                 info=b"Content-Encoding: nonce\x00").derive(ikm)
    plain = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert plain == b'{"title":"oi"}\x02'

    env = _vapid_env()
    header = mi_notifications.vapid_authorization(
        sub["endpoint"], public_key=env["MI_VAPID_PUBLIC_KEY"],
        private_key=env["MI_VAPID_PRIVATE_KEY"],
        subject=env["MI_VAPID_SUBJECT"])
    assert header.startswith("vapid t=")
    assert f"k={env['MI_VAPID_PUBLIC_KEY']}" in header
