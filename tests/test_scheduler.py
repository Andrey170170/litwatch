"""The scheduler (docs/plans/a2-work-gate.md, P3; a3-lanes.md, P3): when a fire is due; that
each is submitted once as a work item, within its catch-up window, and never once a run of its
kind served it, the nightly's next one ahead; that a fire no longer due ends unrun; that a
nightly's close that fails still closes its run; and that `serve` runs the fires through its
Work gate and, stopped, leaves a nightly to go on at the next."""

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest
from pydantic import ValidationError

from litwatch.config import Schedule
from litwatch.core.work import NIGHTLY, ItemState, WorkItem
from litwatch.gates import work as work_gate
from litwatch.gates.work import Later, WorkGate
from litwatch.jobs import nightly, scheduler, steps
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import runs, work
from tests import settling
from tests.conftest import TREE, gate_on, paper, started
from tests.scripted import CONFIG, Scripted
from tests.sessions import Session, in_read, in_write
from tests.working import (
    QUIET,
    items_of,
    job_of,
    nightly_run,
    nightly_workers,
    on_tonight,
    served,
    serving,
    stranded,
    until,
)

DAY = datetime(2026, 10, 12, tzinfo=UTC)  # a Monday
ZONE = CONFIG.schedule.zone


def at(hour, minute=0, days=0):
    return DAY + timedelta(days=days, hours=hour, minutes=minute)


def test_a_job_is_due_once_after_its_time_and_not_long_after():
    nightly = "0 6 * * *"
    assert scheduler.due_fire(nightly, at(6, 10), None) == at(6, 0)
    assert scheduler.due_fire(nightly, at(6, 10), last_run=at(6, 0, days=-1)) == at(6, 0)
    ran = at(6) + timedelta(seconds=5)
    assert not scheduler.due_fire(nightly, at(6, 10), last_run=ran)  # ran already
    assert not scheduler.due_fire(nightly, at(6, 10), last_run=at(6))  # ran at its time
    assert not scheduler.due_fire(nightly, at(5, 59), last_run=at(6, 0, days=-1))  # not yet
    assert not scheduler.due_fire(nightly, at(13, 0), last_run=None)  # missed by too long
    weekly = "0 7 * * 1"
    assert scheduler.due_fire(weekly, at(7, 1), last_run=at(7, 0, days=-7)) == at(7, 0)
    assert not scheduler.due_fire(weekly, at(7, 1, days=1), last_run=at(7, 0, days=-7))


def test_the_repeated_hour_of_a_fall_back_is_scheduled_like_any_other():
    denver = ZoneInfo("America/Denver")
    second = datetime(2026, 11, 1, 1, 15, 10, tzinfo=denver, fold=1)  # 01:15 MST, after 01:59 MDT
    assert scheduler.last_fire("* * * * *", second).astimezone(UTC) == datetime(
        2026, 11, 1, 8, 15, tzinfo=UTC
    )
    before_fallback = datetime(2026, 11, 1, 1, 59, tzinfo=denver)  # MDT, an hour earlier
    assert scheduler.due_fire("* * * * *", second, last_run=before_fallback)


def test_the_next_fire_steps_through_a_fall_back_in_the_zone():
    denver = ZoneInfo("America/Denver")
    # 01:45 MDT on the morning the clocks go back: 01:30 comes round again an hour later.
    first = datetime(2026, 11, 1, 1, 45, tzinfo=denver)
    again = scheduler.next_fire("30 1 * * *", first)
    assert again.astimezone(UTC) == datetime(2026, 11, 1, 8, 30, tzinfo=UTC)  # 01:30 MST
    assert again.fold == 1 and again.tzinfo is denver
    # After the repeated half hour, the next one is the day after.
    later = scheduler.next_fire("30 1 * * *", again)
    assert later.astimezone(UTC) == datetime(2026, 11, 2, 8, 30, tzinfo=UTC)
    # Exactly on a fire the next one is the one after; a weekly fires on its day.
    assert scheduler.next_fire("0 6 * * *", at(6, 0)) == at(6, 0, days=1)
    assert scheduler.next_fire("0 7 * * 1", at(7, 1)) == at(7, 0, days=7)
    # Within a second, the next second: `now` is taken as it is, not rounded.
    every_second = at(8).replace(microsecond=999999)
    assert scheduler.next_fire("* * * * * *", every_second) == at(8) + timedelta(seconds=1)


