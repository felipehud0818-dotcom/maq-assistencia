"""Mi agent: memória persistente, ações (roteiros/OSs), PDFs, anexos e regiões de Sabará."""
import io
import os
import re
import json
import uuid
import asyncio
import logging
import unicodedata
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def _n(s) -> str:
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower().strip()


REGIONS = {
    "Regional Sede (Centro Histórico e Entorno)": ["Adelmolândia", "Alto do Cabral", "Alto São Francisco", "Arraial Velho",
        "Centro", "Coração de Jesus", "Esplanada", "Mangabeiras", "Morro São Francisco", "Paciência", "Siderúrgica", "Vila Santa Rita"],
    "Distrito de Carvalho de Brito (Eixo General Carneiro / divisa com BH)": ["Alvorada", "Castanheiras", "General Carneiro",
        "Itacolomi", "Nações Unidas", "Novo Alvorada", "Roça Grande", "Santo Antônio de Roça Grande", "Vila Michel"],
    "Regional Ana Lúcia / Nova Vista": ["Ana Lúcia", "Bom Retiro", "Nova Vista", "Novo Santa Inês", "Rio Negro", "Vila Ribeiro"],
    "Regional Borges / Km 14": ["Borges", "Km 14", "Morada da Serra", "Pompéu"],
    "Distrito de Ravena": ["Ravena", "Centro de Ravena"],
    "Distrito de Mestre Caetano": ["Mestre Caetano", "Km 25"],
}
REGION_KEYS = {  # termos que identificam a regional na pergunta
    "Regional Sede (Centro Histórico e Entorno)": ["regional sede", "centro historico"],
    "Distrito de Carvalho de Brito (Eixo General Carneiro / divisa com BH)": ["carvalho de brito", "general carneiro"],
    "Regional Ana Lúcia / Nova Vista": ["ana lucia", "nova vista"],
    "Regional Borges / Km 14": ["borges", "km 14"],
    "Distrito de Ravena": ["ravena"],
    "Distrito de Mestre Caetano": ["mestre caetano"],
}


def regions_text() -> str:
    return "\n".join(f"- {r}: {', '.join(b)}" for r, b in REGIONS.items())


def region_context(q: str, docs: list) -> str:
    """OSs de Sabará cuja bairro pertence à regional citada na pergunta."""
    nq = _n(q)
    if "sabara" not in nq and not any(k in nq for ks in REGION_KEYS.values() for k in ks):
        return ""
    out = []
    for region, keys in REGION_KEYS.items():
        if not any(k in nq for k in keys) and "sabara" not in nq:
            continue
        bairros = {_n(b) for b in REGIONS[region]}
        hits = [d for d in docs if "sabara" in _n(d.get("city")) and _n(d.get("neighborhood")) in bairros]
        if not any(k in nq for k in keys) and not hits:
            continue
        out.append(f"{region}: {len(hits)} OSs")
        out += [f"- OS {d.get('os_number')}; status {d.get('status')}; {d.get('address') or ''} {d.get('number') or ''}, "
                f"{d.get('neighborhood')}; cliente {d.get('customer_name') or ''}; {d.get('product') or d.get('model') or ''}"
                for d in hits[:80]]
    return "\n".join(out)


# --- Memória persistente (regras/observações/preferências/correções/fatos;
# vale para todas as conversas e, no escopo empresa, para toda a equipe) ---
async def get_memories(mongo_db, email: str, is_admin: bool = False):
    import mi_memory
    service = mi_memory.MemoryService(mi_memory.MongoMemoryStore(mongo_db))
    return await service.list_visible(email, include_all=is_admin)


async def remember(mongo_db, email: str, fact: str, kind: str = None,
                   scope: str = None):
    import mi_memory
    fact = (fact or "").strip()
    if not fact:
        return None
    service = mi_memory.MemoryService(mi_memory.MongoMemoryStore(mongo_db))
    return await service.remember(user_email=email, fact=fact, kind=kind,
                                  scope=scope, source="chat")


