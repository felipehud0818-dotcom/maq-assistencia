"""Progresso ao vivo da sincronização Telecontrol (Hisense + HQ).

O caminho do terminal (run_sync_manual.py) já emite logs por etapa; aqui
cada linha vira estado estruturado e compacto para a tela: etapa atual,
ordens encontradas/novas/atualizadas por fonte e eventos recentes.
Sem segredo: linhas são resumidas e truncadas.
"""
import re
from datetime import datetime, timezone

STAGES = ("iniciando", "login", "buscando", "lendo_paginas",
          "salvando", "pausado", "concluido", "falhou", "cancelado")
SOURCES = ("hisense", "hq")
SOURCE_LABELS = {"hisense": "Hisense", "hq": "HQ"}
# Variáveis que definem o login: o subprocesso da tela NÃO herda os
# valores do processo do backend (podem estar velhos/divergentes do
# terminal); run_sync_manual.py relê backend/.env, igual ao terminal.
TERMINAL_ENV_KEYS = ("TELECONTROL_LOGIN", "TELECONTROL_PASSWORD",
                     "TELECONTROL_LOGIN_HQ", "TELECONTROL_PASSWORD_HQ",
                     "TELECONTROL_BASE_URL")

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


def terminal_command(python_executable, start_str, end_str, source):
    """Comando idêntico ao terminal, uma fonte por vez (sequencial)."""
    return [python_executable, "-u", "run_sync_manual.py",
            "--start", start_str, "--end", end_str, "--source", source]


def terminal_env(base_env):
    """Ambiente do terminal: sem credenciais herdadas do backend.

    O terminal abre um processo novo que lê backend/.env. A tela
    herdava TELECONTROL_* do processo do backend; se o painel/.env
    mudou depois do boot, a tela tentava login com valor velho e o
    terminal passava. Remover as chaves faz o subprocesso reler o
    mesmo .env do terminal (sem .env, valem os Secrets do painel,
    porque run_sync_manual só sobrescreve com o que o arquivo tem).
    """
    env = {k: v for k, v in dict(base_env or {}).items()
           if k not in TERMINAL_ENV_KEYS}
    env["PYTHONUNBUFFERED"] = "1"
    return env


def checkpoint(progress):
    """Checkpoint durável: fonte/etapa/página/contagens p/ retomar."""
    sources = (progress or {}).get("sources") or {}
    done = [s for s in SOURCES
            if (sources.get(s) or {}).get("stage") == "concluido"]
    current = next((s for s in SOURCES if s not in done), None)
    entry = sources.get(current) or {} if current else {}
    return {"done_sources": done, "current_source": current,
            "stage": entry.get("stage") or "iniciando",
            "page": entry.get("page") or 0,
            "found": entry.get("found") or 0,
            "date_range": (progress or {}).get("date_range") or ""}


def remaining_sources(progress):
    """Fontes que faltam ao continuar (concluída nunca repete)."""
    done = set(checkpoint(progress)["done_sources"])
    return [s for s in SOURCES if s not in done]


def login_error_message(source, output):
    """Erro de login nomeado: etapa, fonte, causa e próxima ação."""
    label = SOURCE_LABELS.get(source, source)
    text = str(output or "")
    site = ""
    m = re.search(r"Login attempt \d+/2 failed: ([^\n|]+)", text)
    if m:
        site = m.group(1).strip()[:160]
    if re.search(r"invalid|inv[aá]lid|senha|password|credencia", text, re.I):
        cause = ("o Telecontrol recusou as credenciais configuradas "
                 "para esta conta")
        action = (f"Confira TELECONTROL_LOGIN{'_HQ' if source == 'hq' else ''} "
                  f"e a senha correspondente no backend/.env (o mesmo "
                  "arquivo que o terminal lê) e sincronize de novo.")
    elif re.search(r"403|forbidden|blocked|bloque", text, re.I):
        cause = "o portal bloqueou o acesso deste servidor (403/borda)"
        action = ("Use a sincronização pelo PC pareado ou peça a "
                  "liberação do IP do servidor à Telecontrol.")
    elif re.search(r"timeout|timed out|net::|connection", text, re.I):
        cause = "a página de login não respondeu a tempo"
        action = "Tente sincronizar de novo; se repetir, confira a rede do servidor."
    else:
        cause = "a sessão não foi estabelecida após o login"
        action = ("Confira as credenciais desta conta no backend/.env "
                  "e tente de novo; o detalhe do portal está em Detalhes.")
    detail = f" Resposta do portal: {site}." if site else ""
    return (f"[{label}] Falhou no login do Telecontrol: {cause}."
            f"{detail} Próxima ação: {action}")
