"""Edição ampliada de arquivos da MI (pedido do Felipe, 19/12/2026).

Anexo editável pelo nome, operações estruturais por formato, nova
versão com original preservado, encadeamento e manual bloqueado.
"""
import io
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_artifacts
import mi_capabilities as cap
import mi_file_edit as edit
import mi_files
from test_mi_orchestrator_hybrid import FakeMongo, run

EMAIL = "admin@mastermaq.example"


def make_ctx(mongo=None, attachments=None):
    return SimpleNamespace(
        db=None, mongo_db=mongo or FakeMongo(),
        payload={"email": EMAIL}, conversation_id="conv1",
        artifacts=[], attachments=attachments or [], proposed=[])


async def seed(ctx, name, data, source="attachment"):
    service = mi_artifacts.ArtifactService(
        mi_artifacts.MongoArtifactStore(ctx.mongo_db))
    meta = await service.create(
        user_email=EMAIL, file_name=name, data=data, source=source,
        conversation_id="conv1", original_name=name)
    ctx.attachments.append({"name": name, "artifact_id": meta["id"],
                            "kind": "document"})
    return meta


# ---------------------------------------------------------------------------
# Motor de operações por formato
# ---------------------------------------------------------------------------

def test_xlsx_structural_edit_with_formula():
    data = mi_files.create_file(
        "xlsx", title="OSs", headers=["OS", "Cliente", "Valor"],
        rows=[["123", "Maria", 100], ["124", "Joao", 200]])
    result = edit.apply_operations("xlsx", data, [
        {"op": "adicionar_linha",
         "valores": {"OS": "125", "Cliente": "Ana", "Valor": 300}},
        {"op": "atualizar_linha", "coluna": "OS", "valor_busca": "123",
         "valores": {"Valor": 150}},
        {"op": "adicionar_coluna", "nome": "Total",
         "formula": "=C{linha}*2"},
        {"op": "ordenar", "coluna": "Valor", "ordem": "decrescente"},
        {"op": "formula", "celula": "C5", "formula": "=SUM(C2:C4)"},
        {"op": "nova_aba", "nome": "Resumo", "cabecalhos": ["Item"]},
        {"op": "formatar", "intervalo": "C2:C5", "formato_numero": "moeda"},
        {"op": "filtrar"},
    ])
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(result["data"]))
    ws = wb.active
    assert ws["A2"].value == "125"          # ordenado: maior valor primeiro
    assert ws["D1"].value == "Total"
    assert ws["D2"].value == "=C2*2"
    assert ws["C5"].value == "=SUM(C2:C4)"
    assert "Resumo" in wb.sheetnames
    assert "R$" in ws["C2"].number_format
    assert ws.auto_filter.ref
    assert len(result["alteracoes"]) >= 7
    # original intacto
    assert load_workbook(io.BytesIO(data)).active.max_row == 3


def test_xlsx_delete_and_rename_sheet():
    data = mi_files.create_file("xlsx", headers=["OS"], rows=[["1"], ["2"]])
    result = edit.apply_operations("xlsx", data, [
        {"op": "remover_linha", "coluna": "OS", "valor_busca": "1"},
        {"op": "renomear_aba", "novo_nome": "Ordens"},
    ])
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(result["data"]))
    assert wb.sheetnames == ["Ordens"]
    assert wb.active["A2"].value == "2"


def test_docx_section_table_and_template():
    data = mi_files.create_file(
        "docx", title="Laudo", content="Cliente: {{cliente}} defeito motor.")
    result = edit.apply_operations("docx", data, [
        {"op": "preencher_modelo", "campos": {"cliente": "Maria"}},
        {"op": "substituir_texto", "de": "motor", "para": "compressor"},
        {"op": "adicionar_titulo", "texto": "Conclusão", "nivel": 2},
        {"op": "adicionar_paragrafo", "texto": "Troca aprovada."},
        {"op": "adicionar_lista", "itens": ["Peça A", "Peça B"]},
        {"op": "adicionar_tabela", "cabecalhos": ["Item", "Qtd"],
         "linhas": [["Filtro", 1]]},
        {"op": "definir_celula_tabela", "tabela": 1, "linha": 2,
         "coluna": 2, "valor": "2"},
        {"op": "cabecalho", "texto": "Mastermaq"},
        {"op": "rodape", "texto": "Página confidencial"},
    ])
    read = mi_files.read_file("docx", result["data"])
    assert "Cliente: Maria defeito compressor." in read["text"]
    assert "Conclusão" in read["text"]
    assert read["tables"][0][1] == ["Filtro", "2"]
    import docx
    doc = docx.Document(io.BytesIO(result["data"]))
    assert doc.sections[0].header.paragraphs[0].text == "Mastermaq"
    assert doc.sections[0].footer.paragraphs[0].text == "Página confidencial"