# --- Ações ---
ACTIONS_PROMPT = (
    "AÇÕES: você pode agir no sistema. Quando o usuário pedir (ou quando for claramente útil), inclua no FINAL da resposta "
    "um bloco <acoes>[...]</acoes> com um array JSON. Tipos:\n"
    '- {"type":"remember","fact":"..."} → guarda na memória permanente (use sempre que o usuário pedir para lembrar, '
    "ou contar preferência/fato duradouro).\n"
    '- {"type":"create_route","name":"...","technician":"...","date":"AAAA-MM-DD","os_numbers":["..."]} (máx. 9 OSs)\n'
    '- {"type":"update_route","route":"nome ou id","fields":{"date":"AAAA-MM-DD","technician":"...","status":"Pendente|Em andamento|Concluído|Cancelado","name":"..."},'
    '"add_os":["..."],"remove_os":["..."]}\n'
    '- {"type":"update_os","os_number":"...","fields":{"status":"...","technician":"...","observations":"...","attendance_date":"AAAA-MM-DD", ...}}\n'
    "  Campos aceitos também: visit_fee (Taxa de Visita, número em reais, ex. 150), visit_fee_paid (true/false), e os Dados para Laudo: "
    "technical_diagnosis, required_parts, installation_correct (SIM|NÃO|NÃO VERIFICADO), voltage_f1f2, voltage_f1_terra, voltage_f2_terra, "
    "serial_number, batch. Para registrar taxa de visita use SEMPRE o campo visit_fee (não só observações).\n"
    '- {"type":"create_os","fields":{"customer_name":"...","phone1":"...","cep":"...","address":"...","number":"...","complement":"...",'
    '"neighborhood":"...","city":"...","product":"...","brand":"...","model":"...","reported_defect":"...","service_type":"..."}} '
    "(número da OS é gerado automaticamente se não informado)\n"
    '- {"type":"edit_docx","replacements":[{"find":"texto exato do documento","replace":"novo texto"}],"pdf":false} → edita o '
    "DOCX anexado mantendo layout e todo o resto do conteúdo igual (só troca os trechos indicados; use pdf=true para entregar em PDF).\n"
    '- {"type":"send_whatsapp","os_number":"... (ou \"phone\":\"31999999999\")","text":"mensagem"} → envia pelo WhatsApp Web '
    "na sessão da MI no PC local (a API oficial está desativada; o envio ainda pede aprovação com o texto exato).\n"
    '- {"type":"delete_os","os_number":"..."} → exclui a OS definitivamente.\n'
    '- {"type":"register_fee_payment","os_number":"...","amount":150.0,"paid_at":"AAAA-MM-DD","method":"pix|dinheiro|debito|credito",'
    '"payer":"nome de quem pagou","transaction_id":"..."} → registra a TAXA DE VISITA como PAGA a partir do comprovante enviado '
    "(preenche Taxa de Visita, marca paga, anexa o comprovante e lança a entrada recebida no Financeiro). Use os dados da seção "
    "'Comprovantes lidos'. Se o comprovante não deixar claro qual é a OS, procure pelo nome do pagador nas OSs; se ainda houver dúvida, "
    "pergunte o número da OS antes. Avise se o valor do comprovante for diferente da taxa já cadastrada na OS.\n"
    '- {"type":"sync_orders"} → puxa as ordens do Telecontrol (Hisense e HQ ao mesmo tempo, do último mês até hoje). Executa direto, sem cartão de confirmação.\n'
    '- {"type":"generate_laudo","os_number":"...","technical_diagnosis":"...","installation_correct":"SIM|NÃO","required_parts":"...",'
    '"technical_notes":"...","final_status":"..."} → gera o laudo com as fotos enviadas na conversa (na ordem FOTO 1..8; '
    "as que faltarem vêm da OS). Escreva technical_diagnosis ESTENDIDO, técnico e profissional, a partir do que o usuário "
    "informou, sem inventar fatos. OS do Telecontrol Hisense usa o modelo Hisense; OS da loja gera o laudo Mastermaq digital. "
    "Se o usuário não disser o número da OS, pergunte antes.\n"
    '- {"type":"simulate_route","os_numbers":["..."],"optimize":true,"origin":"base | lat,lng | endereço","return_to_base":true} '
    "→ calcula NA HORA a rota real (Google, com trânsito): ordem otimizada, km e minutos por trecho e total, link do Maps. "
    "Não grava nada. Use sempre que pedirem para calcular/simular rota ou roteiro; nunca invente distâncias.\n"
    '- {"type":"generate_pdf","title":"...","content":"texto completo do documento"} → gera PDF novo do zero e devolve link.\n'
    '- {"type":"browser_task","task":"descrição completa do que verificar/fazer e trazer","domains":["dominio.com.br"]} '
    "→ executa DIRETO no navegador da MI (nuvem ou PC, conforme roteamento), sem cartão de confirmação: o usuário já pediu a "
    "execução. Nunca diga que deixou proposta aberta, que falta confirmar cartão, nem que não tem acesso ao site tendo o "
    "navegador da MI. Ação sensível dentro do site (enviar, salvar, excluir, pagar) pausa para aprovação no próprio executor. "
    "Telecontrol Hisense/HQ: domains [\"posvenda.telecontrol.com.br\"].\n"
    "Ações create_route/update_route/update_os/create_os/send_whatsapp/delete_os/generate_laudo/register_fee_payment ficam aguardando o usuário clicar em Confirmar; diga isso em uma frase. "
    "Nunca escreva o JSON fora do bloco <acoes>."
)
OS_EDITABLE = {"status", "technician", "observations", "attendance_date", "priority", "reported_defect", "technical_diagnosis",
               "required_parts", "customer_name", "phone1", "address", "number", "neighborhood", "city", "model",
               "serial_number", "product", "service_type", "visit_fee", "visit_fee_paid", "installation_correct",
               "voltage_f1f2", "voltage_f1_terra", "voltage_f2_terra", "batch"}
# browser_task NÃO exige cartão: pedir a execução já é a autorização, e
# ação sensível dentro do site pausa para aprovação no próprio executor
# (mi_browser_tools.action_requires_approval). Cartão prévio só gerava
# proposta órfã que o usuário não achava para confirmar.
CONFIRM_TYPES = {"create_route", "update_route", "update_os", "create_os", "send_whatsapp", "delete_os", "generate_laudo",
                 "register_fee_payment", "whatsapp_web_task"}
# Executam direto no pedido explícito do usuário, sem cartão.
DIRECT_TYPES = {"sync_orders", "browser_task"}
CREATE_OS = None  # injetado pelo server.py (cria OS reutilizando o endpoint)
SYNC_ORDERS = None  # injetado pelo server.py (sync Hisense + HQ)
BASE = (-19.8881334, -43.9420748)


