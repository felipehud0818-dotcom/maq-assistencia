"""Offline tests: tela do cofre (URL, PATCH/update, status desligado).

Complementa test_mi_subagents_vault.py cobrindo o contrato que a tela
MiPage.js consome: campo URL completo + domínio derivado, atualização
com re-cifra (troca de senha/usuário/domínio) e GET /status sempre 200.
"""
import asyncio
import base64
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_vault as vault


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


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
        return type("R", (), {"modified_count": 0})()


class FakeMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


KEY_B64 = base64.b64encode(bytes(range(32))).decode()
EMAIL = "admin@mastermaq.example"
OTHER = "outro@mastermaq.example"
OLD_PASSWORD = "senha-antiga-de-teste"
NEW_PASSWORD = "senha-nova-de-teste"


@pytest.fixture
def vault_env(monkeypatch):
    monkeypatch.setenv("MI_VAULT_KEY", KEY_B64)
    return FakeMongo()


def _payload(email=EMAIL, **extra):
    return {"email": email, "role": "admin", **extra}


def _client(mongo):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    router = APIRouter(prefix="/api")
    vault.setup_mi_vault_routes(router, mongo, lambda: _payload())
    app.include_router(router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# URL -> domínio
# ---------------------------------------------------------------------------

def test_normalize_login_url_rules():
    url, domain = vault.normalize_login_url(
        "https://www.Portal.Exemplo.com:443/login?next=/os#topo")
    assert url == "https://www.portal.exemplo.com/login?next=/os"
    assert domain == "portal.exemplo.com"
    # Sem esquema assume https e mantém o caminho.
    url, domain = vault.normalize_login_url("portal.exemplo.com/entrar")
    assert (url, domain) == ("https://portal.exemplo.com/entrar",
                             "portal.exemplo.com")
    with pytest.raises(ValueError):
        vault.normalize_login_url("http://portal.exemplo.com/login")
    with pytest.raises(ValueError):
        vault.normalize_login_url("https://user:pass@portal.exemplo.com/")
    with pytest.raises(ValueError):
        vault.normalize_login_url("https://localhost/login")
    with pytest.raises(ValueError):
        vault.normalize_login_url("")


def test_create_with_url_stores_url_and_derived_domain(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), url="https://portal.exemplo.com/login",
            username="felipe", password=OLD_PASSWORD, label="Telecontrol")
        assert created["url"] == "https://portal.exemplo.com/login"
        assert created["domain"] == "portal.exemplo.com"
        assert created["label"] == created["name"] == "Telecontrol"
        assert OLD_PASSWORD not in json.dumps(created)
        assert "envelope" not in created and "password" not in created
        listed = await vault.list_credentials(mongo, _payload())
        assert listed[0]["url"] == "https://portal.exemplo.com/login"
        assert OLD_PASSWORD not in json.dumps(listed)
        # Executor recebe a URL de login junto (para abrir a página).
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="portal.exemplo.com",
            approved_by=EMAIL)
        assert secret["url"] == "https://portal.exemplo.com/login"
        assert secret["password"] == OLD_PASSWORD
    run(scenario())


def test_legacy_domain_only_credential_derives_url(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), domain="portal.exemplo.com",
            username="felipe", password=OLD_PASSWORD)
        assert created["url"] == "https://portal.exemplo.com/"
        # Documento antigo sem campo url: listagem deriva da leitura.
        del mongo[vault.CREDENTIALS_COLLECTION].docs[0]["url"]
        listed = await vault.list_credentials(mongo, _payload())
        assert listed[0]["url"] == "https://portal.exemplo.com/"
    run(scenario())


# ---------------------------------------------------------------------------
# PATCH / update com re-cifra
# ---------------------------------------------------------------------------

