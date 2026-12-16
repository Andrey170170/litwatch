"""Owner-only Jobs views. The same Work incidents drive the list and the monitor."""

import re
from dataclasses import replace
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import HTTPException, Path, Query, Request
from pydantic import BaseModel

from litwatch.api import jobs
from litwatch.api import schemas as s
from litwatch.api.deps import Db, protected
from litwatch.api.recorder import PRESSURE_MS
from litwatch.core import FAILED_RUNS
from litwatch.core.fulltext import PassState
from litwatch.core.work import NIGHTLIES, STEPS, Incident, WorkHistory, reason_code, step_of
from litwatch.gates.database import ReadUnit
from litwatch.jobs import steps
from litwatch.store import activity as store
from litwatch.store import jobs as job_store
from litwatch.store import taxonomy, telemetry, work, work_history

router = protected("/api/activity")


class ActivityGroup(BaseModel):
    """A stable row, even for an offer with no work or a night with six children."""

    key: str
    category: Literal["jobs", "nights", "background"]
    kind: str
    day: date
    zone: str
    at: datetime
    total: int
    active: int
    failed: int
    recovered: bool
    incident: Incident | None
    job: s.Job | None
    needs_you: bool
    integration: str | None
    work_id: int | None
    cost: float | None
    unknown_charges: int = 0


class ActivityPage(BaseModel):
    groups: list[ActivityGroup]
    next_cursor: str | None


class ActivityItem(BaseModel):
    work_id: int
    kind: str
    state: Literal["running", "pending", "ended"]
    outcome: Literal["done", "failed"] | None
    submitted_at: datetime
    ended_at: datetime | None
    progress: dict[str, int]
    attempts: int
    failures: int
    wait_reason: str | None
    recovered_at: datetime | None
    incident: Incident | None
    cost: float | None
    unknown_charges: int = 0
    paper_id: str | None
    pass_id: int | None


class NightStep(BaseModel):
    name: str
    item: ActivityItem | None
    status: Literal[
        "pending", "running", "done", "failed", "omitted", "withheld", "upcoming", "unavailable"
    ]
    reason: str | None


class LinkedPass(BaseModel):
    pass_state: PassState | None
    work_status: Literal["pending", "running", "done", "failed"] | None
    pass_id: int
    work_id: int | None
    paper_id: str | None
    dispatched: bool
    waited: bool
    blocked: bool = False
    drained: bool = False


class DigestWait(BaseModel):
    active: bool
    night_id: int
    wait_began: datetime | None
    cutoff: datetime | None
    waited_seconds: int | None
    left: int | None
    pass_count: int
    checked_at: datetime | None = None
    next_check: datetime | None = None
    drain_until: datetime | None = None


class NightActivity(DigestWait):
    steps: list[NightStep]


class ActivityDetail(BaseModel):
    group: ActivityGroup
    items: list[ActivityItem]
    next_cursor: str | None
    night: NightActivity | None


class PassPage(BaseModel):
    night_open: bool
    passes: list[LinkedPass]
    next_cursor: str | None


class ActivityEvent(BaseModel):
    id: int
    at: datetime
    gate: str
    operation: str
    outcome: str
    duration_ms: float
    attempt: int | None
    detail: dict[str, float | Literal["read", "write", "workers", "work_gate", "rest"]]


class ItemDetail(BaseModel):
    history: WorkHistory
    needs_you: bool
    executed_by: int | None = None
    group_key: str
    job_id: int | None
    pass_id: int | None
    paper_id: str | None
    error: s.Diagnostic | None
    incident: Incident | None
    cost: float | None
    unknown_charges: int = 0
    digest_wait: DigestWait | None = None
    possible_gap: bool = False
    can_cancel: bool
    cancelling: bool
    events: list[ActivityEvent]
    next_attempt: int | None
    next_event: str | None


WorkId = Annotated[int, Path(gt=0, lt=2**63)]
Before = Annotated[int | None, Query(gt=0, lt=2**63)]
Limit = Annotated[int, Query(ge=1, le=100)]
View = Literal["all", "jobs", "nights", "background", "attention"]


