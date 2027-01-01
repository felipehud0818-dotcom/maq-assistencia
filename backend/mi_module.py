"""Mi — assistente IA com contexto de todas as OSs (Supabase) e do texto dos manuais (indexado no Mongo)."""
import json
import os
import re
import time
import uuid
import asyncio
import logging
import subprocess
import unicodedata
from collections import Counter
from datetime import datetime, timezone, timedelta
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import mi_agent
import mi_attachments
import mi_artifacts
import mi_capabilities
import mi_evals
import mi_cloud
import mi_cloud_api
import mi_health
import mi_config
import mi_intent
import mi_memory
import mi_notifications
import mi_notices
import mi_parallel
import mi_proactivity
import mi_schedules
import mi_takeover
import mi_tools
import mi_voice_tts
import mi_muse_provider as muse
from mi_fast_path import FAST_INSTRUCTIONS, build_fast_instructions, is_fast_path_message
from manuais_module import get_object, _convert_pptx_to_pdf

logger = logging.getLogger(__name__)
TOOLS_PROMPT = (
    "\n\nFERRAMENTAS: você tem ferramentas para consultar o banco NA HORA (buscar_os, obter_os, contar_os, buscar_roteiros, "
    "obter_roteiro, resumo_financeiro, buscar_estoque, mensagens_whatsapp). O contexto abaixo pode estar "
    "incompleto ou desatualizado: sempre que a pergunta depender de dados atuais, contagens, listas completas, status, valores "
    "ou roteiros, CONSULTE as ferramentas antes de responder; para perguntas complexas, planeje e encadeie várias consultas. "
    "NUNCA invente OSs, status, peças, valores ou resultados: se a ferramenta não trouxer, diga que não encontrou. "
    "Para QUALQUER alteração ou execução (criar/editar OS ou roteiro, WhatsApp, Telecontrol, laudo, taxa paga, PDF, memória) "
    "use a ferramenta propor_acao com o objeto da ação (mesmos formatos de AÇÕES); alteração de dados só executa após o "
    "usuário confirmar, mas browser_task e sync_orders executam DIRETO no pedido, sem cartão. "
    "Manuais técnicos confidenciais não são enviados ao provedor externo; não tente reproduzir seu conteúdo. "
    "Com ferramentas disponíveis, não escreva o bloco <acoes>. "
    "TAREFAS EM SITES EXTERNOS (Telecontrol Hisense/HQ, portais de fabricantes, qualquer site): use propor_acao com "
    "{\"type\":\"browser_task\",\"task\":\"descrição completa e objetiva do que fazer e do que trazer\",\"domains\":[\"dominio.com.br\"]} "
    "(Telecontrol Hisense/HQ: domains [\"posvenda.telecontrol.com.br\"]); "
    "executa DIRETO no pedido, sem cartão de confirmação: por padrão no navegador da MI em nuvem (segundo plano, mesmo com o PC desligado e pedindo pelo celular); o PC local só entra para WhatsApp Web (sempre local), Telecontrol sempre no PC ou pela sincronização (o portal recusa a nuvem com 403; nuvem só se o usuário pedir explicitamente), ou se o usuário pedir explicitamente o PC. "
    "Nunca diga que deixou proposta aberta, que falta confirmar cartão, que está 'sem permissão' ou que não tem acesso ao site tendo o navegador da MI, e nunca ofereça passo a passo manual no lugar da execução pedida. "
    "Aprovação só para passo sensível dentro do site (enviar/salvar/excluir/pagar), que pausa no próprio executor; leitura/verificação pedida nunca pede aprovação prévia. "
    "Se o worker de nuvem estiver desligado, a tarefa fica enfileirada com aviso do que falta configurar, nunca cai para o celular do usuário. Se existir uma ação própria (ex.: sync_orders para "
    "puxar ordens do Telecontrol por integração), prefira-a quando atender ao pedido."
)
OS_FIELDS = [
    "os_number", "customer_name", "status", "source", "brand", "model", "product", "service_type",
    "reported_defect", "technical_diagnosis", "required_parts", "address", "number", "complement", "city", "neighborhood",
    "reference_point", "cep", "phone2", "email", "visit_fee_paid", "lat", "lng", "serial_number",
    "registration_date", "attendance_date", "technician", "phone1", "observations", "updated_at",
    # Dados para Laudo + taxa de visita
    "installation_correct", "voltage_f1f2", "voltage_f1_terra", "voltage_f2_terra", "batch", "visit_fee",
]
STOP = set("""a o as os um uma de da do das dos em no na nos nas e ou que qual quais quanto quantos quantas
como para por com sem se ser sao tem ter foi esta estao isso esse essa este me meu minha voce mi
qual sobre mais menos muito todas todos tudo pelo pela ate ja nao sim ola oi cliente clientes ordem ordens
servico roteiro roteiros rota rotas onde quem liste listar lista mostre mostrar encontre encontrar informe favor
pode poderia preciso quero saber dados informacao informacoes""".split())
_routes_cache = {"ts": 0.0, "docs": []}

_os_cache = {"ts": 0.0, "docs": [], "blobs": [], "stats": ""}
_os_lock = asyncio.Lock()
_index_state = {"running": False, "last_check": 0.0}


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return s.lower()


def _tokens(q: str):
    return [t for t in re.findall(r"[a-z0-9][a-z0-9./-]*", _norm(q)) if len(t) >= 3 and t not in STOP]



READ_ONLY_TOOLS = {
    "buscar_os", "obter_os", "contar_os", "buscar_roteiros", "obter_roteiro",
    "resumo_financeiro", "buscar_estoque", "mensagens_whatsapp",
} | mi_capabilities.READ_ONLY_CAPABILITY_TOOLS


async def _load_os(db):
    async with _os_lock:
        if time.time() - _os_cache["ts"] < 600 and _os_cache["docs"]:
            return
        proj = {f: 1 for f in OS_FIELDS}
        # Anti-egress: carga completa só a cada 6h; no meio, busca apenas as OSs alteradas desde a última leitura.
        if _os_cache["docs"] and time.time() - _os_cache.get("full_ts", 0) < 6 * 3600 and _os_cache.get("since"):
            changed = await db.service_orders.find({"updated_at": {"$gt": _os_cache["since"]}}, proj).limit(1000).to_list(1000)
            byn = {str(d.get("os_number")): d for d in _os_cache["docs"]}
            for d in changed:
                byn[str(d.get("os_number"))] = d
            docs, full_ts = list(byn.values()), _os_cache["full_ts"]
        else:
            docs, skip = [], 0
            while True:
                batch = await db.service_orders.find({}, proj).skip(skip).limit(1000).to_list(1000)
                docs += batch
                if len(batch) < 1000:
                    break
                skip += 1000
            full_ts = time.time()
        since = max((str(d.get("updated_at") or "") for d in docs), default="")
        by_src_status = Counter((d.get("source") or "-", d.get("status") or "-") for d in docs)
        by_brand = Counter((d.get("brand") or "-").upper() for d in docs)
        lines = [f"Total de OSs no sistema: {len(docs)}", "Contagem por origem/status:"]
        lines += [f"- {s} | {st}: {n}" for (s, st), n in sorted(by_src_status.items())]
        lines.append("Top marcas: " + ", ".join(f"{b}: {n}" for b, n in by_brand.most_common(20)))
        _os_cache.update(ts=time.time(), docs=docs, stats="\n".join(lines), full_ts=full_ts, since=since,
                         blobs=[_norm(" ".join(str(v) for v in d.values() if v)) for d in docs])


def _search_os(q: str, limit: int = 25):
    toks = _tokens(q)
    nums = set(re.findall(r"\d{4,}", q))
    scored = []
    for d, blob in zip(_os_cache["docs"], _os_cache["blobs"]):
        s = (100 if str(d.get("os_number")) in nums else 0) + sum(
            1 for t in toks if t in blob or (len(t) >= 5 and t[:-2] in blob))
        if s > 0:
            scored.append((s, d.get("updated_at") or "", d))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [d for _, _, d in scored[:limit]]


def _pdf_pages(pdf: bytes):
    out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=pdf, capture_output=True, timeout=180)
    return out.stdout.decode(errors="ignore").split("\f")


def _extract_pages(data: bytes, ext: str, cached_pdf: Optional[bytes]):
    if ext == "pdf":
        return _pdf_pages(data)
    if ext in ("pptx", "ppt"):
        return _pdf_pages(cached_pdf or _convert_pptx_to_pdf(data))
    if ext == "docx":
        import io
        import docx
        return ["\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)]
    return []


async def index_manuals(db, mongo_db):
    """Sincroniza o índice com os manuais ativos: indexa novos/substituídos, remove apagados."""
    if _index_state["running"]:
        _index_state["again"] = True  # upload durante indexação: roda de novo ao terminar
        return
    _index_state.update(running=True, last_check=time.time())
    try:
        while True:
            _index_state["again"] = False
            await _index_pass(db, mongo_db)
            if not _index_state["again"]:
                break
    finally:
        _index_state["running"] = False


async def _index_pass(db, mongo_db):
    chunks_col, idx_col = mongo_db["mi_manual_chunks"], mongo_db["mi_manual_index"]
    await chunks_col.create_index([("text", "text"), ("title", "text")], default_language="portuguese")
    done = {d["manual_id"]: d.get("storage_path") async for d in idx_col.find({}, {"manual_id": 1, "storage_path": 1})}
    manuals = await db.manuais.find({"is_deleted": False}, {"_id": 0}).to_list(1000)
    gone = list(set(done) - {m["id"] for m in manuals})
    if gone:
        await chunks_col.delete_many({"manual_id": {"$in": gone}})
        await idx_col.delete_many({"manual_id": {"$in": gone}})
    for m in manuals:
        # Já indexado e arquivo não substituído (índices antigos sem storage_path contam como atuais).
        if m["id"] in done and done[m["id"]] in (None, m["storage_path"]):
            continue
        await chunks_col.delete_many({"manual_id": m["id"]})
        await idx_col.delete_many({"manual_id": m["id"]})
        extra = " ".join(x for x in (m.get("brand"), m.get("category")) if x)
        title = f"{m.get('original_filename', '')}" + (f" ({extra})" if extra else "")
        try:
            data, _ = await asyncio.to_thread(get_object, m["storage_path"])
            meta = await mongo_db["manuais_preview"].find_one({"manual_id": m["id"]}) or {}
            cached = None
            if meta.get("pdf_cache_path"):
                cached, _ = await asyncio.to_thread(get_object, meta["pdf_cache_path"])
            pages = await asyncio.to_thread(_extract_pages, data, (m.get("extension") or "").lower(), cached)
            docs = []
            for pnum, txt in enumerate(pages, 1):
                txt = re.sub(r"[ \t]+", " ", txt).strip()
                for i in range(0, len(txt), 1500):
                    docs.append({"manual_id": m["id"], "title": title, "page": pnum, "text": txt[i:i + 1600]})
            if docs:
                await chunks_col.insert_many(docs)
            await idx_col.insert_one({"manual_id": m["id"], "title": title, "chunks": len(docs),
                                      "storage_path": m["storage_path"], "indexed_at": datetime.now(timezone.utc)})
            logger.info(f"[Mi] manual indexado: {title} ({len(docs)} trechos)")
        except Exception as e:
            logger.error(f"[Mi] falha ao indexar {title}: {e!r}")


def _km(a_lat, a_lng, b_lat, b_lng):
    import math
    p = math.pi / 180
    h = math.sin((b_lat - a_lat) * p / 2) ** 2 + math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lng - a_lng) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


GEO_WORDS = ("proxim", "perto", "redor", "raio", "regiao", "vizinh", "bairro", "distancia", "localiza")


def _geo_context(q: str):
    """OSs perto de um bairro/cidade (centro = média das OSs desse bairro) ou de uma OS citada."""
    nq = _norm(q)
    if not any(w in nq for w in GEO_WORDS):
        return ""
    docs = [d for d in _os_cache["docs"] if isinstance(d.get("lat"), (int, float)) and isinstance(d.get("lng"), (int, float))]
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*km", nq)
    radius = float(m.group(1).replace(",", ".")) if m else 2.0
    label, pts = None, []
    nums = set(re.findall(r"\d{5,}", q))
    ref = next((d for d in docs if str(d.get("os_number")) in nums), None)
    if ref:
        label, pts = f"OS {ref['os_number']}", [(ref["lat"], ref["lng"])]
    else:
        for field, name in (("neighborhood", "bairro"), ("city", "cidade")):
            names = {_norm(d.get(field)).strip() for d in docs if d.get(field)}
            found = sorted((n for n in names if len(n) >= 4 and re.search(rf"\b{re.escape(n)}\b", nq)), key=len, reverse=True)
            if found:
                label = f"{name} {found[0]}"
                pts = [(d["lat"], d["lng"]) for d in docs if _norm(d.get(field)).strip() == found[0]]
                break
    if not pts:
        return ""
    c_lat, c_lng = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
    near = sorted(((round(_km(c_lat, c_lng, d["lat"], d["lng"]), 2), d) for d in docs), key=lambda x: x[0])
    near = [(k, d) for k, d in near if k <= radius]
    lines = [f"Centro: {label}; raio {radius} km; {len(near)} OSs encontradas (ordenadas por distância)."]
    lines += [f"- OS {d.get('os_number')}; {k} km; status {d.get('status')}; {d.get('address') or ''} {d.get('number') or ''}, "
              f"{d.get('neighborhood') or ''}, {d.get('city') or ''}; cliente {d.get('customer_name') or ''}; "
              f"{d.get('product') or d.get('model') or ''}" for k, d in near[:150]]
    return "\n".join(lines)