def test_update_password_reciphers_and_old_password_dies(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), url="https://portal.exemplo.com/login",
            username="felipe", password=OLD_PASSWORD, label="Portal")
        envelope_before = copy.deepcopy(
            mongo[vault.CREDENTIALS_COLLECTION].docs[0]["envelope"])

        updated = await vault.update_credential(
            mongo, _payload(), created["id"], password=NEW_PASSWORD)
        assert updated["id"] == created["id"]
        assert NEW_PASSWORD not in json.dumps(updated)
        assert OLD_PASSWORD not in json.dumps(updated)
        envelope_after = mongo[vault.CREDENTIALS_COLLECTION].docs[0]["envelope"]
        assert envelope_after != envelope_before  # nonce/ciphertext novos

        secret = await vault.get_for_executor(
            mongo, _payload(), domain="portal.exemplo.com",
            approved_by=EMAIL)
        assert secret["password"] == NEW_PASSWORD
        assert secret["password"] != OLD_PASSWORD
        listed = await vault.list_credentials(mongo, _payload())
        assert NEW_PASSWORD not in json.dumps(listed)
        assert "envelope" not in listed[0]
        audit = mongo[vault.AUDIT_COLLECTION].docs
        assert any(a["event"] == "updated" and "password" in (a["reason"] or "")
                   for a in audit)
        assert NEW_PASSWORD not in json.dumps(audit)
    run(scenario())


def test_update_label_only_keeps_envelope(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), url="https://portal.exemplo.com/login",
            username="felipe", password=OLD_PASSWORD, label="Portal")
        envelope_before = copy.deepcopy(
            mongo[vault.CREDENTIALS_COLLECTION].docs[0]["envelope"])
        updated = await vault.update_credential(
            mongo, _payload(), created["id"], name="Telecontrol")
        assert updated["label"] == updated["name"] == "Telecontrol"
        assert mongo[vault.CREDENTIALS_COLLECTION].docs[0]["envelope"] \
            == envelope_before
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="portal.exemplo.com",
            approved_by=EMAIL)
        assert secret["password"] == OLD_PASSWORD
    run(scenario())


def test_update_username_and_url_domain_reciphers_with_new_aad(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), url="https://portal.exemplo.com/login",
            username="felipe", password=OLD_PASSWORD, label="Portal")
        # Troca usuário + domínio sem informar senha: a atual é mantida,
        # re-cifrada com o AAD do domínio novo.
        updated = await vault.update_credential(
            mongo, _payload(), created["id"], username="felipe.novo",
            url="https://novo.exemplo.com/entrar")
        assert updated["domain"] == "novo.exemplo.com"
        assert updated["url"] == "https://novo.exemplo.com/entrar"
        assert updated["username"] == "felipe.novo"
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="novo.exemplo.com",
            approved_by=EMAIL)
        assert secret["username"] == "felipe.novo"
        assert secret["password"] == OLD_PASSWORD
        # Domínio antigo não casa mais.
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="portal.exemplo.com",
                approved_by=EMAIL)
        # URL http na edição é recusada e não altera nada.
        with pytest.raises(ValueError):
            await vault.update_credential(
                mongo, _payload(), created["id"],
                url="http://novo.exemplo.com/entrar")
    run(scenario())


def test_update_owner_isolation_and_revoked(vault_env):
    mongo = vault_env

    async def scenario():
        created = await vault.create_credential(
            mongo, _payload(), url="https://portal.exemplo.com/login",
            username="felipe", password=OLD_PASSWORD)
        # Outro usuário: None (rota 404), sem vazar existência.
        assert await vault.update_credential(
            mongo, _payload(OTHER), created["id"],
            password=NEW_PASSWORD) is None
        assert await vault.update_credential(
            mongo, _payload(), "inexistente", label="x") is None
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="portal.exemplo.com",
            approved_by=EMAIL)
        assert secret["password"] == OLD_PASSWORD
        # Revogada não é editável.
        assert await vault.revoke_credential(
            mongo, _payload(), created["id"]) is True
        with pytest.raises(ValueError):
            await vault.update_credential(
                mongo, _payload(), created["id"], label="de novo")
    run(scenario())