def test_the_soonest_fire_of_two_is_compared_in_utc_through_a_fall_back():
    """01:30 MDT on the morning the clocks go back: 01:45 MDT comes before 01:15 MST, which
    reads earlier on the wall clock."""
    now = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/Denver"))
    soonest = scheduler.soonest(["15 1 * * *", "45 1 * * *"], now)
    assert soonest == datetime(2026, 11, 1, 7, 45, tzinfo=UTC)


def test_a_bad_cron_expression_is_refused_at_load():
    for job in ("nightly", "publications"):
        with pytest.raises(ValidationError, match="not a cron expression"):
            Schedule(**{job: "every night"})
    with pytest.raises(ValidationError, match="not a time zone"):
        Schedule(timezone="Mars/Olympus_Mons")


# -- fires as work items ---------------------------------------------------------------------


def daily(ago: timedelta) -> str:
    """A daily cron expression that last fired `ago` before now, in the configured zone."""
    fired = datetime.now(ZONE) - ago
    return f"{fired.minute} {fired.hour} * * *"


def schedule(nightly: str, publications: str = QUIET.publications):
    return CONFIG.model_copy(
        update={"schedule": Schedule(enabled=True, nightly=nightly, publications=publications)}
    )


ITEM = WorkItem(  # the scheduler's own item, which it does not read
    id=0, kind=scheduler.SCHEDULE, key=scheduler.SCHEDULE, admission=scheduler.SCHEDULE,
    state=ItemState.RUNNING, not_before=DAY, attempts=1,
)  # fmt: skip


def quiet_night(monkeypatch, *, digests: bool = False) -> None:
    """Each nightly runs on what the test seeded: no fetch, and no digests unless `digests`."""
    inputs = nightly._inputs

    async def given(turn, config, models, archived=True):
        given = await inputs(turn, config, models, archived)
        return {**given, "fetch": False, "digests": digests}

    monkeypatch.setattr(nightly, "_inputs", given)


async def fire(db, fired: datetime) -> WorkItem:
    """The fire's item, as the scheduler submits it: a parent in turns, holding what its
    class declares (`nightly`, `digests`)."""
    async with db.write("a fire's item") as unit:
        return await work.submit(unit, NIGHTLY, scheduler.fire_key(fired), lasting=True, turns=True)


async def of_kind(conn: Session, kind: str) -> list[dict]:
    """The work items of `kind`, oldest first."""
    query = "SELECT * FROM work_items WHERE kind = %s ORDER BY id"
    return await (await conn.execute(query, (kind,))).fetchall()


def item_ended(conn: Session, kind: str, key: str):
    async def check() -> bool:
        found = await items_of(conn, kind, key)
        return bool(found) and found[0]["state"] == "ended"

    return check


async def test_a_fire_is_submitted_once_within_its_catch_up_window_and_never_after(
    conn: Session, db
):
    """The nightly fired two minutes ago: its item is submitted, keyed by the fire, and looking
    again (another process, a restart) finds it, even once it has ended. The lookup fired seven
    hours ago, past `CATCH_UP`: skipped. The scheduler then waits for the next fire."""
    config = schedule(daily(timedelta(minutes=2)), daily(timedelta(hours=7)))
    fired = scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE))
    waits = await scheduler.ScheduleWorker(db, config)(ITEM)
    assert isinstance(waits, Later)
    tomorrow = [scheduler.next_fire(j.cron, datetime.now(ZONE)) for j in scheduler.jobs(config)]
    assert waits.at == min(tomorrow).astimezone(UTC)
    (item,) = await items_of(conn, "nightly", scheduler.fire_key(fired))
    assert (item["state"], item["lasting"], item["not_before"]) == ("pending", True, fired)

    await conn.execute("UPDATE work_items SET state = 'ended', outcome = 'done'")
    async with gate_on(conn) as other:  # another process, or this one restarted
        await scheduler.ScheduleWorker(other, config)(ITEM)
    assert len(await items_of(conn, "nightly", scheduler.fire_key(fired))) == 1
    assert await items_of(conn, "publications", scheduler.fire_key(fired)) == []
    assert not await (
        await conn.execute("SELECT 1 FROM work_items WHERE kind = 'publications'")
    ).fetchall()


