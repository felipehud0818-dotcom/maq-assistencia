"""Configuração central dos modelos da Mi (sem parâmetros espalhados pelo código).

Ordem de precedência: padrão do código < variáveis MI_* do ambiente < ajustes do admin (Mongo `mi_settings`).
Só parâmetros suportados pelo modelo são enviados (ex.: temperatura não vai para modelos de raciocínio).
"""
import os
import time
from pydantic import BaseModel, Field


class MiModelConfig(BaseModel):
    provider: str = "meta"
    model: str = "muse-spark-1.3"
    max_output_tokens: int = Field(default=6000, ge=256, le=32000)
    tools_enabled: bool = True
    max_tool_rounds: int = Field(default=6, ge=1, le=12)
    execution_mode: str = Field(default="tools", pattern="^(tools|context_only)$")
    timeout_s: int = Field(default=90, ge=10, le=300)
    retries: int = Field(default=1, ge=0, le=3)
    key_cooldown_s: int = Field(default=30, ge=0, le=3600)
    ollama_fallback: bool = False


_ENV = {"max_output_tokens": "MI_MAX_OUTPUT_TOKENS", "max_tool_rounds": "MI_MAX_TOOL_ROUNDS"}
_cache = {"ts": 0.0, "cfg": None}


def _env_overrides() -> dict:
    return {k: os.environ[v] for k, v in _ENV.items() if os.environ.get(v)}


async def get_config(mongo_db) -> MiModelConfig:
    if _cache["cfg"] and time.time() - _cache["ts"] < 30:
        return _cache["cfg"]
    saved = await mongo_db["mi_settings"].find_one({"id": "model"}, {"_id": 0, "id": 0, "updated_at": 0, "updated_by": 0}) or {}
    # Ignore provider/model/fallback saved by older versions: MI uses Meta Muse only.
    for legacy in ("provider", "model", "ollama_fallback"):
        saved.pop(legacy, None)
    cfg = MiModelConfig(**{**_env_overrides(), **saved})
    _cache.update(ts=time.time(), cfg=cfg)
    return cfg


async def save_config(mongo_db, data: dict, user: str) -> MiModelConfig:
    from datetime import datetime, timezone
    safe_data = {k: v for k, v in data.items() if k not in {"provider", "model", "ollama_fallback"}}
    cfg = MiModelConfig(**{**(await get_config(mongo_db)).model_dump(), **safe_data})
    await mongo_db["mi_settings"].update_one(
        {"id": "model"}, {"$set": {**cfg.model_dump(), "updated_by": user,
                                   "updated_at": datetime.now(timezone.utc).isoformat()}}, upsert=True)
    _cache.update(ts=0.0, cfg=None)
    return cfg


