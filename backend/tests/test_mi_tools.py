"""Configuração central dos modelos e ferramentas estruturadas da Mi."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET", "test-secret-mi")

import pytest  # noqa: E402
import mi_config  # noqa: E402
import mi_tools  # noqa: E402


def test_default_config_uses_meta_muse_without_fallback():
    cfg = mi_config.MiModelConfig()
    assert cfg.provider == "meta"
    assert cfg.model == "muse-spark-1.3"
    assert cfg.ollama_fallback is False


def test_invalid_config_rejected():
    with pytest.raises(Exception):
        mi_config.MiModelConfig(reasoning_effort="extreme")


def test_every_tool_has_handler_and_schema():
    names = {t["function"]["name"] for t in mi_tools.TOOLS}
    assert names == set(mi_tools.HANDLERS)
    for t in mi_tools.TOOLS:
        assert t["function"]["parameters"]["type"] == "object"


class _Col:
    async def insert_one(self, doc):
        return None


def _ctx(role="admin"):
    return mi_tools.ToolContext(db=None, mongo_db={"mi_tool_audit": _Col()}, payload={"role": role, "email": "t@x"},
                                conversation_id="TEST_conv")


def _run(c):
    return asyncio.get_event_loop().run_until_complete(c)


def test_unknown_tool_returns_error_json():
    res = json.loads(_run(mi_tools.dispatch(_ctx(), "apagar_tudo", {})))
    assert res["ok"] is False


def test_propose_action_only_queues():
    ctx = _ctx()
    res = json.loads(_run(mi_tools.dispatch(ctx, "propor_acao", {"acao": {"type": "delete_os", "os_number": "1"}})))
    assert res["data"]["aguarda_confirmacao"] is True and ctx.proposed[0]["type"] == "delete_os"


def test_propose_action_rejects_unknown_type_and_non_admin():
    assert json.loads(_run(mi_tools.dispatch(_ctx(), "propor_acao", {"acao": {"type": "drop_db"}})))["data"]["erro"]
    ctx = _ctx(role="technician")
    assert "erro" in json.loads(_run(mi_tools.dispatch(ctx, "propor_acao", {"acao": {"type": "delete_os"}})))["data"]
    assert ctx.proposed == []


def test_finance_blocked_without_unlock():
    res = json.loads(_run(mi_tools.dispatch(_ctx(), "resumo_financeiro", {"data_inicio": "2026-01-01", "data_fim": "2026-01-31"})))
    assert res["data"]["bloqueado"] is True
