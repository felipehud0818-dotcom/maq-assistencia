"""Recurring MI tasks (schedules) that fire orchestrator runs.

Supported expressions, deliberately small and predictable:
- ``every 30m`` / ``every 2h`` / ``every 1d``  (interval)
- ``daily 08:00``                               (every day, UTC offset of server)
- ``weekly mon 08:00``                          (weekday + time)
- ``*/15 * * * *`` / ``0 8 * * 1-5``            (5-field cron subset)

Firing is idempotent per scheduled window: a schedule records the window it
last fired for, so overlapping scheduler loops never duplicate a run.
"""
from __future__ import annotations

import copy
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
            "seg": 0, "ter": 1, "qua": 2, "qui": 3, "sex": 4, "sab": 5, "dom": 6}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_cron_field(field: str, low: int, high: int) -> set:
    values = set()
    for part in field.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            part, step_raw = part.split("/", 1)
            step = int(step_raw)
            if step <= 0:
                raise ValueError("Passo de cron inválido.")
        if part == "*":
            start, end = low, high
        elif "-" in part:
            start_raw, end_raw = part.split("-", 1)
            start, end = int(start_raw), int(end_raw)
        else:
            start = end = int(part)
        if start < low or end > high or start > end:
            raise ValueError(f"Campo de cron fora do intervalo: {field}")
        values.update(range(start, end + 1, step))
    return values


def parse_expression(expression: str) -> Dict[str, Any]:
    expr = str(expression or "").strip().lower()
    match = re.fullmatch(r"every\s+(\d+)\s*(m|min|h|d)", expr)
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        minutes = amount * {"m": 1, "min": 1, "h": 60, "d": 1440}[unit]
        if minutes < 5 or minutes > 60 * 24 * 30:
            raise ValueError("Intervalo deve ficar entre 5 minutos e 30 dias.")
        return {"kind": "interval", "minutes": minutes}
    match = re.fullmatch(r"daily\s+(\d{1,2}):(\d{2})", expr)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour > 23 or minute > 59:
            raise ValueError("Horário inválido.")
        return {"kind": "daily", "hour": hour, "minute": minute}
    match = re.fullmatch(r"weekly\s+([a-z]{3})\s+(\d{1,2}):(\d{2})", expr)
    if match and match.group(1) in WEEKDAYS:
        hour, minute = int(match.group(2)), int(match.group(3))
        if hour > 23 or minute > 59:
            raise ValueError("Horário inválido.")
        return {"kind": "weekly", "weekday": WEEKDAYS[match.group(1)],
                "hour": hour, "minute": minute}
    fields = expr.split()
    if len(fields) == 5:
        minutes = _parse_cron_field(fields[0], 0, 59)
        hours = _parse_cron_field(fields[1], 0, 23)
        dom = _parse_cron_field(fields[2], 1, 31)
        months = _parse_cron_field(fields[3], 1, 12)
        dow = _parse_cron_field(fields[4], 0, 7)
        dow = {0 if d == 7 else d for d in dow}  # cron: 0 and 7 = Sunday
        return {"kind": "cron", "minutes": sorted(minutes), "hours": sorted(hours),
                "dom": sorted(dom), "months": sorted(months), "dow": sorted(dow),
                "dom_restricted": fields[2] != "*", "dow_restricted": fields[4] != "*"}
    raise ValueError(
        "Expressão não suportada. Use 'every 2h', 'daily 08:00', "
        "'weekly mon 08:00' ou cron de 5 campos.")


def next_run(expression: str, after: Optional[datetime] = None) -> datetime:
    spec = parse_expression(expression)
    after = after or _now()
    if spec["kind"] == "interval":
        return after + timedelta(minutes=spec["minutes"])
    # Minute-by-minute scan, bounded to ~40 days; simple and correct for the
    # supported subset (daily/weekly/cron).
    candidate = (after + timedelta(minutes=1)).replace(second=0, microsecond=0)
    deadline = after + timedelta(days=40)
    while candidate <= deadline:
        if _matches(spec, candidate):
            return candidate
        candidate += timedelta(minutes=1)
    raise ValueError("Não foi possível calcular a próxima execução.")


def _matches(spec: Dict[str, Any], when: datetime) -> bool:
    if spec["kind"] == "daily":
        return when.hour == spec["hour"] and when.minute == spec["minute"]
    if spec["kind"] == "weekly":
        return (when.weekday() == spec["weekday"]
                and when.hour == spec["hour"] and when.minute == spec["minute"])
    if spec["kind"] == "cron":
        if when.minute not in spec["minutes"] or when.hour not in spec["hours"]:
            return False
        if when.month not in spec["months"]:
            return False
        cron_dow = (when.weekday() + 1) % 7  # Mon=1 ... Sun=0
        dom_ok = when.day in spec["dom"]
        dow_ok = cron_dow in spec["dow"]
        if spec["dom_restricted"] and spec["dow_restricted"]:
            return dom_ok or dow_ok
        if spec["dom_restricted"]:
            return dom_ok
        if spec["dow_restricted"]:
            return dow_ok
        return True
    return False


