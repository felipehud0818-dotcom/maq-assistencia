"""Conservative fast-path routing for MI chat (pure, easily testable)."""
import re
import unicodedata


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return s.lower()

FAST_INSTRUCTIONS = (
    "Você é a Mi, assistente da Mastermaq. Responda em português do Brasil, direto ao ponto, "
    "sem narrar seu processo de preparo. Se a pergunta depender de dados atuais do sistema "
    "Mastermaq que você não tem nesta conversa, diga que precisa consultar o sistema em vez de inventar."
)

# Any of these terms means the request may depend on Mastermaq data, an action,
# a browser task or confidential material: never use the fast path.
_FAST_BLOCKED = re.compile(
    r"\b(mastermaq|telecontrol|hisense|os|oss|ordem|ordens|roteiro|roteiros|rota|rotas|"
    r"financeiro|financas|estoque|manual|manuais|whatsapp|zap|wpp|cliente|clientes|tecnico|tecnicos|"
    r"atendimento|atendimentos|aparelho|geladeira|lavadora|fogao|ar-condicionado|laudo|assinatura|"
    r"taxa|pagamento|pago|paga|valor|preco|orcamento|peca|pecas|visita|agendamento|agenda|"
    r"crie|criar|edite|editar|exclua|excluir|delete|deletar|envie|enviar|mande|mandar|"
    r"abra|abrir|acesse|acessar|navegador|site|portal|login|senha|computador|windows|"
    r"sincronize|sincronizar|gere|gerar|imprima|imprimir|lembre|lembrar|memorize|"
    r"hoje|amanha|ontem|atrasada|atrasadas|pendente|pendentes|status)\b"
)


def is_fast_path_message(text: str, *, has_attachment: bool = False, has_photos: bool = False) -> bool:
    """Conservative fast-path classifier.

    True only for short greetings/general questions with no sign of Mastermaq
    data, actions, browser work or attachments. Any doubt returns False and
    the full context/tool path runs unchanged.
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
    return True


