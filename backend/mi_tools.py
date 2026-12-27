"""Ferramentas estruturadas da Mi (function calling).

Leitura: consultam a fonte oficial (banco) na hora, com esquema validado e resposta padronizada
{"ok": bool, "data"|"error": ...}. Escrita: só via `propor_acao`, que vira um cartão "Confirmar/Cancelar"
(o mesmo fluxo de autorização de antes). Toda chamada é auditada em `mi_tool_audit`.
"""
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import mi_agent
import mi_capabilities

logger = logging.getLogger(__name__)

OS_BRIEF = ["os_number", "customer_name", "status", "source", "brand", "product", "model", "service_type", "address",
            "number", "complement", "neighborhood", "city", "technician", "attendance_date", "registration_date",
            "reported_defect", "visit_fee", "visit_fee_paid", "phone1", "updated_at"]
PRODUCT_FIELDS = {"_id": 0, "code": 1, "name": 1, "category": 1, "brand": 1, "model": 1, "unit": 1, "cost": 1,
                  "sale_price": 1, "min_stock": 1, "current_stock": 1, "location": 1, "default_supplier": 1}
ACTION_TYPES = mi_agent.CONFIRM_TYPES | mi_agent.DIRECT_TYPES | {"remember", "generate_pdf", "edit_docx", "simulate_route"}
_cache = {"routes": (0.0, []), "products": (0.0, [])}


@dataclass
class ToolContext:
    db: object
    mongo_db: object
    payload: dict
    conversation_id: str
    finance_unlocked: bool = False
    proposed: list = field(default_factory=list)
    artifacts: list = field(default_factory=list)
    # Anexos da conversa (nome/artifact_id) p/ editar pelo nome.
    attachments: list = field(default_factory=list)
    # Subagentes (mi_subagents): profundidade atual (0 = MI principal),
    # run sob a qual delegar (run pai das filhas) e grupos permitidos
    # (None = sem restrição, comportamento atual da MI principal).
    subagent_depth: int = 0
    parent_run_id: object = None
    allowed_groups: object = None


def _s(v):
    return str(v or "").strip()


def _fold(s) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", _s(s).lower()) if unicodedata.category(c) != "Mn")