async def test_the_next_fire_is_submitted_ahead_due_at_its_time(conn: Session, db):
    """The nightly's next fire is submitted as the scheduler looks, a parent due at its time,
    holding nothing until it is taken."""
    config = schedule(daily(timedelta(hours=-2)))  # two hours from now
    await scheduler.ScheduleWorker(db, config)(ITEM)
    ahead = scheduler.next_fire(config.schedule.nightly, datetime.now(ZONE))
    (item,) = await items_of(conn, "nightly", scheduler.fire_key(ahead))
    assert (item["state"], item["turns"], item["admission"]) == ("pending", True, "nightly")
    assert item["not_before"] == ahead


async def test_a_fire_a_run_served_already_is_neither_submitted_nor_run(conn: Session, db):
    """A nightly started after the fire (by hand, or by the scheduler before the Work gate)
    served it: the scheduler, which reads the runs before the key, submits nothing; and a fire's
    item found served when it runs (its end lost after its run closed, say) runs nothing."""
    config = schedule(daily(timedelta(minutes=2)))
    fired = scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE))
    await in_write(conn, runs.finish, await started(conn, "nightly"))
    await scheduler.ScheduleWorker(db, config)(ITEM)
    assert await items_of(conn, "nightly", scheduler.fire_key(fired)) == []
    item = await fire(db, fired)
    async with serving(WorkGate(db), nightly_workers(db, config, Scripted().gate(config))):
        await until(item_ended(conn, "nightly", item.key), "the fire's item to end")
    (row,) = await items_of(conn, "nightly", item.key)
    assert (row["outcome"], row["run_id"]) == ("done", None)  # it opened no run
    assert len(await (await conn.execute("SELECT 1 FROM runs")).fetchall()) == 1


@pytest.mark.parametrize("ended", ["failed", "still open"])
async def test_a_run_of_this_image_that_has_not_closed_cleanly_leaves_the_fire_due(
    conn: Session, db, ended
):
    """A nightly by hand after the fire, in a command item of this image, failed or not closed
    yet: it serves no fire yet, so the fire is submitted (and, the lookup's too); the fire's
    item finds out under its `nightly` hold what that run did."""
    cron = daily(timedelta(minutes=2))  # once, so both fires are one
    config = schedule(cron, cron)
    fired = scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE))
    for kind in ("nightly", "publications"):
        run = await started(conn, kind, alive=True)
        if ended == "failed":
            await in_write(conn, runs.finish, run, error="RuntimeError: it broke")
    await scheduler.ScheduleWorker(db, config)(ITEM)
    for kind in ("nightly", "publications"):
        (item,) = await items_of(conn, kind, scheduler.fire_key(fired))
        assert item["state"] == "pending"


async def test_a_run_started_before_a_fire_does_not_serve_it(conn: Session, db, monkeypatch):
    """A nightly run by hand before the fire's time: the fire is submitted, and its item runs
    the nightly. Only a run started at or after a fire serves it."""
    await settling.save_tree(conn, TREE)
    quiet_night(monkeypatch)
    config = schedule(daily(timedelta(minutes=2)))
    fired = scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE))
    before = await started(conn, "nightly")
    await conn.execute(
        "UPDATE runs SET started_at = %s, finished_at = %s WHERE id = %s",
        (fired - timedelta(minutes=1), fired - timedelta(seconds=30), before),
    )
    await scheduler.ScheduleWorker(db, config)(ITEM)
    key = scheduler.fire_key(fired)
    async with serving(WorkGate(db), nightly_workers(db, config, Scripted().gate(config))):
        await until(item_ended(conn, "nightly", key), "the fire's item to end")
    (row,) = await items_of(conn, "nightly", key)
    assert row["outcome"] == "done" and row["run_id"] not in (None, before)