# ---------------------------------------------------------------------------
# Rotas que a tela consome + status desligado
# ---------------------------------------------------------------------------

def test_vault_routes_url_patch_and_no_secret(vault_env):
    client = _client(vault_env)
    created = client.post("/api/mi-vault/credentials", json={
        "name": "Telecontrol", "url": "https://portal.exemplo.com/login",
        "username": "felipe", "password": OLD_PASSWORD})
    assert created.status_code == 200, created.text
    assert OLD_PASSWORD not in created.text
    cred = created.json()["credential"]
    assert cred["url"] == "https://portal.exemplo.com/login"
    assert cred["domain"] == "portal.exemplo.com"
    assert cred["label"] == "Telecontrol"

    patched = client.patch(f"/api/mi-vault/credentials/{cred['id']}", json={
        "label": "Telecontrol novo", "password": NEW_PASSWORD})
    assert patched.status_code == 200, patched.text
    assert NEW_PASSWORD not in patched.text
    assert patched.json()["credential"]["label"] == "Telecontrol novo"

    listed = client.get("/api/mi-vault/credentials")
    assert listed.status_code == 200
    assert OLD_PASSWORD not in listed.text
    assert NEW_PASSWORD not in listed.text
    assert "envelope" not in listed.text

    assert client.patch("/api/mi-vault/credentials/inexistente",
                        json={"label": "x"}).status_code == 404
    bad = client.post("/api/mi-vault/credentials", json={
        "url": "http://portal.exemplo.com/login",
        "username": "felipe", "password": OLD_PASSWORD})
    assert bad.status_code == 400


def test_status_always_answers_when_disabled(monkeypatch):
    monkeypatch.delenv("MI_VAULT_KEY", raising=False)
    status = vault.vault_status()
    assert status["enabled"] is False
    assert "MI_VAULT_KEY" in status["message"]
    assert "32 bytes" in status["message"]
    assert "backup" in status["message"].lower()

    client = _client(FakeMongo())
    res = client.get("/api/mi-vault/status")
    assert res.status_code == 200, res.text
    assert res.json()["enabled"] is False
    assert "MI_VAULT_KEY" in res.json()["message"]
    # Escrita continua recusada com mensagem clara (sem fallback em claro).
    created = client.post("/api/mi-vault/credentials", json={
        "url": "https://portal.exemplo.com/login",
        "username": "felipe", "password": OLD_PASSWORD})
    assert created.status_code == 503
    assert "MI_VAULT_KEY" in created.json()["detail"]


def test_status_enabled_message_mentions_backup(vault_env):
    status = vault.vault_status()
    assert status["enabled"] is True
    assert "MI_VAULT_KEY" in status["setup"]
    assert "backup" in status["setup"].lower()


# ---------------------------------------------------------------------------
# Várias credenciais no mesmo domínio (Telecontrol HQ x Hisense)
# ---------------------------------------------------------------------------

TELECONTROL_URL = "https://telecontrol.exemplo.com/login"
HQ_USER = "logistica.hq@mastermaq.example"
HISENSE_USER = "logistica.hisense@mastermaq.example"
HQ_PASSWORD = "senha-hq-de-teste"
HISENSE_PASSWORD = "senha-hisense-de-teste"


async def _create_hq_hisense(mongo):
    hq = await vault.create_credential(
        mongo, _payload(), url=TELECONTROL_URL, username=HQ_USER,
        password=HQ_PASSWORD, label="Telecontrol HQ")
    hisense = await vault.create_credential(
        mongo, _payload(), url=TELECONTROL_URL, username=HISENSE_USER,
        password=HISENSE_PASSWORD, label="Telecontrol Hisense")
    return hq, hisense


