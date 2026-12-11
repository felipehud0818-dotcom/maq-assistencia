"""Status persistente de atendimento por roteiro + OS (independente da sessão de GPS).

Coleção Mongo `route_stop_status`: {route_id, os_number, stop_status, version, updated_at, updated_by}
Histórico em `route_stop_status_history`. A sessão de navegação guarda só a atividade do técnico.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

STATUSES = {"pending", "in_transit", "arrived", "in_progress", "completed", "skipped"}
DONE = {"completed", "skipped"}
_LEGACY = {"next": "in_transit", "concluida": "completed", "pendente": "pending"}
_indexed = False


def norm_status(s) -> Optional[str]:
    s = _LEGACY.get(str(s or "").strip().lower(), str(s or "").strip().lower())
    return s if s in STATUSES else None


def pick_next_stop(sequence: list, statuses: dict) -> dict:
    """Próximo destino: a parada em atendimento; senão a 1ª pendente na sequência; senão finalizado.
    Nunca devolve a base: retorno à base é ação explícita do técnico."""
    for n in sequence:
        if statuses.get(n) == "in_progress":
            return {"os_number": n, "mode": "attending", "finished": False}
    for n in sequence:
        if statuses.get(n, "pending") not in DONE:
            return {"os_number": n, "mode": "navigate", "finished": False}
    return {"os_number": None, "mode": "finished", "finished": bool(sequence)}


def route_sequence(route: dict) -> list:
    orders = sorted(route.get("orders") or [], key=lambda o: (o.get("sequence") or 0))
    return [str(o["os_number"]) for o in orders if o.get("os_number")]


def _mongo():
    from server import mongo_db
    return mongo_db


async def _ensure_index():
    global _indexed
    if _indexed:
        return
    m = _mongo()
    await m["route_stop_status"].create_index([("route_id", 1), ("os_number", 1)], unique=True)
    await m["route_stop_status_history"].create_index([("route_id", 1), ("at", -1)])
    _indexed = True


async def load_statuses(route_ids: list) -> dict:
    """{route_id: {os_number: {stop_status, version, updated_at, updated_by}}}"""
    if not route_ids:
        return {}
    await _ensure_index()
    out: dict = {}
    cur = _mongo()["route_stop_status"].find({"route_id": {"$in": list(route_ids)}}, {"_id": 0})
    for d in await cur.to_list(None):
        out.setdefault(d["route_id"], {})[d["os_number"]] = d
    return out


async def seed_legacy(route: dict) -> dict:
    """Primeira leitura de um roteiro sem status persistidos: importa os status antigos
    (routes.orders.stop_status e a sessão mais recente) para não perder atendimentos já feitos."""
    rid = route["id"]
    legacy = {str(o["os_number"]): norm_status(o.get("stop_status")) for o in route.get("orders") or [] if o.get("os_number")}
    ses = await _mongo()["tracking_sessions"].find({"route_id": rid}, {"_id": 0, "stop_statuses": 1, "updated_at": 1}) \
        .sort("updated_at", -1).to_list(5)
    for s in ses:
        for k, v in (s.get("stop_statuses") or {}).items():
            if not legacy.get(str(k)) or legacy.get(str(k)) == "pending":
                legacy[str(k)] = norm_status(v)
    ms = await _mongo()["route_map_state"].find_one({"route_id": rid}, {"_id": 0, "status": 1})
    for k, v in ((ms or {}).get("status") or {}).items():
        n = str(k)[3:] if str(k).startswith("os-") else None
        if n and norm_status(v) in DONE and n in legacy:
            legacy[n] = norm_status(v)
    now = datetime.now(timezone.utc).isoformat()
    docs = {}
    for n, st in legacy.items():
        if not st or st == "pending":
            continue
        doc = {"route_id": rid, "os_number": n, "stop_status": st, "version": 1, "updated_at": now, "updated_by": "legacy_import"}
        try:
            await _mongo()["route_stop_status"].update_one({"route_id": rid, "os_number": n}, {"$setOnInsert": doc}, upsert=True)
            docs[n] = doc
        except Exception as e:
            logger.warning(f"seed_legacy {rid}/{n}: {e!r}")
    return docs


class VersionConflict(Exception):
    def __init__(self, current: dict):
        self.current = current


async def set_status(route: dict, os_number: str, status: str, user: str,
                     expected_version: Optional[int] = None, only_from_done_for_pending: bool = False) -> dict:
    """Grava imediatamente. Idempotente (mesmo status = nada muda) e com controle otimista de versão."""
    await _ensure_index()
    rid, os_number = route["id"], str(os_number)
    col = _mongo()["route_stop_status"]
    cur = await col.find_one({"route_id": rid, "os_number": os_number}, {"_id": 0})
    cur_status = (cur or {}).get("stop_status", "pending")
    cur_ver = (cur or {}).get("version", 0)
    if expected_version is not None and expected_version != cur_ver:
        raise VersionConflict(cur or {"route_id": rid, "os_number": os_number, "stop_status": "pending", "version": 0})
    if status == cur_status:
        return {**(cur or {"route_id": rid, "os_number": os_number, "stop_status": status, "version": 0}), "changed": False}
    # Clientes binários (concluída / não concluída) só "desfazem" uma conclusão; não rebaixam atendimento em andamento.
    if only_from_done_for_pending and status == "pending" and cur_status not in DONE:
        return {**(cur or {"route_id": rid, "os_number": os_number, "stop_status": cur_status, "version": 0}), "changed": False}
    now = datetime.now(timezone.utc).isoformat()
    new = {"stop_status": status, "updated_at": now, "updated_by": user, "version": cur_ver + 1}
    if cur:
        res = await col.update_one({"route_id": rid, "os_number": os_number, "version": cur_ver}, {"$set": new})
        if res.matched_count == 0:
            raise VersionConflict(await col.find_one({"route_id": rid, "os_number": os_number}, {"_id": 0}))
    else:
        try:
            await col.insert_one({"route_id": rid, "os_number": os_number, **new})
        except Exception:
            raise VersionConflict(await col.find_one({"route_id": rid, "os_number": os_number}, {"_id": 0}))
    await _mongo()["route_stop_status_history"].insert_one(
        {"route_id": rid, "os_number": os_number, "from": cur_status, "to": status, "by": user, "at": now, "version": cur_ver + 1})
    asyncio.create_task(_mirror_route(rid, os_number, status, now))
    return {"route_id": rid, "os_number": os_number, **new, "changed": True}


async def _mirror_route(rid: str, os_number: str, status: str, now: str):
    """Espelha no documento do roteiro (busca de OS / histórico). Melhor esforço."""
    try:
        from supabase_db import db
        route = await db.routes.find_one({"id": rid}, {"_id": 0, "orders": 1})
        orders = (route or {}).get("orders") or []
        for o in orders:
            if str(o.get("os_number")) == os_number:
                o["stop_status"] = status
                o["stop_status_at"] = now
        if orders:
            await db.routes.update_one({"id": rid}, {"$set": {"orders": orders}})
    except Exception as e:
        logger.warning(f"mirror stop_status {rid}/{os_number}: {e!r}")


async def overlay_routes(routes: list) -> list:
    """Aplica os status persistidos em `orders[].stop_status` (fonte única para todas as telas)."""
    st = await load_statuses([r["id"] for r in routes if r.get("id")])
    for r in routes:
        per = st.get(r.get("id")) or {}
        for o in r.get("orders") or []:
            d = per.get(str(o.get("os_number")))
            if d:
                o["stop_status"] = d["stop_status"]
                o["stop_status_at"] = d["updated_at"]
    return routes