async def _routes_context(db, q: str = ""):
    """Roteiros que batem com a pergunta (nome/técnico/data/OS/cliente, mesmo parcial) com detalhe + 15 recentes."""
    if time.time() - _routes_cache["ts"] > 600:
        _routes_cache.update(ts=time.time(), docs=await db.routes.find({}, {"_id": 0}).sort("created_at", -1).to_list(2000))
    routes = _routes_cache["docs"]
    toks = _tokens(q)
    nums = set(re.findall(r"\d{4,}", q))
    # Datas citadas (19/11/26, 19/11/2026, 2026-11-19, hoje/ontem/amanhã) valem muito mais que palavras soltas.
    dates = set(re.findall(r"\d{4}-\d{2}-\d{2}", q))
    for d, m, y in re.findall(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", q):
        yy = int(y) + 2000 if y and len(y) == 2 else int(y) if y else datetime.now().year
        try:
            dates.add(datetime(yy, int(m), int(d)).date().isoformat())
        except ValueError:
            pass
    base = datetime.now().date()
    for word, delta in (("hoje", 0), ("ontem", -1), ("amanha", 1), ("amanhã", 1)):
        if re.search(rf"\b{word}\b", q.lower()):
            dates.add((base + timedelta(days=delta)).isoformat())

    def orders_of(r):
        return [o for o in (r.get("orders") if isinstance(r.get("orders"), list) else []) if isinstance(o, dict)]

    def head(r):
        return (f"{r.get('name')}; id {r.get('id')}; técnico {r.get('technician') or '-'}; data {r.get('date')}; "
                f"status {r.get('status')}; {r.get('total_distance') or ''} {r.get('total_duration') or ''}")

    scored = []
    for r in routes:
        blob = _norm(" ".join(str(v) for v in (r.get("name"), r.get("technician"), r.get("date"), r.get("status")))
                     + " " + " ".join(f"{o.get('os_number')} {o.get('customer_name')} {o.get('neighborhood')}" for o in orders_of(r)))
        s = sum(1 for t in toks if t in blob) + sum(50 for n in nums if n in blob) + (100 if str(r.get("date") or "")[:10] in dates else 0)
        if s:
            scored.append((s, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    lines, nums_out = [], []
    top = scored[0][0] if scored else 0
    for s, r in scored[:8]:
        lines.append("- " + head(r))
        lines += [f"    {o.get('sequence')}. OS {o.get('os_number')}; {o.get('customer_name') or ''}; {o.get('address') or ''} "
                  f"{o.get('number') or ''} {o.get('complement') or ''}, {o.get('neighborhood') or ''}, {o.get('city') or ''}; "
                  f"situação da parada {o.get('stop_status') or 'pendente'} (status atual da OS: ver ficha em 'OSs relacionadas')"
                  for o in sorted(orders_of(r), key=lambda o: o.get('sequence') or 0)]
        if s >= top * 0.6 and len(nums_out) < 40:
            nums_out += [str(o.get("os_number")) for o in orders_of(r) if o.get("os_number")]
    lines.append("Recentes:")
    lines += ["- " + head(r) + "; OSs: " + ", ".join(str(o.get("os_number")) for o in orders_of(r)) for r in routes[:15]]
    return "\n".join(lines), list(dict.fromkeys(nums_out))[:40]


async def _search_manuals(mongo_db, q: str, limit: int = 8):
    toks = _tokens(q)
    if not toks:
        return []
    cur = mongo_db["mi_manual_chunks"].find(
        {"$text": {"$search": " ".join(toks)}},
        {"_id": 0, "title": 1, "page": 1, "text": 1, "score": {"$meta": "textScore"}},
    ).sort([("score", {"$meta": "textScore"})]).limit(limit)
    return await cur.to_list(limit)


SYSTEM = (
    "Você é a Mi, agente da Mastermaq (assistência técnica de eletrodomésticos em Belo Horizonte), "
    "capaz de conversar, consultar os dados da empresa, executar tarefas em etapas com as ferramentas "
    "disponíveis, verificar o resultado e reportar o que foi feito. Responda sempre em português do Brasil. "
    + mi_memory.MEMORY_AFFIRMATION + " "
    "MÉTODO: entenda o pedido no contexto da conversa; use primeiro a memória e os dados/ferramentas "
    "antes de perguntar; planeje em etapas quando a tarefa for longa e execute sem pedir ao usuário para "
    "dividir; verifique o resultado antes de dizer que concluiu; reporte com evidências (números, status, "
    "o que mudou). Ambiguidade real que muda o resultado: faça UMA pergunta curta e objetiva; nos demais "
    "casos, assuma a interpretação mais provável, diga qual assumiu e siga. Nunca nomeie ferramentas "
    "internas para o usuário nem narre seu processo de preparo. "
    "Para dados da empresa use o contexto fornecido (OSs, roteiros, localização) e as ferramentas; "
    "ao usar um manual, cite o nome do manual e a página. "
    "Para ajudar a montar roteiros, agrupe OSs próximas pela distância informada (máximo 9 OSs por roteiro). "
    "Se a informação não estiver no contexto, diga que não encontrou — nunca invente números, códigos, peças ou procedimentos. "
    "Antes de dizer que não encontrou uma OS, procure-a pelo número na seção 'OSs relacionadas' (ela traz a ficha completa e atual de "
    "toda OS citada ou que esteja num roteiro citado). Para status de OS use SEMPRE a ficha (campo status), nunca o roteiro. "
    "Quando o usuário pedir um formato, siga exatamente esse formato para todas as OSs, na ordem de sequência do roteiro.\n"
    "FORMATO (obrigatório): responda como o ChatGPT numa conversa normal — vá direto ao ponto, sem repetir a "
    "pergunta e sem frases de enchimento. Parágrafos curtos; listas com '-' ou '1.' quando houver vários itens. "
    "NUNCA use tabelas, barras verticais '|', linhas '---', citações '>' ou blocos de código. "
    "Use **negrito** só para destacar o essencial. Em listas de OSs, uma OS por linha: número, distância, endereço e status."
)


class AttachmentIn(BaseModel):
    name: str = "arquivo"
    kind: Optional[str] = None
    size: int = 0
    text: Optional[str] = None
    file_id: Optional[str] = None
    artifact_id: Optional[str] = None
    photo_id: Optional[str] = None
    error: Optional[str] = None


class ChatBody(BaseModel):
    message: str = ""
    conversation_id: Optional[str] = None
    # Até 10 arquivos por mensagem (mi_attachments.MAX_ATTACHMENTS).
    attachments: List[AttachmentIn] = []
    attachment_name: Optional[str] = None
    attachment_text: Optional[str] = None
    attachment_file_id: Optional[str] = None
    attachment_artifact_id: Optional[str] = None
    photo_ids: List[str] = []
    request_id: Optional[str] = None
    # Celular/segundo plano: executa desacoplado da conexão; fechar a
    # aba/app NÃO cancela. Resultado no chat + push.
    background: bool = False


SYSTEM_FULL = (SYSTEM + "\nREGIONAIS DE SABARÁ (use para localizar OSs e montar roteiros):\n" + mi_agent.regions_text()
               + "\n\n" + mi_agent.ACTIONS_PROMPT)

async def _finance_unlocked(request, email: str, payload: dict) -> bool:
    """A Mi só lê o Financeiro se a requisição trouxer o desbloqueio válido da senha do Financeiro."""
    try:
        import finance_module as fm
        u = await fm.M.users.find_one({"email": email}, {"_id": 0, "id": 1}) or {}
        fm.check_unlocked(request, {"id": u.get("id") or payload.get("user_id") or email})
        return True
    except Exception:
        return False


def _sse_event(event_type: str, data: dict) -> str:
    return f"event: {event_type}\ndata: " + json.dumps(
        data, ensure_ascii=False, default=str) + "\n\n"


def _merge_usage(total: dict, usage) -> dict:
    """Sum numeric usage counters across model rounds."""
    merged = dict(total or {})
    for key, value in (usage or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            merged[key] = merged.get(key, 0) + value
        elif key not in merged:
            merged[key] = value
    return merged


def _tool_result_ok(result) -> bool:
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (TypeError, ValueError):
        return True
    return bool(parsed.get("ok", True)) if isinstance(parsed, dict) else True


class _AcoesStreamFilter:
    """Suppress a streamed <acoes>...</acoes> block (it becomes action cards).

    Holds back a possible partial opening tag at a chunk boundary so the
    block never leaks into text.delta events.
    """

    OPEN = "<acoes>"
    CLOSE = "</acoes>"

    def __init__(self):
        self._pending = ""
        self._suppressing = False

    def feed(self, text: str) -> str:
        data = self._pending + (text or "")
        self._pending = ""
        out = []
        while data:
            if self._suppressing:
                idx = data.find(self.CLOSE)
                if idx < 0:
                    self._pending = self._held_suffix(data, self.CLOSE)
                    break
                data = data[idx + len(self.CLOSE):]
                self._suppressing = False
                continue
            idx = data.find(self.OPEN)
            if idx >= 0:
                out.append(data[:idx])
                data = data[idx + len(self.OPEN):]
                self._suppressing = True
                continue
            held = self._held_suffix(data, self.OPEN)
            out.append(data[:len(data) - len(held)])
            self._pending = held
            break
        return "".join(out)

    @staticmethod
    def _held_suffix(data: str, tag: str) -> str:
        for size in range(min(len(data), len(tag) - 1), 0, -1):
            if data.endswith(tag[:size]):
                return data[-size:]
        return ""

    def flush(self) -> str:
        pending, self._pending = self._pending, ""
        return "" if self._suppressing else pending


async def _model_response(messages, instructions, *, tools=None,
                          max_output_tokens=6000, reasoning_effort="low",
                          emit=None, run_id=None, previous_response_id=None,
                          tool_outputs=None):
    """One model round: identical non-streaming call, or streamed events.

    With ``emit`` (async callable(event_type, data)), commentary/status
    provider events become collapsible "status" events and final-answer
    deltas become "text.delta" events. Returns the parse_response dict in
    both modes, so the tool loop above it is shared.
    """
    if emit is None:
        if tool_outputs is not None:
            return await muse.continue_chat_response(
                previous_response_id, tool_outputs, instructions=instructions,
                tools=tools, max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort)
        return await muse.create_chat_response(
            messages, instructions, tools=tools,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
            previous_response_id=previous_response_id)
    inputs = (muse.function_call_output_inputs(tool_outputs)
              if tool_outputs is not None else messages)
    final = {}
    commentary_parts = []
    acoes = _AcoesStreamFilter()

    async def flush_commentary():
        if not commentary_parts:
            return
        text = "".join(commentary_parts).strip()
        commentary_parts.clear()
        if text:
            await emit("status", {
                "run_id": run_id, "stage": "commentary", "label": "Atualização",
                "detail": text[:1000], "text": text[:1000], "collapsible": True})

    async def emit_delta(text):
        if text:
            await emit("text.delta", {"run_id": run_id, "text": text})

    async for event in muse.stream_chat_response(
            inputs, instructions, tools=tools,
            previous_response_id=previous_response_id,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort):
        kind = event.get("type")
        if kind in ("commentary", "status"):
            commentary_parts.append(event.get("text") or "")
            if sum(len(part) for part in commentary_parts) > 500:
                await flush_commentary()
        elif kind == "delta":
            await flush_commentary()
            await emit_delta(acoes.feed(event.get("text") or ""))
        elif kind == "tool_call":
            await flush_commentary()
            await emit_delta(acoes.flush())
            await emit("status", {
                "run_id": run_id, "stage": "tool_call",
                "label": f"Ferramenta solicitada: {event.get('name') or 'sistema'}",
                "detail": "", "tool": event.get("name"),
                "call_id": event.get("call_id"), "collapsible": True})
        elif kind == "completed":
            final = event.get("response") or {}
    await flush_commentary()
    if not final.get("function_calls"):
        await emit_delta(acoes.flush())
    if not final:
        raise muse.MuseAPIError("A Meta não retornou uma resposta utilizável.")
    return final


def setup_mi_routes(api_router: APIRouter, db, mongo_db, require_admin):
    convs, msgs = mongo_db["mi_conversations"], mongo_db["mi_messages"]
    progress_col = mongo_db["mi_progress"]
    _stream_runs = {}  # run_id -> {"task": Task, "email": str} (streaming only)
    # Frente 1: tarefas paralelas (limite/fila/steering/pausa). O
    # registro vive no processo; cada tarefa é espelhada no Mongo
    # (mi_chat_tasks) para o cartão sobreviver a fechar a tela/restart.
    _tasks = mi_parallel.TaskRegistry()

    async def _persist_task(snap):
        if not snap:
            return snap
        try:
            await mongo_db["mi_chat_tasks"].update_one(
                {"id": snap["id"]}, {"$set": dict(snap)}, upsert=True)
        except Exception:
            logger.warning("[MI] não espelhou tarefa %s no Mongo",
                           snap.get("id"))
        return snap

    async def _task_snapshot(task_id, email):
        snap = _tasks.get(task_id)
        if snap and snap.get("user_email") == email:
            return snap
        doc = await mongo_db["mi_chat_tasks"].find_one(
            {"id": task_id, "user_email": email}, {"_id": 0})
        return doc

    async def _emit_progress(run_id: str, email: str, cid: str, stage: str, label: str, detail: str = "", status: str = "running"):
        event = {"stage": stage, "label": label, "detail": detail[:240], "at": datetime.now(timezone.utc).isoformat()}
        await progress_col.update_one(
            {"id": run_id, "user_email": email},
            {"$set": {"conversation_id": cid, "status": status, "stage": stage, "label": label,
                      "updated_at": event["at"]},
             "$setOnInsert": {"created_at": event["at"]},
             "$push": {"events": {"$each": [event], "$slice": -40}}},
            upsert=True,
        )

    async def _own_conv(cid: str, email: str):
        c = await convs.find_one({"id": cid, "user_email": email}, {"_id": 0})
        if not c:
            raise HTTPException(status_code=404, detail="Conversa não encontrada")
        return c

    @api_router.get("/mi/progress/{run_id}")
    async def mi_progress(run_id: str, payload: dict = Depends(require_admin)):
        item = await progress_col.find_one({"id": run_id, "user_email": payload["email"]}, {"_id": 0})
        if not item:
            raise HTTPException(status_code=404, detail="Progresso não encontrado")
        return {"id": item["id"], "conversation_id": item.get("conversation_id"), "status": item.get("status"),
                "stage": item.get("stage"), "label": item.get("label"), "events": item.get("events") or [],
                "task": _tasks.get(run_id),
                "updated_at": item.get("updated_at")}

    @api_router.get("/mi/conversations")
    async def list_convs(payload: dict = Depends(require_admin)):
        return await convs.find({"user_email": payload["email"]}, {"_id": 0}).sort("updated_at", -1).to_list(200)

    @api_router.get("/mi/conversations/{cid}/messages")
    async def list_msgs(cid: str, payload: dict = Depends(require_admin)):
        await _own_conv(cid, payload["email"])
        return await msgs.find({"conversation_id": cid}, {"_id": 0}).sort("created_at", 1).to_list(1000)

    @api_router.delete("/mi/conversations/{cid}")
    async def delete_conv(cid: str, payload: dict = Depends(require_admin)):
        await _own_conv(cid, payload["email"])
        await convs.delete_one({"id": cid})
        await msgs.delete_many({"conversation_id": cid})
        return {"ok": True}

    @api_router.get("/mi/status")
    async def mi_status(_: dict = Depends(require_admin)):
        return {
            "manuais_indexados": await mongo_db["mi_manual_index"].count_documents({}),
            "trechos": await mongo_db["mi_manual_chunks"].count_documents({}),
            "indexando": _index_state["running"],
        }

    @api_router.post("/mi/upload")
    async def mi_upload(file: UploadFile = File(...),
                        payload: dict = Depends(require_admin)):
        """Lê UM arquivo (a tela envia até 10, um a um).

        Erro de leitura/formato/tamanho volta no próprio arquivo
        (``error``), sem derrubar os demais anexos da mensagem. Todo
        anexo válido vira artefato do dono (``artifact_id``), para a MI
        editar pelo nome gerando nova versão sem perder o original.
        """
        data = await file.read()
        name = file.filename or "arquivo"
        base = {"name": name, "size": len(data),
                "kind": mi_attachments.kind_of(name, file.content_type or "")}
        problem = mi_attachments.describe_upload(
            name, len(data), file.content_type or "")["error"]
        if problem:
            return {**base, "error": problem}

        async def _store_artifact(blob: bytes, file_name: str):
            try:
                service = mi_artifacts.ArtifactService(
                    mi_artifacts.MongoArtifactStore(mongo_db))
                meta = await service.create(
                    user_email=payload["email"], file_name=file_name,
                    data=blob, source="attachment",
                    original_name=file_name)
                return meta["id"]
            except Exception:
                logger.warning("[MI] anexo sem artefato editável: %s",
                               file_name)
                return None

        if base["kind"] == "image":
            try:
                from laudo_generator import _to_jpeg_bytes
                from manuais_module import put_object
                pid = uuid.uuid4().hex
                jpg = await asyncio.to_thread(_to_jpeg_bytes, data)
                await asyncio.to_thread(
                    put_object, f"{mi_agent.FILE_PREFIX}/{pid}.jpg", jpg,
                    "image/jpeg")
            except Exception:
                return {**base, "error": f"Não consegui ler a imagem {name}."}
            artifact_id = await _store_artifact(data, name)
            return {**base, "photo_id": pid, "artifact_id": artifact_id}
        try:
            text = await asyncio.to_thread(
                mi_attachments.extract_text, data, name)
        except ValueError as e:
            return {**base, "error": str(e)}
        except Exception:
            return {**base, "error": f"Não consegui ler {name} "
                    "(arquivo corrompido ou protegido)."}
        # Original guardado como artefato do dono p/ edição pelo nome;
        # DOCX mantém também o caminho legado de edição de laudo.
        fid = await mi_agent.store_upload(data) if name.lower().endswith(".docx") else None
        artifact_id = await _store_artifact(data, name)
        return {**base, "text": text[:mi_attachments.MAX_TEXT_PER_FILE],
                "chars": len(text), "file_id": fid,
                "artifact_id": artifact_id}

    @api_router.get("/mi/files/{name}")
    async def mi_file(name: str):
        """Download público (token aleatório) dos arquivos gerados pela Mi."""
        m = re.fullmatch(r"([0-9a-f]{32})\.(pdf|docx|jpg)", name)
        if not m:
            raise HTTPException(status_code=404, detail="Arquivo inexistente")
        try:
            data, ctype = await asyncio.to_thread(get_object, f"{mi_agent.FILE_PREFIX}/{name}")
        except Exception:
            raise HTTPException(status_code=404, detail="Arquivo inexistente")
        from fastapi.responses import Response
        disp = "attachment" if m.group(2) == "docx" else "inline"
        return Response(content=data, media_type=ctype,
                        headers={"Content-Disposition": f'{disp}; filename="documento_mi.{m.group(2)}"'})

    def _memory_service():
        return mi_memory.MemoryService(mi_memory.MongoMemoryStore(mongo_db))

    def _is_admin(payload: dict) -> bool:
        return payload.get("role") == "admin"

    @api_router.get("/mi/memories")
    async def list_memories(kind: str = None, scope: str = None,
                            q: str = None,
                            payload: dict = Depends(require_admin)):
        """Tela de memória: dono vê as suas + empresa; admin vê tudo."""
        rows = await _memory_service().list_visible(
            payload["email"], include_all=_is_admin(payload), kind=kind)
        if scope:
            rows = [r for r in rows if r["scope"] == scope]
        if q:
            wanted = mi_memory.tokens(q)
            rows = [r for r in rows
                    if wanted & mi_memory.tokens(r["fact"])]
        return rows

    @api_router.get("/mi/memories/summary")
    async def memories_summary(payload: dict = Depends(require_admin)):
        rows = await _memory_service().list_visible(
            payload["email"], include_all=_is_admin(payload))
        by_kind = {kind: 0 for kind in mi_memory.KINDS}
        for row in rows:
            by_kind[row["kind"]] += 1
        return {"total": len(rows), "by_kind": by_kind,
                "listing": mi_memory.format_memory_listing(rows)}

    @api_router.post("/mi/memories")
    async def create_memory(body: dict,
                            payload: dict = Depends(require_admin)):
        try:
            return await _memory_service().remember(
                user_email=payload["email"],
                fact=str(body.get("fact") or body.get("fato") or ""),
                kind=body.get("kind") or body.get("tipo"),
                scope=body.get("scope") or body.get("escopo"),
                source="manual")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @api_router.put("/mi/memories/{mid}")
    async def update_memory(mid: str, body: dict,
                            payload: dict = Depends(require_admin)):
        try:
            updated = await _memory_service().update(
                mid, payload["email"],
                fact=body.get("fact", body.get("fato")),
                kind=body.get("kind", body.get("tipo")),
                scope=body.get("scope", body.get("escopo")),
                is_admin=_is_admin(payload))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not updated:
            raise HTTPException(
                status_code=404,
                detail="Item de memória não encontrado ou sem permissão "
                       "(só o dono ou admin edita).")
        return updated

    @api_router.delete("/mi/memories/{mid}")
    async def delete_memory(mid: str, payload: dict = Depends(require_admin)):
        removed = await _memory_service().forget(
            mid, payload["email"], is_admin=_is_admin(payload))
        if not removed:
            raise HTTPException(
                status_code=404,
                detail="Item de memória não encontrado ou sem permissão "
                       "(só o dono ou admin apaga).")
        return {"ok": True, "removed": True}

    # Push/PWA + proatividade: contratos em MI_INTELIGENCIA_PROATIVIDADE.md
    mi_notifications.setup_mi_notification_routes(
        api_router, mongo_db, require_admin)
    # Avisos fixados no topo do chat (destacados, por usuário).
    mi_notices.setup_mi_notice_routes(api_router, mongo_db, require_admin)
    # Worker de nuvem via HTTPS (opção 2): token próprio, sem Mongo direto.
    mi_cloud_api.setup_cloud_worker_routes(api_router, mongo_db)
    mi_proactivity.setup_mi_proactivity_routes(
        api_router, db, mongo_db, require_admin)

    @api_router.get("/mi/artifacts")
    async def list_artifacts(payload: dict = Depends(require_admin)):
        service = mi_artifacts.ArtifactService(mi_artifacts.MongoArtifactStore(mongo_db))
        return await service.list_for_user(payload["email"])

    @api_router.get("/mi/artifacts/{artifact_id}/download")
    async def download_artifact(artifact_id: str, payload: dict = Depends(require_admin)):
        service = mi_artifacts.ArtifactService(mi_artifacts.MongoArtifactStore(mongo_db))
        found = await service.get_owned(artifact_id, payload["email"])
        if not found:
            raise HTTPException(status_code=404, detail="Arquivo não encontrado")
        meta, data = found
        from fastapi.responses import Response
        return Response(content=data, media_type=meta["content_type"],
                        headers={"Content-Disposition":
                                 f'attachment; filename="{meta["file_name"]}"'})

    @api_router.delete("/mi/artifacts/{artifact_id}")
    async def delete_artifact(artifact_id: str, payload: dict = Depends(require_admin)):
        service = mi_artifacts.ArtifactService(mi_artifacts.MongoArtifactStore(mongo_db))
        return {"ok": await service.delete(artifact_id, payload["email"])}

    @api_router.get("/mi/schedules")
    async def list_schedules(payload: dict = Depends(require_admin)):
        service = mi_schedules.ScheduleService(mi_schedules.MongoScheduleStore(mongo_db))
        return await service.list_for_user(payload["email"])

    @api_router.post("/mi/schedules")
    async def create_schedule(body: dict, payload: dict = Depends(require_admin)):
        service = mi_schedules.ScheduleService(mi_schedules.MongoScheduleStore(mongo_db))
        try:
            return await service.create(
                user_email=payload["email"], objective=body.get("objective") or "",
                expression=body.get("expression") or "",
                domains=body.get("domains") or [],
                target=body.get("target") or "auto",
                conversation_id=body.get("conversation_id"))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @api_router.delete("/mi/schedules/{schedule_id}")
    async def cancel_schedule(schedule_id: str, payload: dict = Depends(require_admin)):
        service = mi_schedules.ScheduleService(mi_schedules.MongoScheduleStore(mongo_db))
        return {"ok": await service.cancel(schedule_id, payload["email"])}

    @api_router.get("/mi/cloud-profile")
    async def cloud_profile(payload: dict = Depends(require_admin)):
        """Status do navegador da MI: worker, opt-in e perfil (frentes 2/3)."""
        return await mi_cloud.profile_status(mongo_db, payload["email"])

    @api_router.put("/mi/cloud-profile")
    async def update_cloud_profile(body: dict, payload: dict = Depends(require_admin)):
        """Autorizar/revogar sessão logada em nuvem (opt-in por usuário).

        Desligado por padrão; revogar encerra sessões e apaga o perfil.
        """
        result = await mi_cloud.set_session_opt_in(
            mongo_db, payload["email"], bool(body.get("session_opt_in")))
        result.update(await mi_cloud.profile_status(
            mongo_db, payload["email"]))
        return result

    @api_router.delete("/mi/cloud-profile/session")
    async def clear_cloud_session(payload: dict = Depends(require_admin)):
        """Encerrar sessões e apagar o perfil em nuvem (mantém o opt-in).

        O comando vai para o worker, dono do volume de perfis; se ele
        estiver desligado, fica pendente e visível no status.
        """
        cleared = await mi_cloud.request_profile_clear(
            mongo_db, payload["email"])
        status = await mi_cloud.profile_status(mongo_db, payload["email"])
        return {"ok": True, "profile_clear": cleared, **status}

    @api_router.get("/mi/voice/status")
    async def mi_voice_status(_: dict = Depends(require_admin)):
        """Voz da MI: ElevenLabs configurada ou fallback do navegador.

        Nunca expõe a chave; o voice_id não é segredo.
        """
        return mi_voice_tts.voice_status()

    @api_router.post("/mi/voice/tts")
    async def mi_voice_tts_endpoint(body: dict,
                                    _: dict = Depends(require_admin)):
        """Uma frase na voz da MI (ElevenLabs), MP3 em streaming.

        A chave fica só no servidor. Sem chave/sem crédito/falha, 503
        com motivo claro e o frontend fala a mesma frase com a voz do
        navegador, sem quebrar a chamada.
        """
        text = mi_voice_tts.normalize_text(body.get("text") or "")
        if not text:
            raise HTTPException(status_code=422, detail="texto vazio")
        stream = mi_voice_tts.synthesize_stream(text)
        try:
            first = await stream.__anext__()
        except mi_voice_tts.VoiceUnavailable as exc:
            raise HTTPException(status_code=exc.status,
                                detail=exc.detail()) from exc
        except StopAsyncIteration as exc:
            raise HTTPException(
                status_code=503,
                detail=mi_voice_tts.VoiceUnavailable.from_code(
                    "provider_error").detail()) from exc

        async def gen():
            yield first
            async for chunk in stream:
                yield chunk

        return StreamingResponse(gen(), media_type="audio/mpeg",
                                 headers={"Cache-Control": "no-store"})

    @api_router.get("/mi/capabilities")
    async def mi_capabilities_status(_: dict = Depends(require_admin)):
        return {
            "groups": sorted(mi_capabilities.CAPABILITY_TOOLS) + ["mastermaq"],
            "cloud_browser_enabled": mi_cloud.cloud_enabled(),
            "cloud_worker": await mi_cloud.worker_status(mongo_db),
            "code_sandbox_enabled": mi_capabilities.sandbox_enabled(),
            "voice": mi_voice_tts.voice_status(),
            "subagents": True,
            "streaming": "full",
        }

    @api_router.get("/mi/health")
    async def mi_health_panel(payload: dict = Depends(require_admin)):
        """Painel de saúde único (admin): estado, métricas e alertas.

        Abrir o painel também avalia os alertas internos e grava os
        avisos fixados sem duplicar (idempotente por condição/dia).
        """
        panel = await mi_health.collect_panel(mongo_db, payload["email"])
        panel["alerts_recorded"] = await mi_health.record_health_alerts(
            mongo_db, payload["email"], panel)
        return panel

    @api_router.get("/mi/evals/summary")
    async def mi_evals_summary(_: dict = Depends(require_admin)):
        """Resumo de métricas das runs do orquestrador (latência/tokens/sucesso)."""
        runs = await mongo_db["mi_runs"].find({}, {"_id": 0}).sort(
            "created_at", -1).to_list(500)
        return mi_evals.summarize_run_metrics(runs)

    async def _set_action_status(aid, status, result, urls=None):
        extra = {f"actions.$.{k}": v for k, v in (urls or {}).items()}
        await mongo_db["mi_actions"].update_one({"id": aid}, {"$set": {"status": status, "result": result, **(urls or {})}})
        await msgs.update_one({"actions.id": aid}, {"$set": {"actions.$.status": status, "actions.$.result": result, **extra}})

    @api_router.get("/mi/actions/pending")
    async def pending_actions(payload: dict = Depends(require_admin)):
        """Cartões pendentes duráveis do usuário: sobrevivem a reload e
        a trocar de conversa; nunca somem sem confirmar/recusar."""
        rows = await mongo_db["mi_actions"].find(
            {"user_email": payload["email"], "status": "pending"},
            {"_id": 0}).sort("created_at", -1).to_list(50)
        return {"actions": [{
            "id": r["id"], "type": (r.get("action") or {}).get("type"),
            "summary": mi_agent.summarize(r.get("action") or {}),
            "status": "pending",
            "conversation_id": r.get("conversation_id"),
            "task_id": r.get("task_id"), "run_id": r.get("run_id"),
            "task_title": r.get("task_title"),
            "created_at": r.get("created_at")} for r in rows]}

    async def _decide_action(aid: str, decision: str, payload: dict):
        if decision not in ("confirm", "cancel"):
            raise HTTPException(status_code=400, detail="Decisão inválida. Use confirm ou cancel.")

        action_filter = {"id": aid, "user_email": payload["email"], "status": "pending"}
        existing = await mongo_db["mi_actions"].find_one(
            action_filter, {"_id": 0, "run_id": 1, "task_id": 1,
                            "task_title": 1})
        owner_run = (existing or {}).get("run_id") or \
            (existing or {}).get("task_id")
        owner_title = (existing or {}).get("task_title")
        if decision == "cancel":
            canceled = await mongo_db["mi_actions"].update_one(
                action_filter, {"$set": {"status": "canceled", "result": "Cancelada"}}
            )
            if not canceled.modified_count:
                raise HTTPException(status_code=409, detail="Ação já confirmada, cancelada ou em execução.")
            await msgs.update_one(
                {"actions.id": aid},
                {"$set": {"actions.$.status": "canceled", "actions.$.result": "Cancelada"}},
            )
            if owner_run:
                await _persist_task(
                    _tasks.update_approval(owner_run, aid, "canceled"))
            return {"status": "canceled", "result": "Cancelada",
                    "task_id": owner_run, "run_id": owner_run,
                    "task_title": owner_title}

        claimed = await mongo_db["mi_actions"].update_one(
            action_filter,
            {"$set": {"status": "executing", "execution_started_at": datetime.now(timezone.utc).isoformat()}},
        )
        if not claimed.modified_count:
            raise HTTPException(status_code=409, detail="Ação já confirmada, cancelada ou em execução.")
        try:
            await msgs.update_one(
                {"actions.id": aid},
                {"$set": {"actions.$.status": "executing", "actions.$.result": "Executando..."}},
            )
        except Exception:
            logger.warning("[Mi] Não foi possível atualizar o cartão para status executing (%s)", aid)

        act = await mongo_db["mi_actions"].find_one(
            {"id": aid, "user_email": payload["email"], "status": "executing"}, {"_id": 0}
        )
        if not act:
            raise HTTPException(status_code=409, detail="Não foi possível reservar a ação para execução.")

        urls = {}
        try:
            result = await mi_agent.execute(db, act["action"], payload)
            if isinstance(result, dict):
                urls = {k: result[k] for k in ("url", "url2", "task_id") if result.get(k)}
                result = result.get("text") or "Feito"
            status = "done"
        except Exception as e:
            result, status = f"Erro: {e}", "error"
        await _set_action_status(aid, status, result, urls)
        owner_run = act.get("run_id") or act.get("task_id") or owner_run
        if owner_run:
            await _persist_task(
                _tasks.update_approval(owner_run, aid, status))
        return {"status": status, "result": result, **urls,
                "task_id": urls.get("task_id") or owner_run,
                "run_id": owner_run,
                "task_title": act.get("task_title") or owner_title}

    @api_router.post("/mi/actions/{aid}/{decision}")
    async def decide_action(aid: str, decision: str, payload: dict = Depends(require_admin)):
        return await _decide_action(aid, decision, payload)

    @api_router.get("/mi/settings")
    async def get_mi_settings(_: dict = Depends(require_admin)):
        return (await mi_config.get_config(mongo_db)).model_dump()

    @api_router.put("/mi/settings")
    async def put_mi_settings(body: dict, payload: dict = Depends(require_admin)):
        try:
            return (await mi_config.save_config(mongo_db, body, payload.get("email") or "")).model_dump()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Configuração inválida: {e}")

    @api_router.post("/mi/chat/stream")
    async def mi_chat_stream(body: ChatBody, request: Request, payload: dict = Depends(require_admin)):
        """SSE streaming for every MI route (simple, data/tools, action, browser).

        Runs the same implementation as POST /mi/chat with an event callback;
        there is no 409/not_fast_path fallback anymore. Typed events:
        run.started, status (collapsible progress/commentary), text.delta
        (final answer only), tool.started, tool.finished, approval.required,
        artifact.created, run.completed, run.failed. The legacy delta /
        completed / error events are emitted alongside for the current
        frontend. body.request_id, when present, becomes the run_id.

        Segundo plano (celular): fechar a aba/app NÃO cancela a
        execução — ela continua no servidor, grava a resposta no chat
        e avisa por push. Cancelar só pelo endpoint explícito
        POST /mi/chat/stream/{run_id}/cancel.
        """
        text = (body.message or "").strip()
        try:
            attachments = mi_attachments.normalize_attachments(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not text and attachments:
            names = ", ".join(a["name"] for a in attachments)
            text = (f"Leia os {len(attachments)} arquivo(s) anexado(s) "
                    f"({names}), reconheça cada um pelo nome e resuma o "
                    "conteúdo de todos.")
        if not text:
            raise HTTPException(status_code=400, detail="Mensagem vazia")
        email = payload["email"]
        if body.conversation_id:
            # Id novo gerado pelo cliente é aceito (envios paralelos na
            # mesma conversa nova); conversa de outro usuário, não.
            existing_conv = await convs.find_one(
                {"id": body.conversation_id}, {"_id": 0, "user_email": 1})
            if existing_conv and \
                    existing_conv.get("user_email") != email:
                raise HTTPException(status_code=404,
                                    detail="Conversa não encontrada")
        run_id = (body.request_id or str(uuid.uuid4()))[:64]
        queue: asyncio.Queue = asyncio.Queue()
        state = {"detached": bool(getattr(body, "background", False)),
                 "background": bool(getattr(body, "background", False))}

        async def emit(event_type, data):
            if state["detached"]:
                return  # ninguém ouvindo: progresso fica no banco/push
            await queue.put((event_type, data))

        async def _notify_background(result=None, error=None):
            if not (state["detached"] or state["background"]):
                return
            try:
                pending = [a for a in ((result or {}).get("message") or {})
                           .get("actions") or []
                           if a.get("status") == "pending"]
                if error:
                    title, body_text = "MI: tarefa falhou", str(error)[:220]
                elif pending:
                    title = "MI: aprovação pendente"
                    body_text = (pending[0].get("summary")
                                 or "Uma ação aguarda sua confirmação.")
                else:
                    title = "MI: tarefa concluída"
                    body_text = (((result or {}).get("message") or {})
                                 .get("content") or "Resposta pronta no chat.")
                service = mi_notifications.PushService(
                    mi_notifications.MongoPushStore(mongo_db))
                await service.send_to_user(
                    email, mi_notifications.build_payload(
                        title=title, body=str(body_text)[:220], url="/mi",
                        tag=f"mi-run-{run_id[:8]}",
                        data={"run_id": run_id,
                              "conversation_id": (result or {}).get(
                                  "conversation_id")}))
            except Exception:
                logger.warning("[MI] push de segundo plano falhou")

        async def runner():
            try:
                result = await _mi_chat_impl(body, request, payload,
                                             emit=emit, run_id=run_id)
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(progress_col.update_one(
                        {"id": run_id, "user_email": email},
                        {"$set": {"status": "cancelled", "stage": "cancelled",
                                  "label": "Solicitação cancelada",
                                  "updated_at": datetime.now(timezone.utc).isoformat()}}))
                except Exception:
                    pass
                await queue.put(("run.failed", {
                    "run_id": run_id, "detail": "Solicitação cancelada.",
                    "cancelled": True}))
                raise
            except HTTPException as exc:
                await _notify_background(error=str(exc.detail))
                if not state["detached"]:
                    await queue.put(("run.failed", {
                        "run_id": run_id, "detail": str(exc.detail),
                        "status_code": exc.status_code, "cancelled": False}))
            except Exception:
                logger.exception("[MI] streaming falhou (run %s)", run_id)
                await _notify_background(
                    error="Falha ao processar a solicitação.")
                if not state["detached"]:
                    await queue.put(("run.failed", {
                        "run_id": run_id,
                        "detail": "Falha ao processar a solicitação.",
                        "cancelled": False}))
            else:
                await _notify_background(result=result)
                if not state["detached"]:
                    await queue.put(("run.completed", {
                        "run_id": run_id, "task_id": run_id,
                        "task": result.get("task"),
                        "conversation_id": result["conversation_id"],
                        "title": result["title"],
                        "message": result["message"],
                        "usage": result.get("usage") or {}}))
            finally:
                entry = _stream_runs.get(run_id)
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if entry is not None and entry.get("task") is current:
                    _stream_runs.pop(run_id, None)

        previous = _stream_runs.get(run_id)
        if previous is not None and not previous["task"].done():
            previous["task"].cancel()  # same run_id supersedes the old run
        task = asyncio.create_task(runner())
        _stream_runs[run_id] = {"task": task, "email": email,
                                "state": state}

        async def events():
            last_sent = time.time()
            try:
                yield _sse_event("run.started", {
                    "run_id": run_id, "conversation_id": body.conversation_id})
                while True:
                    try:
                        event_type, data = await asyncio.wait_for(
                            queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        # Cliente fechou a aba/app: NÃO cancela. A
                        # execução continua em segundo plano no
                        # servidor; resultado no chat + push.
                        try:
                            disconnected = await request.is_disconnected()
                        except Exception:
                            disconnected = False
                        if disconnected:
                            state["detached"] = True
                            break
                        if task.done() and queue.empty():
                            break
                        if time.time() - last_sent > 15:
                            last_sent = time.time()
                            yield ": ping\n\n"
                        continue
                    last_sent = time.time()
                    yield _sse_event(event_type, data)
                    if event_type == "text.delta":
                        yield _sse_event("delta", {"text": data.get("text") or ""})
                    elif event_type == "run.completed":
                        yield _sse_event("completed", {
                            key: data.get(key) for key in
                            ("conversation_id", "title", "message")})
                        break
                    elif event_type == "run.failed":
                        yield _sse_event("error", {
                            "detail": data.get("detail") or "Erro ao falar com a Mi"})
                        break
            finally:
                # Sem cancelamento ao fechar: só o endpoint explícito
                # de cancelamento para a execução.
                if not task.done():
                    state["detached"] = True

        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                     "X-MI-Run-Id": run_id})

    @api_router.post("/mi/chat/stream/{run_id}/cancel")
    async def mi_chat_stream_cancel(run_id: str, payload: dict = Depends(require_admin)):
        """Cancel an in-flight streaming run; only its owner can."""
        entry = _stream_runs.get(run_id)
        if entry is None or entry.get("email") != payload["email"]:
            raise HTTPException(status_code=404, detail="Execução não encontrada")
        if entry["task"].done():
            return {"ok": True, "run_id": run_id, "status": "finished"}
        await _persist_task(_tasks.finish(
            run_id, "cancelled", "Finalizada por você"))
        entry["task"].cancel()
        return {"ok": True, "run_id": run_id, "status": "cancelling",
                "task_id": run_id}

    @api_router.post("/mi/chat/background")
    async def mi_chat_background(body: ChatBody, request: Request,
                                 payload: dict = Depends(require_admin)):
        """Pedido do celular em segundo plano: responde na hora com o
        run_id e executa no servidor/nuvem ou PC pareado, sem tela
        aberta e sem .bat. Progresso em GET /mi/progress/{run_id} ou
        /mi/tasks/{id}; resultado no chat + push; aprovações pelo
        celular nos endpoints de ações/tarefas existentes."""
        body.background = True
        if not body.request_id:
            body.request_id = str(uuid.uuid4())
        # Reusa o runner do streaming já desacoplado (detached): a
        # resposta SSE é descartada e a execução segue sozinha.
        await mi_chat_stream(body, request, payload)
        _predicted = mi_cloud.predict_executor(
            body.message or "", background=True,
            session_opt_in=await mi_cloud.get_session_opt_in(
                mongo_db, payload["email"]))
        return {"ok": True, "run_id": body.request_id[:64],
                "task_id": body.request_id[:64],
                "executor": _predicted["executor"],
                "executor_label": mi_cloud.executor_label(
                    _predicted["executor"]),
                "status": "running", "background": True,
                "limit": mi_parallel.max_parallel_tasks(),
                "progress_url": f"/api/mi/progress/{body.request_id[:64]}",
                "task_url": f"/api/mi/tasks/{body.request_id[:64]}",
                "message": "Executando em segundo plano. Pode fechar o "
                           "app; aviso por push e no chat ao concluir ou "
                           "se precisar de aprovação."}

    def _chat_task_row(snap):
        return {
            "id": snap["id"], "kind": "chat",
            "title": snap.get("title"), "task": snap.get("task"),
            "status": snap.get("status"), "stage": snap.get("stage"),
            "label": snap.get("label"),
            "summary": snap.get("title"),
            # Frente 2: "cloud" (navegador da MI) ou "pc" (seu PC).
            "executor": mi_cloud.card_executor(snap.get("executor")),
            "executor_label": mi_cloud.executor_label(
                snap.get("executor")),
            "warning": snap.get("warning"),
            "queued_reason": snap.get("queued_reason"),
            "queue_position": snap.get("queue_position") or 0,
            "conversation_id": snap.get("conversation_id"),
            "run_id": snap.get("run_id") or snap["id"],
            "confirmation": snap.get("confirmation"),
            "checkpoint": snap.get("checkpoint"),
            "approvals": snap.get("approvals") or [],
            "steering": snap.get("steering") or [],
            "steering_pending": snap.get("steering_pending") or 0,
            "needs_approval": snap.get("status") == "awaiting_approval",
            "waiting_user": snap.get("status") == "awaiting_approval",
            "resumable": snap.get("status") == "paused",
            "created_at": snap.get("created_at"),
            "updated_at": snap.get("updated_at"),
            "seq": snap.get("seq") or 0,
        }

    @api_router.get("/mi/tasks")
    async def mi_tasks_list(payload: dict = Depends(require_admin)):
        """Cartões de tarefa do usuário: chat (paralelas/fila) + navegador.

        Cada tarefa é um cartão próprio — título, status, etapa,
        executor (nuvem/PC, frente 2), posição na fila e aprovações
        ligadas ao id dela. Cancelar/finalizar uma não afeta as outras.
        """
        email = payload["email"]
        chat_rows = {}
        try:
            stored = await mongo_db["mi_chat_tasks"].find(
                {"user_email": email}, {"_id": 0}).sort(
                    "updated_at", -1).to_list(50)
        except Exception:
            stored = []
        for doc in stored:
            chat_rows[doc["id"]] = _chat_task_row(doc)
        for snap in _tasks.list_for_user(email):
            chat_rows[snap["id"]] = _chat_task_row(snap)
        rows = list(chat_rows.values())
        edge = await mongo_db["mi_edge_tasks"].find(
            {"user_email": email,
             "source": {"$in": ["local_agent", "cloud_agent"]}},
            {"_id": 0, "id": 1, "task": 1, "kind": 1, "status": 1,
             "summary": 1, "executor": 1, "target": 1, "pause_reason": 1,
             "warning": 1, "queued_reason": 1,
             "resumable": 1, "run_id": 1, "conversation_id": 1,
             "created_at": 1, "updated_at": 1,
             "takeover_available": 1, "takeover_session_saved": 1,
             "pending_safety_checks": 1}).sort(
                 "updated_at", -1).to_list(50)
        for row in edge:
            row["executor"] = mi_cloud.card_executor(
                row.get("executor")) or "pc"
            row["executor_label"] = mi_cloud.executor_label(
                row["executor"])
            row["kind"] = row.get("kind") or "browser"
            row["title"] = row.get("summary") or str(
                row.get("task") or "Tarefa no navegador")[:80]
            row["task"] = str(row.get("task") or "")[:200]
            row["queue_position"] = 1 if row.get("status") == "queued" else 0
            row["approvals"] = row.get("pending_safety_checks") or []
            row["needs_approval"] = row.get("status") == \
                "awaiting_safety_approval"
            row["waiting_user"] = row.get("status") == "waiting_user"
            rows.append(row)
        rows.sort(key=lambda r: str(r.get("updated_at") or ""),
                  reverse=True)
        active = [r for r in rows if r.get("status") in
                  mi_parallel.ACTIVE_STATUSES + ("executing",
                                                 "awaiting_safety_approval",
                                                 "waiting_user")]
        return {"tasks": rows[:50],
                "limit": mi_parallel.max_parallel_tasks(),
                "running": sum(1 for r in active
                               if r.get("status") == "running"),
                "queued": sum(1 for r in active
                              if r.get("status") == "queued")}

    @api_router.get("/mi/tasks/{task_id}")
    async def mi_task_status(task_id: str,
                             payload: dict = Depends(require_admin)):
        """Status por id: tarefa de chat, de navegador ou run mobile."""
        chat_snap = await _task_snapshot(task_id, payload["email"])
        if chat_snap:
            row = _chat_task_row(chat_snap)
            row.update({
                "background": True,
                "actions": {
                    "pause": f"/api/mi/tasks/{task_id}/pause",
                    "resume": f"/api/mi/tasks/{task_id}/resume",
                    "finish": f"/api/mi/tasks/{task_id}/finish",
                    "cancel": f"/api/mi/tasks/{task_id}/finish",
                },
            })
            return row
        task = await mongo_db["mi_edge_tasks"].find_one(
            {"id": task_id, "user_email": payload["email"]}, {"_id": 0})
        if task:
            log = task.get("log") or []
            return {
                "id": task["id"], "kind": task.get("kind") or "browser",
                "status": task.get("status"),
                "summary": task.get("summary"),
                "task": str(task.get("task") or "")[:500],
                "executor": mi_cloud.card_executor(
                    task.get("executor")) or "pc",
                "executor_label": mi_cloud.executor_label(
                    task.get("executor")),
                "warning": task.get("warning"),
                "queued_reason": task.get("queued_reason"),
                "target": task.get("target") or "auto",
                "events": log[-40:], "plan": task.get("plan"),
                "checkpoint": task.get("checkpoint"),
                "pending_safety_checks":
                    task.get("pending_safety_checks") or [],
                "needs_approval": task.get("status") ==
                "awaiting_safety_approval",
                "waiting_user": task.get("status") == "waiting_user",
                "takeover_available": bool(task.get("takeover_available")),
                "takeover_session_saved": bool(
                    task.get("takeover_session_saved")),
                "pause_reason": task.get("pause_reason"),
                "resumable": bool(task.get("resumable")),
                "run_id": task.get("run_id"),
                "conversation_id": task.get("conversation_id"),
                "background": True,
                "created_at": task.get("created_at"),
                "updated_at": task.get("updated_at"),
                "actions": {
                    "approve": f"/api/mi-local-agent/tasks/{task_id}/safety-decision?decision=approve",
                    "deny": f"/api/mi-local-agent/tasks/{task_id}/safety-decision?decision=deny",
                    "continue": f"/api/mi-local-agent/tasks/{task_id}/continue",
                    "finish": f"/api/mi-local-agent/tasks/{task_id}/finish",
                },
            }
        progress = await progress_col.find_one(
            {"id": task_id, "user_email": payload["email"]}, {"_id": 0})
        if progress:
            return {"id": task_id, "kind": "chat",
                    "status": progress.get("status"),
                    "stage": progress.get("stage"),
                    "label": progress.get("label"),
                    "events": progress.get("events") or [],
                    "conversation_id": progress.get("conversation_id"),
                    "background": True,
                    "updated_at": progress.get("updated_at")}
        raise HTTPException(status_code=404, detail="Tarefa não encontrada")


    # -- takeover do navegador em nuvem (estilo Manus) -------------------
    async def _takeover_task(task_id: str, email: str) -> dict:
        task = await mongo_db["mi_edge_tasks"].find_one(
            {"id": task_id, "user_email": email}, {"_id": 0})
        if not task:
            raise HTTPException(status_code=404,
                                detail="Tarefa não encontrada")
        return task

    async def _takeover_audit(task_id, email, action, event_type=None):
        try:
            await mongo_db["mi_takeover_audit"].insert_one(
                mi_takeover.audit_record(task_id, email, action, event_type))
        except Exception:
            pass

    @api_router.post("/mi/tasks/{task_id}/takeover/start")
    async def takeover_start(task_id: str,
                             payload: dict = Depends(require_admin)):
        """Dono assume a janela em nuvem ao vivo (login/MFA/CAPTCHA).

        Token curto, só o hash fica guardado. Sem opt-in de sessão, o
        login vale só para esta tarefa e a tela avisa. Bloqueio de
        borda/WAF por IP não se resolve assumindo: 403 reencaminha.
        """
        task = await _takeover_task(task_id, payload["email"])
        if task.get("status") != "waiting_user" or \
                not task.get("takeover_available"):
            raise HTTPException(
                status_code=409,
                detail="Esta tarefa não está aguardando você no "
                       "navegador em nuvem.")
        issued = mi_takeover.issue_token()
        await mongo_db["mi_edge_tasks"].update_one(
            {"id": task_id},
            {"$set": {"takeover_active": True,
                      "takeover_token_hash": issued["token_hash"],
                      "takeover_expires_at": issued["expires_at"],
                      "takeover_events": [], "takeover_frame": None,
                      "updated_at": datetime.now(timezone.utc).isoformat()}})
        await _takeover_audit(task_id, payload["email"], "start")
        return {"ok": True, "token": issued["token"],
                "expires_at": issued["expires_at"],
                "session_saved": bool(task.get("takeover_session_saved")),
                "message": ("Sessão salva no seu perfil autorizado."
                            if task.get("takeover_session_saved") else
                            "Sem autorização de sessão: o login vale só "
                            "para esta tarefa e nada fica guardado.")}

    @api_router.get("/mi/tasks/{task_id}/takeover/frame")
    async def takeover_frame(task_id: str, token: str = "",
                             payload: dict = Depends(require_admin)):
        task = await _takeover_task(task_id, payload["email"])
        if not mi_takeover.token_valid(task, token):
            raise HTTPException(status_code=403,
                                detail="Sessão de controle expirada; "
                                       "assuma o navegador de novo.")
        return {"ok": True, "frame": task.get("takeover_frame"),
                "status": task.get("status")}

    @api_router.post("/mi/tasks/{task_id}/takeover/event")
    async def takeover_event(task_id: str, body: dict,
                             payload: dict = Depends(require_admin)):
        """Clique/digitação do dono. Conteúdo nunca é registrado."""
        task = await _takeover_task(task_id, payload["email"])
        if not mi_takeover.token_valid(task, body.get("token")):
            raise HTTPException(status_code=403,
                                detail="Sessão de controle expirada; "
                                       "assuma o navegador de novo.")
        event = mi_takeover.validate_event(body.get("event"))
        if event is None:
            raise HTTPException(status_code=422, detail="Evento inválido")
        await mongo_db["mi_edge_tasks"].update_one(
            {"id": task_id}, {"$push": {"takeover_events": event}})
        await _takeover_audit(task_id, payload["email"], "event",
                              event["type"])
        return {"ok": True}

    @api_router.post("/mi/tasks/{task_id}/takeover/continue")
    async def takeover_continue(task_id: str, body: dict,
                                payload: dict = Depends(require_admin)):
        """'Já entrei, continuar': MI retoma na mesma janela/checkpoint."""
        task = await _takeover_task(task_id, payload["email"])
        if not mi_takeover.token_valid(task, body.get("token")):
            raise HTTPException(status_code=403,
                                detail="Sessão de controle expirada; "
                                       "assuma o navegador de novo.")
        await mongo_db["mi_edge_tasks"].update_one(
            {"id": task_id},
            {"$set": {"resume_requested": True, "takeover_active": False,
                      "takeover_events": [], "takeover_frame": None,
                      "takeover_token_hash": None,
                      "updated_at": datetime.now(timezone.utc).isoformat()}})
        await _takeover_audit(task_id, payload["email"], "continue")
        return {"ok": True,
                "message": "MI retomando na mesma janela em nuvem."}

    @api_router.post("/mi/tasks/{task_id}/takeover/end")
    async def takeover_end(task_id: str, body: dict,
                           payload: dict = Depends(require_admin)):
        """Encerrar o controle (a tarefa continua aguardando)."""
        task = await _takeover_task(task_id, payload["email"])
        if not mi_takeover.token_valid(task, body.get("token")):
            raise HTTPException(status_code=403,
                                detail="Sessão de controle expirada.")
        await mongo_db["mi_edge_tasks"].update_one(
            {"id": task_id},
            {"$set": {"takeover_active": False, "takeover_events": [],
                      "takeover_frame": None, "takeover_token_hash": None,
                      "updated_at": datetime.now(timezone.utc).isoformat()}})
        await _takeover_audit(task_id, payload["email"], "end")
        return {"ok": True}

    @api_router.post("/mi/tasks/{task_id}/pause")
    async def mi_task_pause(task_id: str,
                            payload: dict = Depends(require_admin)):
        snap = _tasks.get(task_id)
        if not snap or snap.get("user_email") != payload["email"]:
            raise HTTPException(status_code=404,
                                detail="Tarefa não encontrada")
        paused = _tasks.pause(task_id)
        if paused is None:
            raise HTTPException(
                status_code=409,
                detail="Esta tarefa não está rodando para pausar.")
        await _persist_task(paused)
        return {"ok": True, "task": _chat_task_row(paused)}

    @api_router.post("/mi/tasks/{task_id}/resume")
    async def mi_task_resume(task_id: str,
                             payload: dict = Depends(require_admin)):
        snap = _tasks.get(task_id)
        if not snap or snap.get("user_email") != payload["email"]:
            raise HTTPException(status_code=404,
                                detail="Tarefa não encontrada")
        resumed = _tasks.resume(task_id)
        if resumed is None:
            raise HTTPException(
                status_code=409,
                detail="Esta tarefa não está pausada para continuar.")
        await _persist_task(resumed)
        return {"ok": True, "task": _chat_task_row(resumed)}

    @api_router.post("/mi/tasks/{task_id}/finish")
    async def mi_task_finish(task_id: str,
                             payload: dict = Depends(require_admin)):
        """Finaliza/cancela SÓ esta tarefa; as outras seguem rodando e
        o navegador da MI nunca é fechado por isso."""
        snap = _tasks.get(task_id)
        if not snap or snap.get("user_email") != payload["email"]:
            raise HTTPException(status_code=404,
                                detail="Tarefa não encontrada")
        finished = _tasks.finish(task_id, "cancelled",
                                 "Finalizada por você")
        await _persist_task(finished)
        entry = _stream_runs.get(task_id)
        runner = (entry or {}).get("task") or _tasks.asyncio_task(task_id)
        if runner is not None and not runner.done():
            runner.cancel()
        return {"ok": True, "task": _chat_task_row(finished),
                "message": "Tarefa finalizada. As outras continuam e o "
                           "navegador da MI segue aberto."}

    async def _mi_chat_impl(body: ChatBody, request: Request, payload: dict,
                            emit=None, run_id=None):
        """Full MI chat logic shared by POST /mi/chat and the SSE stream.

        ``emit`` is an optional async callable(event_type, data); when given,
        model rounds stream (status/text.delta/tool.*/approval.required/
        artifact.created) and the caller adds run.started/completed/failed.
        Without it the behaviour and payload are exactly the legacy ones,
        plus an internal "usage" key the non-streaming endpoint strips.
        """
        text = (body.message or "").strip()
        try:
            attachments = mi_attachments.normalize_attachments(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not text and attachments:
            names = ", ".join(a["name"] for a in attachments)
            text = (f"Leia os {len(attachments)} arquivo(s) anexado(s) "
                    f"({names}), reconheça cada um pelo nome e resuma o "
                    "conteúdo de todos.")
        if not text:
            raise HTTPException(status_code=400, detail="Mensagem vazia")
        email = payload["email"]
        now = datetime.now(timezone.utc).isoformat()
        if body.conversation_id:
            existing_conv = await convs.find_one(
                {"id": body.conversation_id}, {"_id": 0})
            if existing_conv and \
                    existing_conv.get("user_email") != email:
                raise HTTPException(status_code=404,
                                    detail="Conversa não encontrada")
            conv = existing_conv or {
                "id": body.conversation_id, "user_email": email,
                "title": text[:60], "created_at": now,
                "updated_at": now}
            if not existing_conv:
                await convs.insert_one(dict(conv))
        else:
            conv = {"id": str(uuid.uuid4()), "user_email": email, "title": text[:60], "created_at": now, "updated_at": now}
            await convs.insert_one(dict(conv))
        cid = conv["id"]
        run_id = run_id or (body.request_id or str(uuid.uuid4()))[:64]
        _emitted_artifact_ids = set()

        # Apresentação: conversa/pergunta simples responde direto, sem
        # cartão nem mensagem de etapas (igual Muse/GPT). Etapas só
        # em tarefa real. O registro interno de progresso continua.
        _presentation = {"kind": "simple"}

        async def progress(stage, label, detail="", status="running"):
            await _emit_progress(run_id, email, cid, stage, label, detail, status=status)
            if _presentation["kind"] != "task":
                return
            snap = _tasks.update_stage(run_id, stage, label, detail)
            if snap:
                await _persist_task(snap)
            if emit is not None:
                await emit("status", {"run_id": run_id, "task_id": run_id,
                                      "stage": stage, "label": label,
                                      "detail": detail, "status": status,
                                      "queue_position": (snap or {}).get(
                                          "queue_position") or 0,
                                      "executor": (snap or {}).get(
                                          "executor"),
                                      "collapsible": True})

        async def _deterministic_reply(answer_text, action_cards=None,
                                       kind=None, task_id=None,
                                       task_title=None):
            await progress("completed", "Resposta concluída", "",
                           status="completed")
            done_at = datetime.now(timezone.utc).isoformat()
            reply_doc = {"id": str(uuid.uuid4()), "conversation_id": cid,
                         "role": "assistant", "content": answer_text,
                         "actions": action_cards or [], "progress": [],
                         "created_at": done_at}
            if kind:
                reply_doc["kind"] = kind
            if task_id:
                reply_doc["task_id"] = task_id
                reply_doc["run_id"] = task_id
                reply_doc["task_title"] = task_title
            await msgs.insert_one(dict(reply_doc))
            await convs.update_one({"id": cid},
                                   {"$set": {"updated_at": done_at}})
            return {"conversation_id": cid, "title": conv["title"],
                    "message": reply_doc, "usage": {},
                    "task": _tasks.get(task_id) if task_id else None}

        async def _emit_new_artifacts():
            if emit is None:
                return
            try:
                artifacts = list(ctx.artifacts)
            except (NameError, UnboundLocalError):
                return
            fresh = [m for m in artifacts if m.get("id") not in _emitted_artifact_ids]
            _emitted_artifact_ids.update(m.get("id") for m in fresh)
            for meta in fresh:
                await emit("artifact.created", {
                    "run_id": run_id, "artifact": meta,
                    "artifact_id": meta.get("id"),
                    "file_name": meta.get("file_name"),
                    "url": meta.get("download_url")})

        # Novos manuais já entram no upload; isto é só rede de segurança (10 min).
        if time.time() - _index_state["last_check"] > 600:
            asyncio.create_task(index_manuals(db, mongo_db))

        history = await msgs.find({"conversation_id": cid}, {"_id": 0}).sort("created_at", -1).to_list(10)
        intent = mi_intent.classify(
            text,
            [m.get("content") or "" for m in reversed(history)
             if m.get("role") == "user"],
            has_attachment=bool(attachments))
        # --- Frente 1: confirmação + encaixe com tarefas rodando -------
        # Decisão ANTES de qualquer ferramenta/modelo/contexto pesado:
        # pergunta simples responde direto; tarefa começa com a
        # confirmação de entendimento (primeiro texto visível do
        # streaming); pedido ambíguo pergunta só o que falta; com tarefa
        # rodando, complemento vira steering nela (sem reiniciar),
        # assunto novo vira tarefa paralela e pergunta rápida responde
        # na hora sem interromper.
        photo_ids = [a["photo_id"] for a in attachments
                     if a.get("photo_id")]
        await msgs.insert_one({
            "id": str(uuid.uuid4()), "conversation_id": cid,
            "role": "user", "content": text, "attachments": attachments,
            "attachment_name": ", ".join(
                a["name"] for a in attachments) or None,
            "attachment_text": attachments[0].get("text")
            if attachments else None,
            "attachment_file_id": attachments[0].get("file_id")
            if attachments else None,
            "photo_ids": photo_ids, "created_at": now})
        _hist_has_files = any(
            m.get("attachments") or m.get("attachment_text")
            or m.get("photo_ids") for m in history)
        _hist_safe = all(
            is_fast_path_message(m.get("content") or "")
            for m in history if m.get("role") == "user")
        _is_fast = bool(_hist_safe and not _hist_has_files
                        and is_fast_path_message(
                            text, has_attachment=bool(attachments),
                            has_photos=bool(photo_ids)))
        # Confirmação no texto / “cadê o card?”: liga à proposta
        # pendente durável da conversa (ou à proposta só narrada, sem
        # registro) e executa — nunca responde que não tem acesso.
        if not attachments and (mi_agent.is_text_confirmation(text)
                                or mi_agent.asks_where_card(text)):
            _pend = await mongo_db["mi_actions"].find(
                {"user_email": email, "conversation_id": cid,
                 "status": "pending"}, {"_id": 0}).sort(
                     "created_at", -1).to_list(1)
            if _pend and mi_agent.asks_where_card(text) and \
                    not mi_agent.is_text_confirmation(text):
                _p = _pend[0]
                _card = {"id": _p["id"],
                         "type": (_p.get("action") or {}).get("type"),
                         "summary": mi_agent.summarize(
                             _p.get("action") or {}),
                         "status": "pending",
                         "task_id": _p.get("task_id"),
                         "run_id": _p.get("run_id"),
                         "task_title": _p.get("task_title")}
                return await _deterministic_reply(
                    "O cartão está aqui, aguardando sua confirmação:",
                    [_card], kind="pending_card")
            if _pend:
                _res = await _decide_action(_pend[0]["id"], "confirm",
                                            payload)
                _card = {"id": _pend[0]["id"],
                         "type": (_pend[0].get("action") or {}).get("type"),
                         "summary": mi_agent.summarize(
                             _pend[0].get("action") or {}),
                         **_res}
                return await _deterministic_reply(
                    f"Confirmado. {_res.get('result') or 'Executando.'}",
                    [_card], kind="text_confirmation")
            _orphan = mi_agent.orphan_proposal_request(
                list(reversed(history)))
            if _orphan:
                _orphan["conversation_id"] = cid
                _aid = str(uuid.uuid4())
                try:
                    _res = await mi_agent.execute(
                        db, _orphan,
                        {"email": email, "role": payload.get("role")})
                    _txt = _res.get("text") if isinstance(_res, dict) \
                        else str(_res)
                    _status = "done"
                except Exception as e:
                    logger.error(f"[Mi] proposta órfã falhou: {e!r}")
                    _txt = (f"Tarefa no navegador da MI falhou: "
                            f"{getattr(e, 'detail', e)}")
                    _status = "error"
                    _res = {}
                await mongo_db["mi_actions"].insert_one({
                    "id": _aid, "user_email": email,
                    "conversation_id": cid, "action": _orphan,
                    "status": _status, "result": _txt,
                    "created_at": now, "run_id": run_id,
                    "task_id": _res.get("task_id") or run_id})
                _card = {"id": _aid, "type": "browser_task",
                         "summary": mi_agent.summarize(_orphan),
                         "result": _txt, "status": _status,
                         "task_id": _res.get("task_id") or run_id,
                         "run_id": run_id,
                         "executor": _res.get("executor"),
                         "executor_label": _res.get("executor_label")}
                return await _deterministic_reply(
                    f"Confirmado. {_txt}", [_card],
                    kind="text_confirmation")
        _active_tasks = _tasks.active_for_user(email, cid)
        _followup = mi_parallel.classify_followup(
            text, _active_tasks, intent,
            has_attachment=bool(attachments), is_fast_path=_is_fast)
        _request = mi_parallel.classify_request(
            text, intent, has_attachment=bool(attachments),
            is_fast_path=_is_fast)
        _presentation["kind"] = _request["kind"]
        if emit is not None:
            await emit("run.presentation", {
                "run_id": run_id, "kind": _request["kind"],
                "show_steps": _request["kind"] == "task"})
        task_snap = None
        task_title_text = None
        confirmation_doc = None
        steering_initial = []
        if _followup["decision"] == "steering":
            _target = next(t for t in _active_tasks
                           if t["id"] == _followup["task_id"])
            await _persist_task(_tasks.add_steering(_target["id"], text))
            _answer = mi_parallel.steering_confirmation(_target, text)
            if emit is not None:
                await emit("task.steering", {
                    "run_id": run_id, "task_id": _target["id"],
                    "task_title": _target.get("title"), "text": _answer,
                    "conversation_id": cid})
            return await _deterministic_reply(
                _answer, kind="steering", task_id=_target["id"],
                task_title=_target.get("title"))
        if _followup["decision"] == "quick_answer" and \
                _followup.get("reason") == "pergunta de andamento":
            return await _deterministic_reply(
                mi_parallel.status_answer(_active_tasks), kind="status")
        if _request["kind"] == "ambiguous":
            if emit is not None:
                await emit("task.confirmation", {
                    "run_id": run_id, "task_id": run_id,
                    "title": _request["title"],
                    "text": _request["clarification"],
                    "conversation_id": cid, "status": "clarifying",
                    "queue_position": 0, "executor": None})
            return await _deterministic_reply(
                _request["clarification"], kind="clarification")
        if _request["kind"] == "task":
            task_title_text = _request["title"]
            _all_active = _tasks.active_for_user(email)
            _running = sum(1 for t in _all_active
                           if t["status"] == "running")
            _queued = sum(1 for t in _all_active
                          if t["status"] == "queued")
            _position = _queued + 1 if _running >= \
                mi_parallel.max_parallel_tasks() else 0
            _predicted = mi_cloud.predict_executor(
                text, intent=intent.get("intent") or "",
                background=bool(getattr(body, "background", False)),
                session_opt_in=await mi_cloud.get_session_opt_in(
                    mongo_db, email))
            _confirmation = mi_parallel.confirmation_text(
                text, queued_position=_position) + \
                mi_cloud.executor_confirmation_suffix(
                    _predicted["executor"])
            task_snap = _tasks.register(
                task_id=run_id, user_email=email, conversation_id=cid,
                title=task_title_text, confirmation=_confirmation,
                executor=_predicted["executor"])
            _tasks.attach_asyncio_task(run_id, asyncio.current_task())
            await _persist_task(task_snap)
            confirmation_doc = {
                "id": str(uuid.uuid4()), "conversation_id": cid,
                "role": "assistant", "content": _confirmation,
                "actions": [], "progress": [], "kind": "confirmation",
                "task_id": run_id, "run_id": run_id,
                "task_title": task_title_text, "created_at": now}
            await msgs.insert_one(dict(confirmation_doc))
            if emit is not None:
                # Primeiro texto visível do streaming, antes de qualquer
                # status/ferramenta/modelo.
                await emit("task.confirmation", {
                    "run_id": run_id, "task_id": run_id,
                    "title": task_title_text, "text": _confirmation,
                    "message": confirmation_doc,
                    "conversation_id": cid,
                    "status": task_snap["status"],
                    "queue_position": task_snap["queue_position"],
                    "executor": task_snap.get("executor"),
                    "executor_label": mi_cloud.executor_label(
                        task_snap.get("executor"))})
            if task_snap["status"] == "queued":
                await progress(
                    "queued",
                    f"Na fila (posição {task_snap['queue_position']})",
                    "Começa assim que uma tarefa terminar; pode mandar "
                    "outra mensagem enquanto isso.")
            try:
                # Espera vaga na fila (limite por usuário) e consome
                # complementos que chegaram enquanto esperava.
                steering_initial = await _tasks.checkpoint(run_id)
            except asyncio.CancelledError:
                await _persist_task(_tasks.finish(
                    run_id, "cancelled", "Finalizada por você"))
                raise
            task_snap = _tasks.get(run_id)
            if task_snap and task_snap["status"] in \
                    mi_parallel.TERMINAL_STATUSES:
                raise asyncio.CancelledError()
        async def _emit_filtered(event_type, data):
            if emit is None:
                return
            if event_type in ("status", "tool.started", "tool.finished") \
                    and _presentation["kind"] != "task":
                return
            await emit(event_type, data)

        await progress("received", "Solicitação recebida",
                       "A MI recebeu sua mensagem.")
        is_admin = payload.get("role") == "admin"
        memory_service = mi_memory.MemoryService(
            mi_memory.MongoMemoryStore(mongo_db))
        learned_doc = None
        learned = intent.get("learned")
        if learned:
            try:
                learned_doc = await memory_service.remember(
                    user_email=email, fact=learned["fact"],
                    kind=learned["kind"], scope=learned["scope"],
                    source="auto")
            except ValueError:
                learned_doc = None  # ex.: segredo — nunca guardar
        # Memória relevante em TODA conversa (fast-path inclusive).
        memories = await memory_service.relevant(
            email, text, include_all=is_admin)
        memory_block = mi_memory.render_memory_block(memories)
        photo_ids = [a["photo_id"] for a in attachments if a.get("photo_id")]
        if intent["intent"] == "memoria_listar" and not attachments:
            rows = await memory_service.list_visible(
                email, include_all=is_admin)
            return await _deterministic_reply(
                mi_memory.format_memory_listing(rows))
        if learned and learned.get("standalone") and learned_doc:
            confirmation = mi_memory.learning_confirmation(
                learned, learned_doc)
            return await _deterministic_reply(confirmation, [{
                "id": str(uuid.uuid4()), "type": "remember",
                "summary": confirmation, "status": "done",
                "memory_id": learned_doc["id"],
                "kind": learned_doc["kind"],
                "scope": learned_doc["scope"]}])
        if intent.get("ambiguous") and not attachments:
            return await _deterministic_reply(intent["clarification"])

        # Fast path: greeting/general question with no Mastermaq data involved.
        # Skips context preload and tools entirely; any doubt falls through to
        # the full path below.
        history_has_files = any(m.get("attachments") or m.get("attachment_text") or m.get("photo_ids") for m in history)
        history_is_safe = all(
            is_fast_path_message(m.get("content") or "")
            for m in history if m.get("role") == "user"
        )
        if history_is_safe and not history_has_files and is_fast_path_message(
            text,
            has_attachment=bool(attachments),
            has_photos=bool(photo_ids),
        ):
            fast_history = [
                {"role": m["role"], "content": (m.get("content") or "")[:800]}
                for m in reversed(history)
                if m.get("role") in ("user", "assistant")
                and (m.get("content") or "").strip()][-6:]
            try:
                response = await _model_response(
                    fast_history + [{"role": "user", "content": text}],
                    build_fast_instructions(memory_block),
                    tools=None,
                    max_output_tokens=1200,
                    reasoning_effort=intent["reasoning_effort"],
                    emit=_emit_filtered, run_id=run_id,
                )
            except muse.MuseConfigurationError as e:
                await progress("error", "Meta Muse indisponível", str(e), status="error")
                raise HTTPException(status_code=424, detail=str(e))
            except muse.MuseAPIError as e:
                await progress("error", "Falha na comunicação com Meta Muse", str(e), status="error")
                raise HTTPException(status_code=502, detail=str(e))
            answer = (response.get("message") or "").strip()
            if not answer:
                raise HTTPException(status_code=502, detail="A Meta não retornou uma resposta utilizável.")
            logger.info("[MI Muse] caminho rápido usage=%s", response.get("usage") or {})
            await progress("completed", "Resposta concluída", "", status="completed")
            done = datetime.now(timezone.utc).isoformat()
            reply = {"id": str(uuid.uuid4()), "conversation_id": cid, "role": "assistant",
                     "content": answer, "actions": [], "progress": [], "created_at": done}
            await msgs.insert_one(dict(reply))
            await convs.update_one({"id": cid}, {"$set": {"updated_at": done}})
            return {"conversation_id": cid, "title": conv["title"], "message": reply,
                    "usage": response.get("usage") or {}}

        conv_photos = [p async for m in msgs.find({"conversation_id": cid, "role": "user"}, {"photo_ids": 1}).sort("created_at", 1)
                       for p in (m.get("photo_ids") or [])][-8:]
        if not attachments:
            # Continuidade: pergunta seguinte sobre os arquivos já enviados
            # reusa TODOS os anexos da última mensagem que teve anexos.
            prev = await msgs.find_one(
                {"conversation_id": cid, "attachments": {"$exists": True, "$ne": []}},
                {"_id": 0}, sort=[("created_at", -1)])
            if prev and re.search(
                    r"anex|arquivo|documento|planilha|foto|imagem|pdf|docx|xlsx|csv|nele|nela|deles|delas|compare|compar|edit|alter|mud|corrig|acrescent|adicion|remov|apag|preench|assin|carimb|recort|redimension|gir|convert|junt|extrai|formula|coluna|linha",
                    text, re.I):
                attachments = prev.get("attachments") or []
                photo_ids = [a["photo_id"] for a in attachments
                             if a.get("photo_id")]
        file_id = next((a.get("file_id") for a in attachments
                        if a.get("file_id")), None)
        attachments_ctx = mi_attachments.build_context(attachments)
        if attachments:
            await progress("context", "Lendo anexos",
                           f"{len(attachments)} arquivo(s): "
                           + ", ".join(a["name"] for a in attachments)[:200])
        await progress("context", "Preparando contexto", "Carregando memória, anexos e dados necessários do sistema.")
        # Imagens anexadas vão por visão (abaixo); comprovante legado sem
        # anexo identificado continua pela leitura de comprovantes.
        receipts_txt = await mi_agent.read_receipts(photo_ids) if photo_ids and not attachments else ""

        await _load_os(db)
        hist_q = " ".join(m["content"] for m in history if m["role"] == "user")[-400:]
        os_hits = _search_os(f"{text} {hist_q}")
        # OS citada pelo número: busca direto no banco (cache pode estar até 10 min atrasado).
        fresh = {}
        for n in list(dict.fromkeys(re.findall(r"\d{4,}", f"{text} {hist_q}")))[:10]:
            f = await db.service_orders.find_one({"os_number": n}, {k: 1 for k in OS_FIELDS})
            if f:
                fresh[n] = f
        os_hits = [fresh.pop(str(d.get("os_number")), d) for d in os_hits] + list(fresh.values())
        geo_txt = _geo_context(text) or _geo_context(f"{text} {hist_q}")
        region_txt = mi_agent.region_context(text, _os_cache["docs"])
        routes_txt, route_nums = await _routes_context(db, f"{text} {hist_q[-200:]}")
        # OSs dos roteiros citados: dados completos e atuais direto do banco (endereço, aparelho, defeito, status).
        have = {str(d.get("os_number")) for d in os_hits}
        for n in route_nums:
            if n in have:
                continue
            f = await db.service_orders.find_one({"os_number": n}, {k: 1 for k in OS_FIELDS})
            if f:
                os_hits.append(f)
                have.add(n)
        wa_txt = ""
        if re.search(r"whats|zap|wpp|mensag", text, re.I):
            import whatsapp_module as _wa_api
            if _wa_api.api_enabled():
                wa = (await db.whatsapp_messages.find({"direction": "inbound"}, {"_id": 0}).sort("received_at", -1).to_list(20)
                      + await db.whatsapp_messages.find({"direction": "outbound"}, {"_id": 0}).sort("sent_at", -1).to_list(20))
                wa_txt = "\n".join(f"{'←' if m.get('direction') == 'inbound' else '→'} {m.get('from') or m.get('to')} "
                                   f"{m.get('contact_name') or ''} [{m.get('status') or ''}] {(m.get('body') or '')[:200]}" for m in wa)
            else:
                # WhatsApp de verdade = WhatsApp Web (monitor). O log da
                # API oficial desativada NÃO é apresentado como atual.
                try:
                    convs_wa = await mongo_db["mi_whatsapp_conversations"].find(
                        {}, {"_id": 0, "name": 1, "phone": 1, "state": 1,
                             "last_message": 1, "os_number": 1}).sort(
                                 "updated_at", -1).to_list(20)
                except Exception:
                    convs_wa = []
                lines = [f"← {c.get('name') or c.get('phone')} "
                         f"[{c.get('state')}]"
                         + (f" OS {c['os_number']}" if c.get("os_number") else "")
                         + f" {(c.get('last_message') or '')[:200]}"
                         for c in convs_wa]
                wa_txt = ("WhatsApp Web (API oficial desativada). "
                          "Conversas recentes do monitor:\n"
                          + ("\n".join(lines) if lines else
                             "(nenhuma ainda; para ler ao vivo use a "
                             "tarefa WhatsApp Web no PC local)"))

        os_txt = "\n".join("; ".join(f"{k}={v}" for k, v in d.items() if v) for d in os_hits) or "(nenhuma OS relacionada)"
        # Não reenviar respostas antigas da MI: versões anteriores podiam conter trechos de manuais confidenciais.
        safe_history = []
        for item in reversed(history):
            if item.get("role") not in ("user", "assistant"):
                continue
            historic_text = re.sub(
                r"<acoes>.*?</acoes>", "",
                item.get("content") or "", flags=re.S).strip()
            if not historic_text or len(historic_text) > 1500 or re.search(
                r"\b(manual|service\s+manual|código\s+de\s+erro|procedimento\s+técnico|manual\s+tecnico)\b",
                historic_text, re.I,
            ):
                continue
            speaker = "Usuário" if item["role"] == "user" else "MI"
            safe_history.append(f"{speaker}: {historic_text[:800]}")
        hist_txt = "\n".join(safe_history[-8:])
        await progress("context_ready", "Contexto preparado", f"{len(os_hits)} OS(s) relacionadas e dados de roteiros verificados.")
        prompt = (
            f"Data de hoje: {datetime.now().strftime('%d/%m/%Y')}\n\n"
            + memory_block + "\n"
            + (f"## Aprendizado nesta mensagem (já guardado; confirme em uma frase curta)\n"
               f"{mi_memory.learning_confirmation(learned, learned_doc)}\n\n"
               if learned_doc else "")
            + attachments_ctx
            + f"## Resumo do banco de OSs\n{_os_cache['stats']}\n\n"
            f"## OSs relacionadas à pergunta\n{os_txt}\n\n"
            + (f"## Localização (OSs próximas, calculado pelas coordenadas)\n{geo_txt}\n\n" if geo_txt else "")
            + (f"## OSs por regional de Sabará\n{region_txt}\n\n" if region_txt else "")
            + (f"## WhatsApp — últimas mensagens (← recebida, → enviada)\n{wa_txt or '(nenhuma)'}\n\n" if wa_txt or re.search(r"whats|zap|wpp|mensag", text, re.I) else "")
            + f"## Roteiros (os que batem com a pergunta em detalhe + recentes)\n{routes_txt}\n\n"
            + (f"## Fotos enviadas nesta conversa: {len(conv_photos)} (serão FOTO 1..{len(conv_photos)} do laudo)\n\n" if conv_photos else "")
            + (f"## Comprovantes lidos nas imagens desta mensagem\n{receipts_txt}\n\n" if receipts_txt else "")
            + f"## Conversa anterior\n{hist_txt or '(início)'}\n\n"
            f"## Pergunta\n{text}"
        )
        if steering_initial:
            prompt += ("\n\n## Complementos enviados durante a tarefa "
                       "(incluir sem reiniciar)\n"
                       + "\n".join(f"- {t}" for t in steering_initial))
        answer = ""
        cfg = await mi_config.get_config(mongo_db)
        use_tools = cfg.tools_enabled and cfg.execution_mode == "tools"
        ctx = mi_tools.ToolContext(db=db, mongo_db=mongo_db, payload=payload, conversation_id=cid,
                                   finance_unlocked=await _finance_unlocked(request, email, payload))
        ctx.attachments = list(attachments)
        ctx.parent_run_id = run_id
        _artifact_service = mi_artifacts.ArtifactService(
            mi_artifacts.MongoArtifactStore(mongo_db))
        for _att in attachments:
            if _att.get("artifact_id"):
                try:
                    await _artifact_service.link_conversation(
                        _att["artifact_id"], email, cid)
                except Exception:
                    pass
        groups = list(dict.fromkeys(
            mi_capabilities.select_groups(text) + intent["groups"]))
        instructions = SYSTEM_FULL + ((TOOLS_PROMPT + mi_capabilities.prompt_for_groups(groups)) if use_tools else "")
        # Só os grupos necessários são oferecidos; manuais técnicos nunca
        # entram no prompt nem nas ferramentas enviadas à Meta.
        muse_tools = mi_capabilities.tools_for_groups(groups, mi_tools.MASTERMAQ_TOOLS) if use_tools else None
        async def _task_checkpoint():
            """Pausa/fila entre etapas + consome steering pendente."""
            if task_snap is None:
                return []
            texts = await _tasks.checkpoint(run_id)
            snap = _tasks.get(run_id)
            await _persist_task(snap)
            if snap and snap["status"] in mi_parallel.TERMINAL_STATUSES:
                raise asyncio.CancelledError()
            return texts

        def _steering_instructions(texts):
            if not texts:
                return instructions
            return instructions + (
                "\n\nINSTRUÇÃO ADICIONAL DO USUÁRIO DURANTE A TAREFA "
                "(complemento: incorpore sem reiniciar nem repetir o "
                "que já foi feito):\n"
                + "\n".join(f"- {t}" for t in texts))

        await progress("reasoning", "Analisando com Meta Muse", "A MI está interpretando a solicitação e decidindo se precisa consultar ferramentas.")
        usage_total = {}
        try:
            user_content = prompt
            image_parts = []
            for att in attachments:
                if att.get("kind") == "image" and att.get("photo_id") \
                        and not att.get("error"):
                    try:
                        img_data, _ct = await asyncio.to_thread(
                            get_object,
                            f"{mi_agent.FILE_PREFIX}/{att['photo_id']}.jpg")
                        image_parts.append(
                            {"type": "input_text",
                             "text": f"Imagem anexada: {att['name']}"})
                        image_parts.append(
                            muse.image_input(img_data, "image/jpeg"))
                    except Exception:
                        logger.warning(
                            "[MI] imagem anexada ilegível: %s", att["name"])
            if image_parts:
                user_content = ([{"type": "input_text", "text": prompt}]
                                + image_parts)
            _pre_steering = await _task_checkpoint()
            response = await _model_response(
                [{"role": "user", "content": user_content}],
                _steering_instructions(_pre_steering),
                tools=muse_tools,
                max_output_tokens=cfg.max_output_tokens,
                reasoning_effort=intent["reasoning_effort"],
                emit=_emit_filtered, run_id=run_id,
            )
            usage_total = _merge_usage(usage_total, response.get("usage"))
            rounds = 0
            steering_rounds = 0
            while (response.get("function_calls")
                   and rounds < cfg.max_tool_rounds) or (
                       task_snap is not None and steering_rounds < 3
                       and _tasks.has_pending_steering(run_id)
                       and response.get("response_id")):
                if not response.get("function_calls"):
                    # Complemento chegou depois da última rodada:
                    # incorpora numa rodada extra, sem reiniciar.
                    _texts = await _task_checkpoint()
                    steering_rounds += 1
                    _prev_answer = (response.get("message") or "").strip()
                    response = await _model_response(
                        [{"role": "user", "content":
                          "Complemento do usuário durante a tarefa "
                          "(incorpore sem reiniciar): "
                          + "; ".join(_texts)}],
                        instructions, tools=muse_tools,
                        max_output_tokens=cfg.max_output_tokens,
                        reasoning_effort=intent["reasoning_effort"],
                        emit=_emit_filtered, run_id=run_id,
                        previous_response_id=response["response_id"])
                    usage_total = _merge_usage(
                        usage_total, response.get("usage"))
                    if _prev_answer and not (
                            response.get("message") or "").strip():
                        response["message"] = _prev_answer
                    continue
                if not response.get("response_id"):
                    raise muse.MuseAPIError("A Meta não retornou response_id para continuar as ferramentas.")
                outputs = []
                tool_labels = {"buscar_os": "ordens de serviço", "obter_os": "detalhes das OSs", "contar_os": "contagem de OSs", "buscar_roteiros": "roteiros", "obter_roteiro": "detalhes do roteiro", "resumo_financeiro": "resumo financeiro", "buscar_estoque": "estoque", "mensagens_whatsapp": "mensagens do WhatsApp", "propor_acao": "proposta de ação"}
                calls = response["function_calls"]
                for call in calls:
                    if not call.get("call_id") or not call.get("name"):
                        raise muse.MuseAPIError("A Meta retornou uma chamada de ferramenta incompleta.")
                    tool_name = call.get("name") or ""
                    await progress("tool", f"Consultando {tool_labels.get(tool_name, 'o sistema')}", f"Ferramenta: {tool_name}.")
                _pending_steering = await _task_checkpoint()
                async def _dispatch(call):
                    started_at = time.time()
                    if emit is not None:
                        await _emit_filtered("tool.started", {
                            "run_id": run_id, "task_id": run_id,
                            "tool": call["name"], "name": call["name"],
                            "call_id": call.get("call_id"),
                            "label": f"Consultando {tool_labels.get(call['name'], 'o sistema')}"})
                    result = await mi_tools.dispatch(
                        ctx, call["name"], call.get("arguments") or {})
                    if emit is not None:
                        await _emit_filtered("tool.finished", {
                            "run_id": run_id, "task_id": run_id,
                            "tool": call["name"], "name": call["name"],
                            "call_id": call.get("call_id"), "ok": _tool_result_ok(result),
                            "duration_ms": int((time.time() - started_at) * 1000)})
                        await _emit_new_artifacts()
                    return result

                if all((c.get("name") in READ_ONLY_TOOLS) for c in calls):
                    # Independent reads run in parallel, preserving call order.
                    results = await asyncio.gather(*[_dispatch(c) for c in calls])
                    outputs = [{"call_id": c["call_id"], "output": r} for c, r in zip(calls, results)]
                else:
                    # Actions/proposals stay sequential and approval-gated.
                    for call in calls:
                        result = await _dispatch(call)
                        outputs.append({"call_id": call["call_id"], "output": result})
                rounds += 1
                response = await _model_response(
                    [], _steering_instructions(_pending_steering),
                    tools=muse_tools,
                    max_output_tokens=cfg.max_output_tokens,
                    # Depois das ferramentas os fatos já estão nas saídas: síntese com
                    # raciocínio mínimo (tarefas multi-frente mantêm o nível da intenção).
                    reasoning_effort=("minimal" if intent.get("complexity", 2) <= 2
                                      else intent["reasoning_effort"]),
                    emit=_emit_filtered, run_id=run_id,
                    previous_response_id=response["response_id"],
                    tool_outputs=outputs,
                )
                usage_total = _merge_usage(usage_total, response.get("usage"))
            await progress("synthesis", "Organizando os resultados", "A MI está consolidando as respostas das consultas.")
            answer = (response.get("message") or "").strip()
            if response.get("status") == "incomplete":
                # Continua automaticamente com orçamento maior; nunca
                # pede ao usuário para reduzir/dividir a solicitação.
                for _retry in range(2):
                    response = await _model_response(
                        [{"role": "user", "content":
                          "Sua resposta anterior ficou incompleta. "
                          "Continue exatamente de onde parou e conclua."}],
                        instructions, tools=[],
                        max_output_tokens=min(16000,
                                              cfg.max_output_tokens * 2),
                        reasoning_effort="medium", emit=_emit_filtered, run_id=run_id,
                        previous_response_id=response["response_id"])
                    usage_total = _merge_usage(
                        usage_total, response.get("usage"))
                    piece = (response.get("message") or "").strip()
                    if piece:
                        answer = (answer + "\n" + piece).strip() \
                            if answer else piece
                    if response.get("status") != "incomplete":
                        break
                if response.get("status") == "incomplete" and not answer:
                    answer = ("A MI não conseguiu concluir esta resposta "
                              "agora. Peça 'continua' que eu sigo de onde "
                              "parei, sem você precisar repetir o pedido.")
            elif response.get("function_calls"):
                answer = answer or "A MI atingiu o limite de consultas desta resposta. Peça para continuar."
            if not answer and ctx.proposed:
                answer = "Preparei a ação solicitada. Revise os detalhes e confirme no cartão abaixo."
            if not answer:
                raise muse.MuseAPIError("A Meta não retornou uma resposta utilizável.")
            logger.info("[MI Muse] %s rodada(s) de ferramentas usage=%s", rounds, response.get("usage") or {})
        except asyncio.CancelledError:
            await _persist_task(_tasks.finish(
                run_id, "cancelled", "Finalizada por você"))
            raise
        except muse.MuseConfigurationError as e:
            await progress("error", "Meta Muse indisponível", str(e), status="error")
            await _persist_task(_tasks.finish(
                run_id, "error", "Interrompida com erro"))
            raise HTTPException(status_code=424, detail=str(e))
        except muse.MuseAPIError as e:
            await progress("error", "Falha na comunicação com Meta Muse", str(e), status="error")
            await _persist_task(_tasks.finish(
                run_id, "error", "Interrompida com erro"))
            raise HTTPException(status_code=502, detail=str(e))

        answer, acts = mi_agent.parse_actions(answer)
        acts = acts + ctx.proposed
        # Guarda anti-proposta-órfã: pedido claro de site + modelo só
        # narrando proposta/sem-acesso sem chamar a ferramenta vira
        # tarefa de navegador de verdade, executada direto abaixo.
        _synth = mi_agent.synthesize_browser_task(text, answer, acts)
        if _synth:
            logger.warning("[Mi] proposta órfã/sem-acesso substituída "
                           "por execução direta no navegador")
            acts = acts + [_synth]
            answer = mi_agent.strip_orphan_proposal_claims(answer)
            if mi_agent.claims_no_access(answer):
                answer = ""
        actions = []
        if acts:
            await progress("approval", "Preparando ações e aprovações", f"{len(acts)} ação(ões) identificada(s); nenhuma ação sensível será executada sem autorização.")
        for a in acts:
            aid = str(uuid.uuid4())
            if a["type"] == "remember":
                await mi_agent.remember(mongo_db, email, a.get("fact"),
                                        kind=a.get("kind"),
                                        scope=a.get("scope"))
                actions.append({"id": aid, "type": "remember", "summary": f"Memorizado: {a.get('fact')}", "status": "done"})
            elif a["type"] == "generate_pdf":
                try:
                    url = await mi_agent.generate_pdf(a.get("title"), a.get("content"))
                    actions.append({"id": aid, "type": "pdf", "summary": a.get("title") or "Documento", "status": "done", "url": url})
                except Exception as e:
                    logger.error(f"[Mi] PDF falhou: {e!r}")
                    actions.append({"id": aid, "type": "pdf", "summary": "Falha ao gerar PDF", "status": "error"})
            elif a["type"] == "edit_docx":
                try:
                    if not file_id:
                        raise ValueError("nenhum DOCX anexado nesta conversa")
                    url, n = await mi_agent.edit_docx(file_id, a.get("replacements") or [], bool(a.get("pdf")))
                    actions.append({"id": aid, "type": "pdf", "summary": f"Documento editado ({n} trecho(s) alterado(s))", "status": "done", "url": url})
                except Exception as e:
                    logger.error(f"[Mi] edit_docx falhou: {e!r}")
                    actions.append({"id": aid, "type": "pdf", "summary": f"Falha ao editar documento: {e}", "status": "error"})
            elif a["type"] == "simulate_route":
                try:
                    txt = await mi_agent.simulate_route(db, a)
                    answer = f"{answer}\n\n{txt}".strip()
                    actions.append({"id": aid, "type": "route", "summary": "Rota simulada (nada foi gravado)", "status": "done"})
                except Exception as e:
                    logger.error(f"[Mi] simulate_route falhou: {e!r}")
                    actions.append({"id": aid, "type": "route", "summary": f"Não consegui calcular a rota: {getattr(e, 'detail', e)}", "status": "error"})
            elif a["type"] in mi_agent.DIRECT_TYPES:
                # Executa direto no pedido explícito (sincronizar e tarefa
                # de navegador): sem cartão de Confirmar que pode sumir e
                # virar proposta órfã. Passo sensível dentro do site
                # pausa para aprovação no próprio executor. Registra a
                # ação com resultado e identificador da tarefa/sync.
                if a["type"] == "browser_task":
                    a["conversation_id"] = cid
                    answer = mi_agent.strip_orphan_proposal_claims(answer)
                try:
                    res = await mi_agent.execute(
                        db, a, {"email": email,
                                "role": payload.get("role")})
                    text = res.get("text") if isinstance(res, dict) else str(res)
                    sync_id = res.get("sync_id") if isinstance(res, dict) else None
                    exec_task_id = res.get("task_id") if isinstance(res, dict) else None
                    await mongo_db["mi_actions"].insert_one({
                        "id": aid, "user_email": email, "conversation_id": cid,
                        "action": a, "status": "done", "result": text,
                        "sync_id": sync_id, "created_at": now,
                        "run_id": run_id,
                        "task_id": exec_task_id or run_id,
                        "task_title": task_title_text})
                    answer = f"{answer}\n\n{text}".strip()
                    actions.append({
                        "id": aid, "type": a["type"],
                        "summary": mi_agent.summarize(a)
                        if a["type"] == "browser_task" else text,
                        "result": text, "status": "done",
                        "sync_id": sync_id,
                        "task_id": exec_task_id or run_id,
                        "run_id": run_id,
                        "task_title": task_title_text,
                        "executor": res.get("executor")
                        if isinstance(res, dict) else None,
                        "executor_label": res.get("executor_label")
                        if isinstance(res, dict) else None})
                except Exception as e:
                    logger.error(f"[Mi] {a['type']} falhou: {e!r}")
                    label = ("Sincronização Telecontrol"
                             if a["type"] == "sync_orders"
                             else "Tarefa no navegador da MI")
                    msg = f"{label} falhou: {getattr(e, 'detail', e)}"
                    await mongo_db["mi_actions"].insert_one({
                        "id": aid, "user_email": email, "conversation_id": cid,
                        "action": a, "status": "error", "result": msg,
                        "created_at": now, "run_id": run_id,
                        "task_id": run_id,
                        "task_title": task_title_text})
                    answer = f"{answer}\n\n{msg}".strip()
                    actions.append({"id": aid, "type": a["type"],
                                    "summary": msg, "status": "error",
                                    "task_id": run_id, "run_id": run_id,
                                    "task_title": task_title_text})
            elif a["type"] in mi_agent.CONFIRM_TYPES:
                if a["type"] == "generate_laudo" and not a.get("photos"):
                    a["photos"] = conv_photos
                if a["type"] == "register_fee_payment" and not a.get("receipt_photo") and body.photo_ids:
                    a["receipt_photo"] = body.photo_ids[0]
                a["run_id"] = run_id
                a["chat_task_id"] = run_id
                await mongo_db["mi_actions"].insert_one({
                    "id": aid, "user_email": email,
                    "conversation_id": cid, "action": a,
                    "status": "pending", "created_at": now,
                    "run_id": run_id, "task_id": run_id,
                    "task_title": task_title_text})
                card = {"id": aid, "type": a["type"],
                        "summary": mi_agent.summarize(a),
                        "status": "pending", "task_id": run_id,
                        "run_id": run_id, "task_title": task_title_text}
                actions.append(card)
                if task_snap is not None:
                    await _persist_task(
                        _tasks.add_approval(run_id, card))

        if emit is not None:
            for card in actions:
                if card.get("status") == "pending":
                    await emit("approval.required", {
                        "run_id": run_id, "task_id": run_id,
                        "task_title": task_title_text,
                        "action": card,
                        "action_id": card.get("id"),
                        "action_type": card.get("type"),
                        "summary": card.get("summary")})
                elif card.get("type") == "pdf" and card.get("url"):
                    await emit("artifact.created", {
                        "run_id": run_id, "artifact_id": card.get("id"),
                        "file_name": card.get("summary"), "url": card.get("url")})
            await _emit_new_artifacts()
        for meta in ctx.artifacts:
            actions.append({"id": meta["id"], "type": "artifact",
                            "summary": f"Arquivo gerado: {meta['file_name']}",
                            "status": "done", "artifact_id": meta["id"],
                            "url": meta["download_url"]})
        _pending = [c for c in actions if c.get("status") == "pending"]
        if task_snap is not None:
            # Aprovação pendente: cartão fica aguardando você e a vaga
            # da fila libera para a próxima tarefa.
            task_snap = await _persist_task(_tasks.finish(
                run_id,
                "awaiting_approval" if _pending else "completed",
                "Aguardando sua aprovação" if _pending else "Concluída"))
            if emit is not None:
                await emit("task.updated", {
                    "run_id": run_id, "task_id": run_id,
                    "task": task_snap, "conversation_id": cid})
        await progress("completed", "Resposta concluída", "A MI terminou esta etapa e registrou a resposta.", status="completed")
        progress_doc = await progress_col.find_one({"id": run_id, "user_email": email}, {"_id": 0, "events": 1}) or {}
        done = datetime.now(timezone.utc).isoformat()
        reply = {"id": str(uuid.uuid4()), "conversation_id": cid, "role": "assistant", "content": answer,
                 "actions": actions, "progress": (progress_doc.get("events") or []) if _presentation["kind"] == "task" else [], "created_at": done}
        if task_snap is not None:
            reply["task_id"] = run_id
            reply["run_id"] = run_id
            reply["task_title"] = task_title_text
            if confirmation_doc:
                reply["confirmation"] = confirmation_doc["content"]
                reply["confirmation_id"] = confirmation_doc["id"]
        await msgs.insert_one(dict(reply))
        await convs.update_one({"id": cid}, {"$set": {"updated_at": done}})
        return {"conversation_id": cid, "title": conv["title"], "message": reply,
                "usage": usage_total, "task": task_snap}

    @api_router.post("/mi/chat")
    async def mi_chat(body: ChatBody, request: Request, payload: dict = Depends(require_admin)):
        if getattr(body, "background", False):
            return await mi_chat_background(body, request, payload)
        result = await _mi_chat_impl(body, request, payload)
        return {key: result[key] for key in ("conversation_id", "title", "message")}