def test_two_credentials_same_domain_url_coexist(vault_env):
    mongo = vault_env

    async def scenario():
        hq, hisense = await _create_hq_hisense(mongo)
        assert hq["id"] != hisense["id"]
        assert hq["domain"] == hisense["domain"] == "telecontrol.exemplo.com"
        assert hq["url"] == hisense["url"] == TELECONTROL_URL
        listed = await vault.list_credentials(mongo, _payload())
        assert [c["label"] for c in listed] == [
            "Telecontrol Hisense", "Telecontrol HQ"]  # domínio + nome
        assert listed[0]["username_masked"] == vault.mask_username(HISENSE_USER)
        assert listed[1]["username_masked"] == vault.mask_username(HQ_USER)
        assert HQ_PASSWORD not in json.dumps(listed)
        assert HISENSE_PASSWORD not in json.dumps(listed)
    run(scenario())


def test_edit_and_revoke_one_same_domain_keeps_other(vault_env):
    mongo = vault_env

    async def scenario():
        hq, hisense = await _create_hq_hisense(mongo)
        # Editar (nome + senha) a HQ não toca na Hisense.
        await vault.update_credential(
            mongo, _payload(), hq["id"], password=NEW_PASSWORD)
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            approved_by=EMAIL, credential_id=hq["id"])
        assert secret["password"] == NEW_PASSWORD
        assert secret["label"] == "Telecontrol HQ"
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            approved_by=EMAIL, credential_id=hisense["id"])
        assert secret["password"] == HISENSE_PASSWORD
        # Revogar a Hisense não afeta a HQ (que vira a única do domínio).
        assert await vault.revoke_credential(
            mongo, _payload(), hisense["id"]) is True
        with pytest.raises(vault.VaultAccessDenied):
            await vault.get_for_executor(
                mongo, _payload(), domain="telecontrol.exemplo.com",
                approved_by=EMAIL, credential_id=hisense["id"])
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            approved_by=EMAIL)
        assert secret["credential_id"] == hq["id"]
        assert secret["password"] == NEW_PASSWORD
    run(scenario())


def test_select_credential_by_task_text_hisense_and_hq():
    candidates = [
        {"id": "1", "label": "Telecontrol HQ", "username": HQ_USER,
         "domain": "telecontrol.exemplo.com", "status": "active"},
        {"id": "2", "label": "Telecontrol Hisense", "username": HISENSE_USER,
         "domain": "telecontrol.exemplo.com", "status": "active"},
    ]
    sel = vault.select_credential(
        candidates, "relatório das OSs da Hisense no Telecontrol")
    assert sel["status"] == "selected"
    assert sel["credential"]["id"] == "2"
    assert sel["credential"]["label"] == "Telecontrol Hisense"
    assert sel["credential"]["username_masked"] == \
        vault.mask_username(HISENSE_USER)
    assert HISENSE_USER not in json.dumps(sel)  # só mascarado
    # Caixa/acentos normalizados; "H.Q." também casa com HQ.
    assert vault.select_credential(
        candidates, "RELATÓRIO DAS OSs DA HISENSE")["credential"]["id"] == "2"
    assert vault.select_credential(
        candidates, "conta HQ do Telecontrol")["credential"]["id"] == "1"
    assert vault.select_credential(
        candidates, "login da H.Q. no telecontrol")["credential"]["id"] == "1"
    # Termo comum às duas ("Telecontrol") não distingue: ambíguo.
    sel = vault.select_credential(candidates, "relatório das OSs no Telecontrol")
    assert sel["status"] == "ambiguous"
    assert sel["credential"] is None
    assert {o["label"] for o in sel["options"]} == {
        "Telecontrol HQ", "Telecontrol Hisense"}
    assert "Qual devo usar?" in sel["question"]
    assert HQ_USER not in json.dumps(sel)
    # As duas citadas: ambíguo, nunca chuta pela ordem.
    assert vault.select_credential(
        candidates, "OSs da HQ e da Hisense")["status"] == "ambiguous"
    # Sem texto: ambíguo. Uma só: escolhida. Nenhuma/revogadas: none.
    assert vault.select_credential(candidates, "")["status"] == "ambiguous"
    assert vault.select_credential(candidates[:1], "qualquer")["status"] \
        == "selected"
    assert vault.select_credential([], "hisense")["status"] == "none"
    revoked = [dict(c, status="revoked") for c in candidates]
    assert vault.select_credential(revoked, "hisense")["status"] == "none"


