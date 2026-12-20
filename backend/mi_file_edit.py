"""Edição estrutural de arquivos da MI (planilha, documento, PDF, imagem).

O modelo descreve a edição como uma lista de operações nomeadas; este
módulo aplica as operações sobre os bytes originais e devolve uma NOVA
versão (o original nunca é alterado), a lista do que mudou e avisos
honestos (ex.: PDF de conteúdo regerado pode mudar o layout).

Operações por formato (nomes em português; aliases em inglês aceitos):

- xlsx: definir_celula, definir_celulas, adicionar_linha(s),
  atualizar_linha, remover_linha, adicionar_coluna, remover_coluna,
  formula, nova_aba, renomear_aba, formatar, ordenar, filtrar,
  substituir_texto
- docx: substituir_texto, preencher_modelo, adicionar_paragrafo,
  adicionar_titulo, adicionar_lista, adicionar_tabela,
  definir_celula_tabela, adicionar_linha_tabela, cabecalho, rodape
- csv: adicionar_linha(s), atualizar_linha, remover_linha,
  adicionar_coluna, remover_coluna, reordenar_colunas, ordenar,
  definir_celula, substituir_texto
- json: definir (caminho), remover_chave, adicionar_registro,
  atualizar_registro, remover_registro
- txt/md: substituir_texto, acrescentar, adicionar_secao,
  inserir_apos, remover_linhas
- pdf: preencher_formulario, adicionar_texto (carimbo/assinatura),
  extrair_paginas, juntar (outros arquivos), substituir_texto
  (regera a partir do texto extraído, com aviso de layout)
- imagem: redimensionar, recortar, girar, converter, anotar, seta

Segurança: conteúdo nunca é executado; fórmulas de planilha são texto
gravado na célula (o Excel calcula), macros não são criadas; limites de
operações/linhas evitam explosão de memória. Erro de operação é
específico e não gera arquivo parcial.
"""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

MAX_OPERATIONS = 200
MAX_ADDED_ROWS = 5000
MAX_CELLS_TOUCHED = 20000

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "bmp"}
EDITABLE_EXTS = {"xlsx", "docx", "csv", "json", "txt", "md", "pdf"} | IMAGE_EXTS

_ALIASES = {
    "set_cell": "definir_celula", "definir_celula": "definir_celula",
    "set_cells": "definir_celulas", "definir_celulas": "definir_celulas",
    "add_row": "adicionar_linha", "adicionar_linha": "adicionar_linha",
    "add_rows": "adicionar_linhas", "adicionar_linhas": "adicionar_linhas",
    "update_row": "atualizar_linha", "atualizar_linha": "atualizar_linha",
    "delete_row": "remover_linha", "remover_linha": "remover_linha",
    "add_column": "adicionar_coluna", "adicionar_coluna": "adicionar_coluna",
    "remove_column": "remover_coluna", "remover_coluna": "remover_coluna",
    "reorder_columns": "reordenar_colunas",
    "reordenar_colunas": "reordenar_colunas",
    "formula": "formula", "definir_formula": "formula",
    "add_sheet": "nova_aba", "nova_aba": "nova_aba",
    "rename_sheet": "renomear_aba", "renomear_aba": "renomear_aba",
    "format": "formatar", "formatar": "formatar",
    "sort": "ordenar", "ordenar": "ordenar",
    "filter": "filtrar", "filtrar": "filtrar",
    "replace_text": "substituir_texto", "substituir_texto": "substituir_texto",
    "substituir": "substituir_texto",
    "fill_template": "preencher_modelo", "preencher_modelo": "preencher_modelo",
    "preencher_campos": "preencher_modelo",
    "add_paragraph": "adicionar_paragrafo",
    "adicionar_paragrafo": "adicionar_paragrafo",
    "add_heading": "adicionar_titulo", "adicionar_titulo": "adicionar_titulo",
    "add_list": "adicionar_lista", "adicionar_lista": "adicionar_lista",
    "add_table": "adicionar_tabela", "adicionar_tabela": "adicionar_tabela",
    "set_table_cell": "definir_celula_tabela",
    "definir_celula_tabela": "definir_celula_tabela",
    "add_table_row": "adicionar_linha_tabela",
    "adicionar_linha_tabela": "adicionar_linha_tabela",
    "header": "cabecalho", "cabecalho": "cabecalho",
    "footer": "rodape", "rodape": "rodape",
    "set": "definir", "definir": "definir",
    "delete_key": "remover_chave", "remover_chave": "remover_chave",
    "add_record": "adicionar_registro",
    "adicionar_registro": "adicionar_registro",
    "update_record": "atualizar_registro",
    "atualizar_registro": "atualizar_registro",
    "remove_record": "remover_registro",
    "remover_registro": "remover_registro",
    "append": "acrescentar", "acrescentar": "acrescentar",
    "add_section": "adicionar_secao", "adicionar_secao": "adicionar_secao",
    "insert_after": "inserir_apos", "inserir_apos": "inserir_apos",
    "remove_lines": "remover_linhas", "remover_linhas": "remover_linhas",
    "fill_form": "preencher_formulario",
    "preencher_formulario": "preencher_formulario",
    "add_text": "adicionar_texto", "adicionar_texto": "adicionar_texto",
    "stamp": "adicionar_texto", "carimbo": "adicionar_texto",
    "assinatura": "adicionar_texto",
    "extract_pages": "extrair_paginas", "extrair_paginas": "extrair_paginas",
    "split": "extrair_paginas", "dividir": "extrair_paginas",
    "merge": "juntar", "juntar": "juntar",
    "resize": "redimensionar", "redimensionar": "redimensionar",
    "crop": "recortar", "recortar": "recortar",
    "rotate": "girar", "girar": "girar",
    "convert": "converter", "converter": "converter",
    "annotate": "anotar", "anotar": "anotar",
    "arrow": "seta", "seta": "seta",
}


def _fold(text: Any) -> str:
    return "".join(c for c in unicodedata.normalize(
        "NFKD", str(text or "").lower()) if unicodedata.category(c) != "Mn")


def _op_name(op: Dict[str, Any]) -> str:
    raw = _fold(op.get("op") or op.get("operacao") or op.get("tipo") or "")
    raw = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return _ALIASES.get(raw, raw)


def _get(op: Dict[str, Any], *names: str, default=None):
    for name in names:
        if op.get(name) is not None:
            return op[name]
    return default


def _short(value: Any, limit: int = 60) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _unsupported(fmt: str, op: str) -> ValueError:
    return ValueError(
        f"Operação '{op}' não suportada para {fmt.upper()}. "
        "O arquivo original foi preservado.")


