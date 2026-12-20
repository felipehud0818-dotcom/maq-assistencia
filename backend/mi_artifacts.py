"""Artifacts produced by MI (files, downloads, code outputs).

An artifact is a file owned by one user, downloadable only by that owner
through the authenticated endpoint. Bytes live in Mongo (base64) behind a
small store interface so tests can use memory and a future object-storage
adapter can replace it without touching callers. Size is capped so a single
artifact never becomes a storage incident.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024

CONTENT_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "json": "application/json",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "zip": "application/zip",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "xml": "application/xml",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_file_name(name: str, default_ext: str = "txt") -> str:
    """Sanitize a user/model supplied file name (no paths, no traversal)."""
    raw = str(name or "").replace("\\", "/").split("/")[-1].strip()
    raw = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-") or "arquivo"
    if "." not in raw:
        raw = f"{raw}.{default_ext}"
    stem, _, ext = raw.rpartition(".")
    ext = re.sub(r"[^A-Za-z0-9]", "", ext).lower()[:10] or default_ext
    return f"{stem[:80]}.{ext}"


def extension_of(name: str) -> str:
    return str(name or "").rsplit(".", 1)[-1].lower() if "." in str(name or "") else ""


class InMemoryArtifactStore:
    def __init__(self):
        self.items: Dict[str, dict] = {}

    async def insert(self, doc: dict) -> dict:
        self.items[doc["id"]] = copy.deepcopy(doc)
        return copy.deepcopy(doc)

    async def get(self, artifact_id: str) -> Optional[dict]:
        doc = self.items.get(artifact_id)
        return copy.deepcopy(doc) if doc else None

    async def list_for_user(self, user_email: str, limit: int = 50) -> List[dict]:
        rows = [d for d in self.items.values() if d.get("user_email") == user_email]
        rows.sort(key=lambda d: d.get("created_at") or "", reverse=True)
        return copy.deepcopy(rows[:limit])

    async def update(self, artifact_id: str, user_email: str,
                     fields: dict) -> bool:
        doc = self.items.get(artifact_id)
        if not doc or doc.get("user_email") != user_email:
            return False
        doc.update(fields)
        return True

    async def delete(self, artifact_id: str, user_email: str) -> bool:
        doc = self.items.get(artifact_id)
        if not doc or doc.get("user_email") != user_email:
            return False
        del self.items[artifact_id]
        return True


class MongoArtifactStore:
    def __init__(self, mongo_db):
        self.col = mongo_db["mi_artifacts"]

    async def insert(self, doc: dict) -> dict:
        await self.col.insert_one(copy.deepcopy(doc))
        return doc

    async def get(self, artifact_id: str) -> Optional[dict]:
        return await self.col.find_one({"id": artifact_id}, {"_id": 0})

    async def list_for_user(self, user_email: str, limit: int = 50) -> List[dict]:
        return await self.col.find(
            {"user_email": user_email}, {"_id": 0, "data_b64": 0},
        ).sort("created_at", -1).to_list(limit)

    async def update(self, artifact_id: str, user_email: str,
                     fields: dict) -> bool:
        res = await self.col.update_one(
            {"id": artifact_id, "user_email": user_email},
            {"$set": dict(fields)})
        return bool(getattr(res, "modified_count", 0))

    async def delete(self, artifact_id: str, user_email: str) -> bool:
        res = await self.col.delete_one({"id": artifact_id, "user_email": user_email})
        return bool(getattr(res, "deleted_count", 0))


def public_meta(doc: dict) -> Dict[str, Any]:
    return {k: doc.get(k) for k in (
        "id", "user_email", "file_name", "content_type", "size_bytes",
        "sha256", "source", "conversation_id", "run_id", "created_at",
        "parent_artifact_id", "root_name", "version", "original_name",
    )}


class ArtifactService:
    def __init__(self, store):
        self.store = store

    async def create(self, *, user_email: str, file_name: str, data: bytes,
                     source: str = "mi", conversation_id: Optional[str] = None,
                     run_id: Optional[str] = None,
                     parent_artifact_id: Optional[str] = None,
                     root_name: Optional[str] = None,
                     version: int = 1,
                     original_name: Optional[str] = None,
                     ) -> Dict[str, Any]:
        if not user_email:
            raise ValueError("Artefato sem dono.")
        if data is None or len(data) == 0:
            raise ValueError("Arquivo vazio.")
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ValueError("Arquivo excede 10 MiB.")
        name = safe_file_name(file_name)
        doc = {
            "id": str(uuid.uuid4()),
            "user_email": user_email,
            "file_name": name,
            "content_type": CONTENT_TYPES.get(extension_of(name),
                                              "application/octet-stream"),
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "source": source,
            "conversation_id": conversation_id,
            "run_id": run_id,
            "parent_artifact_id": parent_artifact_id,
            "root_name": root_name or name,
            "version": int(version or 1),
            "original_name": original_name or file_name,
            "data_b64": base64.b64encode(data).decode("ascii"),
            "created_at": _now(),
        }
        await self.store.insert(doc)
        meta = public_meta(doc)
        meta["download_url"] = f"/api/mi/artifacts/{doc['id']}/download"
        return meta

    async def get_owned(self, artifact_id: str,
                        user_email: str) -> Optional[Tuple[Dict[str, Any], bytes]]:
        doc = await self.store.get(str(artifact_id or ""))
        if not doc or doc.get("user_email") != user_email:
            return None
        data = base64.b64decode(doc.get("data_b64") or "")
        return public_meta(doc), data

    async def list_for_user(self, user_email: str, limit: int = 50) -> List[dict]:
        rows = await self.store.list_for_user(user_email, limit=limit)
        return [public_meta({**r, "download_url": None}) | {
            "download_url": f"/api/mi/artifacts/{r['id']}/download"} for r in rows]

    async def delete(self, artifact_id: str, user_email: str) -> bool:
        return await self.store.delete(str(artifact_id or ""), user_email)

    async def link_conversation(self, artifact_id: str, user_email: str,
                                conversation_id: str) -> bool:
        """Liga um anexo enviado antes da conversa existir a ela."""
        if not artifact_id or not conversation_id:
            return False
        found = await self.get_owned(artifact_id, user_email)
        if not found:
            return False
        meta, _data = found
        if meta.get("conversation_id"):
            return meta["conversation_id"] == conversation_id
        return await self.store.update(
            str(artifact_id), user_email,
            {"conversation_id": conversation_id})