def test_csv_json_text_structural():
    csv_data = "os;cliente;valor\n123;Maria;100\n124;Joao;200".encode()
    result = edit.apply_operations("csv", csv_data, [
        {"op": "adicionar_linha",
         "valores": {"os": "125", "cliente": "Ana", "valor": "300"}},
        {"op": "atualizar_linha", "coluna": "os", "valor_busca": "123",
         "valores": {"valor": "150"}},
        {"op": "adicionar_coluna", "nome": "status",
         "valores": ["aberta", "fechada", "aberta"]},
        {"op": "reordenar_colunas", "colunas": ["cliente", "os"]},
        {"op": "ordenar", "coluna": "valor", "ordem": "decrescente"},
    ])
    text = result["data"].decode("utf-8-sig")
    assert text.splitlines()[0].startswith("cliente;os")
    assert "Ana;125" in text and "150" in text

    json_data = json.dumps({"cliente": {"nome": "Maria"},
                            "oss": [{"os": "123", "valor": 100}]}).encode()
    result = edit.apply_operations("json", json_data, [
        {"op": "definir", "chave": "cliente.nome", "valor": "Maria Silva"},
        {"op": "adicionar_registro", "caminho": "oss",
         "registro": {"os": "124", "valor": 200}},
        {"op": "atualizar_registro", "caminho": "oss", "chave": "os",
         "valor_busca": "123", "valores": {"valor": 150}},
        {"op": "remover_chave", "chave": "cliente.nome"},
    ])
    parsed = json.loads(result["data"])
    assert parsed["oss"][0]["valor"] == 150
    assert len(parsed["oss"]) == 2 and "nome" not in parsed["cliente"]

    result = edit.apply_operations("md", b"# Titulo\nlinha velha\n", [
        {"op": "substituir_texto", "de": "velha", "para": "nova"},
        {"op": "adicionar_secao", "titulo": "Resumo", "texto": "Fim."},
        {"op": "remover_linhas", "contendo": "Titulo"},
    ])
    assert b"linha nova" in result["data"]
    assert b"## Resumo" in result["data"]


def _form_pdf():
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    pdf.drawString(40, 800, "Ficha")
    pdf.acroForm.textfield(name="cliente", x=40, y=760, width=200,
                           height=20)
    pdf.showPage()
    pdf.drawString(40, 800, "Pagina 2")
    pdf.save()
    return buf.getvalue()


def test_pdf_form_stamp_extract_merge_and_content():
    data = _form_pdf()
    result = edit.apply_operations("pdf", data, [
        {"op": "preencher_formulario", "campos": {"cliente": "Maria"}},
        {"op": "adicionar_texto", "texto": "Assinado: Felipe",
         "pagina": 2, "x": 40, "y": 60},
    ])
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(result["data"]))
    assert reader.get_fields()["cliente"]["/V"] == "Maria"
    assert "Assinado" in (reader.pages[1].extract_text() or "")

    extracted = edit.apply_operations("pdf", data, [
        {"op": "extrair_paginas", "paginas": [2]}])
    assert len(PdfReader(io.BytesIO(extracted["data"])).pages) == 1

    other = mi_files.create_file("pdf", content="Outro documento")
    merged = edit.apply_operations(
        "pdf", data, [{"op": "juntar", "arquivos": ["outro.pdf"]}],
        extra_files={"outro.pdf": other})
    assert len(PdfReader(io.BytesIO(merged["data"])).pages) == 3

    content = edit.apply_operations("pdf", data, [
        {"op": "substituir_texto", "de": "Ficha", "para": "Ficha nova"}])
    assert content["avisos"] and "layout" in content["avisos"][0]

    try:
        edit.apply_operations("pdf", other, [
            {"op": "preencher_formulario", "campos": {"x": "y"}}])
        raise AssertionError("PDF sem formulário deveria recusar")
    except ValueError as exc:
        assert "formulário" in str(exc)


def test_image_resize_crop_rotate_convert_annotate():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), (255, 0, 0)).save(buf, format="PNG")
    result = edit.apply_operations("png", buf.getvalue(), [
        {"op": "redimensionar", "largura": 100},
        {"op": "recortar", "x": 0, "y": 0, "largura": 80, "altura": 40},
        {"op": "girar", "graus": 90},
        {"op": "anotar", "texto": "defeito", "x": 2, "y": 2},
        {"op": "seta", "de": [5, 5], "para": [30, 60]},
        {"op": "converter", "formato": "jpg"},
    ])
    image = Image.open(io.BytesIO(result["data"]))
    assert result["ext"] == "jpg" and image.format == "JPEG"
    assert image.size == (40, 80)


def test_invalid_operation_is_specific_and_no_partial():
    data = mi_files.create_file("xlsx", headers=["OS"], rows=[["1"]])
    try:
        edit.apply_operations("xlsx", data, [
            {"op": "adicionar_linha", "valores": ["2"]},
            {"op": "remover_linha", "coluna": "OS", "valor_busca": "999"},
        ])
        raise AssertionError("operação inválida deveria abortar")
    except ValueError as exc:
        assert "999" in str(exc)


# ---------------------------------------------------------------------------
# Ferramenta: pelo nome, encadeamento, ambiguidade, manual, vários arquivos
# ---------------------------------------------------------------------------

