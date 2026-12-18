"""Create/read/edit office files for MI capabilities.

Pure byte-level helpers (CSV, XLSX, DOCX, PDF, TXT/MD/JSON) using libraries
already in the backend requirements (openpyxl, python-docx, reportlab).
PDF reading uses pdftotext when available, same as the manual indexer.
All functions bound rows/cells/text so a model call cannot explode memory.
"""
from __future__ import annotations

import csv
import io
import json
import re
import subprocess
from typing import Any, Dict, List, Optional

MAX_ROWS = 5000
MAX_COLS = 50
MAX_TEXT_CHARS = 60000

SUPPORTED = {"csv", "xlsx", "docx", "pdf", "txt", "md", "json"}


def _rows(value: Any) -> List[List[Any]]:
    rows = []
    for row in (value or [])[:MAX_ROWS]:
        if isinstance(row, dict):
            rows.append(list(row.values())[:MAX_COLS])
        elif isinstance(row, (list, tuple)):
            rows.append(list(row)[:MAX_COLS])
        else:
            rows.append([row])
    return rows


def create_file(fmt: str, *, title: str = "", content: str = "",
                rows: Optional[list] = None,
                headers: Optional[list] = None) -> bytes:
    fmt = (fmt or "").lower().strip().lstrip(".")
    if fmt not in SUPPORTED:
        raise ValueError(f"Formato não suportado: {fmt}. Use CSV, XLSX, DOCX, PDF ou TXT.")
    data_rows = _rows(rows)
    if headers:
        data_rows = [[str(h) for h in list(headers)[:MAX_COLS]]] + data_rows
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        if data_rows:
            writer.writerows(data_rows)
        else:
            writer.writerow([content])
        return buf.getvalue().encode("utf-8-sig")
    if fmt in ("txt", "md"):
        text = (f"# {title}\n\n" if title and fmt == "md" else
                (f"{title}\n\n" if title else "")) + (content or "")
        if data_rows and not content:
            text += "\n".join(" | ".join(str(c) for c in r) for r in data_rows)
        return text.encode("utf-8")
    if fmt == "json":
        payload = {"title": title, "content": content, "rows": data_rows}
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    if fmt == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = (title or "Planilha")[:31] or "Planilha"
        for row in data_rows or [[content]]:
            ws.append([c if isinstance(c, (int, float)) else str(c) for c in row])
        if data_rows:
            from openpyxl.styles import Font
            for cell in ws[1]:
                cell.font = Font(bold=True)
            ws.freeze_panes = "A2"
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()
    if fmt == "docx":
        import docx
        doc = docx.Document()
        if title:
            doc.add_heading(title, level=1)
        for paragraph in (content or "").split("\n"):
            if paragraph.strip():
                doc.add_paragraph(paragraph)
        if data_rows:
            table = doc.add_table(rows=len(data_rows),
                                  cols=max(len(r) for r in data_rows))
            table.style = "Light Grid Accent 1"
            for i, row in enumerate(data_rows):
                for j, value in enumerate(row):
                    table.cell(i, j).text = str(value)
        out = io.BytesIO()
        doc.save(out)
        return out.getvalue()
    # pdf via reportlab
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)
    from reportlab.lib import colors
    from xml.sax.saxutils import escape
    out = io.BytesIO()
    styles = getSampleStyleSheet()
    story = []
    if title:
        story += [Paragraph(escape(title), styles["Title"]), Spacer(1, 6 * mm)]
    for paragraph in (content or "").split("\n"):
        if paragraph.strip():
            story.append(Paragraph(escape(paragraph), styles["BodyText"]))
            story.append(Spacer(1, 2 * mm))
    if data_rows:
        table_data = [[Paragraph(escape(str(c)), styles["BodyText"]) for c in row]
                      for row in data_rows[:500]]
        table = Table(table_data, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a8f")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cccccc")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        story.append(table)
    if not story:
        story.append(Paragraph("(sem conteúdo)", styles["BodyText"]))
    SimpleDocTemplate(out, pagesize=A4, topMargin=15 * mm, bottomMargin=15 * mm,
                      leftMargin=15 * mm, rightMargin=15 * mm).build(story)
    return out.getvalue()


