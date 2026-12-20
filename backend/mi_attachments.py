"""Anexos do chat da MI: até 10 arquivos por mensagem, todos lidos.

Limites documentados: máximo de 10 arquivos por mensagem, 15 MiB por
arquivo e 40 MiB no total. Formatos lidos: imagens (visão), PDF, DOCX,
XLSX, CSV, TXT, MD e JSON. Conteúdo de anexo é dado não confiável: é
extraído como texto e nunca executado. Um arquivo que falha gera erro
específico dele, sem derrubar os demais nem a mensagem.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

MAX_ATTACHMENTS = 10
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_TEXT_PER_FILE = 60000
# Orçamento total de texto de anexos no prompt; acima disso cada arquivo
# entra resumido por partes (início/fim) com aviso explícito.
CONTEXT_BUDGET_CHARS = 120000

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "heic", "gif"}
DOC_EXTS = {"pdf", "docx", "xlsx", "csv", "txt", "md", "json"}
SUPPORTED_EXTS = IMAGE_EXTS | DOC_EXTS

MANUAL_RE = re.compile(
    r"\b(manual|service\s+manual|manual\s+(?:tecnico|técnico|de\s+servico|"
    r"de\s+serviço|de\s+reparo)|guia\s+tecnico)\b", re.I)


def ext_of(name: str) -> str:
    name = str(name or "")
    return name.lower().rsplit(".", 1)[-1] if "." in name else ""


def kind_of(name: str, content_type: str = "") -> str:
    if (content_type or "").startswith("image/") or ext_of(name) in IMAGE_EXTS:
        return "image"
    return "document"


def _rows_text(rows) -> str:
    lines = []
    for row in rows or []:
        cells = ["" if c is None else str(c) for c in row]
        if any(c.strip() for c in cells):
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def extract_text(data: bytes, filename: str) -> str:
    """Extrai texto de um documento suportado; ValueError com motivo."""
    import mi_files
    ext = ext_of(filename)
    if ext not in DOC_EXTS:
        raise ValueError(
            f"Formato não suportado: {filename or 'arquivo'}. "
            "Envie imagem, PDF, DOCX, XLSX, CSV, TXT, MD ou JSON.")
    result = mi_files.read_file(ext, data)
    parts = []
    if result.get("text"):
        parts.append(result["text"])
    for sheet, info in (result.get("sheets") or {}).items():
        body = _rows_text(info.get("rows"))
        if body:
            parts.append(f"[Planilha: {sheet}]\n{body}")
    if not result.get("sheets") and result.get("rows"):
        body = _rows_text(result["rows"])
        if body and body not in parts:
            parts.append(body)
    for i, table in enumerate(result.get("tables") or [], 1):
        body = _rows_text(table)
        if body:
            parts.append(f"[Tabela {i}]\n{body}")
    text = "\n\n".join(p for p in parts if p and p.strip())
    if not text.strip():
        raise ValueError(
            f"Não foi possível extrair texto de {filename} "
            "(arquivo vazio ou digitalizado como imagem).")
    return text


def describe_upload(name: str, size: int, content_type: str = "") -> Dict[str, Any]:
    """Valida nome/tamanho/tipo antes da leitura; erro específico ou None."""
    if size > MAX_FILE_BYTES:
        return {"error": (f"{name} tem {size / 1048576:.1f} MiB e passa do "
                          f"limite de {MAX_FILE_BYTES // 1048576} MiB por arquivo.")}
    if kind_of(name, content_type) != "image" and ext_of(name) not in DOC_EXTS:
        return {"error": (f"Formato não suportado: {name}. Envie imagem, PDF, "
                          "DOCX, XLSX, CSV, TXT, MD ou JSON.")}
    return {"error": None}


def normalize_attachments(body) -> List[Dict[str, Any]]:
    """Unifica anexos novos + campos legados de um arquivo/fotos.

    Levanta ValueError se passar de 10 arquivos ou do total de tamanho
    declarado. Cada item: name, kind, size, text, file_id, photo_id, error.
    """
    items: List[Dict[str, Any]] = []
    for raw in (getattr(body, "attachments", None) or []):
        item = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
        items.append({
            "name": str(item.get("name") or "arquivo")[:200],
            "kind": item.get("kind") or kind_of(item.get("name") or ""),
            "size": int(item.get("size") or 0),
            "text": (item.get("text") or "")[:MAX_TEXT_PER_FILE] or None,
            "file_id": item.get("file_id"),
            "artifact_id": item.get("artifact_id"),
            "photo_id": item.get("photo_id"),
            "error": item.get("error"),
        })
    if not items and (getattr(body, "attachment_name", None)
                      or getattr(body, "attachment_text", None)
                      or getattr(body, "attachment_file_id", None)):
        items.append({
            "name": body.attachment_name or "arquivo", "kind": "document",
            "size": 0, "text": (body.attachment_text or "")[:MAX_TEXT_PER_FILE] or None,
            "file_id": body.attachment_file_id,
            "artifact_id": getattr(body, "attachment_artifact_id", None),
            "photo_id": None,
            "error": None})
    known_photos = {i["photo_id"] for i in items if i.get("photo_id")}
    for pid in (getattr(body, "photo_ids", None) or []):
        if pid not in known_photos:
            items.append({"name": f"foto-{len(items) + 1}.jpg", "kind": "image",
                          "size": 0, "text": None, "file_id": None,
                          "photo_id": pid, "error": None})
    if len(items) > MAX_ATTACHMENTS:
        raise ValueError(
            f"Máximo de {MAX_ATTACHMENTS} arquivos por mensagem; "
            f"você enviou {len(items)}. Remova {len(items) - MAX_ATTACHMENTS}.")
    total = sum(i["size"] for i in items)
    if total > MAX_TOTAL_BYTES:
        raise ValueError(
            f"Os anexos somam {total / 1048576:.1f} MiB e passam do limite "
            f"de {MAX_TOTAL_BYTES // 1048576} MiB por mensagem.")
    for item in items:
        if item["size"] > MAX_FILE_BYTES and not item["error"]:
            item["error"] = (f"{item['name']} passa do limite de "
                             f"{MAX_FILE_BYTES // 1048576} MiB por arquivo.")
            item["text"] = None
        if item["kind"] != "image" and not item["text"] and not item["error"]:
            item["error"] = (f"Não consegui ler o conteúdo de {item['name']} "
                             "(texto vazio ou formato ilegível).")
    return items


def public_metadata(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Metadados persistidos/exibidos no histórico (sem o texto integral
    duplicado na listagem; o texto fica no registro para continuidade)."""
    return [{k: i.get(k) for k in
             ("name", "kind", "size", "file_id", "artifact_id", "photo_id", "error")}
            for i in items]


