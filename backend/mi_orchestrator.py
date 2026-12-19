"""Durable task orchestrator for MI runs.

A *run* is one unit of agent work (browser task, long action, research).
The orchestrator owns the state machine, leases, checkpoints, approvals,
idempotency keys, retry classification and loop detection. Persistence sits
behind a small async store interface:

- ``InMemoryStore`` for tests and local development;
- ``MongoStore`` using the collections already available in the backend, so
  the feature works today without new infrastructure;
- a Postgres/Supabase migration lives in
  ``backend/migrations/mi_orchestrator_postgres.sql`` for when the durable
  state moves off the local Mongo. Nothing here requires Supabase to be
  configured.

Documents are plain JSON-able dicts with ISO-8601 UTC timestamps so the same
shape can move between stores unchanged.
"""
from __future__ import annotations

import copy
import hashlib
import json
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

RUN_STATES = {
    "queued", "running", "waiting_approval", "waiting_user",
    "completed", "failed", "cancelled",
}
TERMINAL_STATES = {"completed", "failed", "cancelled"}

# Valid transitions. Terminal states never leave; a failed run that is
# retryable goes back to queued through fail(retry=True), not by editing
# status directly.
TRANSITIONS: Dict[str, set] = {
    "queued": {"running", "cancelled", "failed"},
    "running": {"waiting_approval", "waiting_user", "completed", "failed",
                "cancelled", "queued"},
    "waiting_approval": {"running", "cancelled", "failed"},
    "waiting_user": {"running", "cancelled", "failed"},
    "completed": set(),
    "failed": {"queued"},  # explicit manual/automatic requeue only
    "cancelled": set(),
}

DEFAULT_BUDGET = {"max_steps": 60, "max_seconds": 1800, "max_tokens": 400000}
DEFAULT_LEASE_SECONDS = 360


class InvalidTransition(RuntimeError):
    pass


class RunNotFound(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Optional[datetime] = None) -> str:
    return (value or _now()).isoformat()