def parse_actions(answer: str):
    m = re.search(r"<acoes>(.*?)</acoes>", answer or "", re.S)
    if not m:
        return answer, []
    try:
        acts = json.loads(m.group(1).strip())
        acts = acts if isinstance(acts, list) else [acts]
    except Exception:
        acts = []
    return (answer[:m.start()] + answer[m.end():]).strip(), [a for a in acts if isinstance(a, dict) and a.get("type")]


# --- Execução direta no navegador: guardas contra proposta órfã --------
# Regressão 27/12: a MI disse que deixou proposta aberta aguardando
# Confirmar, o cartão nunca apareceu, o usuário confirmou no texto e a
# MI respondeu que não tinha acesso ao Telecontrol. Estas guardas puras
# ligam confirmação textual à proposta pendente/órfã e sintetizam a
# tarefa quando o modelo só narra em vez de executar.

_TEXT_CONFIRM = re.compile(
    r"^\s*(sim[,.!]?\s*)?(confirmo|confirmar|confirmado|pode\s+executar|"
    r"executa(\s+agora)?|pode\s+fazer|faz\s+ai|manda\s+ver|prossegue|"
    r"pode\s+prosseguir|autorizo|autorizado)[\s!.]*$")
_CARD_ASK = re.compile(
    r"\b(cade|onde\s+(esta|ta|ficou)|nao\s+apareceu|nao\s+vejo)\b"
    r"[^?.!]{0,30}\b(card|cartao|confirmar|proposta)\b"
    r"|\b(card|cartao)\b[^?.!]{0,20}\?")
_ORPHAN_CLAIM = re.compile(
    r"(proposta\s+(nova\s+)?aberta|deixei\s+(a\s+)?proposta|"
    r"confirmar\s+no\s+cartao|clicar\s+em\s+confirmar|"
    r"cartao\s+para\s+voce|aguardando\s+(sua\s+)?confirmacao|"
    r"falta\s+voce\s+(clicar|confirmar))")
_NO_ACCESS_CLAIM = re.compile(
    r"(nao\s+tenho\s+(o\s+)?acesso|sem\s+acesso\s+ao|"
    r"nesta\s+conversa\s+eu\s+nao|nao\s+consigo\s+acessar|"
    r"precisa\s+consultar\s+o\s+sistema\s+em\s+vez|"
    r"passo\s+a\s+passo\s+para\s+voce\s+extrair)")
_BROWSER_SITE = re.compile(
    r"\b(telecontrol|portal|site|navegador|posvenda)\b|https?://|"
    r"\b[a-z0-9-]+\.(com\.br|com|net|org)\b")
_BROWSER_VERB = re.compile(
    r"\b(verifique|verificar|confira|conferir|consulte|consultar|"
    r"liste|listar|compare|comparar|comparativo|baixe|baixar|"
    r"acesse|acessar|entre|abra|abrir|puxe|puxar|traga|trazer|"
    r"execute|executar|sincronize|sincronizar|confere|verifica|"
    r"consulta|baixa)\b")


def is_text_confirmation(text: str) -> bool:
    """“confirmo”/“pode executar” curto: confirma a proposta pendente."""
    return bool(_TEXT_CONFIRM.match(_n(text)))


def asks_where_card(text: str) -> bool:
    return bool(_CARD_ASK.search(_n(text)))


def claims_orphan_proposal(answer: str) -> bool:
    return bool(_ORPHAN_CLAIM.search(_n(answer)))


def claims_no_access(answer: str) -> bool:
    return bool(_NO_ACCESS_CLAIM.search(_n(answer)))


def browser_domains_for(text: str) -> list:
    folded = _n(text)
    domains = []
    if "telecontrol" in folded:
        domains.append("posvenda.telecontrol.com.br")
    for host in re.findall(r"(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)",
                           folded):
        if "." in host and host not in domains and \
                not host.endswith((".jpg", ".png", ".pdf", ".xlsx")):
            domains.append(host)
    return domains


def is_browser_execution_request(text: str) -> bool:
    folded = _n(text)
    return bool(_BROWSER_SITE.search(folded)
                and _BROWSER_VERB.search(folded))


def synthesize_browser_task(user_text: str, answer: str, acts: list):
    """Tarefa a executar quando o modelo narrou proposta/sem-acesso sem
    chamar a ferramenta. None quando já há execução ou não é pedido
    claro de site."""
    if any(a.get("type") in DIRECT_TYPES for a in acts or []):
        return None
    if not is_browser_execution_request(user_text):
        return None
    if not (claims_orphan_proposal(answer) or claims_no_access(answer)):
        return None
    return {"type": "browser_task", "task": str(user_text).strip(),
            "domains": browser_domains_for(user_text),
            "origin": "chat_guard"}


def orphan_proposal_request(history: list):
    """Pedido original atrás de uma proposta só narrada (sem registro).

    history: mensagens {role, content} em ordem cronológica. Devolve a
    browser_task reconstruída do último pedido de site do usuário
    anterior à alegação de proposta, ou None."""
    claim_at = None
    for i, m in enumerate(history or []):
        if m.get("role") == "assistant" and \
                claims_orphan_proposal(m.get("content") or ""):
            claim_at = i
    if claim_at is None:
        return None
    for m in reversed((history or [])[:claim_at]):
        if m.get("role") == "user" and \
                is_browser_execution_request(m.get("content") or ""):
            text = str(m.get("content") or "").strip()
            return {"type": "browser_task", "task": text,
                    "domains": browser_domains_for(text),
                    "origin": "chat_guard"}
    return None