def test_select_credential_accented_label_tokens():
    candidates = [
        {"id": "1", "label": "Portal Logística", "username": "a@x.example",
         "domain": "portal.exemplo.com", "status": "active"},
        {"id": "2", "label": "Portal Financeiro", "username": "b@x.example",
         "domain": "portal.exemplo.com", "status": "active"},
    ]
    assert vault.select_credential(
        candidates, "relatorio da logistica")["credential"]["id"] == "1"
    assert vault.select_credential(
        candidates, "contas do financeiro")["credential"]["id"] == "2"


def test_find_credentials_for_domain_selection_and_ambiguity(vault_env):
    mongo = vault_env

    async def scenario():
        hq, hisense = await _create_hq_hisense(mongo)
        sel = await vault.find_credentials_for_domain(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            task_text="relatório das OSs da Hisense no Telecontrol")
        assert sel["status"] == "selected"
        assert sel["credential"]["id"] == hisense["id"]
        assert sel["credential"]["username_masked"] == \
            vault.mask_username(HISENSE_USER)
        assert HISENSE_PASSWORD not in json.dumps(sel)
        sel = await vault.find_credentials_for_domain(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            task_text="relatório das OSs no Telecontrol")
        assert sel["status"] == "ambiguous"
        assert {o["id"] for o in sel["options"]} == {hq["id"], hisense["id"]}
        assert "Telecontrol HQ" in sel["question"]
        assert "Telecontrol Hisense" in sel["question"]
        sel = await vault.find_credentials_for_domain(
            mongo, _payload(), domain="outro.exemplo.com")
        assert sel["status"] == "none" and sel["options"] == []
    run(scenario())


def test_get_for_executor_ambiguous_decrypts_nothing(vault_env):
    mongo = vault_env

    async def scenario():
        hq, hisense = await _create_hq_hisense(mongo)
        # Várias no domínio, sem id nem contexto: ambiguidade, sem chute.
        with pytest.raises(vault.VaultAmbiguousCredential) as excinfo:
            await vault.get_for_executor(
                mongo, _payload(), domain="telecontrol.exemplo.com",
                approved_by=EMAIL)
        exc = excinfo.value
        assert isinstance(exc, vault.VaultAccessDenied)
        assert {o["id"] for o in exc.options} == {hq["id"], hisense["id"]}
        assert HQ_PASSWORD not in str(exc)
        assert HISENSE_PASSWORD not in str(exc)
        assert HQ_USER not in json.dumps(exc.options)
        # Nada foi usado/decifrado: last_used_at segue vazio nas duas.
        listed = await vault.list_credentials(mongo, _payload())
        assert all(c["last_used_at"] is None for c in listed)
        audit = mongo[vault.AUDIT_COLLECTION].docs
        assert any(a["event"] == "access_denied" for a in audit)
        assert HQ_PASSWORD not in json.dumps(audit)
        # Contexto que não distingue também é ambíguo.
        with pytest.raises(vault.VaultAmbiguousCredential):
            await vault.get_for_executor(
                mongo, _payload(), domain="telecontrol.exemplo.com",
                approved_by=EMAIL, task_text="OSs no Telecontrol")
        # Contexto Hisense/HQ seleciona a conta certa.
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            approved_by=EMAIL,
            task_text="relatório das OSs da Hisense no Telecontrol")
        assert secret["credential_id"] == hisense["id"]
        assert secret["username"] == HISENSE_USER
        assert secret["password"] == HISENSE_PASSWORD
        assert secret["label"] == "Telecontrol Hisense"
        assert secret["username_masked"] == vault.mask_username(HISENSE_USER)
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            approved_by=EMAIL, task_text="OSs da HQ")
        assert secret["credential_id"] == hq["id"]
        assert secret["password"] == HQ_PASSWORD
    run(scenario())