def _parse(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def normalize_budget(budget: Optional[Dict[str, Any]]) -> Dict[str, int]:
    merged = dict(DEFAULT_BUDGET)
    for key, value in (budget or {}).items():
        if key in merged and value is not None:
            merged[key] = int(value)
    merged["max_steps"] = max(1, min(500, merged["max_steps"]))
    merged["max_seconds"] = max(30, min(86400, merged["max_seconds"]))
    merged["max_tokens"] = max(1000, min(5000000, merged["max_tokens"]))
    return merged


def classify_error(error: Any) -> str:
    """Classify a failure as transient, permanent or ambiguous.

    Ambiguous means the side effect may already have happened (timeout after
    sending, connection reset mid-write); such steps must be verified before
    any retry so effects are never duplicated blindly.
    """
    text = str(error or "").lower()
    status = getattr(error, "status_code", None) or getattr(error, "status", None)
    if isinstance(error, dict):
        status = error.get("status_code") or error.get("status")
        text = (text + " " + str(error.get("code") or "")).strip()
    if status in (408, 425, 429, 500, 502, 503, 504):
        return "transient"
    if status in (400, 401, 403, 404, 409, 410, 422):
        return "permanent"
    ambiguous_markers = (
        "timeout after", "timed out after sending", "connection reset",
        "broken pipe", "eof occurred", "ambiguous", "unknown outcome",
        "resultado desconhecido", "pode ter sido executad",
    )
    if any(marker in text for marker in ambiguous_markers):
        return "ambiguous"
    transient_markers = (
        "timeout", "timed out", "temporar", "rate limit", "429", "503",
        "connection error", "network", "dns", "unavailable", "overloaded",
        "try again", "tente novamente",
    )
    if any(marker in text for marker in transient_markers):
        return "transient"
    permanent_markers = (
        "permission", "forbidden", "unauthorized", "invalid", "not found",
        "domínio fora", "domain_not_allowed", "confidential_manual",
        "manual técnico", "revogado", "cancelled", "cancelado",
    )
    if any(marker in text for marker in permanent_markers):
        return "permanent"
    return "transient"


def backoff_delay(attempt: int, *, base: float = 2.0, cap: float = 120.0,
                  rng: Optional[Callable[[], float]] = None) -> float:
    """Exponential backoff with full jitter. attempt starts at 1."""
    ceiling = min(cap, base * (2 ** max(0, attempt - 1)))
    rand = rng or random.random
    return round(ceiling * (0.5 + 0.5 * rand()), 3)


def action_signature(action: Dict[str, Any], state_fingerprint: str = "") -> str:
    payload = json.dumps({"action": action, "state": state_fingerprint},
                         sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def detect_loop(signatures: List[str], *, window: int = 6, repeats: int = 3) -> bool:
    """True when the same action+state repeats too often in a recent window."""
    recent = [s for s in signatures[-window:] if s]
    if len(recent) < repeats:
        return False
    return any(recent.count(sig) >= repeats for sig in set(recent))


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------

class InMemoryStore:
    """Async store backed by dicts; used by tests and local development."""

    def __init__(self):
        self.runs: Dict[str, dict] = {}
        self.steps: List[dict] = []
        self.events: List[dict] = []
        self.approvals: List[dict] = []
        self.actions: Dict[Tuple[str, str], dict] = {}

    async def insert_run(self, run: dict) -> dict:
        self.runs[run["id"]] = copy.deepcopy(run)
        return copy.deepcopy(run)

    async def get_run(self, run_id: str) -> Optional[dict]:
        run = self.runs.get(run_id)
        return copy.deepcopy(run) if run else None

    async def update_run(self, run_id: str, fields: Dict[str, Any]) -> Optional[dict]:
        run = self.runs.get(run_id)
        if not run:
            return None
        run.update(copy.deepcopy(fields))
        return copy.deepcopy(run)

    async def list_runs(self, *, user_email: Optional[str] = None,
                        statuses: Optional[List[str]] = None,
                        routes: Optional[List[str]] = None,
                        parent_run_id: Optional[str] = None,
                        limit: int = 50) -> List[dict]:
        rows = [r for r in self.runs.values()
                if (user_email is None or r.get("user_email") == user_email)
                and (not statuses or r.get("status") in statuses)
                and (not routes or r.get("route") in routes)
                and (parent_run_id is None
                     or r.get("parent_run_id") == parent_run_id
                     or (r.get("metadata") or {}).get("parent_run_id") == parent_run_id)]
        rows.sort(key=lambda r: r.get("created_at") or "")
        return copy.deepcopy(rows[:limit])

    async def append_step(self, step: dict) -> dict:
        self.steps.append(copy.deepcopy(step))
        return copy.deepcopy(step)

    async def list_steps(self, run_id: str, limit: int = 200) -> List[dict]:
        return copy.deepcopy([s for s in self.steps if s["run_id"] == run_id][-limit:])

    async def append_event(self, event: dict) -> dict:
        self.events.append(copy.deepcopy(event))
        return copy.deepcopy(event)

    async def list_events(self, run_id: str, limit: int = 200) -> List[dict]:
        return copy.deepcopy([e for e in self.events if e["run_id"] == run_id][-limit:])

    async def insert_approval(self, approval: dict) -> dict:
        self.approvals.append(copy.deepcopy(approval))
        return copy.deepcopy(approval)

    async def update_approval(self, approval_id: str, fields: Dict[str, Any]) -> Optional[dict]:
        for approval in self.approvals:
            if approval["id"] == approval_id:
                approval.update(copy.deepcopy(fields))
                return copy.deepcopy(approval)
        return None

    async def list_approvals(self, run_id: str) -> List[dict]:
        return copy.deepcopy([a for a in self.approvals if a["run_id"] == run_id])

    async def claim_action(self, run_id: str, key: str, payload: dict) -> Tuple[bool, dict]:
        existing = self.actions.get((run_id, key))
        if existing:
            return False, copy.deepcopy(existing)
        doc = {"run_id": run_id, "key": key, "status": "started",
               "payload": copy.deepcopy(payload), "result": None,
               "created_at": _iso(), "updated_at": _iso()}
        self.actions[(run_id, key)] = doc
        return True, copy.deepcopy(doc)

    async def complete_action(self, run_id: str, key: str, result: Any,
                              status: str = "completed") -> Optional[dict]:
        doc = self.actions.get((run_id, key))
        if not doc:
            return None
        doc.update({"status": status, "result": copy.deepcopy(result),
                    "updated_at": _iso()})
        return copy.deepcopy(doc)


class MongoStore:
    """Store over the backend's existing Mongo (motor-style async API).

    Collections: mi_runs, mi_run_steps, mi_run_events, mi_approvals,
    mi_run_actions. A unique index on (run_id, key) in mi_run_actions is
    recommended; claim_action tolerates its absence by checking first.
    """

    def __init__(self, mongo_db):
        self.runs = mongo_db["mi_runs"]
        self.steps = mongo_db["mi_run_steps"]
        self.events = mongo_db["mi_run_events"]
        self.approvals = mongo_db["mi_approvals"]
        self.actions = mongo_db["mi_run_actions"]

    async def insert_run(self, run: dict) -> dict:
        await self.runs.insert_one(copy.deepcopy(run))
        return run

    async def get_run(self, run_id: str) -> Optional[dict]:
        return await self.runs.find_one({"id": run_id}, {"_id": 0})

    async def update_run(self, run_id: str, fields: Dict[str, Any]) -> Optional[dict]:
        await self.runs.update_one({"id": run_id}, {"$set": fields})
        return await self.get_run(run_id)

    async def list_runs(self, *, user_email: Optional[str] = None,
                        statuses: Optional[List[str]] = None,
                        routes: Optional[List[str]] = None,
                        parent_run_id: Optional[str] = None,
                        limit: int = 50) -> List[dict]:
        query: Dict[str, Any] = {}
        if user_email:
            query["user_email"] = user_email
        if statuses:
            query["status"] = {"$in": statuses}
        if routes:
            query["route"] = {"$in": routes}
        if parent_run_id:
            query["$or"] = [{"parent_run_id": parent_run_id},
                            {"metadata.parent_run_id": parent_run_id}]
        return await self.runs.find(query, {"_id": 0}).sort("created_at", 1).to_list(limit)

    async def append_step(self, step: dict) -> dict:
        await self.steps.insert_one(copy.deepcopy(step))
        return step

    async def list_steps(self, run_id: str, limit: int = 200) -> List[dict]:
        rows = await self.steps.find({"run_id": run_id}, {"_id": 0}) \
            .sort("seq", -1).to_list(limit)
        return list(reversed(rows))

    async def append_event(self, event: dict) -> dict:
        await self.events.insert_one(copy.deepcopy(event))
        return event

    async def list_events(self, run_id: str, limit: int = 200) -> List[dict]:
        rows = await self.events.find({"run_id": run_id}, {"_id": 0}) \
            .sort("at", -1).to_list(limit)
        return list(reversed(rows))

    async def insert_approval(self, approval: dict) -> dict:
        await self.approvals.insert_one(copy.deepcopy(approval))
        return approval

    async def update_approval(self, approval_id: str, fields: Dict[str, Any]) -> Optional[dict]:
        await self.approvals.update_one({"id": approval_id}, {"$set": fields})
        return await self.approvals.find_one({"id": approval_id}, {"_id": 0})

    async def list_approvals(self, run_id: str) -> List[dict]:
        return await self.approvals.find({"run_id": run_id}, {"_id": 0}) \
            .sort("created_at", 1).to_list(100)

    async def claim_action(self, run_id: str, key: str, payload: dict) -> Tuple[bool, dict]:
        existing = await self.actions.find_one(
            {"run_id": run_id, "key": key}, {"_id": 0})
        if existing:
            return False, existing
        doc = {"run_id": run_id, "key": key, "status": "started",
               "payload": payload, "result": None,
               "created_at": _iso(), "updated_at": _iso()}
        try:
            await self.actions.insert_one(copy.deepcopy(doc))
        except Exception:
            # Unique index race: another worker claimed it first.
            existing = await self.actions.find_one(
                {"run_id": run_id, "key": key}, {"_id": 0})
            if existing:
                return False, existing
            raise
        return True, doc

    async def complete_action(self, run_id: str, key: str, result: Any,
                              status: str = "completed") -> Optional[dict]:
        await self.actions.update_one(
            {"run_id": run_id, "key": key},
            {"$set": {"status": status, "result": result, "updated_at": _iso()}})
        return await self.actions.find_one({"run_id": run_id, "key": key}, {"_id": 0})


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

class Orchestrator:
    def __init__(self, store, *, lease_seconds: int = DEFAULT_LEASE_SECONDS,
                 clock: Callable[[], datetime] = _now):
        self.store = store
        self.lease_seconds = max(30, int(lease_seconds))
        self._clock = clock

    def _now_iso(self) -> str:
        return self._clock().isoformat()

    async def create_run(self, *, objective: str, user_email: str,
                         conversation_id: Optional[str] = None,
                         route: str = "browser",
                         budget: Optional[Dict[str, Any]] = None,
                         metadata: Optional[Dict[str, Any]] = None,
                         parent_run_id: Optional[str] = None) -> dict:
        if not objective or not objective.strip():
            raise ValueError("Objetivo da tarefa vazio.")
        now = self._now_iso()
        run = {
            "id": str(uuid.uuid4()),
            "objective": objective.strip()[:4000],
            "user_email": user_email,
            "conversation_id": conversation_id,
            # Subagentes: run filha aponta para a run pai (também espelhado
            # em metadata.parent_run_id para consultas antigas).
            "parent_run_id": parent_run_id,
            "route": route,
            "status": "queued",
            "budget": normalize_budget(budget),
            "checkpoint": {"plan": [], "results": [], "url": None,
                           "state": {}, "collected": []},
            "result": None,
            "error": None,
            "error_kind": None,
            "attempts": 0,
            "steps_done": 0,
            "tokens_used": 0,
            "worker_id": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "next_retry_at": None,
            "cancel_requested": False,
            "metadata": metadata or {},
            "created_at": now,
            "updated_at": now,
            "finished_at": None,
        }
        await self.store.insert_run(run)
        await self._event(run["id"], "run.queued", {"route": route})
        return run

    async def get_run(self, run_id: str) -> dict:
        run = await self.store.get_run(run_id)
        if not run:
            raise RunNotFound(run_id)
        return run

    async def _event(self, run_id: str, kind: str, data: Optional[dict] = None):
        await self.store.append_event({
            "id": str(uuid.uuid4()), "run_id": run_id, "kind": kind,
            "data": data or {}, "at": self._now_iso(),
        })

    async def transition(self, run_id: str, target: str,
                         fields: Optional[Dict[str, Any]] = None) -> dict:
        if target not in RUN_STATES:
            raise InvalidTransition(f"Estado desconhecido: {target}")
        run = await self.get_run(run_id)
        current = run["status"]
        if current == target:
            if fields:
                return await self.store.update_run(
                    run_id, {**fields, "updated_at": self._now_iso()})
            return run
        if target not in TRANSITIONS.get(current, set()):
            raise InvalidTransition(f"{current} -> {target} não é permitido.")
        update = dict(fields or {})
        update.update({"status": target, "updated_at": self._now_iso()})
        if target in TERMINAL_STATES:
            update["finished_at"] = self._now_iso()
            update["lease_expires_at"] = None
        updated = await self.store.update_run(run_id, update)
        await self._event(run_id, f"run.{target}", {"from": current})
        return updated

    async def claim_run(self, run_id: str, worker_id: str) -> Optional[dict]:
        """Claim one specific queued run (never a different user's task)."""
        run = await self.store.get_run(run_id)
        if not run or run.get("status") != "queued":
            return None
        if run.get("cancel_requested"):
            await self.transition(run_id, "cancelled")
            return None
        now = self._clock()
        return await self.transition(run_id, "running", {
            "worker_id": worker_id,
            "attempts": int(run.get("attempts") or 0) + 1,
            "heartbeat_at": self._now_iso(),
            "lease_expires_at": (now + timedelta(seconds=self.lease_seconds)).isoformat(),
            "next_retry_at": None,
        })

    async def claim_next(self, worker_id: str, *,
                         user_email: Optional[str] = None,
                         routes: Optional[List[str]] = None) -> Optional[dict]:
        """Claim the oldest queued run whose retry time has arrived."""
        now = self._clock()
        candidates = await self.store.list_runs(
            user_email=user_email, statuses=["queued"], routes=routes, limit=50)
        for run in candidates:
            retry_at = _parse(run.get("next_retry_at"))
            if retry_at and retry_at > now:
                continue
            if run.get("cancel_requested"):
                await self.transition(run["id"], "cancelled")
                continue
            return await self.transition(run["id"], "running", {
                "worker_id": worker_id,
                "attempts": int(run.get("attempts") or 0) + 1,
                "heartbeat_at": self._now_iso(),
                "lease_expires_at": (now + timedelta(seconds=self.lease_seconds)).isoformat(),
                "next_retry_at": None,
            })
        return None

    async def heartbeat(self, run_id: str, worker_id: Optional[str] = None) -> dict:
        run = await self.get_run(run_id)
        fields: Dict[str, Any] = {
            "heartbeat_at": self._now_iso(),
            "lease_expires_at": (self._clock() + timedelta(seconds=self.lease_seconds)).isoformat(),
            "updated_at": self._now_iso(),
        }
        if worker_id:
            fields["worker_id"] = worker_id
        return await self.store.update_run(run_id, fields)

    async def resume_orphans(self) -> List[dict]:
        """Requeue running runs whose lease expired (worker died/restarted).

        Runs waiting for a human are never touched. The checkpoint is kept,
        so the next worker resumes instead of restarting from zero.
        """
        now = self._clock()
        resumed = []
        for run in await self.store.list_runs(statuses=["running"], limit=200):
            lease = _parse(run.get("lease_expires_at"))
            heartbeat = _parse(run.get("heartbeat_at")) or _parse(run.get("updated_at"))
            expired = (lease and lease < now) or (
                not lease and heartbeat
                and heartbeat < now - timedelta(seconds=self.lease_seconds))
            if not expired:
                continue
            if run.get("cancel_requested"):
                resumed.append(await self.transition(run["id"], "cancelled"))
                continue
            updated = await self.transition(run["id"], "queued", {
                "worker_id": None, "lease_expires_at": None,
                "error": "Worker interrompido; retomando do checkpoint.",
                "error_kind": "transient",
            })
            await self._event(run["id"], "run.resumed_orphan",
                              {"checkpoint_steps": run.get("steps_done") or 0})
            resumed.append(updated)
        return resumed

    async def checkpoint(self, run_id: str, patch: Dict[str, Any]) -> dict:
        run = await self.get_run(run_id)
        checkpoint = dict(run.get("checkpoint") or {})
        for key, value in (patch or {}).items():
            if key in ("results", "collected", "plan") and isinstance(value, list):
                checkpoint[key] = (checkpoint.get(key) or []) + value
            elif key == "state" and isinstance(value, dict):
                merged = dict(checkpoint.get("state") or {})
                merged.update(value)
                checkpoint["state"] = merged
            else:
                checkpoint[key] = value
        return await self.store.update_run(run_id, {
            "checkpoint": checkpoint, "updated_at": self._now_iso()})

    async def record_step(self, run_id: str, *, kind: str, name: str,
                          summary: str = "", status: str = "completed",
                          duration_ms: Optional[int] = None,
                          signature: str = "",
                          tokens: int = 0) -> dict:
        run = await self.get_run(run_id)
        seq = int(run.get("steps_done") or 0) + 1
        step = {
            "id": str(uuid.uuid4()), "run_id": run_id, "seq": seq,
            "kind": kind, "name": name, "summary": (summary or "")[:2000],
            "status": status, "duration_ms": duration_ms,
            "signature": signature, "at": self._now_iso(),
        }
        await self.store.append_step(step)
        await self.store.update_run(run_id, {
            "steps_done": seq,
            "tokens_used": int(run.get("tokens_used") or 0) + max(0, int(tokens or 0)),
            "updated_at": self._now_iso(),
        })
        await self._event(run_id, "step.recorded",
                          {"seq": seq, "kind": kind, "name": name, "status": status})
        return step

    async def budget_exceeded(self, run_id: str) -> Optional[str]:
        run = await self.get_run(run_id)
        budget = run.get("budget") or DEFAULT_BUDGET
        if int(run.get("steps_done") or 0) >= int(budget["max_steps"]):
            return "steps"
        if int(run.get("tokens_used") or 0) >= int(budget["max_tokens"]):
            return "tokens"
        started = _parse(run.get("created_at"))
        if started and (self._clock() - started).total_seconds() > int(budget["max_seconds"]):
            return "time"
        return None

    async def loop_detected(self, run_id: str) -> bool:
        steps = await self.store.list_steps(run_id, limit=50)
        return detect_loop([s.get("signature") or "" for s in steps])

    # -- idempotent side effects -------------------------------------------
    async def begin_action(self, run_id: str, key: str,
                           payload: Optional[dict] = None) -> Tuple[bool, dict]:
        """Claim an idempotency key. Returns (should_execute, record).

        When should_execute is False the effect was already started/finished;
        the caller must verify state instead of repeating it.
        """
        if not key:
            raise ValueError("Chave de idempotência obrigatória.")
        created, record = await self.store.claim_action(run_id, key, payload or {})
        if created:
            await self._event(run_id, "action.started", {"key": key})
        return created, record

    async def finish_action(self, run_id: str, key: str, result: Any,
                            status: str = "completed") -> Optional[dict]:
        record = await self.store.complete_action(run_id, key, result, status)
        await self._event(run_id, f"action.{status}", {"key": key})
        return record

    # -- approvals ----------------------------------------------------------
    async def request_approval(self, run_id: str, *, summary: str,
                               risk: str = "sensitive",
                               expires_in_seconds: int = 3600,
                               payload: Optional[dict] = None) -> dict:
        approval = {
            "id": str(uuid.uuid4()), "run_id": run_id,
            "summary": (summary or "")[:2000], "risk": risk,
            "status": "pending", "payload": payload or {},
            "decided_by": None, "decided_at": None,
            "expires_at": (self._clock() + timedelta(seconds=expires_in_seconds)).isoformat(),
            "created_at": self._now_iso(),
        }
        await self.store.insert_approval(approval)
        run = await self.get_run(run_id)
        if run["status"] == "running":
            await self.transition(run_id, "waiting_approval")
        await self._event(run_id, "approval.requested",
                          {"approval_id": approval["id"], "risk": risk})
        return approval

    async def decide_approval(self, run_id: str, approval_id: str, *,
                              approved: bool, decided_by: str) -> dict:
        approvals = await self.store.list_approvals(run_id)
        approval = next((a for a in approvals if a["id"] == approval_id), None)
        if not approval:
            raise RunNotFound(approval_id)
        if approval["status"] != "pending":
            raise InvalidTransition("Aprovação já decidida.")
        expires = _parse(approval.get("expires_at"))
        if expires and expires < self._clock():
            await self.store.update_approval(approval_id, {"status": "expired"})
            raise InvalidTransition("Aprovação expirada.")
        updated = await self.store.update_approval(approval_id, {
            "status": "approved" if approved else "denied",
            "decided_by": decided_by, "decided_at": self._now_iso(),
        })
        run = await self.get_run(run_id)
        if run["status"] == "waiting_approval":
            if approved:
                await self.transition(run_id, "running", {
                    "heartbeat_at": self._now_iso(),
                    "lease_expires_at": (self._clock() + timedelta(seconds=self.lease_seconds)).isoformat(),
                })
            else:
                await self.transition(run_id, "cancelled", {
                    "error": "Ação negada na aprovação.", "error_kind": "permanent"})
        await self._event(run_id, "approval.decided",
                          {"approval_id": approval_id, "approved": approved,
                           "decided_by": decided_by})
        return updated

    async def wait_user(self, run_id: str, reason: str) -> dict:
        updated = await self.transition(run_id, "waiting_user",
                                        {"error": reason[:2000]})
        await self._event(run_id, "run.waiting_user", {"reason": reason[:500]})
        return updated

    # -- completion / failure / cancellation --------------------------------
    async def complete(self, run_id: str, result: Any) -> dict:
        return await self.transition(run_id, "completed", {
            "result": result, "error": None, "error_kind": None})

    async def fail(self, run_id: str, error: Any, *,
                   max_attempts: int = 3,
                   rng: Optional[Callable[[], float]] = None) -> dict:
        """Fail or requeue with backoff, based on the error classification.

        Transient errors requeue until max_attempts. Permanent errors fail.
        Ambiguous errors never auto-retry: the run waits for verification.
        """
        run = await self.get_run(run_id)
        kind = classify_error(error)
        message = str(error)[:2000]
        attempts = int(run.get("attempts") or 0)
        if kind == "ambiguous" and run["status"] == "running":
            updated = await self.transition(run_id, "waiting_user", {
                "error": "Resultado ambíguo; verificar antes de repetir: " + message,
                "error_kind": kind})
            await self._event(run_id, "run.ambiguous", {"error": message})
            return updated
        if kind == "transient" and attempts < max_attempts and run["status"] == "running":
            delay = backoff_delay(attempts + 1, rng=rng)
            updated = await self.transition(run_id, "queued", {
                "error": message, "error_kind": kind, "worker_id": None,
                "lease_expires_at": None,
                "next_retry_at": (self._clock() + timedelta(seconds=delay)).isoformat(),
            })
            await self._event(run_id, "run.retry_scheduled",
                              {"attempt": attempts, "delay_seconds": delay})
            return updated
        if run["status"] in TERMINAL_STATES:
            return run
        return await self.transition(run_id, "failed", {
            "error": message, "error_kind": kind})

    async def cancel(self, run_id: str, *, requested_by: str = "") -> dict:
        run = await self.get_run(run_id)
        if run["status"] in TERMINAL_STATES:
            return run
        await self.store.update_run(run_id, {"cancel_requested": True})
        updated = await self.transition(run_id, "cancelled", {
            "error": "Cancelado" + (f" por {requested_by}" if requested_by else "") + ".",
            "error_kind": "permanent"})
        await self._event(run_id, "run.cancelled", {"requested_by": requested_by})
        return updated

    # -- subagentes: filhas e cancelamento em cascata -----------------------
    async def list_children(self, parent_run_id: str,
                            limit: int = 100) -> List[dict]:
        """Runs filhas diretas de uma run pai (subagentes)."""
        return await self.store.list_runs(
            parent_run_id=parent_run_id, limit=limit)

    async def cancel_cascade(self, run_id: str, *,
                             requested_by: str = "") -> List[dict]:
        """Cancela a run e, recursivamente, todas as filhas não terminais.

        Filhas já terminais são preservadas como evidência. Devolve as runs
        efetivamente canceladas (pai primeiro).
        """
        cancelled: List[dict] = []
        seen = set()

        async def _walk(current_id: str, is_root: bool = False):
            if current_id in seen:
                return
            seen.add(current_id)
            children = await self.list_children(current_id)
            for child in children:
                await _walk(child["id"])
            run = await self.store.get_run(current_id)
            if run and run["status"] not in TERMINAL_STATES:
                cancelled.append(await self.cancel(
                    current_id, requested_by=requested_by))
            elif is_root and run:
                cancelled.append(run)

        await _walk(run_id, is_root=True)
        # Pai primeiro no retorno, mesmo cancelando as filhas antes.
        cancelled.sort(key=lambda r: 0 if r["id"] == run_id else 1)
        return cancelled

    async def detail(self, run_id: str) -> dict:
        run = await self.get_run(run_id)
        return {
            **run,
            "steps": await self.store.list_steps(run_id),
            "events": await self.store.list_events(run_id),
            "approvals": await self.store.list_approvals(run_id),
        }