def normalize_operations(operations: Any,
                         replacements: Any = None) -> List[Dict[str, Any]]:
    """Aceita operações novas + substituições legadas find/replace."""
    ops: List[Dict[str, Any]] = []
    for raw in operations or []:
        if isinstance(raw, dict) and raw:
            ops.append(dict(raw))
    for raw in replacements or []:
        if isinstance(raw, dict) and str(raw.get("find") or ""):
            ops.append({"op": "substituir_texto",
                        "de": raw.get("find"), "para": raw.get("replace") or ""})
    if not ops:
        raise ValueError(
            "Informe ao menos uma operação de edição (ex.: adicionar_linha, "
            "definir_celula, substituir_texto, adicionar_paragrafo).")
    if len(ops) > MAX_OPERATIONS:
        raise ValueError(f"Máximo de {MAX_OPERATIONS} operações por edição.")
    return ops


def apply_operations(fmt: str, data: bytes, operations: Any,
                     replacements: Any = None,
                     extra_files: Optional[Dict[str, bytes]] = None,
                     ) -> Dict[str, Any]:
    """Aplica operações e devolve {data, ext, alteracoes, avisos}.

    ``extra_files`` mapeia nome -> bytes de outros anexos da conversa
    (usado para juntar PDFs). Qualquer operação inválida aborta a
    edição inteira com erro específico; nada parcial é gerado.
    """
    fmt = (fmt or "").lower().strip().lstrip(".")
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in EDITABLE_EXTS:
        raise ValueError(
            f"Edição não suportada para '{fmt or 'sem extensão'}'. "
            "Formatos editáveis: XLSX, DOCX, CSV, JSON, TXT, MD, PDF e "
            "imagens (JPG/PNG/WEBP).")
    if not data:
        raise ValueError("Arquivo vazio; nada para editar.")
    ops = normalize_operations(operations, replacements)
    handler = {
        "xlsx": _edit_xlsx, "docx": _edit_docx, "csv": _edit_csv,
        "json": _edit_json, "txt": _edit_text, "md": _edit_text,
        "pdf": _edit_pdf,
    }.get(fmt)
    if handler is None:  # imagem
        new_data, ext, changes, warnings = _edit_image(fmt, data, ops)
    else:
        new_data, ext, changes, warnings = handler(
            fmt, data, ops, extra_files or {})
    if not changes:
        raise ValueError(
            "Nenhuma alteração foi aplicada (confira os valores/valores "
            "procurados). O arquivo original foi preservado.")
    return {"data": new_data, "ext": ext, "alteracoes": changes,
            "avisos": warnings}


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------

def _sheet(wb, op):
    name = _get(op, "aba", "planilha", "sheet")
    if name:
        for ws in wb.worksheets:
            if _fold(ws.title) == _fold(name):
                return ws
        raise ValueError(f"Aba '{name}' não existe. Abas: "
                         + ", ".join(ws.title for ws in wb.worksheets))
    return wb.active


def _headers(ws) -> List[str]:
    return ["" if c.value is None else str(c.value) for c in ws[1]]


def _col_index(ws, column: Any) -> int:
    """Coluna por nome do cabeçalho, letra (A/B/C) ou número (1-based)."""
    if isinstance(column, int) and column >= 1:
        return column
    text = str(column or "").strip()
    headers = _headers(ws)
    for i, header in enumerate(headers, 1):
        if _fold(header) == _fold(text) and text:
            return i
    if re.fullmatch(r"[A-Za-z]{1,3}", text):
        from openpyxl.utils import column_index_from_string
        return column_index_from_string(text.upper())
    raise ValueError(f"Coluna '{column}' não encontrada. Cabeçalhos: "
                     + ", ".join(h for h in headers if h))


def _row_values(ws, values: Any) -> List[Any]:
    """Linha como lista ou dict {cabeçalho: valor} alinhado ao cabeçalho."""
    if isinstance(values, dict):
        headers = _headers(ws)
        row: List[Any] = [None] * max(len(headers), 1)
        for key, value in values.items():
            idx = _col_index(ws, key)
            while len(row) < idx:
                row.append(None)
            row[idx - 1] = value
        return row
    if isinstance(values, (list, tuple)):
        return list(values)[:100]
    return [values]


def _find_row(ws, op) -> int:
    """Linha por número ou por coluna+valor procurado."""
    row_no = _get(op, "linha", "row", "numero_linha")
    if isinstance(row_no, int) and row_no >= 1:
        return row_no
    column = _get(op, "coluna", "column", "onde_coluna")
    needle = _get(op, "valor_busca", "buscar", "onde_valor", "procurar")
    if column is not None and needle is not None:
        idx = _col_index(ws, column)
        for row in ws.iter_rows(min_row=2):
            cell = row[idx - 1] if len(row) >= idx else None
            if cell is not None and _fold(cell.value) == _fold(needle):
                return cell.row
        raise ValueError(f"Nenhuma linha com {column} = '{needle}'.")
    raise ValueError("Informe a linha (número) ou coluna + valor_busca.")


