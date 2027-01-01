"""Painel de saúde: agregação, marcador de build e alertas sem duplicar."""
import asyncio
import copy
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mi_health  # noqa: E402

NOW = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)


def _panel(**overrides):
    data = dict(
        now=NOW,
        marker={"commit": "a" * 40, "commit_short": "aaaaaaa",
                "branch": "feature/x", "source": "variável MI_BUILD_COMMIT",
                "proven": True, "instruction": None},
        worker={"cloud_enabled": True, "worker_online": True,
                "last_seen": NOW.isoformat(), "heartbeat_age_seconds": 5},
        devices=[{"agent_version": "2.5.0", "last_seen": NOW.isoformat(),
                  "browser_session": {"whatsapp": {"state": "connected"}}}],
        syncs=[{"status": "completed", "started_at": NOW.isoformat(),
                "completed_at": NOW.isoformat(), "errors": [],
                "sources": {"hisense": {"found": 10, "new": 2, "updated": 3},
                            "hq": {"found": 5, "new": 1, "updated": 1}}}],
        runs=[{"status": "completed", "created_at": NOW.isoformat(),
               "finished_at": (NOW + timedelta(seconds=2)).isoformat(),
               "tokens_used": 2000},
              {"status": "failed", "created_at": NOW.isoformat(),
               "finished_at": (NOW + timedelta(seconds=4)).isoformat(),
               "tokens_used": 1000}],
        voice={"elevenlabs_configured": True, "reason_code": None,
               "reason": None, "last_error": None},
        model={"api_key_configured": True, "model": "muse-spark-1.3",
               "model_proxy": True},
    )
    data.update(overrides)
    return mi_health.aggregate(**data)


def test_panel_ok_states_and_metrics():
    panel = _panel()
    assert panel["overall"] == "ok"
    states = {i["key"]: i["state"] for i in panel["items"]}
    assert states == {"backend": "ok", "cloud_worker": "ok",
                      "local_agent": "ok", "telecontrol_sync": "ok",
                      "voice": "ok", "whatsapp": "ok", "model": "ok"}
    metrics = panel["metrics"]
    assert metrics["tasks_today"] == 2
    assert metrics["success_rate"] == 50
    assert metrics["avg_response_ms"] == 3000
    assert metrics["last_sync_counts"] == {"found": 15, "new": 3,
                                           "updated": 4}
    # Sem preço configurado, custo não é inventado.
    assert metrics["estimated_cost_brl_today"] is None
    assert "sem registro ainda" in metrics["cost_label"]


def test_panel_without_records_says_no_record():
    panel = _panel(devices=[], syncs=[], runs=[])
    metrics = panel["metrics"]
    assert metrics["tasks_today"] is None
    assert metrics["tasks_today_label"] == "sem registro ainda"
    assert metrics["success_rate"] is None
    sync = [i for i in panel["items"]
            if i["key"] == "telecontrol_sync"][0]
    assert sync["detail"] == "sem registro ainda"
    assert sync["next_action"]


def test_build_marker_env_file_and_missing(tmp_path):
    marker = mi_health.build_marker(
        env={"MI_BUILD_COMMIT": "B" * 40, "MI_BUILD_BRANCH": "feature/x"},
        root=tmp_path)
    assert marker["proven"] and marker["commit_short"] == "bbbbbbb"
    assert marker["source"] == "variável MI_BUILD_COMMIT"

    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "build_info.json").write_text(
        '{"commit": "' + "c" * 40 + '", "branch": "main"}')
    marker = mi_health.build_marker(env={}, root=tmp_path)
    assert marker["proven"] and marker["branch"] == "main"

    empty = tmp_path / "empty"
    empty.mkdir()
    marker = mi_health.build_marker(env={}, root=empty)
    assert marker["commit"] is None and not marker["proven"]
    assert "MI_BUILD_COMMIT" in marker["instruction"]


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, *_args):
        return self

    async def to_list(self, limit):
        return copy.deepcopy(self.rows[:limit])


class _Collection:
    def __init__(self):
        self.rows = []

    def find(self, query, _projection=None):
        rows = [r for r in self.rows
                if all(r.get(k) == v for k, v in query.items())]
        return _Cursor(rows)

    async def find_one(self, query, _projection=None):
        for row in self.rows:
            if all(row.get(k) == v for k, v in query.items()):
                return copy.deepcopy(row)
        return None

    async def insert_one(self, doc):
        self.rows.append(copy.deepcopy(doc))


class _Db:
    def __init__(self):
        self.cols = {}

    def __getitem__(self, name):
        return self.cols.setdefault(name, _Collection())


def test_health_alerts_do_not_duplicate():
    old = (NOW - timedelta(hours=6)).isoformat()
    panel = _panel(
        worker={"cloud_enabled": True, "worker_online": False,
                "last_seen": old, "heartbeat_age_seconds": 6 * 3600},
        devices=[{"agent_version": "2.5.0", "last_seen": old,
                  "browser_session": {}}],
        syncs=[{"status": "failed", "started_at": NOW.isoformat(),
                "errors": ["login recusado"], "sources": {}},
               {"status": "completed_with_errors",
                "started_at": NOW.isoformat(), "errors": ["timeout"],
                "sources": {}}],
        voice={"elevenlabs_configured": True,
               "reason_code": "quota_exceeded",
               "reason": "Sem crédito na ElevenLabs.",
               "last_error": {"message": "Sem crédito."}})
    panel["alerts"] = mi_health.alert_candidates(panel, NOW)
    keys = {a["key"] for a in panel["alerts"]}
    assert keys == {"sync_failures", "worker_silent", "agent_offline",
                    "voice_error"}
    db = _Db()
    first = asyncio.run(mi_health.record_health_alerts(
        db, "Felipe@Example.com", panel, NOW))
    second = asyncio.run(mi_health.record_health_alerts(
        db, "felipe@example.com", panel, NOW))
    assert first == 4 and second == 0
    assert len(db["mi_notices"].rows) == 4
    assert all(r["suggested_actions"] for r in db["mi_notices"].rows)


def test_health_ui_wired():
    page = open(os.path.join(os.path.dirname(__file__), "..", "..",
                             "frontend", "src", "pages", "MiPage.js"),
                encoding="utf-8").read()
    assert "mi-health-panel" in page
    assert "/mi/health" in page
    assert "Saúde do sistema" in page