def strip_orphan_proposal_claims(answer: str) -> str:
    """Remove frases que pedem confirmar cartão quando a tarefa já
    executa direto (o texto do modelo não pode contradizer a execução)."""
    parts = re.split(r"(?<=[.!?])\s+", str(answer or "").strip())
    kept = [p for p in parts if p and not _ORPHAN_CLAIM.search(_n(p))]
    return " ".join(kept).strip()


def summarize(a: dict) -> str:
    t = a.get("type")
    if t == "create_route":
        from routes_module import create_route, RouteCreate
        return f"Criar roteiro \"{a.get('name') or 'Roteiro'}\" — {a.get('technician')}, {a.get('date')}, OSs {', '.join(map(str, a.get('os_numbers') or []))}"
    if t == "update_route":
        from routes_module import update_route, RouteUpdate
        extra = [f"{k}={v}" for k, v in (a.get("fields") or {}).items()]
        if a.get("add_os"):
            extra.append("+OS " + ", ".join(map(str, a["add_os"])))
        if a.get("remove_os"):
            extra.append("-OS " + ", ".join(map(str, a["remove_os"])))
        return f"Alterar roteiro \"{a.get('route')}\": {'; '.join(extra)}"
    if t == "update_os":
        return f"Alterar OS {a.get('os_number')}: " + "; ".join(f"{k}={v}" for k, v in (a.get("fields") or {}).items())
    if t == "delete_os":
        return f"EXCLUIR OS {a.get('os_number')} (definitivo)"
    if t == "sync_orders":
        return "Puxar ordens do Telecontrol (Hisense + HQ, último mês)"
    if t == "generate_laudo":
        n = len(a.get("photos") or [])
        return f"Gerar laudo da OS {a.get('os_number')} com {n} foto(s) enviada(s) — diagnóstico: {(a.get('technical_diagnosis') or '')[:300]}"
    if t == "register_fee_payment":
        return (f"Registrar taxa de visita PAGA na OS {a.get('os_number')}: R$ {a.get('amount') or '(valor da OS)'}"
                f" em {a.get('paid_at') or 'hoje'} via {a.get('method') or 'pix'}" + (f" — pagador {a['payer']}" if a.get("payer") else "")
                + (" · com comprovante anexado" if a.get("receipt_photo") else ""))
    if t == "send_whatsapp":
        return (f"Enviar pelo WhatsApp Web para "
                f"{a.get('os_number') and 'OS ' + str(a['os_number']) or a.get('phone')}: "
                f"\"{a.get('text')}\" (aprovação com texto exato em seguida)")
    if t == "create_os":
        return "Criar OS: " + "; ".join(f"{k}={v}" for k, v in (a.get("fields") or {}).items() if v)
    if t == "whatsapp_web_task":
        import mi_whatsapp
        spec = a.get("whatsapp") or {}
        action = spec.get("action") or "ler"
        if action == "conectar":
            return "Conectar o WhatsApp Web na janela da MI (PC local; escaneie o QR code se aparecer)"
        if action == "enviar":
            attach = (f" com o anexo {spec['attachment_name']}"
                      if spec.get("attachment_name") else "")
            group = (" (GRUPO — todos os participantes verão; só "
                     "confirme se foi isso que você pediu)"
                     if spec.get("confirm_group") else "")
            return (f"Enviar pelo WhatsApp Web para "
                    f"{mi_whatsapp.recipient_label(spec)}{group}{attach}: "
                    f"\"{spec.get('text') or ''}\" "
                    "(o envio ainda pede aprovação com o texto exato)")
        return ("WhatsApp Web (PC local): "
                + mi_whatsapp.task_text(spec)[:300])
    if t == "browser_task":
        alvo = {"cloud": "navegador em nuvem", "local": "Chrome do computador pareado"}.get(
            str(a.get("target") or "auto"), "navegador (nuvem ou PC local)")
        return (f"Executar no {alvo}: {str(a.get('task'))[:400]}"
                + (f" — sites: {', '.join(a.get('domains') or [])}" if a.get("domains") else ""))
    return t


async def _route_orders(db, os_numbers):
    orders = []
    for i, num in enumerate(os_numbers, 1):
        d = await db.service_orders.find_one({"os_number": str(num)}, {"_id": 0})
        if not d:
            raise ValueError(f"OS {num} não encontrada")
        orders.append({k: d.get(k) for k in ("os_number", "customer_name", "neighborhood", "city", "address", "number",
                                             "phone1", "lat", "lng", "attendance_date", "status")} | {"sequence": i})
    return orders


def _money(v) -> float:
    s = str(v).replace("R$", "").strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    return round(float(s), 2)


RECEIPT_PROMPT = (
    "Leia a imagem. Se for comprovante de pagamento (Pix, TED, boleto, maquininha, recibo), responda SOMENTE um JSON: "
    '{"comprovante":true,"valor":0.0,"data":"AAAA-MM-DD","hora":"HH:MM","pagador":"...","recebedor":"...",'
    '"banco":"...","tipo":"pix|ted|boleto|cartao|dinheiro|outro","id_transacao":"...","descricao":"..."}. '
    'Campos que não aparecerem ficam vazios. Se não for comprovante, responda {"comprovante":false}. Nunca invente valores.'
)