def _fn(name, desc, props, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": list(required), "additionalProperties": False}}}


_STR = {"type": "string"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 50}
TOOLS = [
    _fn("buscar_os", "Pesquisa OSs por texto livre (cliente, endereço, produto, defeito, série...) e/ou filtros exatos. "
        "Use para encontrar OSs; para dados completos de OSs conhecidas use obter_os.",
        {"texto": _STR, "status": _STR, "marca": _STR, "cidade": _STR, "bairro": _STR, "tecnico": _STR,
         "origem": {"type": "string", "description": "hisense | hq | loja ..."}, "limite": _LIMIT}),
    _fn("obter_os", "Dados completos e atuais (direto do banco) de OSs pelo número, incluindo em quais roteiros aparecem e se foram atendidas.",
        {"numeros": {"type": "array", "items": _STR, "minItems": 1, "maxItems": 20}}, ["numeros"]),
    _fn("contar_os", "Conta OSs agrupando por um campo (status, marca, cidade, tecnico, origem), com filtros opcionais.",
        {"agrupar_por": {"type": "string", "enum": ["status", "brand", "city", "neighborhood", "technician", "source", "service_type"]},
         "status": _STR, "marca": _STR, "cidade": _STR, "tecnico": _STR, "origem": _STR}, ["agrupar_por"]),
    _fn("buscar_roteiros", "Lista roteiros por período (AAAA-MM-DD), técnico, nome ou OS contida.",
        {"data_inicio": _STR, "data_fim": _STR, "tecnico": _STR, "nome": _STR, "os_numero": _STR, "limite": _LIMIT}),
    _fn("obter_roteiro", "Roteiro completo: paradas na sequência, status persistido de cada parada, localização aprovada e próximo destino.",
        {"roteiro_id": _STR}, ["roteiro_id"]),
    _fn("resumo_financeiro", "Resumo financeiro do período (entradas, saídas, a receber, a pagar, atrasados, saldo). "
        "Só funciona com o Financeiro desbloqueado pela senha.",
        {"data_inicio": _STR, "data_fim": _STR}, ["data_inicio", "data_fim"]),
    _fn("buscar_estoque", "Pesquisa produtos/peças do estoque por código, nome, marca ou modelo (quantidade, preço, local).",
        {"texto": _STR, "somente_abaixo_minimo": {"type": "boolean"}, "limite": _LIMIT}),
    _fn("buscar_manuais", "Busca trechos dos manuais técnicos indexados (códigos de erro, procedimentos, peças).",
        {"texto": _STR}, ["texto"]),
    _fn("mensagens_whatsapp", "Últimas mensagens do WhatsApp Web (monitor da MI), opcionalmente de um telefone ou da OS. A API oficial está desativada.",
        {"telefone": _STR, "os_numero": _STR, "limite": _LIMIT}),
    _fn("propor_acao", "Propõe uma ação que ALTERA dados ou executa algo (criar/editar OS ou roteiro, enviar WhatsApp, "
        "sincronizar Telecontrol, laudo, taxa paga, PDF, memória...). Ação que altera dados só executa após o usuário confirmar; "
        "browser_task e sync_orders executam DIRETO no pedido (sem cartão), com aprovação só para passo sensível dentro do site. "
        "O objeto segue os mesmos formatos de AÇÕES descritos nas instruções.",
        {"acao": {"type": "object", "description": "ex.: {\"type\":\"update_os\",\"os_number\":\"123\",\"fields\":{...}}"}}, ["acao"]),
]


def _brief(d: dict) -> dict:
    return {k: d.get(k) for k in OS_BRIEF if d.get(k) not in (None, "", [])}


def _match(d: dict, a: dict) -> bool:
    for arg, f in (("status", "status"), ("marca", "brand"), ("cidade", "city"), ("bairro", "neighborhood"),
                   ("tecnico", "technician"), ("origem", "source")):
        if a.get(arg) and _fold(a[arg]) not in _fold(d.get(f)):
            return False
    return True


async def _os_docs(ctx):
    from mi_module import _load_os, _os_cache
    await _load_os(ctx.db)
    return _os_cache


async def buscar_os(ctx, a):
    cache = await _os_docs(ctx)
    lim = min(int(a.get("limite") or 25), 50)
    if a.get("texto"):
        from mi_module import _search_os
        docs = [d for d in _search_os(a["texto"], limit=400) if _match(d, a)]
    else:
        docs = [d for d in cache["docs"] if _match(d, a)]
        docs.sort(key=lambda d: _s(d.get("updated_at")), reverse=True)
    return {"total_encontrado": len(docs), "mostrando": min(lim, len(docs)), "os": [_brief(d) for d in docs[:lim]]}


async def obter_os(ctx, a):
    from mi_module import OS_FIELDS
    from routes_module import search_os_in_routes
    nums = [_s(n) for n in a.get("numeros") or [] if _s(n)][:20]
    docs = await ctx.db.service_orders.find({"os_number": {"$in": nums}}, {k: 1 for k in OS_FIELDS}).to_list(len(nums))
    out, found = [], set()
    for d in docs:
        d.pop("_id", None)
        n = _s(d.get("os_number"))
        found.add(n)
        hits = [h for h in await search_os_in_routes(q=n, payload=ctx.payload) if h["os_number"] == n]
        d["roteiros"] = hits[0]["appearances"] if hits else []
        out.append({k: v for k, v in d.items() if v not in (None, "", [])})
    return {"os": out, "nao_encontradas": [n for n in nums if n not in found]}


async def contar_os(ctx, a):
    from collections import Counter
    cache = await _os_docs(ctx)
    docs = [d for d in cache["docs"] if _match(d, a)]
    c = Counter(_s(d.get(a["agrupar_por"])) or "(vazio)" for d in docs)
    return {"total": len(docs), "grupos": dict(c.most_common(60))}


async def _routes(ctx):
    ts, docs = _cache["routes"]
    if time.time() - ts > 60:
        import stop_state
        docs = await ctx.db.routes.find({}, {"_id": 0}).sort("date", -1).to_list(3000)
        docs = await stop_state.overlay_routes(docs)
        _cache["routes"] = (time.time(), docs)
    from routes_module import _is_own
    return [r for r in docs if _is_own(r.get("technician"), ctx.payload)]


async def buscar_roteiros(ctx, a):
    out = []
    for r in await _routes(ctx):
        d = _s(r.get("date"))[:10]
        if a.get("data_inicio") and d < a["data_inicio"]:
            continue
        if a.get("data_fim") and d > a["data_fim"]:
            continue
        if a.get("tecnico") and _fold(a["tecnico"]) not in _fold(r.get("technician")):
            continue
        if a.get("nome") and _fold(a["nome"]) not in _fold(r.get("name")):
            continue
        orders = r.get("orders") or []
        if a.get("os_numero") and _s(a["os_numero"]) not in {_s(o.get("os_number")) for o in orders}:
            continue
        out.append({"id": r.get("id"), "nome": r.get("name"), "data": d, "tecnico": r.get("technician"),
                    "status": r.get("status"), "distancia": r.get("total_distance"), "duracao": r.get("total_duration"),
                    # Já traz cliente/bairro de cada parada: evita rodadas extras de obter_roteiro/obter_os.
                    "os": [" · ".join(str(x) for x in (
                        o.get("os_number"), o.get("customer_name"), o.get("neighborhood"), o.get("city"),
                        o.get("stop_status") or "pendente") if x) for o in orders]})
    lim = min(int(a.get("limite") or 20), 50)
    return {"total_encontrado": len(out), "roteiros": out[:lim]}


async def obter_roteiro(ctx, a):
    from tracking_module import get_route_state
    st = await get_route_state(_s(a["roteiro_id"]), payload=ctx.payload)
    route = next((r for r in await _routes(ctx) if r.get("id") == st["route_id"]), {})
    by = {s["os_number"]: s for s in st["stops"]}
    stops = [{**{k: o.get(k) for k in ("sequence", "os_number", "customer_name", "address", "number", "neighborhood", "city")},
              **{k: by.get(_s(o.get("os_number")), {}).get(k) for k in ("status", "geo_status", "lat", "lng")}}
             for o in sorted(route.get("orders") or [], key=lambda o: o.get("sequence") or 0)]
    return {"id": st["route_id"], "nome": route.get("name"), "data": _s(route.get("date"))[:10],
            "tecnico": route.get("technician"), "status": route.get("status"), "paradas": stops, "proximo_destino": st["next"]}


async def resumo_financeiro(ctx, a):
    if not ctx.finance_unlocked:
        return {"bloqueado": True, "mensagem": "Financeiro bloqueado: abra o Financeiro e informe a senha para a Mi consultar."}
    import finance_module as fm
    txs = [fm.with_status(t) for t in await fm.M.fin_transactions.find(
        {"date": {"$gte": a["data_inicio"], "$lte": a["data_fim"]}}, {"_id": 0}).to_list(20000)]
    return {"periodo": [a["data_inicio"], a["data_fim"]], "lancamentos": len(txs), **fm.summarize(txs)}


async def buscar_estoque(ctx, a):
    ts, prods = _cache["products"]
    if time.time() - ts > 300:
        prods = await ctx.db.products.find({}, PRODUCT_FIELDS).to_list(5000)
        _cache["products"] = (time.time(), prods)
    terms = _fold(a.get("texto")).split()
    out = [p for p in prods if all(t in _fold(" ".join(_s(v) for v in p.values())) for t in terms)]
    if a.get("somente_abaixo_minimo"):
        out = [p for p in out if float(p.get("current_stock") or 0) < float(p.get("min_stock") or 0)]
    lim = min(int(a.get("limite") or 25), 50)
    return {"total_encontrado": len(out), "produtos": out[:lim]}


async def buscar_manuais(ctx, a):
    from mi_module import _search_manuals
    hits = await _search_manuals(ctx.mongo_db, a["texto"], limit=8)
    return {"trechos": [{"manual": h["title"], "pagina": h["page"], "texto": h["text"][:1500]} for h in hits]}


async def mensagens_whatsapp(ctx, a):
    phone = re.sub(r"\D", "", _s(a.get("telefone")))
    if a.get("os_numero") and not phone:
        o = await ctx.db.service_orders.find_one({"os_number": _s(a["os_numero"])}, {"phone1": 1})
        phone = re.sub(r"\D", "", _s((o or {}).get("phone1")))
    lim = min(int(a.get("limite") or 20), 50)
    import whatsapp_module
    if not whatsapp_module.api_enabled():
        # Leitura pelo WhatsApp Web: registros do monitor (conversas,
        # estado, última mensagem, OS criada) + fila de envios.
        try:
            convs = await ctx.mongo_db["mi_whatsapp_conversations"].find(
                {}, {"_id": 0}).sort("updated_at", -1).to_list(100)
        except Exception:
            convs = []
        if phone:
            convs = [c for c in convs
                     if phone[-8:] in re.sub(r"\D", "", str(c.get("phone")))]
        return {"fonte": "whatsapp_web",
                "nota": "API oficial desativada; para ler a conversa ao "
                        "vivo use whatsapp_web (nao_lidas/ler) no PC local.",
                "mensagens": [{
                    "direcao": "inbound", "contato": c.get("name") or c.get("phone"),
                    "telefone": c.get("phone"), "status": c.get("state"),
                    "quando": c.get("last_message_at"),
                    "os_number": c.get("os_number"),
                    "texto": _s(c.get("last_message"))[:300]}
                    for c in convs[:lim]]}
    docs = (await ctx.db.whatsapp_messages.find({"direction": "inbound"}, {"_id": 0}).sort("received_at", -1).to_list(200)
            + await ctx.db.whatsapp_messages.find({"direction": "outbound"}, {"_id": 0}).sort("sent_at", -1).to_list(200))
    docs.sort(key=lambda m: _s(m.get("received_at") or m.get("sent_at")), reverse=True)
    if phone:
        docs = [m for m in docs if phone[-8:] and phone[-8:] in re.sub(r"\D", "", f"{m.get('from')}{m.get('to')}")]
    return {"mensagens": [{"direcao": m.get("direction"), "contato": m.get("contact_name") or m.get("from") or m.get("to"),
                           "status": m.get("status"), "quando": m.get("received_at") or m.get("sent_at"),
                           "texto": _s(m.get("body"))[:300]} for m in docs[:lim]]}


async def propor_acao(ctx, a):
    act = a.get("acao") or {}
    if not isinstance(act, dict) or act.get("type") not in ACTION_TYPES:
        return {"erro": f"tipo de ação desconhecido: {act.get('type') if isinstance(act, dict) else act}"}
    if act["type"] in (mi_agent.CONFIRM_TYPES | {"browser_task"}) and (ctx.payload or {}).get("role") in ("technician", "tecnico"):
        return {"erro": "técnicos não podem propor esta ação"}
    ctx.proposed.append(act)
    direct = act["type"] in mi_agent.DIRECT_TYPES
    return {"proposta_registrada": not direct,
            "tarefa_registrada": direct,
            "executa_direto": direct,
            "aguarda_confirmacao": act["type"] in mi_agent.CONFIRM_TYPES,
            "nota": ("Executa direto no navegador da MI (nuvem ou PC); "
                     "não peça confirmar cartão nem diga que não tem "
                     "acesso ao site." if direct else None)}


MASTERMAQ_TOOLS = list(TOOLS)
TOOLS = MASTERMAQ_TOOLS + [tool for group in mi_capabilities.CAPABILITY_TOOLS.values()
                           for tool in group]

HANDLERS = {f.__name__: f for f in (buscar_os, obter_os, contar_os, buscar_roteiros, obter_roteiro, resumo_financeiro,
                                    buscar_estoque, buscar_manuais, mensagens_whatsapp, propor_acao)}
HANDLERS.update(mi_capabilities.HANDLERS)


async def dispatch(ctx: ToolContext, name: str, args) -> str:
    """Executa a ferramenta com validação básica e auditoria. Sempre devolve JSON."""
    t0 = time.time()
    args = args if isinstance(args, dict) else {}
    handler = HANDLERS.get(name)
    try:
        if not handler:
            raise ValueError(f"ferramenta desconhecida: {name}")
        # Defesa em profundidade: contexto de subagente (profundidade > 0)
        # nunca executa ação sensível nem manuais, mesmo se chamado fora
        # do dispatch restrito de mi_subagents.
        if int(getattr(ctx, "subagent_depth", 0) or 0) > 0 and name != "delegar_subagentes":
            import mi_subagents
            if name not in mi_subagents.READ_ONLY_TOOLS:
                raise ValueError(
                    "Subagente não executa ação sensível; o pedido deve "
                    "voltar para aprovação do usuário.")
        res = {"ok": True, "data": await handler(ctx, args)}
    except Exception as e:
        logger.warning(f"[Mi tool] {name} falhou: {e!r}")
        res = {"ok": False, "error": str(getattr(e, "detail", e))[:300]}
    try:
        await ctx.mongo_db["mi_tool_audit"].insert_one({
            "id": str(uuid.uuid4()), "user_email": (ctx.payload or {}).get("email"), "conversation_id": ctx.conversation_id,
            "tool": name, "args": {k: str(v)[:200] for k, v in args.items()},
            "ok": res["ok"], "error": res.get("error"), "ms": int((time.time() - t0) * 1000),
            "at": datetime.now(timezone.utc).isoformat()})
    except Exception:
        pass
    return json.dumps(res, ensure_ascii=False, default=str)[:30000]
