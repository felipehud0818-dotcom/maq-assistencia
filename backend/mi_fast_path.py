"""Conservative fast-path routing for MI chat (pure, easily testable).

Even on the fast path the MI receives its persistent memory: rules,
observations, preferences, corrections and relevant facts are
injected into the instructions of EVERY conversation, so a greeting
already respects what the team taught her and she never denies
having memory. Anything about memory itself (listing rules, teaching,
forgetting) leaves the fast path for the deterministic/full path.
"""
import re
import unicodedata

import mi_memory


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return s.lower()

FAST_INSTRUCTIONS = (
    "Você é a Mi, assistente da Mastermaq. Responda em português do Brasil, direto ao ponto, "
    "sem narrar seu processo de preparo. "
    + mi_memory.MEMORY_AFFIRMATION + " "
    "Se a pergunta depender de dados atuais do sistema Mastermaq que você não tem nesta conversa, "
    "diga que precisa consultar o sistema em vez de inventar."
)


def build_fast_instructions(memory_block: str = "") -> str:
    """Fast-path instructions WITH the persistent-memory section."""
    block = (memory_block or "").strip()
    if not block:
        block = mi_memory.render_memory_block([])
    return FAST_INSTRUCTIONS + "\n\n" + block

# Any of these terms means the request may depend on Mastermaq data, an action,
# a browser task, memory itself or confidential material: never fast path.
_FAST_BLOCKED = re.compile(
    r"\b(mastermaq|telecontrol|hisense|os|oss|ordem|ordens|roteiro|roteiros|rota|rotas|"
    r"financeiro|financas|estoque|manual|manuais|whatsapp|zap|wpp|cliente|clientes|tecnico|tecnicos|"
    r"atendimento|atendimentos|aparelho|geladeira|lavadora|fogao|ar-condicionado|laudo|assinatura|"
    r"taxa|pagamento|pago|paga|valor|preco|orcamento|peca|pecas|visita|agendamento|agenda|"
    r"crie|criar|edite|editar|exclua|excluir|delete|deletar|envie|enviar|mande|mandar|"
    r"abra|abrir|acesse|acessar|navegador|site|portal|login|senha|computador|windows|"
    r"sincronize|sincronizar|gere|gerar|imprima|imprimir|lembre|lembrar|lembra|lembrou|memorize|"
    r"memoria|regras|regra|observacoes|observacao|preferencias|preferencia|correcoes|anota|"
    r"esqueca|esquecer|guarde|guardou|aprendeu|meu nome|quem sou eu|"
    r"hoje|amanha|ontem|atrasada|atrasadas|pendente|pendentes|status)\b"
)


def is_fast_path_message(text: str, *, has_attachment: bool = False, has_photos: bool = False) -> bool:
    """Conservative fast-path classifier.

    True only for short greetings/general questions with no sign of Mastermaq
    data, actions, browser work, memory questions or attachments. Any doubt
    returns False and the full context/tool path runs unchanged. Memory is
    injected either way (see build_fast_instructions).
    """
    if has_attachment or has_photos:
        return False
    clean = (text or "").strip()
    if not clean or len(clean) > 600:
        return False
    if re.search(r"\d{4,}", clean):  # possible OS number / phone / document
        return False
    if _FAST_BLOCKED.search(_norm(clean)):
        return False
    if mi_memory.is_memory_question(clean) or mi_memory.detect_learning(clean):
        return False
    return True
