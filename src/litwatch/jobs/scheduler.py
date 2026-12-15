"""The schedule (docs/plans/a2-work-gate.md, P3): the nightly run and the publication lookup at
their cron times, in the configured timezone, each fire a work item. Off unless `[schedule]
enabled = true`; nothing runs on a schedule before cutover (spec decision 22).

The scheduler only submits. Its Worker (`ScheduleWorker`, the one item of kind `schedule`)
submits each fire of each job that is due, and the nightly's next fire ahead of its time, then
waits for the next fire. A fire is due from its time until `CATCH_UP` after it, unless a run of
its kind that serves it started since (`store.runs.last_served`: one the CLI ran that closed
without an error, or one of the image before the Work gate, which counted by starting): a missed
one is submitted late, one missed by longer is skipped. Its item's key is the fire's time, which
holds for good (`store.work.submit`, `lasting`), so a fire is submitted once, however many
processes or restarts look at it.

The nightly's next fire is submitted ahead, its `not_before` the fire's time (docs/plans/
a3-lanes.md, P3), so a due fire is always a row, with no gap before the scheduler publishes it.
A fire's item is a parent run in turns (`jobs.nightly`), holding `nightly` and `digests` from
its first claim to its end (`core.work.DECLARED`). It runs nothing, as its first claim decides
and keeps for its every try, when a run
served the fire meanwhile (`store.runs.served`: one of its kind started after the fire that
closed without an error, a nightly run by hand while the fire waited), or when it came due too
late, past `CATCH_UP` (its `serve` down), or is no fire of the schedule's expression now
(changed since it was submitted ahead): `unserved` says why.

The publication lookup's fire is submitted as it comes due, and its Worker
(`PublicationsWorker`) runs it unless a run served it meanwhile. One cut off (the database
lost, its process or the service stopped) served nothing: the fire runs its job again. An
expression that never fires again, or never fired, is left out; the others go on."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from croniter import CroniterBadDateError, croniter

from litwatch.config import Config
from litwatch.core.work import NIGHTLY, PUBLICATIONS, WorkClass, WorkItem
from litwatch.core.work import SCHEDULE as SCHEDULE_WORK
from litwatch.gates.database import DatabaseGate, LeaseLostError, WriteUnit
from litwatch.gates.work import Later, retryable
from litwatch.jobs import nightly, publications
from litwatch.llm import ModelGate
from litwatch.publications import Dblp, PublicationSource
from litwatch.store import runs, work

log = logging.getLogger(__name__)

CATCH_UP = timedelta(hours=6)
# How long the scheduler waits to look again after submitting the fires failed.
WAIT = timedelta(seconds=30)
# The scheduler's own work item: one, which waits for the next fire.
SCHEDULE = SCHEDULE_WORK.kind


@dataclass(frozen=True)
class Job:
    work: WorkClass  # its fires' class of work, whose kind is the run kind its runs record
    cron: str

    @property
    def kind(self) -> str:
        return self.work.kind


def last_fire(cron: str, now: datetime) -> datetime:
    """The most recent time at or before `now` (an aware time in the configured zone) the
    expression fired. The step past `now` is taken in UTC: wall-clock arithmetic would lose
    which of a fall-back's two hours `now` is in."""
    after = (now.astimezone(UTC) + timedelta(microseconds=1)).astimezone(now.tzinfo)
    return croniter(cron, after).get_prev(datetime)


def next_fire(cron: str, now: datetime) -> datetime:
    """The first time after `now` (an aware time in the configured zone) the expression
    fires, in that zone; a fall-back's repeated hour is stepped through rather than skipped."""
    return croniter(cron, now).get_next(datetime)


def _last(cron: str, now: datetime) -> datetime | None:
    """`last_fire`, None for an expression that never fired (one bound to a later year)."""
    try:
        return last_fire(cron, now)
    except CroniterBadDateError:
        return None


def _next(cron: str, now: datetime) -> datetime | None:
    """`next_fire`, None for an expression that never fires again (one bound to a past year)."""
    try:
        return next_fire(cron, now)
    except CroniterBadDateError:
        return None


def due_fire(cron: str, now: datetime, last_run: datetime | None) -> datetime | None:
    """The latest fire at `now`, if it is due: within `CATCH_UP` of it, and no run of its kind
    that serves it started (`last_run`) since. None when not, or when it never fired."""
    if (fired := _last(cron, now)) is None:
        return None
    if now.astimezone(UTC) - fired.astimezone(UTC) > CATCH_UP:
        return None
    if last_run is not None and last_run.astimezone(UTC) >= fired.astimezone(UTC):
        return None
    return fired


def soonest(crons: list[str], now: datetime) -> datetime | None:
    """The soonest of the expressions' next fires after `now`, in UTC, None when none fires
    again: each converted before they are compared, as two times in the zone compare by their
    wall clocks when a fall-back's `fold` sets them apart."""
    found = [at.astimezone(UTC) for cron in crons if (at := _next(cron, now)) is not None]
    return min(found, default=None)


def jobs(config: Config) -> list[Job]:
    return [
        Job(NIGHTLY, config.schedule.nightly),
        Job(PUBLICATIONS, config.schedule.publications),
    ]