def _cursor(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or int(value) >= 2**63:
        raise HTTPException(422, "invalid cursor")
    return int(value)


def _position(value: str) -> tuple[datetime, str]:
    try:
        stamp, key = value.split("|", 1)
        time = datetime.fromisoformat(stamp)
        if time.tzinfo is None or not key:
            raise ValueError
        return time, key
    except ValueError:
        raise HTTPException(422, "invalid cursor") from None


async def _warnings(request: Request, unit: ReadUnit) -> dict[int, Incident]:
    return await store.warnings(unit, [i.name for i in request.app.state.integrations])


class ActivityPressure(BaseModel):
    waiters: int
    oldest_seconds: float
    dropped: int


@router.get("/pressure")
async def pressure(request: Request, db: Db) -> ActivityPressure:
    """Local signal, available even when every database connection is busy."""
    live = db.pressure()
    recorder = getattr(request.app.state, "recorder", None)
    return ActivityPressure(
        waiters=live.waiters if live.oldest_wait_ms >= PRESSURE_MS else 0,
        oldest_seconds=live.oldest_wait_ms / 1000,
        dropped=recorder.dropped if recorder else 0,
    )


@router.get("/attention")
async def attention(request: Request, db: Db) -> int:
    async with db.read("activity: attention") as unit:
        count = await store.attention(
            unit, request.app.state.config.schedule.zone, await _warnings(request, unit)
        )
    return count


async def _groups(
    request: Request, unit: ReadUnit, warnings: dict[int, Incident], rows: list[dict[str, Any]]
) -> list[ActivityGroup]:
    config = request.app.state.config
    zone = config.schedule.zone
    owner_keys = [r["key"] for r in rows if r["category"] == "jobs"]
    owners = {}
    if owner_keys:
        found = await job_store.listing(unit, 0, FAILED_RUNS, keys=owner_keys)
        tree = await taxonomy.load(unit)
        live = None if tree is None else steps.fingerprint(tree, config.classification.thresholds)
        for r in found:
            job = jobs._job(r, tree, live)
            owners[job.key] = (job, job.state == "failed" and r["stuck"])
    result = []
    for r in rows:
        key = r["key"]
        job, needs_you = owners.get(key, (None, False))
        day = (
            date.fromisoformat(key.split(":")[1])
            if r["category"] == "background"
            else (r["night_at"] or r["at"]).astimezone(zone).date()
        )
        cost = r["known"]
        if cost is None and not r["unknown_charges"]:
            cost = _unbilled(r)
        result.append(
            ActivityGroup.model_validate(
                {
                    **r,
                    "kind": job.kind if job else work_history.kind(r["kind"]),
                    "day": day,
                    "zone": str(zone),
                    "incident": warnings.get(r["warning"]),
                    "job": job,
                    "needs_you": needs_you,
                    "cost": job.cost if job else cost,
                }
            )
        )
    return result


@router.get("")
async def activity(
    request: Request, db: Db, view: View = "all", cursor: str | None = None, limit: Limit = 25
) -> ActivityPage:
    before = _position(cursor) if cursor is not None else None
    async with db.read("activity: groups") as unit:
        warnings = await _warnings(request, unit)
        rows = await store.groups(
            unit,
            request.app.state.config.schedule.zone,
            warnings,
            view=view,
            before=before,
            limit=limit + 1,
        )
        groups = await _groups(request, unit, warnings, rows[:limit])
    next_cursor = f"{groups[-1].at.isoformat()}|{groups[-1].key}" if len(rows) > limit else None
    return ActivityPage(groups=groups, next_cursor=next_cursor)


def _unbilled(row: dict[str, Any]) -> float | None:
    cost = row["night_cost"] if row.get("category") == "nights" else row["cost"]
    if cost is None and work_history.kind(row["kind"]) not in (
        "links",
        "deep",
        "command:deep",
        "unknown",
    ):
        return 0
    return cost


def _summary(
    row: dict[str, Any], warnings: dict[int, Incident], spend: dict[int, dict[str, Any]]
) -> ActivityItem:
    work_id = row["work_id"]
    charges = spend.get(work_id)
    return ActivityItem.model_validate(
        {
            **row,
            "kind": work_history.kind(row["kind"]),
            "progress": work_history.progress(row["progress"]),
            "wait_reason": reason_code(row["wait_reason"]),
            "cost": charges["known"] if charges else _unbilled(row),
            "unknown_charges": charges["unknown_charges"] if charges else 0,
            "outcome": "failed"
            if row["service_failed"] and row["state"] == "ended"
            else row["outcome"],
            "incident": warnings.get(work_id),
        }
    )


def _step(
    name: str, child: ActivityItem | None, parent: ActivityItem, night: dict[str, Any]
) -> NightStep:
    if child:
        status = child.outcome or ("running" if child.state == "running" else "pending")
        return NightStep(name=name, item=child, status=status, reason=None)
    if night["retired"]:
        return NightStep(name=name, item=None, status="omitted", reason="Schedule turned off")
    if night["unrun"]:
        return NightStep(
            name=name, item=None, status="omitted", reason="Scheduled fire did not run"
        )
    if (name == "intake" and night["fetch"] is False) or (
        name == "digests" and night["digests"] is False
    ):
        return NightStep(name=name, item=None, status="omitted", reason="Disabled for this run")
    if name == "digests" and night["withheld"]:
        # Use only the judging step and the known failure category from the recorded decision.
        reasons = []
        for why in night["withheld"]:
            step = str(why).split(" ", 1)[0]
            if step in STEPS and re.fullmatch(r"[a-z]+ failed for \d+ of \d+ papers \(\d+%\)", why):
                reasons.append(why)
            elif step in STEPS:
                reasons.append(
                    "Intake coverage incomplete"
                    if why.startswith("intake may")
                    else f"{step} failed"
                )
        return NightStep(
            name=name,
            item=None,
            status="withheld",
            reason=", ".join(reasons) or "Judging incomplete",
        )
    if parent.outcome == "failed":
        return NightStep(
            name=name, item=None, status="omitted", reason="Night ended before this step"
        )
    if parent.state == "ended":
        return NightStep(name=name, item=None, status="unavailable", reason="No step recorded")
    return NightStep(name=name, item=None, status="upcoming", reason=None)


async def _wait(unit: ReadUnit, inputs: dict[str, Any]) -> DigestWait:
    check = inputs["digest_wait"] or {}
    final = inputs["waited"]
    waited = final if final is not None else check
    return DigestWait(
        active=final is None and not inputs["ended"],
        night_id=inputs["id"],
        wait_began=inputs["wait_began"],
        cutoff=inputs["cutoff"],
        waited_seconds=waited.get("seconds"),
        left=waited.get("left"),
        checked_at=check.get("checked_at"),
        next_check=inputs["scheduled_check"] if final is None and check.get("next_check") else None,
        drain_until=check.get("drain_until"),
        pass_count=await store.pass_count(unit, inputs["id"]),
    )


@router.get("/groups/{key}", responses={404: {"description": "No such activity group"}})
async def group(
    request: Request,
    db: Db,
    key: str,
    failed: bool = False,
    cursor: str | None = None,
    limit: Limit = 25,
) -> ActivityDetail:
    zone = request.app.state.config.schedule.zone
    before = _cursor(cursor) if cursor is not None else None
    async with db.read("activity: group") as unit:
        warnings = await _warnings(request, unit)
        page = await store.groups(unit, zone, warnings, key=key)
        if not page:
            raise HTTPException(404, "no such activity group")
        (summary,) = await _groups(request, unit, warnings, page)
        night = summary.category == "nights"
        rows = await store.items(
            unit,
            zone,
            warnings,
            key=key,
            failed=failed and not night,
            before=None if night else before,
            limit=len(STEPS) + 1 if night else limit + 1,
        )
        spend = await store.spend(unit, [r["work_id"] for r in rows])
        items = [_summary(r, warnings, spend) for r in rows]
        if night:
            parent = next(i for i in items if i.work_id == summary.work_id)
            inputs = next(r["night"] for r in rows if r["work_id"] == parent.work_id)
            children = {step_of(i.kind): i for i in items if step_of(i.kind)}
            detail = NightActivity(
                steps=[_step(name, children.get(name), parent, inputs) for name in STEPS],
                **(await _wait(unit, inputs)).model_dump(),
            )
            return ActivityDetail(group=summary, items=[parent], next_cursor=None, night=detail)
    return ActivityDetail(
        group=summary,
        items=items[:limit],
        next_cursor=str(items[limit - 1].work_id) if len(items) > limit else None,
        night=None,
    )


@router.get("/nights/{work_id}/passes", responses={404: {"description": "No such nightly"}})
async def passes(db: Db, work_id: WorkId, cursor: str | None = None, limit: Limit = 25) -> PassPage:
    after = (0, 0)
    if cursor is not None:
        first, _, second = cursor.partition(":")
        after = (_cursor(first), _cursor(second))
    async with db.read("activity: passes") as unit:
        parent = await work.get(unit, work_id)
        if not parent or parent.kind not in NIGHTLIES:
            raise HTTPException(404, "no such nightly")
        rows = await store.passes(unit, work_id, after, limit + 1)
    found = [LinkedPass(**r) for r in rows[:limit]]
    return PassPage(
        night_open=parent.state != "ended",
        passes=found,
        next_cursor=f"{found[-1].pass_id}:{found[-1].work_id or 0}" if len(rows) > limit else None,
    )


def _event(row: dict[str, Any]) -> ActivityEvent:
    # Only Database gate labels and timings belong here, never arbitrary string fields.
    detail = {
        k: v
        for k, v in row["detail"].items()
        if type(v) in (float, int)
        or (k == "kind" and v in ("read", "write"))
        or (k == "share" and v in ("workers", "rest", "work_gate"))
    }
    return ActivityEvent.model_validate({**row, "detail": detail})


@router.get("/items/{work_id}", responses={404: {"description": "No such item"}})
async def item(
    request: Request,
    db: Db,
    work_id: WorkId,
    before_attempt: Before = None,
    before_event: str | None = None,
    limit: Limit = 25,
) -> ItemDetail:
    before = None
    if before_event is not None:
        stamp, event_id = _position(before_event)
        before = (stamp, _cursor(event_id))
    async with db.read("activity: item") as unit:
        history = await work_history.history(
            unit, work_id, before_attempt=before_attempt, limit=limit + 1
        )
        if history is None:
            raise HTTPException(404, "no such item")
        warnings = await _warnings(request, unit)
        (row,) = await store.items(
            unit, request.app.state.config.schedule.zone, warnings, work_id=work_id
        )
        spend = await store.spend(unit, [work_id])
        wait = await _wait(unit, row["night"]) if row["night"] else None
        events = await telemetry.events(unit, work_id=work_id, before=before, limit=limit + 1)
    more = len(history.details) > limit
    if more:
        history = replace(history, details=history.details[1:], omitted=history.omitted + 1)
    key = row["group_key"]
    return ItemDetail(
        history=history,
        needs_you=row["needs_you"],
        executed_by=row["executed_by"],
        group_key=key,
        job_id=int(key.split(":")[1]) if key.startswith("job:") else None,
        pass_id=row["pass_id"],
        paper_id=row["paper_id"],
        error=row["error"],
        cost=spend[work_id]["known"] if work_id in spend else _unbilled(row),
        unknown_charges=spend[work_id]["unknown_charges"] if work_id in spend else 0,
        digest_wait=wait,
        possible_gap=row["possible_gap"],
        incident=warnings.get(work_id),
        can_cancel=work.once(history.kind) and history.state != "ended" and not row["cancelling"],
        cancelling=row["cancelling"] and history.state != "ended",
        events=[_event(e) for e in events[:limit]],
        next_attempt=history.details[0].attempt if more else None,
        next_event=f"{events[limit - 1]['at'].isoformat()}|{events[limit - 1]['id']}"
        if len(events) > limit
        else None,
    )


@router.post(
    "/items/{work_id}/cancel",
    status_code=202,
    responses={409: {"description": "Command cannot be cancelled"}},
)
async def cancel(db: Db, work_id: WorkId) -> None:
    """Only the CLI's own cancellable commands. Keep the gate's child-before-parent lock order."""
    async with db.write("activity: cancel") as unit:
        result = await work.cancel(unit, work_id)
        if result is None or result.cancel_asked is None:
            raise HTTPException(409, "command cannot be cancelled")
