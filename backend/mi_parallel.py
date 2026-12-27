"""Confirmação prévia + tarefas paralelas da MI (frente 1).

Três peças puras/testáveis, sem rede nem banco:

1. ``classify_request`` — decide, ANTES de qualquer ferramenta/modelo, se
   a mensagem é pergunta simples (responde direto, sem cerimônia), tarefa
   (começa com confirmação curta de entendimento) ou pedido ambíguo
   (confirma o entendimento e pergunta só o que falta, sem executar).
2. ``classify_followup`` — com tarefas rodando, decide o encaixe da nova
   mensagem: complemento vira *steering* na tarefa em andamento (sem
   reiniciar nem perder checkpoint), assunto novo vira tarefa paralela e
   pergunta rápida responde na hora sem interromper nada.
3. ``TaskRegistry`` — registro em memória das tarefas de chat do usuário:
   limite de simultâneas (env ``MI_MAX_PARALLEL_TASKS``, padrão 3), fila
   FIFO com posição visível, pausar/continuar/finalizar independentes,
   steering pendente consumido pelo loop da tarefa entre etapas e
   aprovações sempre ligadas ao id da tarefa. O campo ``executor``
   (``"cloud"``/``"pc"``) já existe no cartão; quem decide/preenche é a
   frente 2 (executor híbrido) — aqui ele nasce ``None``.

O registro é por processo (o backend roda um processo); ``mi_module``
espelha cada tarefa no Mongo (``mi_chat_tasks``) para listagem após
restart/fechar a tela. A fila/limite valem dentro do processo.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
import unicodedata
import uuid
from typing import Any, Dict, List, Optional

ACTIVE_STATUSES = ("queued", "running", "paused", "awaiting_approval")
TERMINAL_STATUSES = ("completed", "error", "cancelled")


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize(
        "NFKD", str(text or "").lower())
        if unicodedata.category(c) != "Mn")


def max_parallel_tasks(env: Optional[Dict[str, str]] = None) -> int:
    """Limite de tarefas simultâneas por usuário (env, padrão 3)."""
    raw = (env if env is not None else os.environ).get(
        "MI_MAX_PARALLEL_TASKS", "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 3
    return max(1, min(10, value))


# ---------------------------------------------------------------------------
# 1) Confirmação antes de executar
# ---------------------------------------------------------------------------

# Imperativo -> infinitivo para a confirmação soar como entendimento
# ("Vou gerar o relatório..."), nunca como preparo interno.
_VERB_INFINITIVE = {
    "gere": "gerar", "gera": "gerar", "monte": "montar", "monta": "montar",
    "crie": "criar", "cria": "criar", "envie": "enviar", "envia": "enviar",
    "mande": "mandar", "manda": "mandar", "abra": "abrir", "abre": "abrir",
    "acesse": "acessar", "consulte": "consultar", "consulta": "consultar",
    "verifique": "verificar", "verifica": "verificar", "liste": "listar",
    "lista": "listar", "busque": "buscar", "busca": "buscar",
    "faca": "fazer", "faz": "fazer", "atualize": "atualizar",
    "cadastre": "cadastrar", "registre": "registrar",
    "sincronize": "sincronizar", "edite": "editar", "exclua": "excluir",
    "apague": "apagar", "baixe": "baixar", "leia": "ler",
    "resuma": "resumir", "compare": "comparar", "calcule": "calcular",
    "agende": "agendar", "imprima": "imprimir", "preencha": "preencher",
    "assine": "assinar", "responda": "responder", "confira": "conferir",
    "veja": "ver", "olhe": "olhar", "puxe": "puxar", "traga": "trazer",
    "prepare": "preparar", "organize": "organizar", "exporte": "exportar",
    "converta": "converter", "corrija": "corrigir", "altere": "alterar",
    "mude": "mudar", "adicione": "adicionar", "inclua": "incluir",
    "remova": "remover", "cancele": "cancelar", "reagende": "reagendar",
    "monitore": "monitorar", "avise": "avisar", "lembre": "lembrar",
}
_POLITE_PREFIX = re.compile(
    r"^\s*(por favor|pfv|mi|ei mi|ola mi|oi mi)[\s,]*", re.I)
_WANT_PREFIX = re.compile(
    r"^\s*(eu\s+)?(quero|preciso|gostaria|pode|poderia|consegue|"
    r"me\s+ajuda\s+a|ajuda\s+a)\s+(que\s+voce\s+|voce\s+)?", re.I)

# Pedidos de ação sem objeto/destinatário identificável: perguntar só o
# que falta em vez de executar no escuro. Estreito de propósito.
_AMBIGUOUS_PATTERNS = [
    (re.compile(r"^\s*(manda|envia|envie|mande)\s+(uma\s+)?mensagem\s*"
                r"(pra|para)?\s*(ele|ela|eles|elas|o cliente|a cliente)?"
                r"\s*[.!?]?\s*$"),
     "pra quem eu mando a mensagem e o que ela deve dizer?"),
    (re.compile(r"^\s*(gera|gere|monta|monte|faz|faca)\s+(o\s+|um\s+)?"
                r"relatorio\s*[.!?]?\s*$"),
     "relatório de quê exatamente — quais OSs/período você quer nele?"),
    (re.compile(r"^\s*(abre|abra|acessa|acesse|entra|entre)\s+"
                r"(no\s+|o\s+|a\s+)?(site|portal|sistema)\s*[.!?]?\s*$"),
     "qual site/portal você quer que eu abra?"),
    (re.compile(r"^\s*(cancela|cancele|reagenda|reagende|exclui|exclua|"
                r"apaga|apague)\s+(a\s+|o\s+)?(os|visita|tarefa)?\s*"
                r"[.!?]?\s*$"),
     "qual OS/visita exatamente você quer que eu altere?"),
]

_SIMPLE_INTENTS = {"saudacao", "memoria_listar", "memoria_aprender"}
_TASK_INTENTS = {"consulta_dados", "acao", "navegador", "arquivo",
                 "agendamento", "whatsapp", "web", "memoria_esquecer"}


def _clean_request(text: str) -> str:
    clean = " ".join(str(text or "").split()).strip(" .!?")
    clean = _POLITE_PREFIX.sub("", clean)
    clean = _WANT_PREFIX.sub("", clean)
    return clean.strip(" .!?")


def task_title(text: str, limit: int = 80) -> str:
    clean = _clean_request(text)
    if not clean:
        return "Tarefa da MI"
    title = clean[0].upper() + clean[1:]
    return title if len(title) <= limit else title[:limit - 1].rstrip() + "…"


def confirmation_text(text: str, *, queued_position: int = 0) -> str:
    """Confirmação curta de entendimento, sem expor preparo interno."""
    clean = _clean_request(text)
    if clean.lower().startswith("leia os"):
        # Texto gerado p/ anexos: confirma só a leitura, com os nomes.
        clean = re.sub(r", reconheça cada um pelo nome e resuma o "
                       r"conteúdo de todos$", "", clean)
    words = clean.split()
    if words:
        first = fold(words[0])
        if first in _VERB_INFINITIVE:
            words[0] = _VERB_INFINITIVE[first]
            clean = " ".join(words)
            body = f"Vou {clean[0].lower() + clean[1:]}"
        elif re.search(r"\?$", str(text or "").strip()) or fold(words[0]) in (
                "quantas", "quantos", "qual", "quais", "quando", "onde",
                "quem", "como", "porque", "por"):
            body = f"Vou consultar isso pra você: {clean}"
        else:
            body = f"Vou cuidar disso: {clean}"
    else:
        body = "Vou cuidar disso"
    if queued_position:
        return (f"Entendi. {body}. Já tem tarefa rodando, então esta "
                f"entrou na fila (posição {queued_position}) e começa "
                "assim que liberar — te aviso quando terminar.")
    return f"Entendi. {body} e te aviso quando terminar."


def classify_request(text: str, intent: Optional[Dict[str, Any]] = None,
                     *, has_attachment: bool = False,
                     is_fast_path: bool = False) -> Dict[str, Any]:
    """simple | task | ambiguous (+ confirmação/título/pergunta)."""
    intent = intent or {}
    name = intent.get("intent") or "geral"
    folded = fold(text)
    title = task_title(text)

    if intent.get("ambiguous"):
        return {"kind": "ambiguous", "title": title,
                "confirmation": None,
                "clarification": (
                    "Entendi que você quer que eu resolva algo — só me "
                    "diz o quê exatamente: qual OS, roteiro, arquivo ou "
                    "tarefa? Aí eu já começo.")}
    for pattern, missing in _AMBIGUOUS_PATTERNS:
        if pattern.match(folded) and not has_attachment:
            return {"kind": "ambiguous", "title": title,
                    "confirmation": None,
                    "clarification": f"Entendi — só falta um detalhe: "
                                     f"{missing}"}
    if name in _SIMPLE_INTENTS and not has_attachment:
        return {"kind": "simple", "title": title, "confirmation": None,
                "clarification": None}
    if is_fast_path and not has_attachment:
        return {"kind": "simple", "title": title, "confirmation": None,
                "clarification": None}
    if name in _TASK_INTENTS or has_attachment \
            or intent.get("complexity", 1) >= 2:
        return {"kind": "task", "title": title,
                "confirmation": confirmation_text(text),
                "clarification": None}
    # Pergunta geral sem dados/ação: responde direto, sem cerimônia.
    return {"kind": "simple", "title": title, "confirmation": None,
            "clarification": None}


# ---------------------------------------------------------------------------
# 2) Encaixe da nova mensagem com tarefas rodando
# ---------------------------------------------------------------------------

_STEERING_CUES = re.compile(
    r"\b(inclui|inclua|incluir|adiciona|adicione|acrescenta|acrescente|"
    r"alem disso|tambem (inclui|coloca|considera|pega|traz)|"
    r"nesse relatorio|nessa tarefa|na mesma tarefa|no mesmo relatorio|"
    r"muda para|troca para|altera para|considera tambem|"
    r"filtra|filtrando|so (os|as|o|a) de|sem (os|as) de|"
    r"na verdade|corrige|corrigindo|ajusta|ajuste|"
    r"ordenado por|agrupado por|separado por)\b")
_STATUS_QUESTION = re.compile(
    r"\b(como (esta|vai|anda)|andamento|terminou|acabou|concluiu|"
    r"ja (terminou|acabou|fez)|status|progresso|falta muito|"
    r"o que (voce )?esta fazendo|quais tarefas)\b")
_QUICK_QUESTION = re.compile(
    r"^\s*(que horas|qual (e )?a data|que dia|obrigad|valeu|"
    r"oi|ola|bom dia|boa tarde|boa noite)\b")
_STOPWORDS = set(
    "para com sem uma uns umas dos das que voce isso essa esse esta "
    "tarefa relatorio lista gerar monte faca quero preciso pode".split())


def _title_tokens(title: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]{4,}", fold(title))
            if t not in _STOPWORDS}


def classify_followup(text: str, active_tasks: List[Dict[str, Any]],
                      intent: Optional[Dict[str, Any]] = None,
                      *, has_attachment: bool = False,
                      is_fast_path: bool = False) -> Dict[str, Any]:
    """steering | parallel | quick_answer (+ tarefa alvo do steering).

    Sem tarefa ativa o encaixe é sempre ``parallel`` (o chamador decide
    simples/tarefa/ambíguo por ``classify_request``).
    """
    running = [t for t in active_tasks
               if t.get("status") in ("queued", "running", "paused")]
    if not running:
        return {"decision": "parallel", "task_id": None,
                "reason": "sem tarefa ativa"}
    folded = fold(text)
    if _STATUS_QUESTION.search(folded) and not _STEERING_CUES.search(folded):
        return {"decision": "quick_answer", "task_id": None,
                "reason": "pergunta de andamento"}
    # Complemento explícito: steering na tarefa certa. Se o texto cita o
    # assunto de uma tarefa específica, é ela; senão, a mais recente.
    if _STEERING_CUES.search(folded) and not has_attachment:
        tokens = set(re.findall(r"[a-z0-9]{4,}", folded))
        scored = [(len(tokens & _title_tokens(t.get("title") or "")), t)
                  for t in running]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if scored and scored[0][0] > 0 and (
                len(scored) == 1 or scored[0][0] > scored[1][0]):
            target = scored[0][1]
        else:
            target = max(running, key=lambda t: t.get("seq") or 0)
        return {"decision": "steering", "task_id": target["id"],
                "reason": "complemento da tarefa em andamento"}
    request = classify_request(text, intent,
                               has_attachment=has_attachment,
                               is_fast_path=is_fast_path)
    if request["kind"] == "simple" or _QUICK_QUESTION.search(folded):
        return {"decision": "quick_answer", "task_id": None,
                "reason": "pergunta rápida"}
    return {"decision": "parallel", "task_id": None,
            "reason": "assunto novo"}


def steering_confirmation(task: Dict[str, Any], text: str) -> str:
    title = task.get("title") or "em andamento"
    return (f"Entendi — incluí na tarefa “{title}”: "
            f"{_clean_request(text)}. Ela continua de onde está, sem "
            "reiniciar, e te aviso quando terminar.")


def status_answer(active_tasks: List[Dict[str, Any]]) -> str:
    running = [t for t in active_tasks
               if t.get("status") in ACTIVE_STATUSES]
    if not running:
        return "Nenhuma tarefa rodando agora — pode pedir a próxima."
    lines = []
    for task in running:
        status = {"queued": f"na fila (posição "
                            f"{task.get('queue_position') or '?'})",
                  "running": "rodando", "paused": "pausada",
                  "awaiting_approval": "aguardando sua aprovação"}.get(
                      task.get("status"), task.get("status"))
        stage = task.get("label") or task.get("stage") or ""
        where = {"cloud": "executando no navegador da MI",
                 "pc": "executando no seu PC",
                 "local": "executando no seu PC"}.get(
                     str(task.get("executor") or "").lower(), "")
        lines.append(f"• {task.get('title') or 'Tarefa'} — {status}"
                     + (f" ({stage})" if stage else "")
                     + (f" — {where}" if where else ""))
    return "Andamento das tarefas:\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# 3) Registro de tarefas paralelas (limite + fila + steering + pausa)
# ---------------------------------------------------------------------------

class TaskRegistry:
    """Tarefas de chat por usuário, com fila e steering consumível.

    ``checkpoint(task_id)`` é o ponto que o loop da tarefa chama entre
    etapas: espera enquanto a tarefa está na fila/pausada (sem perder o
    que já foi feito) e devolve os complementos (steering) pendentes,
    marcando-os como consumidos uma única vez.
    """

    def __init__(self, limit_fn=max_parallel_tasks):
        self._limit_fn = limit_fn
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._seq = 0

    # -- leitura ------------------------------------------------------
    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = self._tasks.get(task_id)
        return self._snapshot(task) if task else None

    def list_for_user(self, email: str,
                      conversation_id: Optional[str] = None,
                      *, include_terminal: bool = True
                      ) -> List[Dict[str, Any]]:
        rows = [t for t in self._tasks.values()
                if t["user_email"] == email
                and (conversation_id is None
                     or t.get("conversation_id") == conversation_id)
                and (include_terminal
                     or t["status"] in ACTIVE_STATUSES)]
        rows.sort(key=lambda t: t["seq"], reverse=True)
        return [self._snapshot(t) for t in rows]

    def active_for_user(self, email: str,
                        conversation_id: Optional[str] = None
                        ) -> List[Dict[str, Any]]:
        return self.list_for_user(email, conversation_id,
                                  include_terminal=False)

    def _snapshot(self, task: Dict[str, Any]) -> Dict[str, Any]:
        snap = {k: v for k, v in task.items()
                if k not in ("asyncio_task",)}
        snap["steering"] = [dict(s) for s in task["steering"]]
        snap["approvals"] = [dict(a) for a in task["approvals"]]
        snap["queue_position"] = self._queue_position(task)
        snap["steering_pending"] = sum(
            1 for s in task["steering"] if not s["consumed"])
        return snap

    def _queue_position(self, task: Dict[str, Any]) -> int:
        if task["status"] != "queued":
            return 0
        queued = sorted(
            (t for t in self._tasks.values()
             if t["user_email"] == task["user_email"]
             and t["status"] == "queued"),
            key=lambda t: t["seq"])
        for index, row in enumerate(queued, start=1):
            if row["id"] == task["id"]:
                return index
        return 0

    def _running_count(self, email: str) -> int:
        return sum(1 for t in self._tasks.values()
                   if t["user_email"] == email
                   and t["status"] == "running")

    # -- ciclo de vida --------------------------------------------------
    def register(self, *, task_id: str, user_email: str,
                 conversation_id: Optional[str], title: str,
                 confirmation: str = "",
                 executor: Optional[str] = None) -> Dict[str, Any]:
        """Admite a tarefa: rodando se há vaga, senão fila com posição."""
        self._seq += 1
        now = time.time()
        task = {
            "id": task_id, "run_id": task_id, "kind": "chat",
            "user_email": user_email,
            "conversation_id": conversation_id,
            "title": title, "task": title,
            "confirmation": confirmation,
            "status": "queued", "stage": "queued",
            "label": "Na fila" ,
            # Frente 2 preenche: "cloud" (nuvem) ou "pc".
            "executor": executor,
            "steering": [], "approvals": [],
            "checkpoint": {"stage": "queued", "label": "Na fila"},
            "seq": self._seq, "created_at": now, "updated_at": now,
            "asyncio_task": None,
        }
        self._tasks[task_id] = task
        self._promote(user_email)
        self._notify()
        return self._snapshot(task)

    def attach_asyncio_task(self, task_id: str, asyncio_task) -> None:
        task = self._tasks.get(task_id)
        if task:
            task["asyncio_task"] = asyncio_task

    def asyncio_task(self, task_id: str):
        task = self._tasks.get(task_id)
        return task.get("asyncio_task") if task else None

    def _promote(self, email: str) -> None:
        """Sobe da fila (FIFO) enquanto houver vaga no limite."""
        limit = self._limit_fn()
        while self._running_count(email) < limit:
            queued = sorted(
                (t for t in self._tasks.values()
                 if t["user_email"] == email and t["status"] == "queued"),
                key=lambda t: t["seq"])
            if not queued:
                return
            nxt = queued[0]
            nxt["status"] = "running"
            nxt["stage"] = "running"
            nxt["label"] = "Executando"
            nxt["updated_at"] = time.time()

    def update_stage(self, task_id: str, stage: str, label: str,
                     detail: str = "") -> Optional[Dict[str, Any]]:
        task = self._tasks.get(task_id)
        if not task or task["status"] in TERMINAL_STATUSES:
            return None
        task["stage"] = stage
        task["label"] = label
        task["checkpoint"] = {"stage": stage, "label": label,
                              "detail": detail[:240]}
        task["updated_at"] = time.time()
        return self._snapshot(task)

    def set_executor(self, task_id: str,
                     executor: Optional[str]) -> Optional[Dict[str, Any]]:
        """Frente 2: registra onde a tarefa executa (cloud/pc)."""
        task = self._tasks.get(task_id)
        if not task:
            return None
        task["executor"] = executor
        task["updated_at"] = time.time()
        self._notify()
        return self._snapshot(task)

    def add_steering(self, task_id: str, text: str
                     ) -> Optional[Dict[str, Any]]:
        task = self._tasks.get(task_id)
        if not task or task["status"] in TERMINAL_STATUSES:
            return None
        task["steering"].append({
            "id": str(uuid.uuid4()), "text": str(text or "").strip(),
            "at": time.time(), "consumed": False})
        task["updated_at"] = time.time()
        self._notify()
        return self._snapshot(task)

    def add_approval(self, task_id: str, approval: Dict[str, Any]
                     ) -> Optional[Dict[str, Any]]:
        """Aprovação sempre com o id da tarefa dona (nunca se mistura)."""
        task = self._tasks.get(task_id)
        if not task:
            return None
        entry = dict(approval)
        entry["task_id"] = task_id
        entry["run_id"] = task_id
        entry["task_title"] = task["title"]
        task["approvals"] = [a for a in task["approvals"]
                             if a.get("id") != entry.get("id")]
        task["approvals"].append(entry)
        task["updated_at"] = time.time()
        self._notify()
        return self._snapshot(task)

    def update_approval(self, task_id: str, approval_id: str,
                        status: str) -> Optional[Dict[str, Any]]:
        task = self._tasks.get(task_id)
        if not task:
            return None
        for entry in task["approvals"]:
            if entry.get("id") == approval_id:
                entry["status"] = status
        if task["status"] == "awaiting_approval" and not any(
                a.get("status") == "pending" for a in task["approvals"]):
            task["status"] = "completed" if status == "done" else \
                "cancelled" if status == "canceled" else task["status"]
        task["updated_at"] = time.time()
        self._notify()
        return self._snapshot(task)

    def pause(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Pausa entre etapas e libera a vaga para a fila andar."""
        task = self._tasks.get(task_id)
        if not task or task["status"] not in ("running", "queued"):
            return None
        task["status"] = "paused"
        task["stage"] = "paused"
        task["label"] = "Pausada — progresso salvo"
        task["updated_at"] = time.time()
        self._promote(task["user_email"])
        self._notify()
        return self._snapshot(task)

    def resume(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Continua de onde parou: vaga livre roda, senão volta à fila
        na frente (checkpoint e steering preservados)."""
        task = self._tasks.get(task_id)
        if not task or task["status"] != "paused":
            return None
        task["status"] = "queued"
        task["stage"] = "queued"
        task["label"] = "Na fila para continuar"
        # Frente da fila sem furar quem já esperava há mais tempo que
        # ela originalmente: mantém o seq original (FIFO justo).
        task["updated_at"] = time.time()
        self._promote(task["user_email"])
        self._notify()
        return self._snapshot(task)

    def finish(self, task_id: str, status: str = "completed",
               label: str = "") -> Optional[Dict[str, Any]]:
        """Encerra só esta tarefa e promove a próxima da fila."""
        task = self._tasks.get(task_id)
        if not task:
            return None
        if task["status"] not in TERMINAL_STATUSES:
            task["status"] = status
            task["stage"] = status
            task["label"] = label or {
                "completed": "Concluída", "error": "Interrompida com erro",
                "cancelled": "Finalizada",
                "awaiting_approval": "Aguardando sua aprovação",
            }.get(status, status)
            task["updated_at"] = time.time()
        self._promote(task["user_email"])
        self._notify()
        return self._snapshot(task)

    # -- loop da tarefa ---------------------------------------------------
    def _notify(self) -> None:
        # Sem Event compartilhado (ver checkpoint): o poll enxerga a
        # mudança de estado em até ~100ms.
        pass

    async def checkpoint(self, task_id: str,
                         poll_seconds: float = 0.2) -> List[str]:
        """Espera vaga/despausa e consome o steering pendente.

        Devolve os textos de complemento ainda não consumidos (uma vez
        só). Cancelamento da tarefa (finalizar) interrompe a espera via
        ``asyncio.CancelledError`` normalmente.
        """
        while True:
            task = self._tasks.get(task_id)
            if task is None or task["status"] in TERMINAL_STATUSES \
                    or task["status"] == "awaiting_approval":
                return []
            if task["status"] == "running":
                pending = [s for s in task["steering"]
                           if not s["consumed"]]
                for entry in pending:
                    entry["consumed"] = True
                    entry["consumed_at"] = time.time()
                if pending:
                    task["updated_at"] = time.time()
                return [s["text"] for s in pending if s["text"]]
            # queued/paused: espera mudança de estado. Poll curto em
            # vez de Event: o registro nasce fora do loop da tarefa
            # (setup das rotas) e Event amarrado a outro loop trava.
            await asyncio.sleep(min(poll_seconds, 0.1))

    def has_pending_steering(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        return bool(task) and any(not s["consumed"]
                                  for s in task["steering"])
