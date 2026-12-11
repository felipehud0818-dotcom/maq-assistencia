"""Status persistente das paradas e seleção do próximo destino (stop_state).
Usa um banco Mongo de teste separado (nunca o banco do app)."""
import asyncio
import os
import sys

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import stop_state  # noqa: E402

SEQ = ["A", "B", "C"]


def test_next_all_pending_is_first():
    assert stop_state.pick_next_stop(SEQ, {})["os_number"] == "A"


def test_next_skips_completed_and_skipped():
    assert stop_state.pick_next_stop(SEQ, {"A": "completed"})["os_number"] == "B"
    assert stop_state.pick_next_stop(SEQ, {"A": "completed", "B": "skipped"})["os_number"] == "C"


def test_in_progress_has_priority_and_does_not_advance():
    r = stop_state.pick_next_stop(SEQ, {"A": "pending", "C": "in_progress"})
    assert r["os_number"] == "C" and r["mode"] == "attending"


def test_all_done_finishes_without_base():
    r = stop_state.pick_next_stop(SEQ, {"A": "completed", "B": "completed", "C": "skipped"})
    assert r == {"os_number": None, "mode": "finished", "finished": True}


def test_legacy_status_names():
    assert stop_state.norm_status("concluida") == "completed"
    assert stop_state.norm_status("next") == "in_transit"
    assert stop_state.norm_status("lixo") is None


@pytest.fixture()
def mdb(monkeypatch):
    client = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
    db = client["test_mastermaq_stop_state"]
    monkeypatch.setattr(stop_state, "_mongo", lambda: db)
    monkeypatch.setattr(stop_state, "_indexed", False)

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(stop_state, "_mirror_route", _noop)
    yield db
    for col in ("route_stop_status", "route_stop_status_history"):
        asyncio.get_event_loop().run_until_complete(db[col].delete_many({"route_id": "TEST_route"}))


ROUTE = {"id": "TEST_route", "orders": [{"os_number": n, "sequence": i} for i, n in enumerate(SEQ)]}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_statuses_survive_session_end_and_restart(mdb):
    _run(stop_state.set_status(ROUTE, "A", "completed", "tec"))
    _run(stop_state.set_status(ROUTE, "B", "completed", "tec"))
    # "fecha o navegador / encerra sessão": nada local; só a persistência.
    st = {n: d["stop_status"] for n, d in _run(stop_state.load_statuses(["TEST_route"]))["TEST_route"].items()}
    assert st == {"A": "completed", "B": "completed"}
    assert stop_state.pick_next_stop(stop_state.route_sequence(ROUTE), st)["os_number"] == "C"


def test_idempotent_and_history(mdb):
    r1 = _run(stop_state.set_status(ROUTE, "A", "completed", "tec"))
    r2 = _run(stop_state.set_status(ROUTE, "A", "completed", "tec"))
    assert r1["changed"] and not r2["changed"]
    assert _run(mdb["route_stop_status_history"].count_documents({"route_id": "TEST_route"})) == 1


def test_version_conflict(mdb):
    _run(stop_state.set_status(ROUTE, "A", "in_progress", "tec1"))
    with pytest.raises(stop_state.VersionConflict):
        _run(stop_state.set_status(ROUTE, "A", "completed", "tec2", expected_version=0))


def test_binary_client_does_not_downgrade_in_progress(mdb):
    _run(stop_state.set_status(ROUTE, "A", "in_progress", "tec"))
    r = _run(stop_state.set_status(ROUTE, "A", "pending", "rotaflow", only_from_done_for_pending=True))
    assert not r["changed"] and r["stop_status"] == "in_progress"
    _run(stop_state.set_status(ROUTE, "A", "completed", "tec"))
    r = _run(stop_state.set_status(ROUTE, "A", "pending", "rotaflow", only_from_done_for_pending=True))
    assert r["changed"] and r["stop_status"] == "pending"


def test_overlay_routes(mdb):
    _run(stop_state.set_status(ROUTE, "B", "skipped", "tec"))
    route = {"id": "TEST_route", "orders": [{"os_number": "A"}, {"os_number": "B"}]}
    _run(stop_state.overlay_routes([route]))
    assert route["orders"][1]["stop_status"] == "skipped" and "stop_status" not in route["orders"][0]
