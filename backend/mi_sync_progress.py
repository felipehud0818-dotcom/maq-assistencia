"""Progresso ao vivo da sincronização Telecontrol (Hisense + HQ).

O caminho do terminal (run_sync_manual.py) já emite logs por etapa; aqui
cada linha vira estado estruturado e compacto para a tela: etapa atual,
ordens encontradas/novas/atualizadas por fonte e eventos recentes.
Sem segredo: linhas são resumidas e truncadas.
"""
import re
from datetime import datetime, timezone

STAGES = ("iniciando", "login", "buscando", "lendo_paginas",
          "salvando", "concluido", "falhou")

_PATTERNS = [
    (re.compile(r"Concluído: (\d+) novas, (\d+) atualizadas"), "concluido"),
    (re.compile(r"Page (\d+): extracted (\d+) orders \(total: (\d+)\)"), "lendo_paginas"),
    (re.compile(r"Successfully extracted (\d+) orders"), "salvando"),
    (re.compile(r"Scraping page (\d+)"), "lendo_paginas"),
    (re.compile(r"Login OK|Ja estava logado"), "buscando"),
    (re.compile(r"Abrindo pagina de login|Browser started"), "login"),
    (re.compile(r"Navigating to search|Setting date range|Clicking search"), "buscando"),
    (re.compile(r"Iniciando|Rodando sync manual"), "iniciando"),
]


def _now():
    return datetime.now(timezone.utc).isoformat()


def new_progress(sync_id, start_str, end_str):
    src = lambda: {"stage": "iniciando", "found": 0, "new": 0,
                   "updated": 0, "page": 0, "error": ""}
    return {"sync_id": sync_id, "status": "running",
            "date_range": f"{start_str} - {end_str}",
            "started_at": _now(), "updated_at": _now(),
            "sources": {"hisense": src(), "hq": src()},
            "events": []}


def apply_line(progress, source, line):
    """Atualiza o progresso com uma linha de log do subprocesso."""
    text = re.sub(r"\s+", " ", str(line or "")).strip()[-300:]
    if not text:
        return progress
    entry = progress["sources"].setdefault(
        source, {"stage": "iniciando", "found": 0, "new": 0,
                 "updated": 0, "page": 0, "error": ""})
    for pattern, stage in _PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        entry["stage"] = stage
        if stage == "concluido":
            entry["new"], entry["updated"] = int(m.group(1)), int(m.group(2))
            entry["found"] = max(entry["found"], entry["new"] + entry["updated"])
        elif "extracted" in text and m.lastindex == 3:
            entry["page"], entry["found"] = int(m.group(1)), int(m.group(3))
        elif "Successfully extracted" in text:
            entry["found"] = int(m.group(1))
        elif "Scraping page" in text:
            entry["page"] = int(m.group(1))
        break
    if re.search(r"\b(ERROR|Falha|failed)\b", text, re.I) and entry["stage"] != "concluido":
        entry["error"] = text[-200:]
    label = "Hisense" if source == "hisense" else "HQ"
    progress["events"] = (progress.get("events") or [])[-29:] + [
        {"at": _now(), "source": label, "text": text}]
    progress["updated_at"] = _now()
    return progress


def finish(progress, errors):
    progress["status"] = "completed_with_errors" if errors else "completed"
    for entry in progress["sources"].values():
        if entry["stage"] != "concluido":
            entry["stage"] = "falhou" if errors else "concluido"
    progress["errors"] = list(errors or [])
    progress["completed_at"] = _now()
    progress["updated_at"] = _now()
    return progress


def percent(progress):
    weights = {"iniciando": 5, "login": 20, "buscando": 40,
               "lendo_paginas": 65, "salvando": 85, "concluido": 100,
               "falhou": 100}
    vals = [weights.get(s.get("stage"), 5)
            for s in (progress.get("sources") or {}).values()] or [0]
    return round(sum(vals) / len(vals))