@pytest.mark.parametrize("year", ["2025", "2099"])
async def test_an_expression_that_never_fires_again_or_never_fired_leaves_the_others_going(
    conn: Session, db, year
):
    """The nightly bound to a year past (it never fires again) or to come (it never fired): it
    is left out, and `serve`'s startup sweep goes on: the lookup due is submitted, and the
    scheduler's item waits for the lookup's next fire."""
    config = schedule(f"0 9 24 11 * 0 {year}", daily(timedelta(minutes=2)))
    now = datetime.now(ZONE)
    fired = scheduler.last_fire(config.schedule.publications, now)
    await scheduler.ScheduleWorker(db, config).sweep()
    (item,) = await items_of(conn, "publications", scheduler.fire_key(fired))
    assert item["state"] == "pending"
    (own,) = await items_of(conn, scheduler.SCHEDULE, scheduler.SCHEDULE)
    assert own["not_before"] == scheduler.next_fire(config.schedule.publications, now)


async def test_the_scheduler_that_fails_looks_again_rather_than_ends_its_item(db, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no such zone today")

    monkeypatch.setattr(scheduler, "last_fire", broken)
    worker = scheduler.ScheduleWorker(db, schedule(daily(timedelta(minutes=2))))
    waits = await worker(ITEM)
    assert isinstance(waits, Later) and waits.at > datetime.now(UTC)


@pytest.mark.parametrize("why", ["off", "late", "changed"])
async def test_a_fire_no_longer_due_ends_unrun(conn: Session, db, why):
    """A fire's item that its first turn finds the schedule off for (a killed `serve` left it,
    and any `serve` takes it: it does not hold its admission), past `CATCH_UP`, or no longer a
    fire of the schedule's expression, ends opening no run."""
    config = schedule(daily(timedelta(minutes=2)))
    fired = scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE))
    if why == "off":
        config = config.model_copy(update={"schedule": Schedule(enabled=False)})
    elif why == "late":
        fired -= timedelta(days=1)
    else:
        config = schedule(daily(timedelta(minutes=3)))
    item = await fire(db, fired)
    async with serving(WorkGate(db), nightly_workers(db, config, Scripted().gate(config))):
        await until(item_ended(conn, "nightly", item.key), "the fire's item to end")
    (row,) = await items_of(conn, "nightly", item.key)
    assert (row["outcome"], row["run_id"]) == ("done", None)
    assert not await (
        await conn.execute("SELECT 1 FROM work_items WHERE parent_id IS NOT NULL")
    ).fetchall()


LOST = psycopg.OperationalError("the server closed the connection unexpectedly")


OTHER = RuntimeError("the release went wrong")


@pytest.mark.parametrize(
    ("error", "fails"), [(LOST, 1), (OTHER, 1), (OTHER, 2)], ids=["lost", "other", "finish too"]
)
async def test_a_nightly_whose_close_fails_still_closes_its_run_and_releases_tonight(
    conn: Session, db, monkeypatch, error, fails
):
    """The nightly's last turn fails to close its run and release tonight's jobs (one unit with
    its end). The database lost, the gate tries the turn again, which closes the run once,
    without an error; any other error fails the parent, and its run closes with that error
    (its `finish`). A `finish` that fails too leaves the parent open, tried again: its turn,
    replayed, closes the run without an error. Each way the job held back for tonight goes in
    the queue."""
    monkeypatch.setattr(work_gate, "RETRY_FIRST", timedelta(milliseconds=50))
    await settling.save_tree(conn, TREE)
    job = await in_write(
        conn, jobs_store.create, "process", {"papers": ["2610.00001"]}, 1, "offered"
    )
    await on_tonight(conn, job)
    real, lost = jobs_store.release, []

    async def drops(unit):
        if len(lost) < fails:
            lost.append(True)
            raise error
        await real(unit)

    monkeypatch.setattr(jobs_store, "release", drops)
    models = Scripted().gate(CONFIG)
    run_id = await nightly_run(
        db, CONFIG, models=models, fetch=False, with_digests=False, night=None
    )
    (item,) = await of_kind(conn, "command:nightly")
    run = await in_read(conn, runs.get, run_id)
    assert lost and run is not None and run["finished_at"] is not None
    if error is LOST or fails == 2:
        assert (item["outcome"], run["error"]) == ("done", None)
    else:
        assert item["outcome"] == "failed"
        assert run["error"] == "nightly failed: RuntimeError: the release went wrong"
    assert job in await in_read(conn, jobs_store.open_ids) and await stranded(conn) == []