def fire_key(fired: datetime) -> str:
    """A fire's work item key: its time, in UTC. One fire per catch-up, the latest: fires missed
    while nothing looked are not each made up, only the last of them within `CATCH_UP`."""
    return fired.astimezone(UTC).isoformat()


class ScheduleWorker:
    """Submits the fires of `config`'s schedule as they come."""

    def __init__(self, db: DatabaseGate, config: Config) -> None:
        self.db, self.todo = db, jobs(config)
        self.zone = config.schedule.zone

    async def sweep(self) -> None:
        """As `serve` starts: the fires due submitted before any other item can start, so no
        job's chunk goes ahead of a nightly due; then the scheduler's item, for the next fire."""
        after = await self.fires()
        async with self.db.write("schedule: the next fire") as unit:
            await work.submit(unit, SCHEDULE_WORK, SCHEDULE, not_before=after.at)

    async def __call__(self, item: WorkItem) -> Later:
        """Submit the fires due, then wait for the next. One that fails waits `WAIT` and looks
        again rather than ending the item, which would leave the schedule with none."""
        try:
            return await self.fires()
        except Exception as exc:
            if retryable(exc) or isinstance(exc, LeaseLostError):
                raise  # the gate tries the item again
            log.exception("scheduler: submitting the fires failed")
            return Later(datetime.now(UTC) + WAIT, reason="backoff", failed=True)

    async def fires(self) -> Later:
        """Submit each job's fire that is due, and the nightly's next one ahead; returns when
        the next fire is (a day on, when none fires again)."""
        now = datetime.now(self.zone)
        for job in self.todo:
            # Each job in a unit of its own: its runs read, its items submitted, at once.
            async with self.db.write(f"schedule: {job.kind}") as unit:
                last = await runs.last_served(unit, job.kind)
                if (fired := due_fire(job.cron, now, last)) is not None:
                    found = await _submit(unit, job.work, fired)
                    log.info("scheduler: %s of %s submitted (item %s)", job.kind, fired, found.id)
                if job.work == NIGHTLY and (ahead := _next(job.cron, now)) is not None:
                    await _submit(unit, job.work, ahead)
        after = soonest([job.cron for job in self.todo], now)
        return Later(after or datetime.now(UTC) + timedelta(days=1), reason="schedule")


async def _submit(unit: WriteUnit, job: WorkClass, fired: datetime) -> WorkItem:
    """The fire's item, due at its time, its key the fire's for good: a nightly's a parent run in
    turns, holding what the CLI's nightlies hold too (`core.work.DECLARED`)."""
    return await work.submit(
        unit, job, fire_key(fired), not_before=fired, lasting=True, turns=job == NIGHTLY
    )


async def _served(db: DatabaseGate, kind: str, item: WorkItem) -> bool:
    """Whether a run served the fire `item` is (`store.runs.served`)."""
    async with db.read(f"{kind}: served already") as unit:
        return await runs.served(unit, kind, datetime.fromisoformat(item.key))


def unserved(config: Config) -> nightly.Check:
    """Why a nightly fire runs nothing, or None, decided as it is first claimed and kept for its
    every try (`jobs.nightly.NightlyWorker.admitted`): the schedule is off (every `serve`
    runs the fires, so one a killed `serve` left started goes on, and holds what it holds no
    longer than it runs); a run served it meanwhile (under the `nightly` hold, which every
    nightly takes, so a run not closed is a dead one); it came due past `CATCH_UP`; or the
    schedule's expression no longer fires then. One the image before had started
    (`EARLIER_ATTEMPT`) is neither new to catch up nor stopped by the schedule turned off."""

    async def check(unit: WriteUnit, item: WorkItem) -> str | None:
        started = item.scope.get(work.EARLIER_ATTEMPT, False)
        if not config.schedule.enabled and not started:
            return nightly.OFF
        fired = datetime.fromisoformat(item.key)
        if await runs.served(unit, NIGHTLY.kind, fired):
            return "a run served it"
        if datetime.now(UTC) - fired > CATCH_UP and not started:
            return f"due more than {CATCH_UP} ago"
        last = _last(config.schedule.nightly, fired.astimezone(config.schedule.zone))
        if last is None or last.astimezone(UTC) != fired.astimezone(UTC):
            return "no fire of the schedule"
        return None

    return check


def nightly_worker(
    db: DatabaseGate, config: Config, models: ModelGate, *, archived: bool = True
) -> nightly.NightlyWorker:
    """The Worker of the nightly's fires (`jobs.nightly.worker`), through `models`, the
    process's Model gate; `archived`: an archive reads the passes' texts."""
    return nightly.worker(db, config, models, unserved(config), archived=archived)


class PublicationsWorker:
    """Looks up the library's publications on `source` (DBLP), for each fire. It calls no
    model; one item of its kind runs at a time, the CLI's too."""

    def __init__(self, db: DatabaseGate, source: PublicationSource | None = None) -> None:
        self.db = db
        self.source: PublicationSource = source or Dblp()

    async def __call__(self, item: WorkItem) -> None:
        if not await _served(self.db, "publications", item):
            await publications.run(self.db, self.source)
