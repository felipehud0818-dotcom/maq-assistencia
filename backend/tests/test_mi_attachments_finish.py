"""Pedidos do Felipe (19/12/2026): finalizar tarefa pendente sem fechar
o navegador e anexar até 10 arquivos que a MI lê todos."""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_attachments as att
import mi_files
import mi_local_agent as local
from test_mi_orchestrator_hybrid import build_client, run

EMAIL = "admin@mastermaq.example"


def body(items):
    return SimpleNamespace(attachments=items, attachment_name=None,
                           attachment_text=None, attachment_file_id=None,
                           photo_ids=[])


def test_ten_attachments_ok_eleventh_refused():
    items = [{"name": f"a{i}.txt", "text": f"conteudo {i}", "size": 10}
             for i in range(10)]
    assert len(att.normalize_attachments(body(items))) == 10
    try:
        att.normalize_attachments(body(items + [
            {"name": "a11.txt", "text": "x", "size": 1}]))
        raise AssertionError("11 arquivos deveriam ser recusados")
    except ValueError as exc:
        assert "10 arquivos" in str(exc)


def test_reads_all_formats_identified_by_name():
    xlsx = mi_files.create_file(
        "xlsx", title="OSs", headers=["OS", "Cliente"],
        rows=[["123", "Maria"], ["124", "Joao"]])
    docx = mi_files.create_file(
        "docx", title="Relatorio", content="Texto do relatorio",
        rows=[["a", "b"]])
    samples = {
        "notas.txt": b"nota importante",
        "dados.csv": "os;cliente\n123;Maria".encode(),
        "config.json": b'{"chave": "valor"}',
        "resumo.md": b"# Titulo\nconteudo md",
        "planilha.xlsx": xlsx,
        "relatorio.docx": docx,
    }
    items = []
    for name, data in samples.items():
        text = att.extract_text(data, name)
        assert text.strip(), name
        items.append({"name": name, "kind": "document", "size": len(data),
                      "text": text})
    items.append({"name": "foto.jpg", "kind": "image", "size": 10,
                  "photo_id": "p1"})
    ctx = att.build_context(att.normalize_attachments(body(items)))
    for name in list(samples) + ["foto.jpg"]:
        assert name in ctx
    assert "Maria" in ctx and "valor" in ctx
    assert "compare" in ctx


def test_invalid_file_does_not_drop_others_and_is_named():
    items = [
        {"name": "bom.txt", "text": "conteudo bom", "size": 12},
        {"name": "ruim.exe", "size": 12,
         "error": "Formato não suportado: ruim.exe."},
        {"name": "vazio.pdf", "size": 12, "text": ""},
    ]
    normalized = att.normalize_attachments(body(items))
    ctx = att.build_context(normalized)
    assert "conteudo bom" in ctx
    assert "ruim.exe" in ctx and "Formato não suportado" in ctx
    assert "vazio.pdf" in ctx and "Não consegui ler" in ctx


def test_unsupported_and_oversize_specific_errors():
    assert "não suportado" in att.describe_upload("x.exe", 10)["error"]
    assert "limite" in att.describe_upload(
        "x.pdf", att.MAX_FILE_BYTES + 1)["error"]
    try:
        att.extract_text(b"%PDF-lixo", "scan.pdf")
        raise AssertionError("pdf sem texto deveria falhar")
    except ValueError as exc:
        assert "scan.pdf" in str(exc) or "PDF" in str(exc)


def test_manual_blocked_per_file_others_continue():
    items = [
        {"name": "manual-tecnico.txt", "size": 10,
         "text": "Manual tecnico confidencial passo a passo"},
        {"name": "os.txt", "size": 10, "text": "OS 123 aberta"},
    ]
    ctx = att.build_context(att.normalize_attachments(body(items)))
    assert "confidencial" in ctx
    assert "passo a passo" not in ctx
    assert "OS 123 aberta" in ctx


def test_frontend_multi_attach_and_finish_buttons():
    path = os.path.join(os.path.dirname(__file__), "..", "..",
                        "frontend", "src", "pages", "MiPage.js")
    src = open(path, encoding="utf-8").read()
    assert "MAX_ATTACHMENTS = 10" in src
    assert "mi-attachments-counter" in src
    assert "onDrop" in src and "onPaste" in src
    assert ".xlsx" in src and ".json" in src
    assert "attachments: atts" in src
    assert "Finalizar tarefa" in src
    assert "/finish" in src
    assert "mi-pending-finish-btn" in src


def test_finish_pending_task_keeps_browser_and_frees_queue(monkeypatch):
    client, mongo, headers = build_client(monkeypatch, [])
    task_id = run(local.queue_task(
        mongo, {"email": EMAIL}, "Relatório Hisense",
        ["telecontrol.example"]))
    doc = mongo["mi_edge_tasks"].docs[0]
    doc.update({"status": "paused", "resumable": True,
                "pending_safety_checks": [{"code": "x"}]})
    checkpoint_before = dict(doc["checkpoint"])
    device = mongo["mi_local_devices"].docs[0]
    device["browser_session"] = {"open": True,
                                 "url": "https://telecontrol.example/os"}

    res = client.post(f"/api/mi-local-agent/tasks/{task_id}/finish",
                      json={})
    assert res.status_code == 200, res.text
    assert res.json()["browser_kept_open"] is True
    assert doc["status"] == "cancelled"
    assert doc["resumable"] is False and doc["resume_requested"] is False
    assert doc["pending_safety_checks"] == []
    assert doc["checkpoint"] == checkpoint_before  # histórico preservado
    assert "browser_closed_at" not in doc
    assert device["browser_session"]["open"] is True

    # Idempotente e some das pendentes.
    again = client.post(f"/api/mi-local-agent/tasks/{task_id}/finish",
                        json={})
    assert again.status_code == 200
    status = client.get("/api/mi-local-agent/status").json()
    assert status["resumable_tasks"] == []

    # Fila livre: tarefa nova é reivindicada normalmente.
    new_id = run(local.queue_task(
        mongo, {"email": EMAIL}, "Nova tarefa", ["telecontrol.example"]))
    nxt = client.get("/api/mi-local-agent/next", headers=headers).json()
    assert nxt["task"]["id"] == new_id