async def test_a_digests_step_that_loses_a_conflict_is_tried_again(conn: Session, db, monkeypatch):
    """A digest's write loses a serialization conflict inside the topics' task group: the group
    is made of retryable errors alone, so the gate tries the digests step again, which writes;
    the nightly ends done, its run closed once without an error."""
    from litwatch import digests  # noqa: PLC0415

    monkeypatch.setattr(work_gate, "RETRY_FIRST", timedelta(milliseconds=50))
    await settling.save_tree(conn, TREE)
    tries = []

    async def write(*_, **__) -> None:
        tries.append(1)
        if len(tries) == 1:
            raise psycopg.errors.SerializationFailure("could not serialize access")

    async def released(unit, today) -> bool:
        return True  # the day's listing is out: each daily digest is written

    monkeypatch.setattr(digests, "write", write)
    monkeypatch.setattr(digests.store_, "released", released)
    models = Scripted().gate(CONFIG)
    run_id = await nightly_run(db, CONFIG, models=models, fetch=False, night=None)
    (step,) = await of_kind(conn, "nightly:digests")
    assert len(tries) >= 2 and (step["outcome"], step["attempts"]) == ("done", 2)
    run = await in_read(conn, runs.get, run_id)
    assert run is not None and run["finished_at"] is not None and run["error"] is None


# -- through `serve` -------------------------------------------------------------------------


async def test_serve_runs_the_due_nightly_and_a_process_job_beside_it(
    conn: Session, db, monkeypatch
):
    """`serve`'s lifespan sweeps the schedule, which submits the fire due before the gate
    starts; the fire runs the nightly in turns, its steps items of their own, and the Process
    job queued before runs in the owner lane beside it (A3's P3), each with its run."""
    await settling.save_tree(conn, TREE)
    a = paper("2610.00001", title="Probes for hidden steps", abstract="Linear probes.")
    await in_write(conn, papers_store.upsert, [a])
    models = Scripted()
    quiet_night(monkeypatch)
    config = schedule(daily(timedelta(minutes=2)))
    job = await in_write(conn, jobs_store.create, "process", {"papers": [a.id]}, 1, "queued")
    fired = scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE))

    async def done() -> bool:
        night = await items_of(conn, "nightly", scheduler.fire_key(fired))
        ended = bool(night) and night[0]["state"] == "ended"
        return ended and (await job_of(conn, job))["state"] == "done"

    async with served(db, config, models=models.gate(config)):
        await until(done, "the nightly to end and the job to be done")
    found = await (
        await conn.execute("SELECT * FROM runs WHERE kind IN ('nightly', 'job') ORDER BY id")
    ).fetchall()
    night, chunk = (next(r for r in found if r["kind"] == kind) for kind in ("nightly", "job"))
    (item,) = await items_of(conn, "nightly", scheduler.fire_key(fired))
    assert (item["outcome"], night["work_id"], night["error"]) == ("done", item["id"], None)
    steps_ = await (
        await conn.execute(
            "SELECT kind, outcome FROM work_items WHERE parent_id = %s", (item["id"],)
        )
    ).fetchall()
    assert {s["kind"] for s in steps_} == {"nightly:" + s for s in nightly.STEPS} - {
        "nightly:intake", "nightly:digests"
    }  # fmt: skip
    assert all(s["outcome"] == "done" for s in steps_)
    chunks = await items_of(conn, jobs_store.WORK, str(job))
    assert chunks and all(c["outcome"] == "done" for c in chunks)
    assert {c["run_id"] for c in chunks} == {chunk["id"]}
    (schedule_item,) = await items_of(conn, scheduler.SCHEDULE, scheduler.SCHEDULE)
    assert schedule_item["state"] == "pending" and schedule_item["not_before"] > datetime.now(UTC)