def read_file(fmt: str, data: bytes) -> Dict[str, Any]:
    fmt = (fmt or "").lower().strip().lstrip(".")
    if fmt == "csv":
        text = data.decode("utf-8-sig", errors="ignore")
        delimiter = ";" if text.count(";") >= text.count(",") else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        return {"rows": rows[:MAX_ROWS], "total_rows": len(rows),
                "text": text[:MAX_TEXT_CHARS]}
    if fmt in ("txt", "md", "json"):
        return {"text": data.decode("utf-8", errors="ignore")[:MAX_TEXT_CHARS]}
    if fmt == "xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheets = {}
        for ws in wb.worksheets[:10]:
            rows = [[c for c in row[:MAX_COLS]]
                    for row in ws.iter_rows(values_only=True)]
            sheets[ws.title] = {"rows": rows[:MAX_ROWS],
                                "total_rows": len(rows)}
        first = next(iter(sheets.values()), {"rows": [], "total_rows": 0})
        return {"sheets": sheets, "rows": first["rows"],
                "total_rows": first["total_rows"]}
    if fmt == "docx":
        import docx
        doc = docx.Document(io.BytesIO(data))
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        tables = [[[cell.text for cell in row.cells] for row in table.rows]
                  for table in doc.tables[:10]]
        return {"text": "\n".join(paragraphs)[:MAX_TEXT_CHARS],
                "paragraphs": paragraphs[:500], "tables": tables}
    if fmt == "pdf":
        try:
            proc = subprocess.run(["pdftotext", "-layout", "-", "-"], input=data,
                                  capture_output=True, timeout=60)
            text = proc.stdout.decode(errors="ignore")
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Leitura de PDF indisponível neste servidor "
                             "(pdftotext ausente ou tempo esgotado).") from exc
        if not text.strip():
            raise ValueError("Não foi possível extrair texto deste PDF "
                             "(pode ser digitalizado como imagem).")
        return {"text": text[:MAX_TEXT_CHARS], "pages": text.count("\f") + 1}
    raise ValueError(f"Formato não suportado para leitura: {fmt}.")


def edit_file(fmt: str, data: bytes, replacements: List[Dict[str, Any]]) -> bytes:
    """Apply find/replace edits, returning a new version of the file."""
    fmt = (fmt or "").lower().strip().lstrip(".")
    pairs = [(str(r.get("find") or ""), str(r.get("replace") or ""))
             for r in (replacements or []) if str(r.get("find") or "")]
    if not pairs:
        raise ValueError("Informe ao menos uma substituição (find/replace).")
    if fmt in ("txt", "md", "json", "csv"):
        text = data.decode("utf-8-sig", errors="ignore")
        for find, replace in pairs:
            text = text.replace(find, replace)
        return text.encode("utf-8-sig" if fmt == "csv" else "utf-8")
    if fmt == "docx":
        import docx
        doc = docx.Document(io.BytesIO(data))
        paragraphs = list(doc.paragraphs)
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    paragraphs += cell.paragraphs
        for find, replace in pairs:
            for paragraph in paragraphs:
                if find in paragraph.text:
                    if any(find in run.text for run in paragraph.runs):
                        for run in paragraph.runs:
                            if find in run.text:
                                run.text = run.text.replace(find, replace)
                    else:
                        full = paragraph.text.replace(find, replace)
                        for i, run in enumerate(paragraph.runs):
                            run.text = full if i == 0 else ""
        out = io.BytesIO()
        doc.save(out)
        return out.getvalue()
    if fmt == "xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data))
        for ws in wb.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str):
                        value = cell.value
                        for find, replace in pairs:
                            value = value.replace(find, replace)
                        cell.value = value
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()
    raise ValueError(f"Edição não suportada para {fmt}; crie um novo arquivo.")
