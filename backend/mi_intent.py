"""Intent/complexity classifier for MI chat (pure, easily testable).

Decides, before any model round: what the user wants, which tool
groups are relevant, how much reasoning the task deserves (never so
little that the MI gets dumb) and whether a short clarification
question is truly needed. The user never has to name a tool.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional

import mi_memory


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize(
        "NFKD", str(text or "").lower())
        if unicodedata.category(c) != "Mn")


_GREETING = re.compile(
    r"^\s*(oi|ola|bom dia|boa tarde|boa noite|e ai|opa|hey|hello|"
    r"tudo bem|obrigad[oa]|valeu|beleza|ok|certo|entendi|perfeito|"
    r"show|legal|tchau|ate mais)[\s!.,]*$", re.I)
_DATA = re.compile(
    r"\b(os|oss|ordem|ordens|roteiro|roteiros|rota|cliente|tecnico|"
    r"estoque|financeiro|taxa|visita|atendimento|telecontrol|hisense|"
    r"garantia|peca|orcamento|laudo|agenda|agendamento)\b")
_ACTION = re.compile(
    r"\b(crie|criar|edite|editar|altere|alterar|exclua|excluir|"
    r"delete|envie|enviar|mande|mandar|gere|gerar|monte|montar|"
    r"atualize|atualizar|cadastre|cadastrar|registre|registrar|"
    r"sincronize|sincronizar|imprima|assine|preencha|faca|faz)\b")
_BROWSER = re.compile(
    r"\b(telecontrol|portal|site|navegador|chrome|acesse|acessar|"
    r"entre no|faca login|baixe do|no computador|windows)\b")
_FILE = re.compile(
    r"\b(arquivo|planilha|anexo|pdf|docx|xlsx|csv|documento|"
    r"relatorio|exporta|download)\b")
_SCHEDULE = re.compile(
    r"\b(agende|agendar|todo dia|toda semana|a cada \d|recorrente|"
    r"me avise quando|monitora|lembrete)\b")
_WEB = re.compile(
    r"\b(pesquise na web|busque na internet|noticia|noticias|"
    r"preco atual|cotacao|clima|https?://)\b")
_WHATSAPP = re.compile(r"\b(whatsapp|whats|zap|wpp)\b")
_CODE = re.compile(r"\b(calcul|media|estatistica|python|script)\b")
_MULTI_FRONT = re.compile(
    r"\b(os|estoque|pecas|roteiros?|financeiro|whatsapp|precos?|"
    r"fornecedores|clientes|tecnicos|garantias?|telecontrol)\b")
# Vague deictic requests with no object: only ambiguous when the
# conversation gives no referent either.
_VAGUE = re.compile(
    r"^\s*(faz|faca|resolve|arruma|ajeita|cuida|ve|verifica|confere|"
    r"manda|envia|apaga|exclui|edita|muda|altera)\s+"
    r"(isso|aquilo|la|ai|esse|essa|ele|ela)\b[^?.!]{0,30}[?.!]?\s*$"
    r"|^\s*(e\s+)?(aquela|aquele|essa|esse)\s*(la)?\s*\?\s*$"
    r"|^\s*(continua|segue|prossegue)\s*[!.]?\s*$")


def _complexity(folded: str, intent: str) -> int:
    """0 greeting, 1 simple, 2 data/action, 3 complex multi-front."""
    if intent == "saudacao":
        return 0
    score = 1
    if intent in ("consulta_dados", "acao", "navegador", "arquivo",
                  "agendamento", "whatsapp", "web"):
        score = 2
    fronts = len(set(_MULTI_FRONT.findall(folded)))
    signals = 0
    if len(folded) > 240:
        signals += 1
    if folded.count("?") >= 2 or folded.count(";") >= 2:
        signals += 1
    if len(re.findall(r"(?:^|\n)\s*(?:\d+[.)]|[-*])\s", folded)) >= 3:
        signals += 1
    if re.search(r"alem disso|tambem (quero|preciso|verifique|confira)|"
                 r"em seguida|depois (disso|verifique|confira)|"
                 r"compare|comparativo|levantamento|auditoria|"
                 r"diagnostico completo|analise completa|visao geral",
                 folded):
        signals += 1
    if fronts >= 3:
        signals += 1
    if signals >= 2 or fronts >= 4:
        score = 3
    return score


# Velocidade: medido com Muse — minimal ~1,5s, low ~5s, medium ~15s para responder.
# Conversa/consulta simples: minimal; dados e ações com ferramentas: low (as ferramentas
# trazem os fatos); só tarefas realmente multi-frente sobem para medium.
_REASONING = {0: "minimal", 1: "minimal", 2: "low", 3: "medium"}


def classify(text: str,
             history_texts: Optional[List[str]] = None,
             *, has_attachment: bool = False) -> Dict[str, Any]:
    """Classify one user message in conversation context."""
    raw = str(text or "").strip()
    folded = fold(raw)
    history = [h for h in (history_texts or []) if str(h or "").strip()]
    learned = mi_memory.detect_learning(raw)

    if mi_memory.is_memory_list_request(raw):
        intent = "memoria_listar"
    elif learned and learned.get("standalone"):
        intent = "memoria_aprender"
    elif re.search(r"\b(esquec[ae]|apag[ae].{0,30}memoria|"
                   r"remov[ae].{0,30}(regra|observacao|preferencia))\b",
                   folded):
        intent = "memoria_esquecer"
    elif _GREETING.match(folded) and not has_attachment:
        intent = "saudacao"
    elif _WHATSAPP.search(folded):
        intent = "whatsapp"
    elif _SCHEDULE.search(folded):
        intent = "agendamento"
    elif _BROWSER.search(folded) and _ACTION.search(folded):
        intent = "navegador"
    elif has_attachment or _FILE.search(folded):
        intent = "arquivo"
    elif _ACTION.search(folded) and (_DATA.search(folded)
                                     or re.search(r"\d{4,}", raw)):
        intent = "acao"
    elif _DATA.search(folded) or re.search(r"\b\d{4,}\b", raw):
        intent = "consulta_dados"
    elif _WEB.search(folded):
        intent = "web"
    else:
        intent = "geral"

    groups = ["mastermaq", "memoria", "navegador"]
    group_hints = {
        "whatsapp": "whatsapp", "agendamento": "agendamento",
        "arquivo": "arquivos", "web": "web",
    }
    if intent in group_hints:
        groups.append(group_hints[intent])
    if _CODE.search(folded):
        groups.append("codigo")
    if _WEB.search(folded) and "web" not in groups:
        groups.append("web")
    if _FILE.search(folded) and "arquivos" not in groups:
        groups.append("arquivos")

    complexity = _complexity(folded, intent)
    if complexity == 3 and "subagentes" not in groups:
        groups.append("subagentes")

    ambiguous = bool(_VAGUE.match(folded)) and not history \
        and not has_attachment
    clarification = None
    if ambiguous:
        clarification = (
            "Consigo fazer — só me diz o quê exatamente: qual OS, "
            "roteiro, arquivo ou tarefa você quer que eu resolva?")
    return {
        "intent": intent,
        "complexity": complexity,
        "reasoning_effort": _REASONING[complexity],
        "groups": groups,
        "learned": learned,
        "ambiguous": ambiguous,
        "clarification": clarification,
        "uses_history": bool(history) and bool(re.search(
            r"\b(isso|aquilo|ele|ela|esse|essa|aquele|aquela|"
            r"continua|de novo|tambem)\b", folded)),
        "memory_question": mi_memory.is_memory_question(raw),
    }