class InMemoryScheduleStore:
    def __init__(self):
        self.items: Dict[str, dict] = {}

    async def insert(self, doc: dict) -> dict:
        self.items[doc["id"]] = copy.deepcopy(doc)
        return copy.deepcopy(doc)

    async def get(self, schedule_id: str) -> Optional[dict]:
        doc = self.items.get(schedule_id)
        return copy.deepcopy(doc) if doc else None

    async def update(self, schedule_id: str, fields: dict) -> Optional[dict]:
        doc = self.items.get(schedule_id)
        if not doc:
            return None
        doc.update(copy.deepcopy(fields))
        return copy.deepcopy(doc)

    async def list_for_user(self, user_email: str) -> List[dict]:
        return copy.deepcopy([d for d in self.items.values()
                              if d.get("user_email") == user_email])

    async def list_active(self) -> List[dict]:
        return copy.deepcopy([d for d in self.items.values() if d.get("active")])


class MongoScheduleStore:
    def __init__(self, mongo_db):
        self.col = mongo_db["mi_schedules"]

    async def insert(self, doc: dict) -> dict:
        await self.col.insert_one(copy.deepcopy(doc))
        return doc

    async def get(self, schedule_id: str) -> Optional[dict]:
        return await self.col.find_one({"id": schedule_id}, {"_id": 0})

    async def update(self, schedule_id: str, fields: dict) -> Optional[dict]:
        await self.col.update_one({"id": schedule_id}, {"$set": fields})
        return await self.get(schedule_id)

    async def list_for_user(self, user_email: str) -> List[dict]:
        return await self.col.find({"user_email": user_email}, {"_id": 0}) \
            .sort("created_at", -1).to_list(100)

    async def list_active(self) -> List[dict]:
        return await self.col.find({"active": True}, {"_id": 0}).to_list(500)


class ScheduleService:
    def __init__(self, store, *, clock: Callable[[], datetime] = _now):
        self.store = store
        self._clock = clock

    async def create(self, *, user_email: str, objective: str, expression: str,
                     domains: Optional[List[str]] = None, target: str = "auto",
                     conversation_id: Optional[str] = None) -> Dict[str, Any]:
        objective = str(objective or "").strip()
        if not objective:
            raise ValueError("Objetivo do agendamento vazio.")
        if target not in ("auto", "cloud", "local"):
            raise ValueError("Alvo inválido: use auto, cloud ou local.")
        now = self._clock()
        doc = {
            "id": str(uuid.uuid4()),
            "user_email": user_email,
            "objective": objective[:2000],
            "expression": str(expression).strip(),
            "domains": [str(d).strip().lower() for d in (domains or []) if str(d).strip()],
            "target": target,
            "conversation_id": conversation_id,
            "active": True,
            "next_run_at": next_run(expression, after=now).isoformat(),
            "last_fired_window": None,
            "last_run_id": None,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        await self.store.insert(doc)
        return doc

    async def list_for_user(self, user_email: str) -> List[dict]:
        return await self.store.list_for_user(user_email)

    async def cancel(self, schedule_id: str, user_email: str) -> bool:
        doc = await self.store.get(str(schedule_id or ""))
        if not doc or doc.get("user_email") != user_email:
            return False
        await self.store.update(doc["id"], {
            "active": False, "updated_at": self._clock().isoformat()})
        return True

    async def due(self, now: Optional[datetime] = None) -> List[dict]:
        now = now or self._clock()
        out = []
        for doc in await self.store.list_active():
            try:
                when = datetime.fromisoformat(doc.get("next_run_at") or "")
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when <= now and doc.get("last_fired_window") != doc.get("next_run_at"):
                out.append(doc)
        return out

    async def mark_fired(self, schedule: dict, run_id: Optional[str],
                         now: Optional[datetime] = None) -> Dict[str, Any]:
        """Advance the schedule; the fired window makes re-firing a no-op."""
        now = now or self._clock()
        return await self.store.update(schedule["id"], {
            "last_fired_window": schedule.get("next_run_at"),
            "last_run_id": run_id,
            "last_fired_at": now.isoformat(),
            "next_run_at": next_run(schedule["expression"], after=now).isoformat(),
            "updated_at": now.isoformat(),
        })