async def test_serve_runs_a_fire_that_comes_while_it_runs(conn: Session, db, monkeypatch):
    """No fire is due as `serve` starts; the nightly's comes three seconds later, while the app
    runs: submitted ahead, its item waits for its time, then the gate runs the nightly. The
    scheduler's clock is held an hour back until `serve` has started, so however slow its
    start, its sweep finds the fire still to come."""
    await settling.save_tree(conn, TREE)
    quiet_night(monkeypatch)

    class Clock(datetime):
        behind = timedelta(hours=1)

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - cls.behind

    monkeypatch.setattr(scheduler, "datetime", Clock)
    soon = datetime.now(ZONE) + timedelta(seconds=3)
    config = schedule(f"{soon.minute} {soon.hour} * * * {soon.second}")  # seconds last
    fired = scheduler.fire_key(soon.replace(microsecond=0))

    async with served(db, config, models=Scripted().gate(config)):
        (ahead,) = await items_of(conn, "nightly", fired)
        assert (ahead["state"], ahead["attempts"]) == ("pending", 0)  # not yet due
        Clock.behind = timedelta(0)
        await until(item_ended(conn, "nightly", fired), "the fire's item to end")
    (item,) = await items_of(conn, "nightly", fired)
    (night,) = await (await conn.execute("SELECT * FROM runs WHERE kind = 'nightly'")).fetchall()
    assert item["outcome"] == "done" and night["work_id"] == item["id"]
    assert night["started_at"] >= soon.replace(microsecond=0) and night["error"] is None
    assert night["finished_at"] is not None


@pytest.mark.parametrize("then", ["on", "off"])
async def test_serve_stopping_mid_nightly_leaves_it_to_go_on_at_the_next_serve(
    conn: Session, db, monkeypatch, then
):
    """`serve` stops in the middle of a real (scripted) nightly's classify step: the step is
    given back, and the nightly waits between its turns, its run open (the parent's, across
    restarts). The next `serve`, the schedule turned off meanwhile too, goes on from the
    classify step, without redoing the steps that ended: one run, closed once without an
    error, and the `nightly` admission not left held."""
    await settling.save_tree(conn, TREE)
    a = paper("2610.00001", title="Probes for hidden steps", abstract="Linear probes.")
    await in_write(conn, papers_store.upsert, [a])
    models = Scripted()
    quiet_night(monkeypatch)
    classify, in_steps = steps.classify, asyncio.Event()

    async def held(*args, **kwargs):
        in_steps.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(steps, "classify", held)
    config = schedule(daily(timedelta(minutes=2)))
    key = scheduler.fire_key(scheduler.last_fire(config.schedule.nightly, datetime.now(ZONE)))
    async with served(db, config, models=models.gate(config)):
        await asyncio.wait_for(in_steps.wait(), 10)
    (night,) = await (await conn.execute("SELECT * FROM runs WHERE kind = 'nightly'")).fetchall()
    (item,) = await items_of(conn, "nightly", key)
    (step,) = await of_kind(conn, "nightly:classify")
    assert (night["finished_at"], item["state"], step["state"]) == (None, "pending", "pending")

    monkeypatch.setattr(steps, "classify", classify)
    if then == "off":
        config = config.model_copy(
            update={"schedule": config.schedule.model_copy(update={"enabled": False})}
        )
    async with served(db, config, models=models.gate(config)):
        await until(item_ended(conn, "nightly", key), "the nightly to end")
    (again,) = await (await conn.execute("SELECT * FROM runs WHERE kind = 'nightly'")).fetchall()
    assert again["id"] == night["id"] and again["error"] is None and again["finished_at"]
    (step,) = await of_kind(conn, "nightly:classify")
    assert (step["outcome"], step["attempts"]) == ("done", 2)
    assert Counter(t for s, t in models.asked if s == "classify") == {a.title: 1}