def test_get_for_executor_credential_id_only_selected(vault_env):
    mongo = vault_env

    async def scenario():
        hq, hisense = await _create_hq_hisense(mongo)
        other = await vault.create_credential(
            mongo, _payload(), url="https://outro.exemplo.com/login",
            username="x", password=OLD_PASSWORD, label="Outro")
        secret = await vault.get_for_executor(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            approved_by=EMAIL, credential_id=hisense["id"])
        assert secret["credential_id"] == hisense["id"]
        assert secret["password"] == HISENSE_PASSWORD
        # Id de outro domínio, id inexistente e id de outro dono: negado.
        for bad_id, payload in ((other["id"], _payload()),
                                ("inexistente", _payload()),
                                (hq["id"], _payload(OTHER))):
            with pytest.raises(vault.VaultAccessDenied):
                await vault.get_for_executor(
                    mongo, payload, domain="telecontrol.exemplo.com",
                    approved_by=EMAIL, credential_id=bad_id)
        # fill_credential com id preenche só a selecionada; ambíguo nem
        # toca no driver.
        filled = {}

        class Driver:
            async def fill_credential(self, username, password):
                filled["username"] = username
                filled["password"] = password

        assert await vault.fill_credential(
            mongo, _payload(), domain="telecontrol.exemplo.com",
            driver=Driver(), approved_by=EMAIL,
            credential_id=hq["id"]) is True
        assert filled == {"username": HQ_USER, "password": HQ_PASSWORD}
        filled.clear()
        with pytest.raises(vault.VaultAmbiguousCredential):
            await vault.fill_credential(
                mongo, _payload(), domain="telecontrol.exemplo.com",
                driver=Driver(), approved_by=EMAIL)
        assert filled == {}
    run(scenario())


def test_vault_routes_two_same_url_and_approval_metadata(vault_env):
    client = _client(vault_env)
    for label, username, password in (
            ("Telecontrol HQ", HQ_USER, HQ_PASSWORD),
            ("Telecontrol Hisense", HISENSE_USER, HISENSE_PASSWORD)):
        created = client.post("/api/mi-vault/credentials", json={
            "label": label, "url": TELECONTROL_URL,
            "username": username, "password": password})
        assert created.status_code == 200, created.text
        assert password not in created.text
    listed = client.get("/api/mi-vault/credentials")
    assert listed.status_code == 200
    creds = listed.json()["credentials"]
    assert [c["label"] for c in creds] == [
        "Telecontrol Hisense", "Telecontrol HQ"]
    assert all(c["username_masked"] for c in creds)
    assert HQ_PASSWORD not in listed.text
    assert HISENSE_PASSWORD not in listed.text


def test_mipage_vault_ui_multiple_accounts_and_approval_card():
    page = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "..", "frontend", "src", "pages", "MiPage.js")
    with open(page, encoding="utf-8") as fh:
        source = fh.read()
    # Pode cadastrar várias no mesmo site, diferenciando pelo nome.
    assert "Telecontrol HQ ou Telecontrol Hisense" in source
    assert "mi-vault-name-help" in source
    assert "mi-vault-same-domain-hint" in source
    assert "mi-vault-group-" in source  # lista agrupada por domínio
    # Cartão de aprovação mostra nome + usuário mascarado do check.
    assert "Credencial escolhida:" in source
    assert "username_masked" in source
    assert "mi-vault-approval-username-masked-" in source
