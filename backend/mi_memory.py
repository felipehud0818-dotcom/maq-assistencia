"""Durable MI memory: scoped facts the user asked to remember.

Scope is ``user`` (only that person) or ``company`` (shared with the team).
Secrets are refused outright: passwords, tokens and keys never enter memory.
Retrieval is simple token relevance so only pertinent facts reach the prompt.
"""
from __future__ import annotations

import copy
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

SECRET_RE = re.compile(
    r"(senha|password|passwd|token|api[_ -]?key|chave\s+(de\s+)?(api|acesso|segreta)|"
    r"secret|credencial|bearer\s+\S+|sk-[A-Za-z0-9]|-----BEGIN)",
    re.IGNORECASE,
)
MAX_FACT_CHARS = 1000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower())
                   if unicodedata.category(c) != "Mn")


def tokens(text: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]{3,}", fold(text))}


def validate_fact(fact: str) -> str:
    fact = str(fact or "").strip()
    if not fact:
        raise ValueError("Fato vazio.")
    if SECRET_RE.search(fact):
        raise ValueError("A MI não guarda senhas, tokens nem credenciais na memória.")
    return fact[:MAX_FACT_CHARS]


class InMemoryMemoryStore:
    def __init__(self):
        self.items: List[dict] = []

    async def insert(self, doc: dict) -> dict:
        self.items.append(copy.deepcopy(doc))
        return copy.deepcopy(doc)

    async def list_visible(self, user_email: str, limit: int = 200) -> List[dict]:
        rows = [d for d in self.items
                if d.get("scope") == "company" or d.get("user_email") == user_email]
        rows.sort(key=lambda d: d.get("created_at") or "", reverse=True)
        return copy.deepcopy(rows[:limit])

    async def delete(self, memory_id: str, user_email: str) -> bool:
        before = len(self.items)
        self.items = [d for d in self.items if not (
            d["id"] == memory_id
            and (d.get("user_email") == user_email or d.get("scope") == "company"))]
        return len(self.items) < before


class MongoMemoryStore:
    """Uses the existing mi_memories collection (legacy docs have no scope)."""

    def __init__(self, mongo_db):
        self.col = mongo_db["mi_memories"]

    async def insert(self, doc: dict) -> dict:
        await self.col.insert_one(copy.deepcopy(doc))
        return doc

    async def list_visible(self, user_email: str, limit: int = 200) -> List[dict]:
        return await self.col.find(
            {"$or": [{"user_email": user_email}, {"scope": "company"}]},
            {"_id": 0}).sort("created_at", -1).to_list(limit)

    async def delete(self, memory_id: str, user_email: str) -> bool:
        res = await self.col.delete_one(
            {"id": memory_id,
             "$or": [{"user_email": user_email}, {"scope": "company"}]})
        return bool(getattr(res, "deleted_count", 0))


class MemoryService:
    def __init__(self, store):
        self.store = store

    async def remember(self, *, user_email: str, fact: str,
                       scope: str = "user") -> Dict[str, Any]:
        scope = "company" if str(scope).lower() in ("company", "empresa") else "user"
        doc = {
            "id": str(uuid.uuid4()),
            "user_email": user_email,
            "scope": scope,
            "fact": validate_fact(fact),
            "created_at": _now(),
        }
        await self.store.insert(doc)
        return doc

    async def list_visible(self, user_email: str) -> List[dict]:
        return await self.store.list_visible(user_email)

    async def relevant(self, user_email: str, query: str,
                       limit: int = 8) -> List[dict]:
        """Facts relevant to the query; falls back to the most recent few."""
        rows = await self.store.list_visible(user_email, limit=200)
        wanted = tokens(query)
        if not wanted:
            return rows[:limit]
        scored = []
        for row in rows:
            overlap = len(wanted & tokens(row.get("fact") or ""))
            if overlap:
                scored.append((overlap, row.get("created_at") or "", row))
        if not scored:
            return rows[:3]
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [row for _, _, row in scored[:limit]]

    async def forget(self, memory_id: str, user_email: str) -> bool:
        return await self.store.delete(str(memory_id or ""), user_email)

    async def forget_matching(self, user_email: str, text: str) -> int:
        wanted = tokens(text)
        removed = 0
        for row in await self.store.list_visible(user_email, limit=200):
            if wanted and wanted <= tokens(row.get("fact") or ""):
                if await self.store.delete(row["id"], user_email):
                    removed += 1
        return removed