def _edit_xlsx(fmt, data, ops, _extra):
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = load_workbook(io.BytesIO(data))
    changes: List[str] = []
    touched = 0
    for op in ops:
        name = _op_name(op)
        ws = _sheet(wb, op)
        if name == "definir_celula":
            cell_ref = _get(op, "celula", "endereco", "cell")
            if not cell_ref:
                column = _get(op, "coluna", "column")
                row_no = _get(op, "linha", "row")
                if column is None or row_no is None:
                    raise ValueError("definir_celula precisa de 'celula' "
                                     "(ex.: B2) ou coluna + linha.")
                cell_ref = f"{get_column_letter(_col_index(ws, column))}{row_no}"
            cell = ws[str(cell_ref).upper()]
            before = cell.value
            cell.value = _get(op, "valor", "value")
            changes.append(f"{ws.title}!{cell.coordinate}: "
                           f"'{_short(before)}' → '{_short(cell.value)}'")
            touched += 1
        elif name == "definir_celulas":
            cells = _get(op, "celulas", "cells") or {}
            items = cells.items() if isinstance(cells, dict) else (
                (c.get("celula"), c.get("valor")) for c in cells)
            for ref, value in items:
                cell = ws[str(ref).upper()]
                before = cell.value
                cell.value = value
                changes.append(f"{ws.title}!{cell.coordinate}: "
                               f"'{_short(before)}' → '{_short(value)}'")
                touched += 1
        elif name in ("adicionar_linha", "adicionar_linhas"):
            rows = _get(op, "linhas", "rows")
            if rows is None:
                rows = [_get(op, "valores", "values", "linha_dados", default=[])]
            if len(rows) > MAX_ADDED_ROWS:
                raise ValueError(f"Máximo de {MAX_ADDED_ROWS} linhas por edição.")
            for values in rows:
                ws.append(_row_values(ws, values))
                changes.append(f"Linha adicionada na aba {ws.title} "
                               f"(linha {ws.max_row}): "
                               + _short(", ".join(
                                   "" if v is None else str(v)
                                   for v in _row_values(ws, values))))
                touched += 1
        elif name == "atualizar_linha":
            row_no = _find_row(ws, op)
            values = _get(op, "valores", "values", default={})
            if isinstance(values, dict):
                for key, value in values.items():
                    cell = ws.cell(row=row_no, column=_col_index(ws, key))
                    before = cell.value
                    cell.value = value
                    changes.append(f"{ws.title} linha {row_no}, {key}: "
                                   f"'{_short(before)}' → '{_short(value)}'")
                    touched += 1
            else:
                for i, value in enumerate(_row_values(ws, values), 1):
                    if value is not None:
                        ws.cell(row=row_no, column=i).value = value
                        touched += 1
                changes.append(f"{ws.title} linha {row_no} atualizada")
        elif name == "remover_linha":
            row_no = _find_row(ws, op)
            preview = ", ".join("" if c.value is None else str(c.value)
                                for c in ws[row_no][:6])
            ws.delete_rows(row_no)
            changes.append(f"Linha {row_no} removida da aba {ws.title} "
                           f"({_short(preview)})")
            touched += 1
        elif name == "adicionar_coluna":
            title = str(_get(op, "nome", "titulo", "coluna", default="Nova coluna"))
            idx = ws.max_column + 1
            ws.cell(row=1, column=idx).value = title
            values = _get(op, "valores", "values") or []
            formula = _get(op, "formula")
            for i in range(2, ws.max_row + 1):
                if formula:
                    ws.cell(row=i, column=idx).value = str(
                        formula).replace("{linha}", str(i))
                elif i - 2 < len(values):
                    ws.cell(row=i, column=idx).value = values[i - 2]
                touched += 1
            changes.append(f"Coluna '{title}' adicionada na aba {ws.title}"
                           + (" com fórmula" if formula else ""))
        elif name == "remover_coluna":
            idx = _col_index(ws, _get(op, "coluna", "column", "nome"))
            title = ws.cell(row=1, column=idx).value
            ws.delete_cols(idx)
            changes.append(f"Coluna '{title}' removida da aba {ws.title}")
            touched += 1
        elif name == "formula":
            cell_ref = _get(op, "celula", "endereco", "cell")
            formula = str(_get(op, "formula", "valor", default="") or "")
            if not cell_ref or not formula:
                raise ValueError("formula precisa de 'celula' e 'formula' "
                                 "(ex.: celula F2, formula =SUM(E2:E10)).")
            if not formula.startswith("="):
                formula = "=" + formula
            ws[str(cell_ref).upper()].value = formula
            changes.append(f"Fórmula em {ws.title}!{str(cell_ref).upper()}: "
                           f"{formula}")
            touched += 1
        elif name == "nova_aba":
            title = str(_get(op, "nome", "titulo", default="Nova aba"))[:31]
            if any(_fold(s.title) == _fold(title) for s in wb.worksheets):
                raise ValueError(f"Já existe uma aba chamada '{title}'.")
            new_ws = wb.create_sheet(title)
            headers = _get(op, "cabecalhos", "headers") or []
            if headers:
                new_ws.append([str(h) for h in headers])
            for values in _get(op, "linhas", "rows") or []:
                new_ws.append(_row_values(new_ws, values))
            changes.append(f"Aba '{title}' criada")
            touched += 1
        elif name == "renomear_aba":
            new_title = str(_get(op, "novo_nome", "para", "nome",
                                 default=""))[:31]
            if not new_title:
                raise ValueError("renomear_aba precisa de 'novo_nome'.")
            before = ws.title
            ws.title = new_title
            changes.append(f"Aba '{before}' renomeada para '{new_title}'")
            touched += 1
        elif name == "formatar":
            ref = _get(op, "intervalo", "celula", "range", default="A1")
            number_format = _get(op, "formato_numero", "formato",
                                 "number_format")
            fmt_map = {"moeda": 'R$ #,##0.00', "numero": '#,##0.00',
                       "inteiro": '#,##0', "data": 'DD/MM/YYYY',
                       "percentual": '0.00%'}
            if number_format:
                number_format = fmt_map.get(_fold(number_format),
                                            str(number_format))
            color = _get(op, "cor", "color")
            bg = _get(op, "cor_fundo", "background")
            bold = _get(op, "negrito", "bold")
            width = _get(op, "largura_coluna", "largura", "width")
            if width:
                column = _get(op, "coluna", "column") or re.match(
                    r"[A-Za-z]+", str(ref)).group(0)
                letter = (column if re.fullmatch(r"[A-Za-z]{1,3}",
                                                 str(column))
                          else get_column_letter(_col_index(ws, column)))
                ws.column_dimensions[letter.upper()].width = float(width)
                changes.append(f"Largura da coluna {letter.upper()} = {width}")
                touched += 1
            for row in ws[str(ref).upper()]:
                cells = row if isinstance(row, tuple) else (row,)
                for cell in cells:
                    if bold is not None or color:
                        cell.font = Font(
                            bold=bool(bold) if bold is not None
                            else bool(cell.font and cell.font.bold),
                            color=str(color).lstrip("#") if color else None)
                    if bg:
                        cell.fill = PatternFill(
                            "solid", fgColor=str(bg).lstrip("#"))
                    if number_format:
                        cell.number_format = number_format
                    touched += 1
            changes.append(f"Formatação aplicada em {ws.title}!{ref}")
        elif name == "ordenar":
            idx = _col_index(ws, _get(op, "coluna", "column"))
            reverse = _fold(_get(op, "ordem", "order", default="crescente")) \
                in ("decrescente", "desc", "maior")
            rows = [(i, [c.value for c in row]) for i, row in
                    enumerate(ws.iter_rows(min_row=2), 2)]
            rows = [(i, r) for i, r in rows
                    if any(v is not None for v in r)]

            def key(item):
                row = item[1]
                value = row[idx - 1] if len(row) >= idx else None
                if isinstance(value, (int, float)) and \
                        not isinstance(value, bool):
                    return (value is None, 0, float(value), "")
                return (value is None, 1, 0.0, _fold(value))
            rows.sort(key=key, reverse=reverse)
            for i, (old_row, values) in enumerate(rows, 2):
                for j, value in enumerate(values, 1):
                    if isinstance(value, str) and value.startswith("=") \
                            and old_row != i:
                        value = re.sub(
                            rf"(?<![A-Z0-9])(\$?[A-Z]{{1,3}})\$?{old_row}\b",
                            rf"\g<1>{i}", value)
                    ws.cell(row=i, column=j).value = value
                    touched += 1
            changes.append(f"Aba {ws.title} ordenada pela coluna "
                           f"{_get(op, 'coluna', 'column')} "
                           f"({'decrescente' if reverse else 'crescente'})")
        elif name == "filtrar":
            ref = _get(op, "intervalo", "range") or \
                f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
            ws.auto_filter.ref = str(ref).upper()
            changes.append(f"Filtro aplicado em {ws.title}!{ref}")
            touched += 1
        elif name == "substituir_texto":
            find = str(_get(op, "de", "find", default="") or "")
            replace = str(_get(op, "para", "replace", default="") or "")
            if not find:
                raise ValueError("substituir_texto precisa de 'de' e 'para'.")
            count = 0
            for sheet in wb.worksheets:
                for row in sheet.iter_rows():
                    for cell in row:
                        if isinstance(cell.value, str) \
                                and find in cell.value \
                                and not cell.value.startswith("="):
                            cell.value = cell.value.replace(find, replace)
                            count += 1
                            touched += 1
            if not count:
                raise ValueError(f"Texto '{find}' não encontrado na planilha.")
            changes.append(f"'{_short(find)}' → '{_short(replace)}' "
                           f"em {count} célula(s)")
        else:
            raise _unsupported(fmt, name)
        if touched > MAX_CELLS_TOUCHED:
            raise ValueError("Edição grande demais para uma vez; "
                             "divida em pedidos menores.")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue(), "xlsx", changes, []


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------

