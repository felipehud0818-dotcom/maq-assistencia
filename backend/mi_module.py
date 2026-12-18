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
import mi_artifacts
import mi_capabilities
import mi_cloud
import mi_config
import mi_memory
import mi_schedules
import mi_tools
import mi_muse_provider as muse
from mi_fast_path import FAST_INSTRUCTIONS, is_fast_path_message
from manuais_module import get_object, _convert_pptx_to_pdf

logger = logging.getLogger(__name__)
TOOLS_PROMPT = (
    "\n\nFERRAMENTAS: você tem ferramentas para consultar o banco NA HORA (buscar_os, obter_os, contar_os, buscar_roteiros, "
    "obter_roteiro, resumo_financeiro, buscar_estoque, mensagens_whatsapp). O contexto abaixo pode estar "
    "incompleto ou desatualizado: sempre que a pergunta depender de dados atuais, contagens, listas completas, status, valores "
    "ou roteiros, CONSULTE as ferramentas antes de responder; para perguntas complexas, planeje e encadeie várias consultas. "
    "NUNCA invente OSs, status, peças, valores ou resultados: se a ferramenta não trouxer, diga que não encontrou. "
    "Para QUALQUER alteração ou execução (criar/editar OS ou roteiro, WhatsApp, Telecontrol, laudo, taxa paga, PDF, memória) "
    "use a ferramenta propor_acao com o objeto da ação (mesmos formatos de AÇÕES); ela só executa após o usuário confirmar. "
    "Manuais técnicos confidenciais não são enviados ao provedor externo; não tente reproduzir seu conteúdo. "
    "Com ferramentas disponíveis, não escreva o bloco <acoes>. "
    "TAREFAS EM SITES EXTERNOS (Telecontrol Hisense/HQ, portais de fabricantes, qualquer site): use propor_acao com "
    "{\"type\":\"browser_task\",\"task\":\"descrição completa e objetiva do que fazer e do que trazer\",\"domains\":[\"dominio.com.br\"]} "
    "(Telecontrol Hisense/HQ: domains [\"posvenda.telecontrol.com.br\"]); "
    "o agente local MI executa no Chrome do computador Windows pareado, sem extensão. Nunca diga que está 'sem permissão': "
    "proponha a browser_task e explique que, ao confirmar o cartão, o agente local executa a tarefa; se não houver computador pareado, ela aguardará na fila. Se existir uma ação própria (ex.: sync_orders para "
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
    "Você é a Mi, assistente da Mastermaq (assistência técnica de eletrodomésticos em Belo Horizonte). "
    "Responda sempre em português do Brasil. Use SOMENTE os dados de contexto fornecidos (OSs, roteiros, "
    "localização das OSs e trechos de manuais). Ao usar um manual, cite o nome do manual e a página. "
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


class ChatBody(BaseModel):
    message: str
    conversation_id: Optional[str] = None
    attachment_name: Optional[str] = None
    attachment_text: Optional[str] = None
    attachment_file_id: Optional[str] = None
    photo_ids: List[str] = []
    request_id: Optional[str] = None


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


def setup_mi_routes(api_router: APIRouter, db, mongo_db, require_admin):
    convs, msgs = mongo_db["mi_conversations"], mongo_db["mi_messages"]
    progress_col = mongo_db["mi_progress"]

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
    async def mi_upload(file: UploadFile = File(...), _: dict = Depends(require_admin)):
        data = await file.read()
        if (file.content_type or "").startswith("image/") or re.search(r"\.(jpe?g|png|webp|heic)$", file.filename or "", re.I):
            from laudo_generator import _to_jpeg_bytes
            from manuais_module import put_object
            pid = uuid.uuid4().hex
            jpg = await asyncio.to_thread(_to_jpeg_bytes, data)
            await asyncio.to_thread(put_object, f"{mi_agent.FILE_PREFIX}/{pid}.jpg", jpg, "image/jpeg")
            return {"name": file.filename, "photo_id": pid}
        try:
            text = await asyncio.to_thread(mi_agent.extract_upload, data, file.filename or "")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        # DOCX: guarda o original para a Mi editar sem perder layout.
        fid = await mi_agent.store_upload(data) if (file.filename or "").lower().endswith(".docx") else None
        return {"name": file.filename, "text": text[:60000], "chars": len(text), "file_id": fid}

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

    @api_router.get("/mi/memories")
    async def list_memories(payload: dict = Depends(require_admin)):
        return await mi_agent.get_memories(mongo_db, payload["email"])

    @api_router.delete("/mi/memories/{mid}")
    async def delete_memory(mid: str, payload: dict = Depends(require_admin)):
        await mongo_db["mi_memories"].delete_one({"id": mid, "user_email": payload["email"]})
        return {"ok": True}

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
        return {"cloud_enabled": mi_cloud.cloud_enabled(),
                "session_opt_in": await mi_cloud.get_session_opt_in(mongo_db, payload["email"])}

    @api_router.put("/mi/cloud-profile")
    async def update_cloud_profile(body: dict, payload: dict = Depends(require_admin)):
        return await mi_cloud.set_session_opt_in(
            mongo_db, payload["email"], bool(body.get("session_opt_in")))

    @api_router.delete("/mi/cloud-profile/session")
    async def clear_cloud_session(payload: dict = Depends(require_admin)):
        await mi_cloud.set_session_opt_in(mongo_db, payload["email"], False)
        return {"ok": True, "session_opt_in": False}

    @api_router.get("/mi/capabilities")
    async def mi_capabilities_status(_: dict = Depends(require_admin)):
        return {
            "groups": sorted(mi_capabilities.CAPABILITY_TOOLS) + ["mastermaq"],
            "cloud_browser_enabled": mi_cloud.cloud_enabled(),
            "code_sandbox_enabled": mi_capabilities.sandbox_enabled(),
        }

    async def _set_action_status(aid, status, result, urls=None):
        extra = {f"actions.$.{k}": v for k, v in (urls or {}).items()}
        await mongo_db["mi_actions"].update_one({"id": aid}, {"$set": {"status": status, "result": result, **(urls or {})}})
        await msgs.update_one({"actions.id": aid}, {"$set": {"actions.$.status": status, "actions.$.result": result, **extra}})

    @api_router.post("/mi/actions/{aid}/{decision}")
    async def decide_action(aid: str, decision: str, payload: dict = Depends(require_admin)):
        if decision not in ("confirm", "cancel"):
            raise HTTPException(status_code=400, detail="Decisão inválida. Use confirm ou cancel.")

        action_filter = {"id": aid, "user_email": payload["email"], "status": "pending"}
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
            return {"status": "canceled", "result": "Cancelada"}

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
        return {"status": status, "result": result, **urls}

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
    async def mi_chat_stream(body: ChatBody, payload: dict = Depends(require_admin)):
        """SSE streaming for the fast path only.

        Returns 409 before any side effect when the message needs the full
        context/tool path, so the frontend can fall back to POST /mi/chat.
        """
        text = (body.message or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Mensagem vazia")
        if not is_fast_path_message(
            text,
            has_attachment=bool(body.attachment_text or body.attachment_file_id),
            has_photos=bool(body.photo_ids),
        ):
            raise HTTPException(status_code=409, detail="not_fast_path")
        email = payload["email"]
        now = datetime.now(timezone.utc).isoformat()
        if body.conversation_id:
            conv = await _own_conv(body.conversation_id, email)
            history = await msgs.find({"conversation_id": conv["id"]}, {"_id": 0}).sort("created_at", -1).to_list(10)
            if any(m.get("attachment_text") or m.get("photo_ids") for m in history) or not all(
                is_fast_path_message(m.get("content") or "")
                for m in history if m.get("role") == "user"
            ):
                raise HTTPException(status_code=409, detail="not_fast_path")
        else:
            conv = {"id": str(uuid.uuid4()), "user_email": email, "title": text[:60],
                    "created_at": now, "updated_at": now}
            await convs.insert_one(dict(conv))
        cid = conv["id"]
        await msgs.insert_one({"id": str(uuid.uuid4()), "conversation_id": cid, "role": "user",
                               "content": text, "attachment_name": None, "attachment_text": None,
                               "attachment_file_id": None, "photo_ids": [], "created_at": now})

        async def events():
            answer_parts = []
            final = {}
            try:
                async for event in muse.stream_chat_response(
                    [{"role": "user", "content": text}],
                    FAST_INSTRUCTIONS,
                    max_output_tokens=1200,
                    reasoning_effort="minimal",
                ):
                    if event.get("type") == "delta":
                        answer_parts.append(event.get("text") or "")
                        yield "event: delta\ndata: " + json.dumps(
                            {"text": event.get("text") or ""}, ensure_ascii=False) + "\n\n"
                    elif event.get("type") == "completed":
                        final = event.get("response") or {}
            except Exception as exc:
                logger.warning("[MI Muse] streaming falhou: %s", type(exc).__name__)
                yield "event: error\ndata: " + json.dumps(
                    {"detail": "Falha na comunicação com Meta Muse."}, ensure_ascii=False) + "\n\n"
                return
            answer = (final.get("message") or "".join(answer_parts)).strip()
            if not answer:
                yield "event: error\ndata: " + json.dumps(
                    {"detail": "A Meta não retornou uma resposta utilizável."}, ensure_ascii=False) + "\n\n"
                return
            logger.info("[MI Muse] streaming caminho rápido usage=%s", final.get("usage") or {})
            done = datetime.now(timezone.utc).isoformat()
            reply = {"id": str(uuid.uuid4()), "conversation_id": cid, "role": "assistant",
                     "content": answer, "actions": [], "progress": [], "created_at": done}
            await msgs.insert_one(dict(reply))
            await convs.update_one({"id": cid}, {"$set": {"updated_at": done}})
            yield "event: completed\ndata: " + json.dumps(
                {"conversation_id": cid, "title": conv["title"], "message": reply},
                ensure_ascii=False) + "\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @api_router.post("/mi/chat")
    async def mi_chat(body: ChatBody, request: Request, payload: dict = Depends(require_admin)):
        text = (body.message or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Mensagem vazia")
        email = payload["email"]
        now = datetime.now(timezone.utc).isoformat()
        if body.conversation_id:
            conv = await _own_conv(body.conversation_id, email)
        else:
            conv = {"id": str(uuid.uuid4()), "user_email": email, "title": text[:60], "created_at": now, "updated_at": now}
            await convs.insert_one(dict(conv))
        cid = conv["id"]
        run_id = (body.request_id or str(uuid.uuid4()))[:64]
        await _emit_progress(run_id, email, cid, "received", "Solicitação recebida", "A MI recebeu sua mensagem.")

        # Novos manuais já entram no upload; isto é só rede de segurança (10 min).
        if time.time() - _index_state["last_check"] > 600:
            asyncio.create_task(index_manuals(db, mongo_db))

        history = await msgs.find({"conversation_id": cid}, {"_id": 0}).sort("created_at", -1).to_list(10)
        await msgs.insert_one({"id": str(uuid.uuid4()), "conversation_id": cid, "role": "user", "content": text,
                               "attachment_name": body.attachment_name, "attachment_text": body.attachment_text,
                               "attachment_file_id": body.attachment_file_id, "photo_ids": body.photo_ids, "created_at": now})
        # Fast path: greeting/general question with no Mastermaq data involved.
        # Skips context preload and tools entirely; any doubt falls through to
        # the full path below.
        history_has_files = any(m.get("attachment_text") or m.get("photo_ids") for m in history)
        history_is_safe = all(
            is_fast_path_message(m.get("content") or "")
            for m in history if m.get("role") == "user"
        )
        if history_is_safe and not history_has_files and is_fast_path_message(
            text,
            has_attachment=bool(body.attachment_text or body.attachment_file_id),
            has_photos=bool(body.photo_ids),
        ):
            try:
                response = await muse.create_chat_response(
                    [{"role": "user", "content": text}],
                    FAST_INSTRUCTIONS,
                    tools=None,
                    max_output_tokens=1200,
                    reasoning_effort="minimal",
                )
            except muse.MuseConfigurationError as e:
                await _emit_progress(run_id, email, cid, "error", "Meta Muse indisponível", str(e), status="error")
                raise HTTPException(status_code=424, detail=str(e))
            except muse.MuseAPIError as e:
                await _emit_progress(run_id, email, cid, "error", "Falha na comunicação com Meta Muse", str(e), status="error")
                raise HTTPException(status_code=502, detail=str(e))
            answer = (response.get("message") or "").strip()
            if not answer:
                raise HTTPException(status_code=502, detail="A Meta não retornou uma resposta utilizável.")
            logger.info("[MI Muse] caminho rápido usage=%s", response.get("usage") or {})
            await _emit_progress(run_id, email, cid, "completed", "Resposta concluída", "", status="completed")
            done = datetime.now(timezone.utc).isoformat()
            reply = {"id": str(uuid.uuid4()), "conversation_id": cid, "role": "assistant",
                     "content": answer, "actions": [], "progress": [], "created_at": done}
            await msgs.insert_one(dict(reply))
            await convs.update_one({"id": cid}, {"$set": {"updated_at": done}})
            return {"conversation_id": cid, "title": conv["title"], "message": reply}

        conv_photos = [p async for m in msgs.find({"conversation_id": cid, "role": "user"}, {"photo_ids": 1}).sort("created_at", 1)
                       for p in (m.get("photo_ids") or [])][-8:]
        attach = body.attachment_text and (body.attachment_name, body.attachment_text)
        file_id = body.attachment_file_id
        if not attach:
            prev = await msgs.find_one({"conversation_id": cid, "attachment_text": {"$nin": [None, ""]}}, {"_id": 0}, sort=[("created_at", -1)])
            attach = prev and (prev["attachment_name"], prev["attachment_text"])
            file_id = prev and prev.get("attachment_file_id")
        manual_attachment_blocked = bool(
            attach and re.search(
                r"\b(manual|service\s+manual|manual\s+(?:tecnico|técnico|de\s+servico|de\s+serviço|de\s+reparo)|guia\s+tecnico)\b",
                f"{attach[0] or ''}\n{(attach[1] or '')[:5000]}",
                re.I,
            )
        )
        if manual_attachment_blocked:
            logger.warning("[MI] Anexo identificado como manual técnico; conteúdo não enviado ao Meta Muse.")
            attach = None
        await _emit_progress(run_id, email, cid, "context", "Preparando contexto", "Carregando memória, anexos e dados necessários do sistema.")
        memories = await mi_memory.MemoryService(
            mi_memory.MongoMemoryStore(mongo_db)).relevant(email, text)
        receipts_txt = await mi_agent.read_receipts(body.photo_ids) if body.photo_ids else ""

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
            wa = (await db.whatsapp_messages.find({"direction": "inbound"}, {"_id": 0}).sort("received_at", -1).to_list(20)
                  + await db.whatsapp_messages.find({"direction": "outbound"}, {"_id": 0}).sort("sent_at", -1).to_list(20))
            wa_txt = "\n".join(f"{'←' if m.get('direction') == 'inbound' else '→'} {m.get('from') or m.get('to')} "
                               f"{m.get('contact_name') or ''} [{m.get('status') or ''}] {(m.get('body') or '')[:200]}" for m in wa)

        os_txt = "\n".join("; ".join(f"{k}={v}" for k, v in d.items() if v) for d in os_hits) or "(nenhuma OS relacionada)"
        # Não reenviar respostas antigas da MI: versões anteriores podiam conter trechos de manuais confidenciais.
        safe_history = []
        for item in reversed(history):
            if item.get("role") != "user":
                continue
            historic_text = (item.get("content") or "").strip()
            if len(historic_text) > 1000 or re.search(
                r"\b(manual|service\s+manual|código\s+de\s+erro|procedimento\s+técnico|manual\s+tecnico)\b",
                historic_text, re.I,
            ):
                continue
            safe_history.append(f"Usuário: {historic_text[:800]}")
        hist_txt = "\n".join(safe_history[-6:])
        await _emit_progress(run_id, email, cid, "context_ready", "Contexto preparado", f"{len(os_hits)} OS(s) relacionadas e dados de roteiros verificados.")
        prompt = (
            f"Data de hoje: {datetime.now().strftime('%d/%m/%Y')}\n\n"
            + ("## Memória permanente (fatos que o usuário pediu para lembrar)\n" + "\n".join(f"- {m['fact']}" for m in memories) + "\n\n" if memories else "")
            + (f"## Documento anexado: {attach[0]}\n{attach[1][:40000]}\n\n" if attach else "")
            + ("## Documento anexado\nO arquivo foi identificado como possível manual técnico confidencial. Seu conteúdo não foi enviado ao Meta Muse.\n\n" if manual_attachment_blocked else "")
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
        answer = ""
        cfg = await mi_config.get_config(mongo_db)
        use_tools = cfg.tools_enabled and cfg.execution_mode == "tools"
        ctx = mi_tools.ToolContext(db=db, mongo_db=mongo_db, payload=payload, conversation_id=cid,
                                   finance_unlocked=await _finance_unlocked(request, email, payload))
        groups = mi_capabilities.select_groups(text)
        instructions = SYSTEM_FULL + ((TOOLS_PROMPT + mi_capabilities.prompt_for_groups(groups)) if use_tools else "")
        # Só os grupos necessários são oferecidos; manuais técnicos nunca
        # entram no prompt nem nas ferramentas enviadas à Meta.
        muse_tools = mi_capabilities.tools_for_groups(groups, mi_tools.MASTERMAQ_TOOLS) if use_tools else None
        await _emit_progress(run_id, email, cid, "reasoning", "Analisando com Meta Muse", "A MI está interpretando a solicitação e decidindo se precisa consultar ferramentas.")
        try:
            response = await muse.create_chat_response(
                [{"role": "user", "content": prompt}],
                instructions,
                tools=muse_tools,
                max_output_tokens=cfg.max_output_tokens,
                reasoning_effort="low",
            )
            rounds = 0
            while response.get("function_calls") and rounds < cfg.max_tool_rounds:
                if not response.get("response_id"):
                    raise muse.MuseAPIError("A Meta não retornou response_id para continuar as ferramentas.")
                outputs = []
                tool_labels = {"buscar_os": "ordens de serviço", "obter_os": "detalhes das OSs", "contar_os": "contagem de OSs", "buscar_roteiros": "roteiros", "obter_roteiro": "detalhes do roteiro", "resumo_financeiro": "resumo financeiro", "buscar_estoque": "estoque", "mensagens_whatsapp": "mensagens do WhatsApp", "propor_acao": "proposta de ação"}
                calls = response["function_calls"]
                for call in calls:
                    if not call.get("call_id") or not call.get("name"):
                        raise muse.MuseAPIError("A Meta retornou uma chamada de ferramenta incompleta.")
                    tool_name = call.get("name") or ""
                    await _emit_progress(run_id, email, cid, "tool", f"Consultando {tool_labels.get(tool_name, 'o sistema')}", f"Ferramenta: {tool_name}.")
                if all((c.get("name") in READ_ONLY_TOOLS) for c in calls):
                    # Independent reads run in parallel, preserving call order.
                    results = await asyncio.gather(*[
                        mi_tools.dispatch(ctx, c["name"], c.get("arguments") or {}) for c in calls
                    ])
                    outputs = [{"call_id": c["call_id"], "output": r} for c, r in zip(calls, results)]
                else:
                    # Actions/proposals stay sequential and approval-gated.
                    for call in calls:
                        result = await mi_tools.dispatch(ctx, call["name"], call.get("arguments") or {})
                        outputs.append({"call_id": call["call_id"], "output": result})
                rounds += 1
                response = await muse.continue_chat_response(
                    response["response_id"], outputs,
                    instructions=instructions,
                    tools=muse_tools,
                    max_output_tokens=cfg.max_output_tokens,
                    reasoning_effort="low",
                )
            await _emit_progress(run_id, email, cid, "synthesis", "Organizando os resultados", "A MI está consolidando as respostas das consultas.")
            answer = (response.get("message") or "").strip()
            if response.get("status") == "incomplete":
                answer = answer or "A resposta da MI ficou incompleta. Tente novamente com uma solicitação menor."
            elif response.get("function_calls"):
                answer = answer or "A MI atingiu o limite de consultas desta resposta. Peça para continuar."
            if not answer and ctx.proposed:
                answer = "Preparei a ação solicitada. Revise os detalhes e confirme no cartão abaixo."
            if not answer:
                raise muse.MuseAPIError("A Meta não retornou uma resposta utilizável.")
            logger.info("[MI Muse] %s rodada(s) de ferramentas usage=%s", rounds, response.get("usage") or {})
        except muse.MuseConfigurationError as e:
            await _emit_progress(run_id, email, cid, "error", "Meta Muse indisponível", str(e), status="error")
            raise HTTPException(status_code=424, detail=str(e))
        except muse.MuseAPIError as e:
            await _emit_progress(run_id, email, cid, "error", "Falha na comunicação com Meta Muse", str(e), status="error")
            raise HTTPException(status_code=502, detail=str(e))

        answer, acts = mi_agent.parse_actions(answer)
        acts = acts + ctx.proposed
        actions = []
        if acts:
            await _emit_progress(run_id, email, cid, "approval", "Preparando ações e aprovações", f"{len(acts)} ação(ões) identificada(s); nenhuma ação sensível será executada sem autorização.")
        for a in acts:
            aid = str(uuid.uuid4())
            if a["type"] == "remember":
                await mi_agent.remember(mongo_db, email, a.get("fact"))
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
            elif a["type"] in mi_agent.CONFIRM_TYPES:
                if a["type"] == "generate_laudo" and not a.get("photos"):
                    a["photos"] = conv_photos
                if a["type"] == "register_fee_payment" and not a.get("receipt_photo") and body.photo_ids:
                    a["receipt_photo"] = body.photo_ids[0]
                if a["type"] == "browser_task":
                    a["conversation_id"] = cid
                await mongo_db["mi_actions"].insert_one({"id": aid, "user_email": email, "conversation_id": cid, "action": a,
                                                         "status": "pending", "created_at": now})
                actions.append({"id": aid, "type": a["type"], "summary": mi_agent.summarize(a), "status": "pending"})

        for meta in ctx.artifacts:
            actions.append({"id": meta["id"], "type": "artifact",
                            "summary": f"Arquivo gerado: {meta['file_name']}",
                            "status": "done", "artifact_id": meta["id"],
                            "url": meta["download_url"]})
        await _emit_progress(run_id, email, cid, "completed", "Resposta concluída", "A MI terminou esta etapa e registrou a resposta.", status="completed")
        progress_doc = await progress_col.find_one({"id": run_id, "user_email": email}, {"_id": 0, "events": 1}) or {}
        done = datetime.now(timezone.utc).isoformat()
        reply = {"id": str(uuid.uuid4()), "conversation_id": cid, "role": "assistant", "content": answer,
                 "actions": actions, "progress": progress_doc.get("events") or [], "created_at": done}
        await msgs.insert_one(dict(reply))
        await convs.update_one({"id": cid}, {"$set": {"updated_at": done}})
        return {"conversation_id": cid, "title": conv["title"], "message": reply}
