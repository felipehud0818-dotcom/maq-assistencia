"""Avisos da MI destacados e fixados no topo do chat.

Contrato: todo aviso espontâneo (proatividade Telecontrol/roteiro,
WhatsApp Web, agendamentos) entra no bloco fixado por usuário com
contador de novos e ações recomendadas; dispensar/concluir tira do
bloco, marcar como lido persiste, recolhido é lembrado por usuário e
avisos antigos (alerta de proatividade ou mensagem da conversa
"Avisos da MI") aparecem como legado sem duplicar.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("JWT_SECRET", "test-secret-mi")

import mi_notifications  # noqa: E402
import mi_notices  # noqa: E402
from test_mi_memory_proactivity_push import FakeDB, _run  # noqa: E402

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
ACTIONS = [{"id": "reagendar", "label": "Reagendar no próximo roteiro",
            "kind": "chat_prompt",
            "payload": {"prompt": "Reagende a OS 2001"}}]


def test_notify_user_registra_aviso_fixado_e_dispensar_persiste():
    async def scenario():
        mongo = FakeDB()
        result = await mi_notifications.notify_user(
            mongo, "Felipe@X", title="MI: ordem não atendida no roteiro",
            body="OS 2001 ficou pendente; cliente ausente.",
            chat_content="**MI — aviso proativo**\n\n**Ordem não atendida**"
                         "\n\nOS 2001 pendente."
                         "\n\n**Recomendação:** reagendar.",
            suggested_actions=ACTIONS, alert_id="alert-1",
            severity="alta", tag="mi-route_unattended")
        assert result["notice_id"]
        # Idempotente por alerta: repetir não duplica o fixado.
        again = await mi_notices.record_notice(
            mongo, "felipe@x", title="dup", alert_id="alert-1")
        assert again["id"] == result["notice_id"]

        listing = await mi_notices.list_notices(mongo, "felipe@x")
        assert listing["total"] == 1
        assert listing["unread_count"] == 1
        notice = listing["notices"][0]
        assert notice["severity"] == "alta"
        assert notice["suggested_actions"] == ACTIONS
        assert "Recomendação" in notice["content"]
        # Isolamento por usuário.
        assert (await mi_notices.list_notices(
            mongo, "outro@x"))["total"] == 0
        assert await mi_notices.set_notice_status(
            mongo, "outro@x", notice["id"], "dismissed") is None

        # Marcar como lido zera o contador mas mantém fixado.
        await mi_notices.set_notice_status(
            mongo, "felipe@x", notice["id"], "read")
        listing = await mi_notices.list_notices(mongo, "felipe@x")
        assert listing["total"] == 1 and listing["unread_count"] == 0
        assert listing["notices"][0]["status"] == "read"

        # Dispensar tira do bloco e sobrevive a recarregar (nova leitura).
        await mi_notices.set_notice_status(
            mongo, "felipe@x", notice["id"], "dismissed")
        listing = await mi_notices.list_notices(mongo, "felipe@x")
        assert listing["total"] == 0
    _run(scenario())


def test_legado_alerta_e_mensagem_whatsapp_sem_duplicar():
    async def scenario():
        mongo = FakeDB({
            "mi_proactivity_alerts": [{
                "id": "alert-old", "recipient": "felipe@x",
                "type": "telecontrol_update", "severity": "media",
                "title": "Atualizações Telecontrol Hisense",
                "body": "2 OSs mudaram de status.",
                "recommendation": "Conferir as OSs.",
                "suggested_actions": ACTIONS, "status": "new",
                "created_at": (NOW - timedelta(hours=2)).isoformat(),
            }, {
                "id": "alert-done", "recipient": "felipe@x",
                "title": "Já resolvido", "body": "x", "status": "dismissed",
                "created_at": (NOW - timedelta(hours=3)).isoformat(),
            }],
            "mi_conversations": [{
                "id": "conv-avisos", "user_email": "felipe@x",
                "kind": "proactive", "title": "Avisos da MI",
                "created_at": NOW, "updated_at": NOW,
            }],
            "mi_messages": [{
                "id": "msg-wa", "conversation_id": "conv-avisos",
                "role": "assistant",
                "content": "**MI: novo contato no WhatsApp**\n\n"
                           "Cliente pediu cadastro de OS.",
                "suggested_actions": [], "proactive_alert_id": None,
                "created_at": NOW - timedelta(hours=1),
            }, {
                "id": "msg-alert", "conversation_id": "conv-avisos",
                "role": "assistant", "content": "aviso do alerta",
                "suggested_actions": [],
                "proactive_alert_id": "alert-old",
                "created_at": NOW - timedelta(hours=2),
            }, {
                "id": "msg-velha", "conversation_id": "conv-avisos",
                "role": "assistant", "content": "aviso antigo demais",
                "suggested_actions": [], "proactive_alert_id": None,
                "created_at": NOW - timedelta(days=30),
            }],
        })
        listing = await mi_notices.list_notices(
            mongo, "felipe@x", now=NOW)
        ids = [n["id"] for n in listing["notices"]]
        # Novo no topo; alerta dispensado e mensagem velha fora; a
        # mensagem do alerta não duplica o alerta legado.
        assert ids == ["msg:msg-wa", "alert-old"]
        assert listing["unread_count"] == 2

        # Lido no legado WhatsApp materializa e persiste.
        await mi_notices.set_notice_status(
            mongo, "felipe@x", "msg:msg-wa", "read")
        listing = await mi_notices.list_notices(
            mongo, "felipe@x", now=NOW)
        by_id = {n["id"]: n for n in listing["notices"]}
        assert listing["unread_count"] == 1
        assert by_id["alert-old"]["unread"] is True
        read_rows = [n for n in listing["notices"]
                     if n["status"] == "read"]
        assert len(read_rows) == 1
        assert "WhatsApp" in read_rows[0]["content"]

        # Concluir o alerta legado tira do bloco.
        await mi_notices.set_notice_status(
            mongo, "felipe@x", "alert-old", "done")
        listing = await mi_notices.list_notices(
            mongo, "felipe@x", now=NOW)
        assert [n["status"] for n in listing["notices"]] == ["read"]
        alert = await mongo["mi_proactivity_alerts"].find_one(
            {"id": "alert-old"})
        assert alert["status"] == "done"
    _run(scenario())


def test_recolhido_lembrado_por_usuario_e_marcar_todos_lidos():
    async def scenario():
        mongo = FakeDB()
        for i in range(2):
            await mi_notifications.notify_user(
                mongo, "felipe@x", title=f"MI: aviso {i}",
                body="corpo", tag="mi-whatsapp")
        listing = await mi_notices.list_notices(mongo, "felipe@x")
        assert listing["unread_count"] == 2
        assert listing["collapsed"] is False

        await mi_notices.set_collapsed(mongo, "felipe@x", True)
        listing = await mi_notices.list_notices(mongo, "felipe@x")
        assert listing["collapsed"] is True
        assert (await mi_notices.list_notices(
            mongo, "outro@x"))["collapsed"] is False

        result = await mi_notices.mark_all_read(mongo, "felipe@x")
        assert result["marked_read"] == 2
        assert result["unread_count"] == 0
        assert result["total"] == 2  # lidos continuam fixados
    _run(scenario())


def test_api_avisos_fixados():
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    mongo = FakeDB()
    _run(mi_notifications.notify_user(
        mongo, "felipe@x", title="MI: Telecontrol HQ atualizado",
        body="OS 3001 aguardando peças.", severity="media",
        suggested_actions=ACTIONS, tag="mi-telecontrol"))
    router = APIRouter(prefix="/api")
    current = {"email": "felipe@x", "role": "admin"}
    mi_notices.setup_mi_notice_routes(
        router, mongo, lambda: current)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        data = client.get("/api/mi/notices").json()
        assert data["total"] == 1 and data["unread_count"] == 1
        notice_id = data["notices"][0]["id"]

        data = client.post(
            f"/api/mi/notices/{notice_id}/read").json()
        assert data["unread_count"] == 0 and data["total"] == 1

        data = client.put("/api/mi/notices/prefs",
                          json={"collapsed": True}).json()
        assert data["collapsed"] is True
        assert client.get("/api/mi/notices").json()["collapsed"] is True

        data = client.post(
            f"/api/mi/notices/{notice_id}/dismiss").json()
        assert data["total"] == 0
        assert client.post(
            "/api/mi/notices/inexistente/read").status_code == 404
        # Outro usuário não vê nem mexe nos avisos do Felipe.
        current["email"] = "outro@x"
        assert client.get("/api/mi/notices").json()["total"] == 0
        assert client.post(
            f"/api/mi/notices/{notice_id}/read").status_code == 404