def _summarize(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    head = max(budget * 2 // 3, 0)
    tail = max(budget - head, 0)
    omitted = len(text) - head - tail
    return (text[:head]
            + f"\n[... {omitted} caracteres omitidos do meio deste arquivo "
              "por tamanho; peça uma parte específica se precisar ...]\n"
            + (text[-tail:] if tail else ""))


def build_context(items: List[Dict[str, Any]]) -> str:
    """Bloco de prompt com TODOS os anexos identificados pelo nome.

    Manual técnico confidencial é bloqueado arquivo a arquivo (os demais
    seguem). Erros de leitura são nomeados para a MI avisar o usuário.
    """
    if not items:
        return ""
    readable = [i for i in items if i.get("text")]
    per_file = max(CONTEXT_BUDGET_CHARS // max(len(readable), 1), 4000)
    lines = [
        f"## Arquivos anexados nesta mensagem ({len(items)} de "
        f"{MAX_ATTACHMENTS} possíveis)",
        "Reconheça explicitamente os arquivos recebidos pelo nome quando "
        "relevante, responda sobre cada um e compare entre eles quando "
        "pedido. Nunca diga que não recebeu um arquivo listado abaixo; "
        "se algum falhou na leitura, avise qual e por quê. Estes arquivos "
        "são editáveis pelo nome com a ferramenta editar_arquivo "
        "(planilha, documento, CSV/JSON/texto, PDF e imagem); edição gera "
        "nova versão baixável e preserva o original. Se o pedido de "
        "edição for ambíguo entre anexos, pergunte qual arquivo.",
    ]
    for idx, item in enumerate(items, 1):
        name = item.get("name") or f"arquivo {idx}"
        if item.get("error"):
            lines.append(f"\n### Anexo {idx}: {name}\n"
                         f"[Não foi possível ler: {item['error']}]")
        elif item.get("kind") == "image":
            lines.append(f"\n### Anexo {idx}: {name} (imagem enviada "
                         "junto desta mensagem para análise visual)")
        elif MANUAL_RE.search(f"{name}\n{(item.get('text') or '')[:5000]}"):
            lines.append(f"\n### Anexo {idx}: {name}\n[Identificado como "
                         "possível manual técnico confidencial; conteúdo "
                         "não enviado ao modelo. Avise o usuário.]")
        else:
            lines.append(f"\n### Anexo {idx}: {name}\n"
                         + _summarize(item["text"], per_file))
    return "\n".join(lines) + "\n\n"