def _docx_paragraphs(doc):
    paragraphs = list(doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs += cell.paragraphs
    for section in doc.sections:
        paragraphs += list(section.header.paragraphs)
        paragraphs += list(section.footer.paragraphs)
    return paragraphs


def _docx_replace(doc, find: str, replace: str) -> int:
    count = 0
    for paragraph in _docx_paragraphs(doc):
        if find not in paragraph.text:
            continue
        count += paragraph.text.count(find)
        if any(find in run.text for run in paragraph.runs):
            for run in paragraph.runs:
                if find in run.text:
                    run.text = run.text.replace(find, replace)
        else:
            # Trecho partido entre runs: mantém a formatação do 1º run.
            full = paragraph.text.replace(find, replace)
            for i, run in enumerate(paragraph.runs):
                run.text = full if i == 0 else ""
    return count


def _edit_docx(fmt, data, ops, _extra):
    import docx
    doc = docx.Document(io.BytesIO(data))
    changes: List[str] = []
    for op in ops:
        name = _op_name(op)
        if name == "substituir_texto":
            find = str(_get(op, "de", "find", default="") or "")
            replace = str(_get(op, "para", "replace", default="") or "")
            if not find:
                raise ValueError("substituir_texto precisa de 'de' e 'para'.")
            count = _docx_replace(doc, find, replace)
            if not count:
                raise ValueError(f"Texto '{find}' não encontrado no documento.")
            changes.append(f"'{_short(find)}' → '{_short(replace)}' "
                           f"({count} ocorrência(s))")
        elif name == "preencher_modelo":
            fields = _get(op, "campos", "fields", "valores") or {}
            if not isinstance(fields, dict) or not fields:
                raise ValueError("preencher_modelo precisa de 'campos' "
                                 "{nome: valor} para os placeholders "
                                 "{{nome}} do modelo.")
            filled = []
            for key, value in fields.items():
                total = 0
                for marker in (f"{{{{{key}}}}}", f"[{key}]", f"<{key}>"):
                    total += _docx_replace(doc, marker, str(value))
                if total:
                    filled.append(key)
            if not filled:
                raise ValueError(
                    "Nenhum placeholder encontrado para os campos: "
                    + ", ".join(fields))
            changes.append("Modelo preenchido: " + ", ".join(filled))
        elif name == "adicionar_paragrafo":
            text = str(_get(op, "texto", "text", default="") or "")
            if not text:
                raise ValueError("adicionar_paragrafo precisa de 'texto'.")
            style = _get(op, "estilo", "style")
            try:
                doc.add_paragraph(text, style=style) if style \
                    else doc.add_paragraph(text)
            except KeyError:
                doc.add_paragraph(text)
            changes.append(f"Parágrafo adicionado: '{_short(text)}'")
        elif name == "adicionar_titulo":
            text = str(_get(op, "texto", "titulo", "text", default="") or "")
            level = int(_get(op, "nivel", "level", default=1) or 1)
            if not text:
                raise ValueError("adicionar_titulo precisa de 'texto'.")
            doc.add_heading(text, level=max(1, min(level, 6)))
            changes.append(f"Título nível {level} adicionado: '{_short(text)}'")
        elif name == "adicionar_lista":
            items = _get(op, "itens", "items") or []
            if not items:
                raise ValueError("adicionar_lista precisa de 'itens'.")
            numbered = bool(_get(op, "numerada", "numbered"))
            style = "List Number" if numbered else "List Bullet"
            for item in items:
                try:
                    doc.add_paragraph(str(item), style=style)
                except KeyError:
                    doc.add_paragraph(("- " if not numbered else "") + str(item))
            changes.append(f"Lista com {len(items)} item(ns) adicionada")
        elif name == "adicionar_tabela":
            rows = _get(op, "linhas", "rows") or []
            headers = _get(op, "cabecalhos", "headers") or []
            all_rows = ([list(headers)] if headers else []) + \
                [list(r) if isinstance(r, (list, tuple)) else [r]
                 for r in rows]
            if not all_rows:
                raise ValueError("adicionar_tabela precisa de 'linhas'.")
            cols = max(len(r) for r in all_rows)
            table = doc.add_table(rows=len(all_rows), cols=cols)
            try:
                table.style = "Light Grid Accent 1"
            except KeyError:
                pass
            for i, row in enumerate(all_rows):
                for j, value in enumerate(row):
                    table.cell(i, j).text = "" if value is None else str(value)
            changes.append(f"Tabela {len(all_rows)}x{cols} adicionada")
        elif name == "definir_celula_tabela":
            t_idx = int(_get(op, "tabela", "table", default=1) or 1) - 1
            row_no = int(_get(op, "linha", "row", default=1) or 1) - 1
            col_no = int(_get(op, "coluna", "column", default=1) or 1) - 1
            if not (0 <= t_idx < len(doc.tables)):
                raise ValueError(f"Tabela {t_idx + 1} não existe "
                                 f"({len(doc.tables)} tabela(s) no documento).")
            table = doc.tables[t_idx]
            if not (0 <= row_no < len(table.rows)) or \
                    not (0 <= col_no < len(table.columns)):
                raise ValueError("Célula fora da tabela.")
            cell = table.cell(row_no, col_no)
            before = cell.text
            cell.text = str(_get(op, "valor", "value", default="") or "")
            changes.append(f"Tabela {t_idx + 1} célula "
                           f"({row_no + 1},{col_no + 1}): "
                           f"'{_short(before)}' → '{_short(cell.text)}'")
        elif name == "adicionar_linha_tabela":
            t_idx = int(_get(op, "tabela", "table", default=1) or 1) - 1
            if not (0 <= t_idx < len(doc.tables)):
                raise ValueError(f"Tabela {t_idx + 1} não existe.")
            values = _get(op, "valores", "values") or []
            row = doc.tables[t_idx].add_row()
            for j, value in enumerate(values):
                if j < len(row.cells):
                    row.cells[j].text = "" if value is None else str(value)
            changes.append(f"Linha adicionada à tabela {t_idx + 1}")
        elif name in ("cabecalho", "rodape"):
            text = str(_get(op, "texto", "text", default="") or "")
            if not text:
                raise ValueError(f"{name} precisa de 'texto'.")
            for section in doc.sections:
                part = section.header if name == "cabecalho" else section.footer
                if part.paragraphs:
                    part.paragraphs[0].text = text
                else:
                    part.add_paragraph(text)
            changes.append(f"{'Cabeçalho' if name == 'cabecalho' else 'Rodapé'}"
                           f" definido: '{_short(text)}'")
        else:
            raise _unsupported(fmt, name)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue(), "docx", changes, []


# ---------------------------------------------------------------------------
# CSV / JSON / TXT / MD
# ---------------------------------------------------------------------------

def _csv_parse(data: bytes):
    text = data.decode("utf-8-sig", errors="ignore")
    first = text.splitlines()[0] if text.splitlines() else ""
    delimiter = ";" if first.count(";") >= first.count(",") else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    return rows, delimiter


def _csv_col(headers, column) -> int:
    if isinstance(column, int) and column >= 1:
        return column - 1
    for i, header in enumerate(headers):
        if _fold(header) == _fold(column):
            return i
    raise ValueError(f"Coluna '{column}' não encontrada. Cabeçalhos: "
                     + ", ".join(headers))


def _edit_csv(fmt, data, ops, _extra):
    rows, delimiter = _csv_parse(data)
    if not rows:
        rows = [[]]
    headers = rows[0]
    changes: List[str] = []
    for op in ops:
        name = _op_name(op)
        if name in ("adicionar_linha", "adicionar_linhas"):
            new_rows = _get(op, "linhas", "rows")
            if new_rows is None:
                new_rows = [_get(op, "valores", "values", default=[])]
            for values in new_rows:
                if isinstance(values, dict):
                    row = [""] * len(headers)
                    for key, value in values.items():
                        row[_csv_col(headers, key)] = value
                else:
                    row = list(values)
                rows.append([("" if v is None else v) for v in row])
                changes.append("Linha adicionada: "
                               + _short(", ".join(str(v) for v in row)))
        elif name in ("atualizar_linha", "remover_linha", "definir_celula"):
            column = _get(op, "coluna", "column")
            needle = _get(op, "valor_busca", "buscar", "onde_valor")
            row_no = _get(op, "linha", "row")
            idx = None
            if isinstance(row_no, int) and 1 <= row_no <= len(rows):
                idx = row_no - 1
            elif column is not None and needle is not None:
                col = _csv_col(headers, column)
                for i in range(1, len(rows)):
                    if len(rows[i]) > col and \
                            _fold(rows[i][col]) == _fold(needle):
                        idx = i
                        break
            if idx is None:
                raise ValueError("Linha não encontrada para a operação.")
            if name == "remover_linha":
                changes.append("Linha removida: "
                               + _short(", ".join(str(v) for v in rows[idx])))
                del rows[idx]
            elif name == "definir_celula":
                col = _csv_col(headers, _get(op, "coluna_destino",
                                             "coluna", "column"))
                while len(rows[idx]) <= col:
                    rows[idx].append("")
                before = rows[idx][col]
                rows[idx][col] = _get(op, "valor", "value", default="")
                changes.append(f"Linha {idx + 1}, {headers[col]}: "
                               f"'{_short(before)}' → "
                               f"'{_short(rows[idx][col])}'")
            else:
                values = _get(op, "valores", "values", default={})
                if isinstance(values, dict):
                    for key, value in values.items():
                        col = _csv_col(headers, key)
                        while len(rows[idx]) <= col:
                            rows[idx].append("")
                        before = rows[idx][col]
                        rows[idx][col] = value
                        changes.append(f"Linha {idx + 1}, {key}: "
                                       f"'{_short(before)}' → '{_short(value)}'")
                else:
                    rows[idx] = list(values)
                    changes.append(f"Linha {idx + 1} atualizada")
        elif name == "adicionar_coluna":
            title = str(_get(op, "nome", "titulo", "coluna",
                             default="Nova coluna"))
            headers.append(title)
            values = _get(op, "valores", "values") or []
            for i in range(1, len(rows)):
                rows[i].append(values[i - 1] if i - 1 < len(values) else "")
            changes.append(f"Coluna '{title}' adicionada")
        elif name == "remover_coluna":
            col = _csv_col(headers, _get(op, "coluna", "column", "nome"))
            title = headers[col]
            for row in rows:
                if len(row) > col:
                    del row[col]
            headers = rows[0]
            changes.append(f"Coluna '{title}' removida")
        elif name == "reordenar_colunas":
            order = _get(op, "colunas", "ordem", "columns") or []
            indexes = [_csv_col(headers, c) for c in order]
            rest = [i for i in range(len(headers)) if i not in indexes]
            indexes += rest
            rows = [[row[i] if i < len(row) else "" for i in indexes]
                    for row in rows]
            headers = rows[0]
            changes.append("Colunas reordenadas: " + ", ".join(order))
        elif name == "ordenar":
            col = _csv_col(headers, _get(op, "coluna", "column"))
            reverse = _fold(_get(op, "ordem", default="crescente")) in (
                "decrescente", "desc")
            body = rows[1:]

            def key(row):
                value = row[col] if len(row) > col else ""
                try:
                    return (0, float(str(value).replace(",", ".")))
                except ValueError:
                    return (1, _fold(value))
            body.sort(key=key, reverse=reverse)
            rows = [headers] + body
            changes.append(f"Ordenado pela coluna {headers[col]}")
        elif name == "substituir_texto":
            find = str(_get(op, "de", "find", default="") or "")
            replace = str(_get(op, "para", "replace", default="") or "")
            count = 0
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    if find and find in str(value):
                        rows[i][j] = str(value).replace(find, replace)
                        count += 1
            if not count:
                raise ValueError(f"Texto '{find}' não encontrado no CSV.")
            changes.append(f"'{_short(find)}' → '{_short(replace)}' "
                           f"em {count} célula(s)")
        else:
            raise _unsupported(fmt, name)
    buf = io.StringIO()
    csv.writer(buf, delimiter=delimiter).writerows(rows)
    return buf.getvalue().encode("utf-8-sig"), "csv", changes, []


def _json_path(root, path: str, create: bool = False):
    parts = [p for p in re.split(r"[.\[\]]", str(path or "")) if p != ""]
    node = root
    for part in parts[:-1]:
        if isinstance(node, list):
            node = node[int(part)]
        elif isinstance(node, dict):
            if part not in node:
                if not create:
                    raise ValueError(f"Caminho '{path}' não existe no JSON.")
                node[part] = {}
            node = node[part]
        else:
            raise ValueError(f"Caminho '{path}' inválido para este JSON.")
    return node, (parts[-1] if parts else "")


def _edit_json(fmt, data, ops, _extra):
    try:
        root = json.loads(data.decode("utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"JSON inválido no arquivo original: {exc}") from exc
    changes: List[str] = []
    for op in ops:
        name = _op_name(op)
        if name == "definir":
            path = str(_get(op, "chave", "caminho", "path", default="") or "")
            value = _get(op, "valor", "value")
            if not path:
                raise ValueError("definir precisa de 'chave' (ex.: cliente.nome).")
            parent, last = _json_path(root, path, create=True)
            if isinstance(parent, list):
                before = parent[int(last)]
                parent[int(last)] = value
            else:
                before = parent.get(last)
                parent[last] = value
            changes.append(f"{path}: '{_short(before)}' → '{_short(value)}'")
        elif name == "remover_chave":
            path = str(_get(op, "chave", "caminho", "path", default="") or "")
            parent, last = _json_path(root, path)
            if isinstance(parent, list):
                del parent[int(last)]
            elif last in parent:
                del parent[last]
            else:
                raise ValueError(f"Chave '{path}' não existe.")
            changes.append(f"Chave '{path}' removida")
        elif name in ("adicionar_registro", "atualizar_registro",
                      "remover_registro"):
            path = str(_get(op, "caminho", "lista", "path", default="") or "")
            target = root
            if path:
                parent, last = _json_path(root, path)
                target = parent[int(last)] if isinstance(parent, list) \
                    else parent[last]
            if not isinstance(target, list):
                raise ValueError("O destino não é uma lista de registros.")
            if name == "adicionar_registro":
                record = _get(op, "registro", "valores", "value")
                target.append(record)
                changes.append(f"Registro adicionado ({len(target)} no total): "
                               + _short(record))
            else:
                key = _get(op, "chave", "campo", "key")
                needle = _get(op, "valor_busca", "buscar", "onde_valor")
                idx = next((i for i, r in enumerate(target)
                            if isinstance(r, dict) and key in r
                            and _fold(r[key]) == _fold(needle)), None)
                if idx is None:
                    raise ValueError(f"Nenhum registro com {key} = '{needle}'.")
                if name == "remover_registro":
                    changes.append("Registro removido: " + _short(target[idx]))
                    del target[idx]
                else:
                    values = _get(op, "valores", "values", default={}) or {}
                    for k, v in values.items():
                        before = target[idx].get(k)
                        target[idx][k] = v
                        changes.append(f"Registro {key}={needle}, {k}: "
                                       f"'{_short(before)}' → '{_short(v)}'")
        elif name == "substituir_texto":
            find = str(_get(op, "de", "find", default="") or "")
            replace = str(_get(op, "para", "replace", default="") or "")
            text = json.dumps(root, ensure_ascii=False)
            if not find or find not in text:
                raise ValueError(f"Texto '{find}' não encontrado no JSON.")
            root = json.loads(text.replace(find, replace))
            changes.append(f"'{_short(find)}' → '{_short(replace)}'")
        else:
            raise _unsupported(fmt, name)
    out = json.dumps(root, ensure_ascii=False, indent=2).encode("utf-8")
    json.loads(out)  # valida o resultado antes de entregar
    return out, "json", changes, []


def _edit_text(fmt, data, ops, _extra):
    text = data.decode("utf-8-sig", errors="ignore")
    changes: List[str] = []
    for op in ops:
        name = _op_name(op)
        if name == "substituir_texto":
            find = str(_get(op, "de", "find", default="") or "")
            replace = str(_get(op, "para", "replace", default="") or "")
            if not find or find not in text:
                raise ValueError(f"Texto '{find}' não encontrado no arquivo.")
            count = text.count(find)
            text = text.replace(find, replace)
            changes.append(f"'{_short(find)}' → '{_short(replace)}' "
                           f"({count} ocorrência(s))")
        elif name == "acrescentar":
            addition = str(_get(op, "texto", "text", default="") or "")
            if not addition:
                raise ValueError("acrescentar precisa de 'texto'.")
            position = _fold(_get(op, "posicao", default="fim"))
            if position in ("inicio", "comeco", "topo"):
                text = addition.rstrip() + "\n\n" + text
                changes.append(f"Texto acrescentado no início: "
                               f"'{_short(addition)}'")
            else:
                text = text.rstrip() + "\n\n" + addition.rstrip() + "\n"
                changes.append(f"Texto acrescentado no fim: "
                               f"'{_short(addition)}'")
        elif name == "adicionar_secao":
            title = str(_get(op, "titulo", "title", default="") or "")
            body = str(_get(op, "texto", "conteudo", "text", default="") or "")
            if not title and not body:
                raise ValueError("adicionar_secao precisa de 'titulo'/'texto'.")
            level = int(_get(op, "nivel", "level", default=2) or 2)
            heading = ("#" * max(1, min(level, 6)) + " " + title) \
                if fmt == "md" and title else title
            text = text.rstrip() + "\n\n" + heading + \
                ("\n\n" + body if body else "") + "\n"
            changes.append(f"Seção '{_short(title)}' adicionada")
        elif name == "inserir_apos":
            anchor = str(_get(op, "apos", "depois_de", "ancora",
                              default="") or "")
            addition = str(_get(op, "texto", "text", default="") or "")
            if not anchor or anchor not in text:
                raise ValueError(f"Trecho âncora '{anchor}' não encontrado.")
            text = text.replace(anchor, anchor + "\n" + addition, 1)
            changes.append(f"Texto inserido após '{_short(anchor)}'")
        elif name == "remover_linhas":
            needle = str(_get(op, "contendo", "texto", "de",
                              default="") or "")
            if not needle:
                raise ValueError("remover_linhas precisa de 'contendo'.")
            lines = text.splitlines()
            kept = [l for l in lines if _fold(needle) not in _fold(l)]
            if len(kept) == len(lines):
                raise ValueError(f"Nenhuma linha contendo '{needle}'.")
            changes.append(f"{len(lines) - len(kept)} linha(s) removida(s) "
                           f"contendo '{_short(needle)}'")
            text = "\n".join(kept) + "\n"
        elif name in ("adicionar_linha", "adicionar_linhas"):
            rows = _get(op, "linhas", "rows") or \
                [_get(op, "texto", "valores", default="")]
            for row in rows:
                line = " | ".join(str(v) for v in row) \
                    if isinstance(row, (list, tuple)) else str(row)
                text = text.rstrip() + "\n" + line + "\n"
                changes.append(f"Linha adicionada: '{_short(line)}'")
        else:
            raise _unsupported(fmt, name)
    return text.encode("utf-8"), fmt, changes, []


# ---------------------------------------------------------------------------
# PDF (pypdf + reportlab para carimbo)
# ---------------------------------------------------------------------------

def _pdf_reader(data: bytes):
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError(
            "Edição de PDF indisponível neste servidor (biblioteca pypdf "
            "ausente). Instale as dependências do backend e reinicie.") from exc
    try:
        return PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise ValueError(f"Não consegui abrir este PDF: {exc}") from exc


def _page_numbers(op, total: int) -> List[int]:
    raw = _get(op, "paginas", "pages", "pagina", "page")
    if raw is None:
        return list(range(total))
    if isinstance(raw, (int, float)):
        raw = [int(raw)]
    if isinstance(raw, str):
        pages = []
        for part in raw.replace(";", ",").split(","):
            part = part.strip()
            if "-" in part:
                start, end = part.split("-", 1)
                pages += list(range(int(start), int(end) + 1))
            elif part:
                pages.append(int(part))
        raw = pages
    result = []
    for page in raw:
        number = int(page)
        if not 1 <= number <= total:
            raise ValueError(f"Página {number} não existe "
                             f"(o PDF tem {total} página(s)).")
        result.append(number - 1)
    return result


def _pdf_stamp(text: str, width: float, height: float,
               x: float, y: float, size: float):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    from pypdf import PdfReader
    buf = io.BytesIO()
    page_w, page_h = (width or A4[0]), (height or A4[1])
    pdf = canvas.Canvas(buf, pagesize=(page_w, page_h))
    pdf.setFont("Helvetica-Bold", size)
    for i, line in enumerate(str(text).split("\n")):
        pdf.drawString(x, y - i * (size + 4), line)
    pdf.save()
    return PdfReader(io.BytesIO(buf.getvalue())).pages[0]


def _edit_pdf(fmt, data, ops, extra_files):
    from pypdf import PdfWriter
    reader = _pdf_reader(data)
    total = len(reader.pages)
    changes: List[str] = []
    warnings: List[str] = []
    current = data
    for op in ops:
        name = _op_name(op)
        reader = _pdf_reader(current)
        total = len(reader.pages)
        writer = PdfWriter()
        if name == "preencher_formulario":
            fields = _get(op, "campos", "fields", "valores") or {}
            if not isinstance(fields, dict) or not fields:
                raise ValueError("preencher_formulario precisa de 'campos' "
                                 "{nome_do_campo: valor}.")
            existing = reader.get_fields() or {}
            if not existing:
                raise ValueError(
                    "Este PDF não tem campos de formulário preenchíveis. "
                    "Posso adicionar o texto como carimbo na página "
                    "(adicionar_texto) ou gerar um novo PDF com o conteúdo.")
            unknown = [k for k in fields if k not in existing]
            if unknown:
                raise ValueError(
                    "Campo(s) inexistente(s) neste PDF: "
                    + ", ".join(unknown) + ". Campos disponíveis: "
                    + ", ".join(sorted(existing)[:20]))
            writer = PdfWriter(clone_from=io.BytesIO(current))
            for page in writer.pages:
                writer.update_page_form_field_values(
                    page, {k: str(v) for k, v in fields.items()},
                    auto_regenerate=False)
            changes.append("Formulário preenchido: "
                           + ", ".join(f"{k}={_short(v)}"
                                       for k, v in fields.items()))
        elif name == "adicionar_texto":
            text = str(_get(op, "texto", "text", default="") or "")
            if not text:
                raise ValueError("adicionar_texto precisa de 'texto'.")
            targets = _page_numbers(
                {**op, "paginas": _get(op, "paginas", "pagina",
                                       default=total)}, total) \
                if _get(op, "paginas", "pagina") is not None else [total - 1]
            x = float(_get(op, "x", default=40) or 40)
            y = float(_get(op, "y", default=60) or 60)
            size = float(_get(op, "tamanho", "size", default=12) or 12)
            writer = PdfWriter(clone_from=io.BytesIO(current))
            for i, page in enumerate(writer.pages):
                if i in targets:
                    box = page.mediabox
                    stamp = _pdf_stamp(text, float(box.width),
                                       float(box.height), x, y, size)
                    page.merge_page(stamp)
            changes.append(f"Texto/carimbo '{_short(text)}' adicionado "
                           f"na(s) página(s) "
                           + ", ".join(str(t + 1) for t in targets))
        elif name == "extrair_paginas":
            targets = _page_numbers(op, total)
            if not targets:
                raise ValueError("Informe as páginas a extrair (ex.: [1, 3] "
                                 "ou '1-3').")
            for i in targets:
                writer.add_page(reader.pages[i])
            changes.append("Páginas extraídas: "
                           + ", ".join(str(t + 1) for t in targets)
                           + f" de {total}")
        elif name == "juntar":
            names = _get(op, "arquivos", "com", "files") or []
            if isinstance(names, str):
                names = [names]
            if not names:
                raise ValueError("juntar precisa de 'arquivos' com os nomes "
                                 "dos outros PDFs anexados.")
            for page in reader.pages:
                writer.add_page(page)
            for other_name in names:
                other = None
                for key, blob in (extra_files or {}).items():
                    if _fold(key) == _fold(other_name):
                        other = blob
                        break
                if other is None:
                    raise ValueError(
                        f"Arquivo '{other_name}' não encontrado entre os "
                        "anexos desta conversa para juntar.")
                other_reader = _pdf_reader(other)
                for page in other_reader.pages:
                    writer.add_page(page)
                changes.append(f"PDF '{other_name}' juntado "
                               f"({len(other_reader.pages)} página(s))")
        elif name == "substituir_texto":
            find = str(_get(op, "de", "find", default="") or "")
            replace = str(_get(op, "para", "replace", default="") or "")
            if not find:
                raise ValueError("substituir_texto precisa de 'de' e 'para'.")
            text = "\n\n".join((page.extract_text() or "")
                               for page in reader.pages).strip()
            if not text:
                raise ValueError(
                    "Este PDF não tem texto extraível (provavelmente é "
                    "digitalizado como imagem); não consigo editar o "
                    "conteúdo dele sem OCR. Posso adicionar carimbo/"
                    "assinatura ou extrair páginas.")
            if find not in text:
                raise ValueError(f"Texto '{find}' não encontrado no PDF.")
            import mi_files
            current = mi_files.create_file(
                "pdf", content=text.replace(find, replace))
            changes.append(f"'{_short(find)}' → '{_short(replace)}' "
                           f"({text.count(find)} ocorrência(s))")
            warnings.append(
                "Edição de conteúdo de PDF: gerei um novo PDF a partir do "
                "texto extraído, então o layout original (fontes, "
                "posições, imagens) pode mudar. Confira antes de enviar.")
            continue
        else:
            raise _unsupported(fmt, name)
        out = io.BytesIO()
        writer.write(out)
        current = out.getvalue()
    return current, "pdf", changes, warnings


# ---------------------------------------------------------------------------
# Imagem (Pillow)
# ---------------------------------------------------------------------------

def _edit_image(fmt, data, ops):
    from PIL import Image, ImageDraw
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        raise ValueError(f"Não consegui abrir esta imagem: {exc}") from exc
    changes: List[str] = []
    out_ext = "jpg" if fmt in ("jpg", "jpeg") else fmt
    for op in ops:
        name = _op_name(op)
        before = f"{image.width}x{image.height}"
        if name == "redimensionar":
            width = _get(op, "largura", "width")
            height = _get(op, "altura", "height")
            scale = _get(op, "escala", "percentual", "scale")
            if scale:
                factor = float(scale) / 100.0 if float(scale) > 3 \
                    else float(scale)
                width = max(1, round(image.width * factor))
                height = max(1, round(image.height * factor))
            elif width and not height:
                height = max(1, round(image.height * int(width) / image.width))
            elif height and not width:
                width = max(1, round(image.width * int(height) / image.height))
            if not width or not height:
                raise ValueError("redimensionar precisa de 'largura', "
                                 "'altura' ou 'escala' (percentual).")
            image = image.resize((int(width), int(height)),
                                 Image.LANCZOS)
            changes.append(f"Redimensionada de {before} para "
                           f"{image.width}x{image.height}")
        elif name == "recortar":
            box = _get(op, "caixa", "box")
            if box and len(box) == 4:
                left, top, right, bottom = [int(v) for v in box]
            else:
                left = int(_get(op, "x", "esquerda", default=0) or 0)
                top = int(_get(op, "y", "topo", default=0) or 0)
                width = _get(op, "largura", "width")
                height = _get(op, "altura", "height")
                right = int(_get(op, "direita", "right",
                                 default=(left + int(width)) if width
                                 else image.width))
                bottom = int(_get(op, "baixo", "bottom",
                                  default=(top + int(height)) if height
                                  else image.height))
            if not (0 <= left < right <= image.width
                    and 0 <= top < bottom <= image.height):
                raise ValueError(
                    f"Recorte fora da imagem ({before}): "
                    f"({left},{top})-({right},{bottom}).")
            image = image.crop((left, top, right, bottom))
            changes.append(f"Recortada de {before} para "
                           f"{image.width}x{image.height}")
        elif name == "girar":
            degrees = float(_get(op, "graus", "angulo", "degrees",
                                 default=90) or 90)
            image = image.rotate(-degrees, expand=True)
            changes.append(f"Girada {degrees:g}° ({image.width}x"
                           f"{image.height})")
        elif name == "converter":
            target = _fold(_get(op, "formato", "para", "format",
                                default="png")).lstrip(".")
            if target == "jpeg":
                target = "jpg"
            if target not in ("jpg", "png", "webp", "gif", "bmp"):
                raise ValueError(f"Formato de imagem não suportado: {target}.")
            out_ext = target
            changes.append(f"Convertida para {target.upper()}")
        elif name in ("anotar", "seta"):
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA")
            draw = ImageDraw.Draw(image)
            color = str(_get(op, "cor", "color", default="red"))
            width = int(_get(op, "espessura", default=4) or 4)
            if name == "anotar":
                text = str(_get(op, "texto", "text", default="") or "")
                if not text:
                    raise ValueError("anotar precisa de 'texto'.")
                x = int(_get(op, "x", default=20) or 20)
                y = int(_get(op, "y", default=20) or 20)
                draw.rectangle([x - 4, y - 4,
                                x + 8 * len(text) + 8, y + 22],
                               fill=(255, 255, 255))
                draw.text((x, y), text, fill=color)
                changes.append(f"Anotação '{_short(text)}' adicionada")
            else:
                start = _get(op, "de", "inicio", "from") or [20, 20]
                end = _get(op, "para", "fim", "to") or \
                    [image.width - 20, image.height - 20]
                x1, y1 = int(start[0]), int(start[1])
                x2, y2 = int(end[0]), int(end[1])
                draw.line([x1, y1, x2, y2], fill=color, width=width)
                draw.ellipse([x2 - 8, y2 - 8, x2 + 8, y2 + 8], fill=color)
                changes.append("Seta/marcador adicionado")
        elif name == "substituir_texto":
            raise ValueError(
                "Imagem não tem texto editável; posso anotar por cima "
                "(anotar), recortar, girar ou converter. Edição "
                "generativa de imagem não é feita aqui.")
        else:
            raise _unsupported(fmt, name)
    out = io.BytesIO()
    save_image = image
    if out_ext == "jpg" and save_image.mode not in ("RGB", "L"):
        background = Image.new("RGB", save_image.size, (255, 255, 255))
        if save_image.mode in ("RGBA", "LA"):
            background.paste(save_image, mask=save_image.split()[-1])
        else:
            background.paste(save_image.convert("RGB"))
        save_image = background
    save_image.save(out, format={"jpg": "JPEG"}.get(out_ext, out_ext.upper()))
    return out.getvalue(), out_ext, changes, []