def test_edit_attachment_by_name_chains_and_preserves_original():
    async def scenario():
        ctx = make_ctx()
        original = mi_files.create_file(
            "xlsx", headers=["OS", "Valor"], rows=[["123", 100]])
        meta = await seed(ctx, "relatorio.xlsx", original)
        first = await cap.editar_arquivo(ctx, {
            "nome_arquivo": "relatorio.xlsx",
            "operacoes": [{"op": "adicionar_linha",
                           "valores": {"OS": "124", "Valor": 200}}]})
        assert first["arquivo"]["file_name"] == "relatorio-v2.xlsx"
        assert first["alteracoes"]
        # Encadeia pelo nome original: usa a v2, gera v3 com as duas linhas.
        second = await cap.editar_arquivo(ctx, {
            "nome_arquivo": "relatorio.xlsx",
            "operacoes": [{"op": "formula", "celula": "B4",
                           "formula": "=SUM(B2:B3)"}]})
        assert second["arquivo"]["file_name"] == "relatorio-v3.xlsx"
        service = mi_artifacts.ArtifactService(
            mi_artifacts.MongoArtifactStore(ctx.mongo_db))
        _m, data = await service.get_owned(second["arquivo"]["id"], EMAIL)
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(data)).active
        assert ws["A3"].value == "124" and ws["B4"].value == "=SUM(B2:B3)"
        _m, original_now = await service.get_owned(meta["id"], EMAIL)
        assert original_now == original
        assert len(ctx.artifacts) == 2  # cartões das duas versões
    run(scenario())


def test_edit_multiple_files_and_ambiguity_and_manual_block():
    async def scenario():
        ctx = make_ctx()
        await seed(ctx, "relatorio-2025.xlsx",
                   mi_files.create_file("xlsx", headers=["OS"],
                                        rows=[["1"]]))
        await seed(ctx, "relatorio-2026.xlsx",
                   mi_files.create_file("xlsx", headers=["OS"],
                                        rows=[["2"]]))
        ambiguous = await cap.editar_arquivo(ctx, {
            "nome_arquivo": "relatorio",
            "operacoes": [{"op": "adicionar_linha", "valores": ["3"]}]})
        assert ambiguous["ambiguo"] is True
        assert len(ambiguous["candidatos"]) == 2

        await seed(ctx, "notas.txt", b"nota velha")
        result = await cap.editar_arquivo(ctx, {"edicoes": [
            {"nome_arquivo": "relatorio-2026.xlsx",
             "operacoes": [{"op": "adicionar_linha", "valores": ["9"]}]},
            {"nome_arquivo": "notas.txt",
             "substituicoes": [{"find": "velha", "replace": "nova"}]},
            {"nome_arquivo": "sumiu.pdf",
             "operacoes": [{"op": "extrair_paginas", "paginas": [1]}]},
        ]})
        assert len(result["edicoes"]) == 2
        assert len(result["erros"]) == 1
        assert result["erros"][0]["arquivo"] == "sumiu.pdf"

        await seed(ctx, "manual-tecnico.txt",
                   b"manual tecnico de servico confidencial")
        try:
            await cap.editar_arquivo(ctx, {
                "nome_arquivo": "manual-tecnico.txt",
                "substituicoes": [{"find": "manual", "replace": "x"}]})
            raise AssertionError("manual deveria ser bloqueado")
        except ValueError as exc:
            assert "manual" in str(exc).lower()
    run(scenario())


def test_attachment_artifact_link_and_normalize():
    import mi_attachments as att
    body = SimpleNamespace(
        attachments=[{"name": "relatorio.xlsx", "size": 10,
                      "text": "OS 123", "artifact_id": "art1"}],
        attachment_name=None, attachment_text=None,
        attachment_file_id=None, attachment_artifact_id=None, photo_ids=[])
    items = att.normalize_attachments(body)
    assert items[0]["artifact_id"] == "art1"
    assert att.public_metadata(items)[0]["artifact_id"] == "art1"
    assert "editar_arquivo" in att.build_context(items)

    async def scenario():
        ctx = make_ctx()
        service = mi_artifacts.ArtifactService(
            mi_artifacts.MongoArtifactStore(ctx.mongo_db))
        meta = await service.create(user_email=EMAIL, file_name="a.txt",
                                    data=b"ola", source="attachment")
        assert await service.link_conversation(meta["id"], EMAIL, "conv1")
        found = await service.get_owned(meta["id"], EMAIL)
        assert found[0]["conversation_id"] == "conv1"
        # Outro dono não resolve nem liga.
        assert not await service.link_conversation(
            meta["id"], "outro@mastermaq.example", "conv2")
    run(scenario())


def test_edit_intent_loads_arquivos_group():
    assert "arquivos" in cap.select_groups(
        "edita a planilha relatorio.xlsx que mandei e adiciona uma linha")
    assert "arquivos" in cap.select_groups(
        "preenche o formulario do pdf e assina")
