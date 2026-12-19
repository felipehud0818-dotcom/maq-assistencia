"""Plano em etapas + checkpoint durável das tarefas de navegador da MI.

Correção do relato do Felipe (19/12/2026): a MI dizia "a resposta do Muse
ficou incompleta, divida a tarefa em etapas menores" e, ao tentar de novo,
recomeçava do zero (reabria o navegador, relogava, repetia tudo).

Aqui ficam as regras puras (testáveis sem Mongo/modelo):
- a própria MI divide a tarefa em etapas menores executáveis;
- cada etapa concluída salva evidências no checkpoint;
- retomada continua da etapa atual, sem repetir etapas concluídas;
- resposta incompleta do modelo é continuada automaticamente com
  orçamento maior e observação compactada, nunca matando a tarefa;
- repetição da mesma URL/ação sem progresso é detectada para mudar de
  estratégia ou pausar pedindo ajuda específica.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional

MAX_INCOMPLETE_RETRIES = 4
INCOMPLETE_TOKEN_LADDER = (3000, 6000, 12000, 16000, 16000)

_REPORT_RE = re.compile(
    r"(relat[oó]rio|listar|lista|todas|todos|exportar|planilha|"
    r"quantas|quantos|levantamento|extrair|coletar)", re.IGNORECASE)
_PAGINATION_RE = re.compile(
    r"(p[aá]gina|paginas|p[aá]ginas|todas as os|todas as ordens|"
    r"per[ií]odo|m[eê]s|ano|hist[oó]rico)", re.IGNORECASE)


def _stage(key: str, title: str, goal: str) -> Dict[str, Any]:
    return {"key": key, "title": title, "goal": goal,
            "status": "pending", "evidence": [], "attempts": 0}


def build_plan(task_text: str, domains: Optional[List[str]] = None) -> Dict[str, Any]:
    """Divide a tarefa em etapas menores, sem pedir nada ao usuário."""
    text = str(task_text or "").strip()
    site = (domains or ["o site"])[0]
    stages = [
        _stage("access", f"Acessar {site} e confirmar a sessão",
               "Abrir o site na janela já aberta, aproveitar a sessão "
               "logada existente e só logar se a tela pedir."),
        _stage("locate", "Localizar a área e aplicar os filtros",
               "Navegar até a tela certa e aplicar filtros/período do pedido."),
    ]
    if _REPORT_RE.search(text):
        stages.append(_stage(
            "collect", "Coletar os dados página a página",
            "Percorrer todas as páginas/resultados salvando os dados de "
            "cada página como evidência antes de avançar."))
        if _PAGINATION_RE.search(text):
            stages.append(_stage(
                "collect_more", "Conferir páginas restantes e totais",
                "Confirmar que nenhuma página ficou faltando e que os "
                "totais batem com o que a tela mostra."))
        stages.append(_stage(
            "consolidate", "Consolidar e conferir os dados coletados",
            "Juntar tudo o que foi coletado, remover duplicidades e "
            "conferir contagens."))
    else:
        stages.append(_stage(
            "execute", "Executar a ação pedida",
            "Realizar a ação principal do pedido na tela localizada."))
        stages.append(_stage(
            "verify", "Verificar o resultado na tela",
            "Confirmar visualmente/estruturalmente que a ação surtiu efeito."))
    stages.append(_stage(
        "deliver", "Entregar o resultado ao usuário",
        "Resumir o que foi feito com as evidências coletadas."))
    return {"objective": text[:1000], "stages": stages,
            "current": 0, "version": 1}


def ensure_plan(task: Dict[str, Any]) -> Dict[str, Any]:
    plan = task.get("plan")
    if isinstance(plan, dict) and plan.get("stages"):
        return plan
    return build_plan(task.get("task") or "", task.get("domains") or [])


def current_stage(plan: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    stages = plan.get("stages") or []
    idx = int(plan.get("current") or 0)
    if 0 <= idx < len(stages):
        return stages[idx]
    return None


def progress_label(plan: Dict[str, Any]) -> str:
    stages = plan.get("stages") or []
    if not stages:
        return ""
    done = sum(1 for s in stages if s.get("status") == "done")
    current = min(int(plan.get("current") or 0) + 1, len(stages))
    if done >= len(stages):
        return f"Etapa {len(stages)} de {len(stages)} concluída"
    return f"Etapa {current} de {len(stages)}: {stages[current - 1]['title']}"


def advance_stage(plan: Dict[str, Any], summary: str = "",
                  evidence: Optional[List[str]] = None) -> Dict[str, Any]:
    """Marca a etapa atual como concluída e avança. Idempotente por etapa."""
    stages = plan.get("stages") or []
    idx = int(plan.get("current") or 0)
    if idx >= len(stages):
        return plan
    stage = stages[idx]
    stage["status"] = "done"
    stage["summary"] = str(summary or "")[:1000]
    seen = list(stage.get("evidence") or [])
    for item in evidence or []:
        text = str(item)[:500]
        if text and text not in seen:
            seen.append(text)
    stage["evidence"] = seen[-30:]
    plan["current"] = idx + 1
    if plan["current"] < len(stages):
        stages[plan["current"]]["status"] = "running"
    return plan


def plan_finished(plan: Dict[str, Any]) -> bool:
    stages = plan.get("stages") or []
    return bool(stages) and all(s.get("status") == "done" for s in stages)


def checkpoint(task: Dict[str, Any], plan: Dict[str, Any], *,
               url: str = "", active_account: str = "") -> Dict[str, Any]:
    """Checkpoint durável: tudo que uma retomada precisa para não repetir."""
    collected: List[str] = []
    for stage in plan.get("stages") or []:
        if stage.get("status") == "done":
            collected.extend(stage.get("evidence") or [])
            if stage.get("summary"):
                collected.append(stage["summary"])
    return {
        "objective": plan.get("objective") or task.get("task") or "",
        "plan": plan,
        "current_stage": int(plan.get("current") or 0),
        "progress": progress_label(plan),
        "collected": collected[-60:],
        "last_url": url or task.get("last_page_url") or "",
        "active_account": active_account
        or (task.get("active_credential") or {}).get("label") or "",
        "steps_done": int(task.get("steps") or 0),
    }


def resume_brief(task: Dict[str, Any]) -> str:
    """Texto de retomada para o modelo: continua daí, sem repetir."""
    plan = ensure_plan(task)
    ckpt = task.get("checkpoint") or checkpoint(task, plan)
    done = [s for s in plan.get("stages") or [] if s.get("status") == "done"]
    stage = current_stage(plan)
    lines = [
        "RETOMADA DE TAREFA (não recomece do zero):",
        f"Objetivo: {ckpt.get('objective') or task.get('task') or ''}",
        f"Progresso: {progress_label(plan)}",
    ]
    if done:
        lines.append("Etapas já concluídas (NÃO repita): "
                     + "; ".join(s["title"] for s in done))
    if ckpt.get("collected"):
        lines.append("Dados/evidências já coletados: "
                     + " | ".join(str(c)[:200]
                                   for c in ckpt["collected"][-15:]))
    if ckpt.get("last_url"):
        lines.append(f"Última página conhecida: {ckpt['last_url']} "
                     "(a janela continua aberta nela ou na sessão logada; "
                     "não relogue se a sessão estiver válida).")
    if ckpt.get("active_account"):
        lines.append(f"Conta ativa na sessão: {ckpt['active_account']}.")
    if stage:
        lines.append(f"Etapa atual: {stage['title']} — {stage['goal']}")
    lines.append("Continue a partir da etapa atual e chame "
                 "browser_stage_done ao concluí-la.")
    return "\n".join(lines)


def incomplete_retry_budget(attempt: int) -> int:
    idx = max(0, min(int(attempt or 0), len(INCOMPLETE_TOKEN_LADDER) - 1))
    return INCOMPLETE_TOKEN_LADDER[idx]


def should_retry_incomplete(attempt: int) -> bool:
    return int(attempt or 0) < MAX_INCOMPLETE_RETRIES


def compact_observation(observation: Dict[str, Any],
                        level: int = 1) -> Dict[str, Any]:
    """Observação menor para caber na continuação após incomplete."""
    obs = dict(observation or {})
    elements = obs.get("elements") or []
    keep = 60 if level <= 1 else 30
    obs["elements"] = elements[:keep]
    text = str(obs.get("text") or "")
    obs["text"] = text[:3000 if level <= 1 else 1200]
    tables = obs.get("tables") or []
    obs["tables"] = tables[:2]
    obs["compacted_for_retry"] = level
    return obs


def _norm(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    return "".join(c for c in value if not unicodedata.combining(c))


def loop_signature(url: str, action: str, stage_key: str = "") -> str:
    path = re.sub(r"\d+", "#", _norm(url)).split("?")[0]
    return f"{stage_key}|{path}|{_norm(action)}"


def detect_restart_loop(signatures: List[str], threshold: int = 3) -> bool:
    """Mesma URL/ação/etapa repetida sem avançar = loop de reinício."""
    if len(signatures) < threshold:
        return False
    tail = signatures[-threshold:]
    return len(set(tail)) == 1