async def read_receipts(photo_ids) -> str:
    """Analisa até três comprovantes com Meta Muse; nunca usa GPT ou chaves antigas."""
    from manuais_module import get_object
    import mi_muse_provider as muse

    out = []
    for i, pid in enumerate(list(photo_ids or [])[:3], 1):
        try:
            data, _ = await asyncio.to_thread(get_object, f"{FILE_PREFIX}/{pid}.jpg")
            response = await muse.create_chat_response(
                [{
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": RECEIPT_PROMPT},
                        muse.image_input(data, "image/jpeg"),
                    ],
                }],
                instructions="Você extrai dados de comprovantes de pagamento brasileiros. Não invente informações; retorne somente o JSON solicitado.",
                max_output_tokens=700,
            )
            raw = response.get("message") or ""
            m = re.search(r"\{.*\}", raw, re.S)
            info = json.loads(m.group(0)) if m else {}
            if info.get("comprovante"):
                out.append(f"- Imagem {i} (photo_id={pid}): " + "; ".join(
                    f"{k}={v}" for k, v in info.items() if v not in (None, "", True)
                ))
        except Exception as e:
            logger.warning(f"[Mi] leitura de comprovante falhou ({pid}): {type(e).__name__}")
    return "\n".join(out)


async def _register_fee_payment(db, a: dict) -> str:
    import finance_module
    num = str(a.get("os_number") or "").strip()
    o = await db.service_orders.find_one({"os_number": num}, {"_id": 0})
    if not o:
        raise ValueError(f"OS {num} não encontrada")
    try:
        amount = _money(a.get("amount")) if a.get("amount") not in (None, "") else _money(o.get("visit_fee") or 0)
    except ValueError:
        raise ValueError(f"Valor inválido: {a.get('amount')}")
    if amount <= 0:
        raise ValueError("Valor da taxa não informado")
    paid_at = str(a.get("paid_at") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", paid_at):
        paid_at = datetime.now(timezone.utc).date().isoformat()
    method = a.get("method") if a.get("method") in ("pix", "dinheiro", "debito", "credito") else "pix"
    pid = a.get("receipt_photo")
    receipt = f"/api/mi/files/{pid}.jpg" if pid else ""
    note = (f"[Mi] Taxa de visita PAGA — R$ {amount:.2f} em {datetime.strptime(paid_at, '%Y-%m-%d').strftime('%d/%m/%Y')} via {method}"
            + (f" ({a['payer']})" if a.get("payer") else "") + (f" · ID {a['transaction_id']}" if a.get("transaction_id") else "")
            + (f" · Comprovante: {receipt}" if receipt else ""))
    obs = f"{o['observations']}\n{note}" if o.get("observations") else note
    now = datetime.now(timezone.utc).isoformat()
    await db.service_orders.update_one({"os_number": num}, {"$set": {"visit_fee": amount, "visit_fee_paid": True, "observations": obs, "updated_at": now}})
    await finance_module.on_os_updated({**o, "visit_fee": amount, "visit_fee_paid": True, "updated_at": now})
    await finance_module.mark_fee_receipt(num, paid_at, method, receipt)
    old = float(o.get("visit_fee") or 0)
    diff = f" (a taxa cadastrada era R$ {old:.2f})" if old and abs(old - amount) > 0.009 else ""
    return f"Taxa da OS {num} registrada como PAGA: R$ {amount:.2f} em {paid_at}{diff}. Entrada lançada no Financeiro."


async def execute(db, a: dict, payload: dict = None):
    """Executa ação confirmada. Retorna texto de resultado."""
    t = a["type"]
    if t == "whatsapp_web_task":
        import mi_local_agent
        import mi_whatsapp
        from server import mongo_db
        spec = mi_whatsapp.validate_spec(a.get("whatsapp") or {})
        tid = await mi_local_agent.queue_whatsapp_task(
            mongo_db, payload, spec,
            conversation_id=a.get("conversation_id"))
        if await mi_local_agent.mi_local_agent_device_online(mongo_db, payload):
            text = (f"Tarefa {tid} do WhatsApp Web enviada para o "
                    "agente local. Ela começará agora na janela da MI.")
        else:
            text = (f"Tarefa {tid} do WhatsApp Web na fila. "
                    + mi_whatsapp.OFFLINE_MESSAGE)
        return {"text": text, "task_id": tid, "executor": "local"}
    if t == "browser_task":
        import mi_cloud
        if not str(a.get("task") or "").strip():
            raise ValueError("Tarefa vazia")
        # Listar/comparar OS Hisense/HQ: a sincronização/integração do
        # backend cobre o pedido e não depende do portal abrir no
        # navegador em nuvem (que o Telecontrol pode recusar com 403).
        if mi_cloud.telecontrol_os_listing(
                str(a.get("task") or ""), a.get("domains") or []):
            result = await SYNC_ORDERS()
            text = result.get("text") if isinstance(result, dict) else str(result)
            return {"text": (text + " As OS novas que entrarem são as "
                             "que estavam no Telecontrol e ainda não "
                             "estavam aqui; ao terminar, o registro "
                             "mostra quantas entraram e quantas foram "
                             "atualizadas."),
                    "sync_id": result.get("sync_id")
                    if isinstance(result, dict) else None,
                    "executor": None}
        from server import mongo_db
        queued = await mi_cloud.queue_browser_task(
            mongo_db, payload, str(a["task"]), a.get("domains") or [],
            a.get("conversation_id"), max_steps=a.get("max_steps"),
            target=str(a.get("target") or "auto"),
            origin=str(a.get("origin") or "chat"))
        tid = queued["task_id"]
        if queued["executor"] == "cloud" and queued.get("warning"):
            # Worker desligado/indisponível: aviso claro + enfileirada,
            # nunca falha silenciosa nem cai para PC/celular.
            text = f"Tarefa {tid} enfileirada. " + queued["warning"]
        elif queued["executor"] == "cloud":
            text = (f"Tarefa {tid} executando no navegador da MI (nuvem); "
                    "roda em segundo plano mesmo com o PC desligado.")
        elif await mi_cloud.local_online(mongo_db, (payload or {}).get("email")):
            text = (f"Tarefa {tid} executando no seu PC. "
                    + queued.get("reason", ""))
        else:
            text = (f"Tarefa {tid} na fila do seu PC. "
                    + (queued.get("queued_reason") or queued.get("reason", "")))
        return {"text": text, "task_id": tid, "run_id": queued.get("run_id"),
                "executor": queued.get("executor_card") or queued["executor"],
                "executor_label": queued.get("executor_label"),
                "warning": queued.get("warning")}
    if t == "delete_os":
        num = str(a.get("os_number") or "")
        res = await db.service_orders.delete_one({"os_number": num})
        if not res.deleted_count:
            raise ValueError(f"OS {num} não encontrada")
        return f"OS {num} excluída."
    if t == "sync_orders":
        return await SYNC_ORDERS()
    if t == "generate_laudo":
        return await _generate_laudo(db, a)
    if t == "register_fee_payment":
        return await _register_fee_payment(db, a)
    if t == "send_whatsapp":
        # WhatsApp de verdade = WhatsApp Web. A API oficial só entra com
        # opt-in explícito (MI_WHATSAPP_API_ENABLED=true + credenciais);
        # sem isso, nada é enviado "para o vazio": vira tarefa no PC
        # local, com aprovação do texto exato antes de enviar.
        import whatsapp_module
        phone = a.get("phone")
        contact = ""
        if a.get("os_number"):
            d = await db.service_orders.find_one(
                {"os_number": str(a["os_number"])},
                {"phone1": 1, "customer_name": 1}) or {}
            phone = d.get("phone1")
            contact = d.get("customer_name") or ""
            if not phone:
                raise ValueError(f"OS {a['os_number']} sem telefone")
        if whatsapp_module.api_enabled():
            sent_to = await whatsapp_module.send_text(
                db, phone, a.get("text") or "")
            return f"WhatsApp (API oficial, opt-in ativo) enviado para {sent_to}."
        import mi_local_agent
        from server import mongo_db
        spec = {"action": "enviar", "contact": contact,
                "phone": phone or "", "text": a.get("text") or ""}
        tid = await mi_local_agent.queue_whatsapp_task(
            mongo_db, payload, spec,
            conversation_id=a.get("conversation_id"))
        online = await mi_local_agent.mi_local_agent_device_online(
            mongo_db, payload)
        where = ("começará agora na janela da MI" if online else
                 "está na fila e sai quando o PC conectar")
        return {"text": (f"Tarefa {tid} de envio pelo WhatsApp Web "
                         f"criada para {contact or phone}; {where}. "
                         "O envio pede sua aprovação com o texto exato "
                         "antes de sair (API oficial desativada)."),
                "task_id": tid, "executor": "local"}
    if t == "create_os":
        r = await CREATE_OS(dict(a.get("fields") or {}), payload or {})
        num = r.get("os_number") if isinstance(r, dict) else getattr(r, "os_number", None)
        return f"OS {num} criada."
    if t == "create_route":
        from routes_module import create_route, RouteCreate
        nums = list(a.get("os_numbers") or [])[:9]
        r = await create_route(RouteCreate(name=a.get("name"), technician=a.get("technician") or "", date=a.get("date") or "",
                                           orders=await _route_orders(db, nums)), payload or {})
        return f"Roteiro \"{r.get('name')}\" criado com {len(nums)} OSs."
    if t == "update_route":
        from routes_module import update_route, RouteUpdate
        ref = str(a.get("route") or "")
        route = await db.routes.find_one({"id": ref}, {"_id": 0}) or await db.routes.find_one({"name": ref}, {"_id": 0})
        if not route:
            raise ValueError(f"Roteiro \"{ref}\" não encontrado")
        fields = {k: v for k, v in (a.get("fields") or {}).items() if k in {"date", "technician", "status", "name"}}
        if a.get("add_os") or a.get("remove_os"):
            remove = {str(x) for x in a.get("remove_os") or []}
            keep = [str(o["os_number"]) for o in route.get("orders") or [] if str(o.get("os_number")) not in remove]
            fields["orders"] = await _route_orders(db, (keep + [str(x) for x in a.get("add_os") or [] if str(x) not in keep])[:9])
        await update_route(route["id"], RouteUpdate(**fields), payload or {})
        return f"Roteiro \"{route.get('name')}\" atualizado."
    if t == "update_os":
        fields = {k: v for k, v in (a.get("fields") or {}).items() if k in OS_EDITABLE}
        if not fields:
            raise ValueError("Nenhum campo permitido para alterar")
        if "visit_fee" in fields:
            try:
                fields["visit_fee"] = _money(fields["visit_fee"])
            except ValueError:
                raise ValueError(f"Taxa de visita inválida: {fields['visit_fee']}")
        if "visit_fee_paid" in fields:
            fields["visit_fee_paid"] = str(fields["visit_fee_paid"]).strip().lower() in ("true", "1", "sim", "paga", "pago")
        fields["updated_at"] = datetime.now(timezone.utc).isoformat()
        if "observations" in fields:  # acrescenta, não apaga (ex: "[SITE] Taxa de visita PAGA")
            cur = await db.service_orders.find_one({"os_number": str(a.get("os_number"))}, {"observations": 1}) or {}
            if cur.get("observations"):
                fields["observations"] = f"{cur['observations']}\n{fields['observations']}"
        res = await db.service_orders.update_one({"os_number": str(a.get("os_number"))}, {"$set": fields})
        if not res.matched_count:
            raise ValueError(f"OS {a.get('os_number')} não encontrada")
        if {"status", "visit_fee", "visit_fee_paid"} & set(fields):
            import finance_module
            o = await db.service_orders.find_one({"os_number": str(a.get("os_number"))}, {"_id": 0})
            if o:
                await finance_module.on_os_updated(o)
        return f"OS {a.get('os_number')} atualizada."
    raise ValueError(f"Ação desconhecida: {t}")


# --- Laudo ---
LAUDO_FIELDS = ("os_number", "customer_name", "model", "serial_number", "batch", "brand", "service_type", "reported_defect",
                "technical_diagnosis", "installation_correct", "required_parts", "technician",
                "voltage_f1f2", "voltage_f1_terra", "voltage_f2_terra")


async def _generate_laudo(db, a: dict) -> dict:
    import base64
    from manuais_module import get_object, put_object
    num = str(a.get("os_number") or "")
    o = await db.service_orders.find_one({"os_number": num}, {"_id": 0})
    if not o:
        raise ValueError(f"OS {num} não encontrada")
    sent = []
    for pid in a.get("photos") or []:
        data, _ = await asyncio.to_thread(get_object, f"{FILE_PREFIX}/{pid}.jpg")
        sent.append("data:image/jpeg;base64," + base64.b64encode(data).decode())
    images = [sent[i] if i < len(sent) else (o.get(f"photo_{i + 1}") or "") for i in range(8)]
    fields = {k: str(a[k]) for k in ("technical_diagnosis", "installation_correct", "required_parts", "technical_notes", "final_status") if a.get(k)}
    d = {**{k: str(o.get(k) or "") for k in LAUDO_FIELDS}, **fields, "images": images,
         "location": "BELO HORIZONTE", "date": datetime.now().strftime("%d/%m/%Y"), "photo_labels": []}
    upd = {k: v for k, v in fields.items() if k in ("technical_diagnosis", "installation_correct", "required_parts")}
    if upd:
        await db.service_orders.update_one({"os_number": num}, {"$set": {**upd, "updated_at": datetime.now(timezone.utc).isoformat()}})
    if o.get("source") == "telecontrol_hisense":
        from laudo_generator import generate_laudo_from_template
        docx = await asyncio.to_thread(generate_laudo_from_template, d)
        tok = uuid.uuid4().hex
        await asyncio.to_thread(put_object, f"{FILE_PREFIX}/{tok}.docx", docx,
                                "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        res = {"text": f"Laudo Hisense da OS {num} gerado.", "url2": f"/api/mi/files/{tok}.docx"}
        try:
            pdf = await asyncio.to_thread(_docx_to_pdf, docx)
            await asyncio.to_thread(put_object, f"{FILE_PREFIX}/{tok}.pdf", pdf, "application/pdf")
            res["url"] = f"/api/mi/files/{tok}.pdf"
        except Exception as e:
            logger.warning(f"[Mi] laudo PDF falhou (DOCX ok): {e!r}")
        return res
    import laudo_digital
    r = await laudo_digital.create(d)
    return {"text": f"Laudo Mastermaq digital da OS {num} gerado.", "url": r["path"]}


# --- Rota ---
async def simulate_route(db, a: dict) -> str:
    from routes_module import compute_route, ComputeRouteRequest, Waypoint
    from urllib.parse import quote
    orders = []
    for n in [str(x) for x in (a.get("os_numbers") or [])][:25]:
        d = await db.service_orders.find_one({"os_number": n}, {"_id": 0, "os_number": 1, "customer_name": 1, "lat": 1, "lng": 1,
                                                              "address": 1, "number": 1, "neighborhood": 1, "city": 1})
        if d:
            orders.append(d)
    if not orders:
        raise ValueError("nenhuma das OSs foi encontrada")

    def wp(o):
        try:
            return Waypoint(lat=float(o["lat"]), lng=float(o["lng"]))
        except (KeyError, TypeError, ValueError):
            return Waypoint(address=", ".join(str(o.get(k)) for k in ("address", "number", "neighborhood", "city") if o.get(k)) + ", MG")

    base = Waypoint(lat=BASE[0], lng=BASE[1])
    org = str(a.get("origin") or "base").strip()
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", org)
    origin = base if org.lower() == "base" else (Waypoint(lat=float(m[1]), lng=float(m[2])) if m else Waypoint(address=org))
    ret = a.get("return_to_base", True) is not False
    inter = orders if ret else orders[:-1]
    data = await compute_route(ComputeRouteRequest(origin=origin, destination=base if ret else wp(orders[-1]),
                                                   intermediates=[wp(o) for o in inter], round_trip=ret,
                                                   optimize_waypoint_order=a.get("optimize", True) is not False))
    route = data["routes"][0]
    idx = route.get("optimizedIntermediateWaypointIndex") or list(range(len(inter)))
    seq = [inter[i] for i in idx] + ([] if ret else [orders[-1]])
    legs = route.get("legs") or []
    km = lambda lg: (lg.get("distanceMeters") or 0) / 1000  # noqa: E731
    mins = lambda lg: round(int(str(lg.get("duration") or "0s").rstrip("s") or 0) / 60)  # noqa: E731
    lines = ["**Rota calculada (Google, com trânsito agora)**"]
    for i, o in enumerate(seq):
        lg = legs[i] if i < len(legs) else {}
        lines.append(f"{i + 1}. OS {o['os_number']} — {o.get('customer_name') or ''} ({o.get('neighborhood') or ''}) — {km(lg):.1f} km, {mins(lg)} min")
    if ret and len(legs) > len(seq):
        lines.append(f"Retorno à base — {km(legs[-1]):.1f} km, {mins(legs[-1])} min")
    lines.append(f"**Total: {sum(km(lg) for lg in legs):.1f} km, {sum(mins(lg) for lg in legs)} min** (sem tempo de atendimento)")
    pts = [f"{origin.lat},{origin.lng}" if origin.lat is not None else origin.address]
    pts += [f"{w.lat},{w.lng}" if w.lat is not None else w.address for w in (wp(o) for o in seq)]
    if ret:
        pts.append(f"{BASE[0]},{BASE[1]}")
    lines.append("Abrir no Maps: https://www.google.com/maps/dir/" + "/".join(quote(p) for p in pts))
    return "\n".join(lines)


# --- PDF ---
def _build_pdf(title: str, content: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from xml.sax.saxutils import escape
    buf = io.BytesIO()
    st = getSampleStyleSheet()
    story = [Paragraph(escape(title or "Documento"), st["Title"]), Spacer(1, 12)]
    for line in (content or "").split("\n"):
        txt = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escape(line.strip()))
        story.append(Paragraph(txt, st["Normal"]) if txt else Spacer(1, 8))
    SimpleDocTemplate(buf, pagesize=A4, title=title or "Documento").build(story)
    return buf.getvalue()


async def generate_pdf(title: str, content: str) -> str:
    from manuais_module import put_object
    token = uuid.uuid4().hex
    data = await asyncio.to_thread(_build_pdf, title, content)
    await asyncio.to_thread(put_object, f"mastermaq-manuais/shared-pdfs/{token}.pdf", data, "application/pdf")
    return f"/api/files/temp-pdf/{token}"


# --- Anexos ---
FILE_PREFIX = "mastermaq-manuais/mi-files"


def _replace_in_paragraph(p, find: str, repl: str) -> bool:
    """Troca texto preservando a formatação do primeiro run do trecho."""
    if find not in p.text:
        return False
    if any(find in r.text for r in p.runs):
        for r in p.runs:
            if find in r.text:
                r.text = r.text.replace(find, repl)
        return True
    full = p.text.replace(find, repl)
    for i, r in enumerate(p.runs):
        r.text = full if i == 0 else ""
    return True


def _edit_docx(data: bytes, replacements: list) -> tuple:
    import docx
    doc = docx.Document(io.BytesIO(data))
    paras = list(doc.paragraphs)
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                paras += cell.paragraphs
    for sec in doc.sections:
        paras += sec.header.paragraphs + sec.footer.paragraphs
    done = 0
    for rp in replacements:
        f, r = str(rp.get("find") or ""), str(rp.get("replace") or "")
        if f:
            done += sum(_replace_in_paragraph(p, f, r) for p in paras)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue(), done


def _docx_to_pdf(data: bytes) -> bytes:
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "doc.docx")
        open(src, "wb").write(data)
        subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", d, src], capture_output=True, timeout=180)
        return open(os.path.join(d, "doc.pdf"), "rb").read()


async def edit_docx(file_id: str, replacements: list, as_pdf: bool) -> tuple:
    from manuais_module import get_object, put_object
    src, _ = await asyncio.to_thread(get_object, f"{FILE_PREFIX}/{file_id}.docx")
    out, done = await asyncio.to_thread(_edit_docx, src, replacements)
    ext, ctype = "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if as_pdf:
        out, ext, ctype = await asyncio.to_thread(_docx_to_pdf, out), "pdf", "application/pdf"
    token = uuid.uuid4().hex
    await asyncio.to_thread(put_object, f"{FILE_PREFIX}/{token}.{ext}", out, ctype)
    return f"/api/mi/files/{token}.{ext}", done


async def store_upload(data: bytes) -> str:
    from manuais_module import put_object
    fid = uuid.uuid4().hex
    await asyncio.to_thread(put_object, f"{FILE_PREFIX}/{fid}.docx", data,
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    return fid


def extract_upload(data: bytes, filename: str) -> str:
    # Leitura completa (PDF, DOCX com tabelas, XLSX, CSV, TXT, MD, JSON);
    # texto vazio/ilegível vira erro específico em vez de anexo silencioso.
    import mi_attachments
    return mi_attachments.extract_text(data, filename)
