"""The nightly as an Orchestrator of steps, and the lanes around it (docs/plans/a3-lanes.md, P3;
V3 and V4): one nightly at a time; the night's passes (D2), claimed by its dispatch alone,
stamped with its account at the claim, and its digests' wait reading the queue live, woken by
every change that can empty it; one record per paper when a Process job and the nightly race;
jobs and Deep passes routed to their lanes; the holds that keep digest writers and intake
commands out of a started night, and background work running in it. On real Postgres; models
scripted (`tests.scripted`)."""

import asyncio
import contextlib
import contextvars
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, LiteralString, cast

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from litwatch import fulltext
from litwatch.config import Config
from litwatch.core import FAILED_RUNS, Cause, Fit, Verdict
from litwatch.core.fulltext import LEASE, TEXT_PRIORITY, TEXT_REQUEST_PRIORITY, TEXT_WAVE, PassKind
from litwatch.core.work import (
    DEEP_BACKGROUND,
    DEEP_REQUEST,
    NIGHTLY,
    NIGHTLY_COMMAND,
    TEXT_AUTOMATIC,
    Level,
    Outcome,
    WorkClass,
    WorkItem,
    command,
)
from litwatch.core.work import step as night_step
from litwatch.feedback import word
from litwatch.fulltext import worker as worker_module
from litwatch.fulltext.worker import TextPassWorker
from litwatch.gates.context import Work, working
from litwatch.gates.database import DatabaseGate, Query, ReadUnit, WriteUnit
from litwatch.gates.work import WorkGate
from litwatch.jobs import commands, nightly, scheduler, steps, worker
from litwatch.jobs.context import model_run
from litwatch.jobs.orchestrator import Turn, Wait
from litwatch.llm import ModelGate
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import runs, verdicts
from litwatch.store import work as queue
from litwatch.store.calls import tally
from tests import briefs, settling
from tests.conftest import TREE, paper
from tests.fakes import ScriptedProvider
from tests.fakes_http import FakeArchive
from tests.scripted import CLASSIFY, CONFIG, Scripted
from tests.sessions import Session, in_write
from tests.working import (
    QUIET,
    ended,
    nightly_run,
    nightly_workers,
    served,
    serving,
    step,
    take,
    until,
)

A = paper("2610.00001", title="Probes for hidden steps", abstract="Linear probes on activations.")
B = paper("2610.00077", title="Steering a reasoning trace", abstract="We steer traces.")


async def submit(db: DatabaseGate, work: WorkClass, key: str, **kwargs: Any) -> WorkItem:
    async with db.write("submit") as unit:
        return await queue.submit(unit, work, key, **kwargs)


async def rows(conn: Session, query: LiteralString, *params: Any) -> list[dict[str, Any]]:
    return await (await conn.execute(query, params)).fetchall()


# -- V3: one nightly at a time ---------------------------------------------------------------------


@pytest.mark.parametrize("second", ["the fire", "the CLI's"])
async def test_a_second_nightly_does_not_start_while_the_first_waits_between_turns(
    conn: Session, db, second
):
    """The CLI's nightly took a turn and waits for its steps: a fire due meanwhile, or another
    CLI nightly, waits on the first's `nightly` hold until the first ends. Each is submitted as
    its submitter does: the CLI's as `jobs.commands` says, a fire by the scheduler."""

    async def the_clis(key: str) -> WorkItem:
        cli = "nightly" in commands.TURNS
        return await submit(db, command("nightly"), key, turns=cli)

    first = await the_clis("first")
    await conn.execute(  # its first turn ran; it waits for a step
        "UPDATE work_items SET attempts = 1, not_before = now() + interval '1 hour' WHERE id = %s",
        (first.id,),
    )
    if second == "the fire":
        kind = NIGHTLY.kind
        async with db.write("test: the fire") as unit:
            other = await scheduler._submit(unit, NIGHTLY, datetime.now(UTC))
    else:
        kind, other = NIGHTLY_COMMAND.kind, await the_clis("second")
    gate = WorkGate(db)
    assert await take(gate, [kind]) is None
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (first.id,)
    )
    taken = await take(gate, [kind])
    assert taken is not None and taken.id == other.id


async def test_serve_makes_an_earlier_images_open_nightlies_parents_before_any_is_taken(
    conn: Session, db
):
    """A fire and a CLI nightly the image before P3 left open (`turns` false, the CLI's in the
    owner's lane under its own kind): as `serve` starts, each becomes a parent in the nightly lane
    holding `nightly` and `digests`, as its class declares, the one never taken with no attempt
    counted."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, lane, lasting, not_before) VALUES "
        "('nightly', '2026-12-05T08:00:00+00:00', 'nightly', 'nightly', true, "
        "now() + interval '1 hour')"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, lane, attempts, not_before) VALUES "
        "('command:nightly', 'k', 'command:nightly', 'owner', 1, now() + interval '1 hour')"
    )
    async with served(db, Config(), models=Scripted().gate(CONFIG)):
        found = await rows(
            conn, "SELECT kind, turns, admission, lane, attempts FROM work_items "
            "WHERE kind IN ('nightly', 'command:nightly') ORDER BY id",
        )  # fmt: skip
        held = await rows(
            conn, "SELECT w.kind, array_agg(h.resource ORDER BY h.resource) AS held "
            "FROM work_items w JOIN work_holds h ON h.item_id = w.id "
            "WHERE w.kind IN ('nightly', 'command:nightly') AND h.exclusive "
            "GROUP BY w.id, w.kind ORDER BY w.id",
        )  # fmt: skip
    assert [tuple(r.values()) for r in found] == [
        ("nightly", True, "nightly", "nightly", 0),
        ("command:nightly", True, "nightly", "nightly", 0),
    ]
    assert [tuple(r.values()) for r in held] == [
        ("nightly", ["digests", "nightly"]), ("command:nightly", ["digests", "nightly"])
    ]  # fmt: skip


async def test_serve_starts_afresh_two_nightlies_a_hard_stop_left_claimed(conn: Session, db):
    """A fire and a CLI nightly, each claimed under its own admission by the image before P3
    when `serve` was hard-stopped: made parents, both would hold `nightly` at once. Each goes
    back to pending, unclaimed, with no turn run nor run of its own, before it takes the shared
    admission (review round 1, item 3)."""
    for kind in ("nightly", "command:nightly"):
        await conn.execute(
            "INSERT INTO work_items (kind, key, admission, lane, state, attempts, lease_token, "
            "lease_until, not_before) VALUES (%s, 'k', %s, 'owner', 'running', 1, "
            "gen_random_uuid(), now() - interval '1 minute', now() - interval '1 hour')",
            (kind, kind),
        )
    async with db.write("test: serve starts") as unit:
        assert await queue.earlier_nightlies(unit) == 2
    found = await rows(
        conn, "SELECT state, attempts, admission, lease_token, run_id FROM work_items ORDER BY id"
    )
    assert [tuple(r.values()) for r in found] == [("pending", 0, "nightly", None, None)] * 2


async def test_serve_gives_open_rows_the_level_of_their_kind_and_priority(conn: Session, db):
    """Rows the image before declared work left (a re-run's chunk with no class) and a Deep
    pass that image made the owner's (its priority raised, its class kept): as `serve` starts,
    each stands at the level of its kind and priority (`core.work.level_of`), the re-run's
    chunk in the background's, the owner's Deep pass in the owner's, a fire in the nightly's."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, lane, priority, work_class, level) VALUES "
        "('job', '1', 'job', 'owner', 1, NULL, 0), "
        "('deep', '2', 'deep', 'passes', 0, 'deep/automatic', 1), "
        "('nightly', 'a fire', 'nightly', 'nightly', 0, NULL, 0)"
    )
    async with db.write("test: as serve starts") as unit:
        await queue.relevel(unit)
    found = await rows(conn, "SELECT kind, level FROM work_items ORDER BY id")
    assert [(r["kind"], r["level"]) for r in found] == [
        ("job", Level.BACKGROUND), ("deep", Level.OWNER), ("nightly", Level.NIGHTLY)
    ]  # fmt: skip


async def test_with_the_schedule_off_serve_ends_an_unstarted_fire_and_keeps_a_started_one(
    conn: Session, db
):
    """The schedule turned off with two fires left: one due and never taken, one started and
    waiting between its turns. As `serve` starts, the first ends unrun and frees its key: the
    schedule on again submits that fire afresh. The started one goes on until it ends."""
    for key, attempts in (("unstarted", 0), ("started", 1)):
        await submit(db, NIGHTLY, key, turns=True, lasting=True)
        await conn.execute(
            "UPDATE work_items SET attempts = %s, not_before = CASE WHEN %s = 0 THEN now() "
            "ELSE now() + interval '1 hour' END WHERE key = %s",
            (attempts, attempts, key),
        )
    async with served(db, Config(), models=Scripted().gate(CONFIG)):
        found = await rows(conn, "SELECT id, key, state, result FROM work_items ORDER BY id")
    assert [(r["key"], r["state"]) for r in found[:2]] == [
        (f"unstarted (not run {found[0]['id']})", "ended"), ("started", "pending")
    ]  # fmt: skip
    assert found[0]["result"] == [{"say": "not run: the schedule is off"}]
    again = await submit(db, NIGHTLY, "unstarted", turns=True, lasting=True)
    assert again.id != found[0]["id"] and again.state == "pending"


async def test_a_nightly_with_no_archive_releases_its_digest_wait_empty_before_the_digests(
    conn: Session, db
):
    """No archive reads the passes' texts: the digests wait for none, their wait recorded
    released by its children with none, before the digests start."""
    await settling.save_tree(conn, TREE)
    models = Scripted().gate(CONFIG)
    await nightly_run(db, CONFIG, models=models, fetch=False, night=None)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    assert (wait["children"], wait["released"]) == ([], "children")
    (digests,) = await rows(conn, "SELECT outcome FROM work_items WHERE kind = 'nightly:digests'")
    assert digests["outcome"] == "done"


# -- V3: the night, its steps and its passes (D2) --------------------------------------------------


def quiet(monkeypatch, conn: Session) -> None:
    """P on the Focus topic, classified and analysed (`tests.briefs`), graded central by the
    night's grade step, which so queues its Brief there: a pass queued during grading."""
    real = steps.grade

    async def grading(*args, **kwargs):
        done = await real(*args, **kwargs)
        await briefs.graded(conn, "central")
        return done

    monkeypatch.setattr(steps, "grade", grading)


async def focus_paper(conn: Session) -> None:
    """The full-text tests' paper (`tests.briefs`), stored and classified in the Focus area."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [briefs.P])
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model) VALUES (%s, 1, 'x', 'interpretability', 'm')",
        (briefs.P.id,),
    )


async def seeded(conn: Session) -> None:
    """P classified and analysed, its grading done (no model grades it), in a night begun an
    hour ago whose first run started half an hour ago: what the steps queue now, the digests
    wait for."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await conn.execute(
        "INSERT INTO runs (kind, started_at, finished_at) "
        "VALUES ('nightly', now() - interval '30 minutes', now() - interval '29 minutes')"
    )
    await conn.execute("UPDATE papers SET dismissed_at = now() WHERE id <> %s", (briefs.P.id,))


def night() -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    return now - timedelta(hours=1), now + timedelta(hours=1)


def steps_only(db, config: Config, models: ModelGate) -> dict:
    """The nightly's parents and steps, no text passes' Worker: the night's tries wait for
    one a test serves."""
    return {
        NIGHTLY_COMMAND.kind: nightly.worker(db, config, models),
        **nightly.step_workers(db, config, models, archived=True),
    }


# -- V3: the night's passes (D2): dispatch, the stamp at claim, the live wait ----------------------


OPEN = {"open": True, "first": True, "claimed": 0, "worked": 0, "retried": 0}


async def open_night(
    conn: Session,
    db,
    *,
    limit: int | None = None,
    batch_until: datetime | None = None,
    dispatch: dict[str, Any] | None = None,
    cutoff: timedelta = timedelta(hours=1),
) -> tuple[WorkItem, int]:
    """A fire taken, its run open, between its steps: its night begun an hour ago, its cutoff
    `cutoff` from now, and its dispatch as `dispatch` says (`store.fulltext.open_dispatch`),
    none before its passes step. The fire, and its run."""
    parent = await submit(db, NIGHTLY, "a fire", turns=True, lasting=True)
    async with db.write("test: the night's run") as unit:
        run_id = await runs.start(unit, "nightly")
    inputs = {
        "first": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "limit": limit,
        "batch_until": None if batch_until is None else batch_until.isoformat(),
    }
    scope: dict[str, Any] = {"inputs": inputs, "cutoff": (datetime.now(UTC) + cutoff).isoformat()}
    if dispatch is not None:
        scope["dispatch"] = dispatch
    await conn.execute(
        "UPDATE work_items SET attempts = 1, run_id = %s, scope = %s, "
        "not_before = now() + interval '1 hour' WHERE id = %s",
        (run_id, Jsonb(scope), parent.id),
    )
    return parent, run_id


async def queued_brief(conn: Session) -> int:
    """P's automatic Brief queued (graded central on the Focus topic), its item pending: its
    pass."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    return await pass_id(conn)


async def pass_id(conn: Session, paper_id: str = briefs.P.id) -> int:
    (found,) = await rows(
        conn, "SELECT id FROM fulltext_passes WHERE kind <> 'deep' AND paper_id = %s", paper_id
    )
    return found["id"]


async def central(conn: Session, p: Any) -> int:
    """`p` stored, classified in the Focus area, analysed and graded central on the Focus
    topic, which queues its automatic Brief: its pass."""
    await in_write(conn, papers_store.upsert, [p])
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model) VALUES (%s, 1, 'x', 'interpretability', 'm')",
        (p.id,),
    )
    await briefs.analysed(conn, "solid", p.id)
    await in_write(conn, verdicts.add, Verdict(
        paper_id=p.id, topic=briefs.FAITH.slug, topic_version="v", fit=Fit.CENTRAL, reason="r",
        opinions={},
    ))  # fmt: skip
    await settling.settle(conn, p.id, cause=Cause.VERDICT)
    return await pass_id(conn, p.id)


async def dispatch_of(conn: Session, parent: WorkItem) -> dict[str, Any]:
    (row,) = await rows(conn, "SELECT scope FROM work_items WHERE id = %s", parent.id)
    return row["scope"]["dispatch"]


async def decided(db, pass_: int, **kwargs: Any) -> fulltext_store.Decision:
    async with db.write("test: an item decides") as unit:
        return await fulltext_store.decide(unit, pass_, LEASE, **kwargs)


async def opened(db, parent: WorkItem, *, dispatch: bool = True) -> int:
    async with db.write("test: the passes step", taxonomy="shared") as unit:
        return await fulltext_store.open_dispatch(
            unit, parent.id, runs=FAILED_RUNS, dispatch=dispatch
        )


async def back(db, item: WorkItem) -> None:
    """The taken item put back to pending, due now: its Worker gone before it claimed."""
    async with db.write("test: back to pending") as unit:
        assert await queue.again(unit, item, after=timedelta(0))


async def pending(conn: Session) -> None:
    """The text passes' items pending, due now."""
    await conn.execute(
        "UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL, "
        "not_before = now() WHERE kind = 'fulltext'"
    )


async def reservation(conn: Session, pass_: int) -> tuple[bool, int | None]:
    (found,) = await rows(
        conn, "SELECT reserved, night_id FROM fulltext_passes WHERE id = %s", pass_
    )
    return found["reserved"], found["night_id"]


async def test_a_pass_is_reserved_by_the_nights_open_dispatch_alone_and_claimed_so(
    conn: Session, db
):
    """While a night has started, P's automatic Brief is not taken until its passes step opens
    the dispatch (the `routed` need); then its take reserves it for the night, counted in the
    first sweep, and its item claims it so, stamped with the night. Past the cutoff no night try
    starts: the claim lost and taken over keeps its stamp, but a fresh try waits until the night
    ends, and is then reserved for no night."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    gate = WorkGate(db)
    assert await take(gate, ["fulltext"]) is None
    await opened(db, parent)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.key == str(pid)
    assert await reservation(conn, pid) == (True, parent.id)
    assert (await dispatch_of(conn, parent))["claimed"] == 1
    claimed = (await decided(db, pid)).claimed
    assert claimed is not None and claimed.night == fulltext_store.Night(parent.id, run_id, None)
    assert await reservation(conn, pid) == (False, parent.id)  # consumed, stamped
    await conn.execute(
        "UPDATE work_items SET scope = scope || %s WHERE id = %s",
        (Jsonb({"cutoff": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}), parent.id),
    )
    await lapsed(conn)
    again = (await decided(db, pid)).claimed
    assert again is not None and again.night is not None and again.night.id == parent.id
    await conn.execute("UPDATE fulltext_passes SET state = 'awaiting_text', lease_until = NULL")
    await pending(conn)
    assert await take(gate, ["fulltext"]) is None
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (parent.id,)
    )
    assert await take(gate, ["fulltext"]) is not None
    assert await reservation(conn, pid) == (False, parent.id)  # no night's: its stamp kept
    fresh = (await decided(db, pid)).claimed
    assert fresh is not None and fresh.night is None


async def test_a_try_is_claimed_as_its_take_decided_whatever_the_night_does_since(
    conn: Session, db
):
    """The take decides once (review round 1 of P3c, items 2, 3, 10): P's item, taken by the
    night's dispatch, claims for the night though the cutoff passed before its Worker decided;
    one taken before the night's first take claims on no night's account though the night
    started meanwhile; and a Worker gone before it claimed has its item take the reservation
    again, spending no second slot of a `--limit`."""
    parent, run_id = await open_night(conn, db, limit=1, dispatch=OPEN)
    pid = await queued_brief(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and await reservation(conn, pid) == (True, parent.id)
    await back(db, taken)  # its Worker gone: the item taken again keeps the reservation
    assert await take(gate, ["fulltext"]) is not None
    assert (await dispatch_of(conn, parent))["claimed"] == 1
    await conn.execute(
        "UPDATE work_items SET scope = scope || %s WHERE id = %s",
        (Jsonb({"cutoff": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}), parent.id),
    )
    claimed = (await decided(db, pid)).claimed
    assert claimed is not None and claimed.night == fulltext_store.Night(parent.id, run_id, None)
    await conn.execute(  # the night ended; its try found no text
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (parent.id,)
    )
    await conn.execute("UPDATE fulltext_passes SET state = 'awaiting_text', lease_until = NULL")
    await pending(conn)
    taken = await take(gate, ["fulltext"])  # before the next night's first take
    assert taken is not None and await reservation(conn, pid) == (False, parent.id)
    later, _ = await open_night(conn, db, dispatch=OPEN)
    claimed = (await decided(db, pid)).claimed
    assert claimed is not None and claimed.night is None


async def test_the_nights_first_take_and_a_passs_take_are_ordered_by_the_claim_lock(
    conn: Session, db
):
    """A pass's take waiting on the claim lock while the night's first take holds it decides
    once that take committed: the night has started and its dispatch is not open, so the pass
    is not taken, nor reserved (review round 1 of P3c, item 2: the decision is ordered against
    the night's first claim)."""
    pid = await queued_brief(conn)
    parent = await submit(db, NIGHTLY, "a fire", turns=True, lasting=True)
    gate = WorkGate(db)
    async with db.write("test: the night's first take") as unit:
        first = await queue.take(unit, [NIGHTLY.kind], LEASE)
        assert first is not None and first.id == parent.id
        # a Worker's take of its own, on a connection of its own
        text = asyncio.create_task(take(gate, ["fulltext"]), context=contextvars.Context())
        await asyncio.sleep(0.3)
        assert not text.done()  # waits on the claim lock
    assert await text is None
    assert await reservation(conn, pid) == (False, None)


async def test_a_nights_limit_is_spent_in_the_bases_order_by_its_takes(conn: Session, db):
    """`--limit 1`: the first sweep's takes reserve one pass, the first in the base's order
    (never tried before the older one), whichever Worker decides first, and none twice (review
    round 1 of P3c, item 3: a second take found the slot free while the first's Worker had not
    claimed). After it, a reservation, a try in flight or one written or failed takes the
    place, one that found no text frees it, and the slot goes in the base's order (least
    recently tried first), not by its item's time."""
    parent, _ = await open_night(conn, db, limit=1, dispatch=OPEN)
    await focus_paper(conn)
    older = await central(conn, B)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'awaiting_text', tried_at = now() - interval '1 hour' "
        "WHERE id = %s",
        (older,),
    )
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    first = await pass_id(conn)
    gate = WorkGate(db)
    one = await take(gate, ["fulltext"])
    assert one is not None and one.key == str(first)  # the base's first wave took P first
    assert await take(gate, ["fulltext"]) is None  # the slot is reserved
    assert (await decided(db, older)).claimed is not None  # a claim of no take's: not the night's
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'awaiting_text', lease_until = NULL, night_id = NULL "
        "WHERE id = %s",
        (older,),
    )
    assert (await decided(db, first)).claimed is not None
    await conn.execute(  # it found no text
        "UPDATE fulltext_passes SET state = 'awaiting_text', lease_until = NULL WHERE id = %s",
        (first,),
    )
    await back(db, one)
    assert await take(gate, ["fulltext"]) is None  # not twice in the first sweep, its one made
    async with db.write("test: the first sweep's tries ended") as unit:
        await fulltext_store.first_swept(unit, parent.id, dispatch=True)
    await conn.execute(  # P's item has waited longer than B's
        "UPDATE work_items SET not_before = CASE WHEN key = %s THEN now() - interval '1 hour' "
        "ELSE now() - interval '1 minute' END WHERE kind = 'fulltext'",
        (str(first),),
    )
    await conn.execute("UPDATE fulltext_passes SET tried_at = now() WHERE id = %s", (first,))
    two = await take(gate, ["fulltext"])
    assert two is not None and two.key == str(older)  # least recently tried first
    assert await take(gate, ["fulltext"]) is None  # one reserved
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'done', reserved = false, lease_until = NULL "
        "WHERE id = %s",
        (older,),
    )
    await conn.execute(
        "UPDATE work_items SET scope = jsonb_set(scope, '{dispatch,worked}', '1') WHERE id = %s",
        (parent.id,),
    )
    assert await take(gate, ["fulltext"]) is None  # one written: the limit is spent


async def test_the_first_sweep_takes_a_pass_awaiting_its_text_at_once(conn: Session, db):
    """P's Brief awaits its text, its item due in 30 seconds: the night's first sweep takes it
    at once, as the base's sweep tried it whatever its retry timer, and its wait sees it due;
    past the first sweep, the timer holds (review round 1 of P3c, item 4)."""
    parent, _ = await open_night(conn, db, dispatch=OPEN)
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'awaiting_text', tried_at = now() - interval '1 hour'"
    )
    await conn.execute(
        "UPDATE work_items SET not_before = now() + interval '30 seconds' WHERE kind = 'fulltext'"
    )
    async with db.read("test: the first sweep") as unit:
        assert not await fulltext_store.night_idle(unit, parent.id)
        seconds = await queue.wait_seconds(unit, ["fulltext"])
        assert seconds is not None and seconds <= 0
    async with db.write("test: past the first sweep") as unit:
        await fulltext_store.first_swept(unit, parent.id, dispatch=True)
    gate = WorkGate(db)
    assert await take(gate, ["fulltext"]) is None
    async with db.write("test: in the first sweep again") as unit:
        await unit.execute(
            "UPDATE work_items SET scope = jsonb_set(scope, '{dispatch,first}', 'true') "
            "WHERE id = %s",
            (parent.id,),
        )
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.key == str(pid)


async def test_a_reruns_brief_left_to_the_regular_queue_is_the_nights_dispatchs(conn: Session, db):
    """A re-run's Brief released to the regular queue (priority 2, `release_job`) while a night
    has started: neither its item nor the inline command takes it before the dispatch opens,
    as the base nightly's queue held it (review round 1 of P3c, item 1)."""
    parent, _ = await open_night(conn, db)
    pid = await queued_brief(conn)
    await conn.execute("DELETE FROM work_items WHERE kind = 'fulltext'")
    await conn.execute(
        "INSERT INTO jobs (kind, scope, state, papers) VALUES ('rerun', '{}', 'running', 1)"
    )
    (job,) = await rows(conn, "SELECT id FROM jobs")
    await conn.execute(
        "UPDATE fulltext_passes SET priority = 2, job_id = %s WHERE id = %s", (job["id"], pid)
    )
    async with db.write("test: the re-run ended", taxonomy="shared") as unit:
        await fulltext_store.release_job(unit, job["id"])
    gate = WorkGate(db)
    assert await take(gate, ["fulltext"]) is None
    async with db.write("test: the inline command") as unit:
        assert await fulltext_store.claim(unit, LEASE, 1) == []
    await opened(db, parent)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and await reservation(conn, pid) == (True, parent.id)


@pytest.mark.parametrize("batching", [False, True])
async def test_the_nights_tries_run_apart_from_the_passes_lane_at_its_waves_width(
    conn: Session, db, batching
):
    """The night's tries take none of the passes lane's room: its ordinary capacity full, the
    night's try is taken. They run `TEXT_WAVE` at once, as the base's waves did, or, the night
    batching, as wide as its batches."""
    until = datetime.now(UTC) + timedelta(hours=1) if batching else None
    parent, _ = await open_night(conn, db, dispatch=OPEN, batch_until=until)
    pid = await queued_brief(conn)
    await conn.execute(  # the passes lane's ordinary room taken
        "INSERT INTO work_items (kind, key, admission, lane, state, lease_token, lease_until) "
        "SELECT 'busy', n::text, 'busy:' || n, 'passes', 'running', gen_random_uuid(), "
        "now() + interval '1 hour' FROM generate_series(1, 4) n"
    )
    others = [
        paper(f"2610.0090{i}", title=f"Other {i}", abstract="Other.") for i in range(TEXT_WAVE)
    ]
    await in_write(conn, papers_store.upsert, others)
    async with db.write("test: the night's tries under way") as unit:
        flying = [
            await fulltext_store.queue(unit, o.id, 1, PassKind.BRIEF, "focus", TEXT_PRIORITY)
            for o in others
        ]
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', night_id = %s, tried_at = now(), "
        "lease_until = now() + interval '30 minutes' WHERE id = ANY(%s)",
        (parent.id, flying),
    )
    await conn.execute(
        "UPDATE work_items SET state = 'running', attempts = 1, lease_token = gen_random_uuid(), "
        "lease_until = now() + interval '30 minutes' WHERE kind = 'fulltext' AND key = ANY(%s)",
        ([str(f) for f in flying],),
    )
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    if batching:
        assert taken is not None and taken.key == str(pid)
        return
    assert taken is None  # `TEXT_WAVE` of the night's under way
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done', ended_at = now(), "
        "lease_token = NULL, lease_until = NULL WHERE kind = 'fulltext' AND key = %s",
        (str(flying[0]),),
    )
    await conn.execute("UPDATE fulltext_passes SET state = 'done' WHERE id = %s", (flying[0],))
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.key == str(pid)


@pytest.mark.parametrize(
    "route",
    ["written", "failed", "given back", "relabelled", "the owner's", "a re-run's", "dropped",
     "deleted", "its paper dismissed", "its paper withdrawn", "its paper revised",
     "its try raised"],
)  # fmt: skip
async def test_each_change_that_can_empty_the_digests_wait_makes_the_night_due(
    conn: Session, db, route
):
    """The digests' wait reads `store.digests.waiting_passes` live, in the nightly's turn. Every
    write that can make it read none, or end a try the wait waits for, makes the waiting nightly
    due as it commits, through the one trigger every such write passes; a write that cannot
    (the pass tried again later) does not."""
    parent, _ = await open_night(conn, db, dispatch=OPEN)
    pid = await queued_brief(conn)
    if route in ("written", "failed", "given back", "its try raised"):
        await conn.execute(
            "UPDATE fulltext_passes SET state = 'running', night_id = %s, "
            "lease_until = now() + interval '30 minutes' WHERE id = %s",
            (parent.id, pid),
        )
        await conn.execute(
            "UPDATE work_items SET state = 'running', attempts = 1, "
            "lease_token = gen_random_uuid(), lease_until = now() + interval '30 minutes' "
            "WHERE kind = 'fulltext'"
        )

    async def due() -> bool:
        (row,) = await rows(
            conn, "SELECT not_before <= now() AS due FROM work_items WHERE id = %s", parent.id
        )
        return row["due"]

    await conn.execute(  # tried again later: not a change that empties the wait
        "UPDATE fulltext_passes SET tried_at = now(), queued_at = queued_at WHERE id = %s", (pid,)
    )
    assert not await due()
    if route == "written":
        await conn.execute("UPDATE fulltext_passes SET state = 'done' WHERE id = %s", (pid,))
    elif route == "failed":
        await conn.execute(
            "UPDATE fulltext_passes SET state = 'failed', failed_runs = 1 WHERE id = %s", (pid,)
        )
    elif route == "given back":
        await conn.execute(
            "UPDATE fulltext_passes SET state = 'awaiting_text' WHERE id = %s", (pid,)
        )
    elif route == "relabelled":
        async with db.write("test: relabelled", taxonomy="shared") as unit:
            await fulltext_store.relabel(unit, pid, PassKind.BRIEF, "revised")
    elif route == "the owner's":
        async with db.write("test: Process") as unit:
            await fulltext_store.owners_first(unit, [briefs.P.id])
    elif route == "a re-run's":
        job = await in_write(
            conn, jobs_store.create, "rerun", {"topic": "agents", "papers": []}, 1, "queued"
        )
        await conn.execute("UPDATE fulltext_passes SET job_id = %s WHERE id = %s", (job, pid))
    elif route == "dropped":
        async with db.write("test: dropped") as unit:
            await fulltext_store.drop(unit, pid)
    elif route == "deleted":
        await conn.execute("DELETE FROM fulltext_passes WHERE id = %s", (pid,))
    elif route in ("its paper dismissed", "its paper withdrawn"):  # dropped, either way
        column = "dismissed_at" if route == "its paper dismissed" else "withdrawn_at"
        await conn.execute(f"UPDATE papers SET {column} = now() WHERE id = %s", (briefs.P.id,))
    elif route == "its paper revised":
        await conn.execute(
            "UPDATE papers SET revision = revision + 1 WHERE id = %s", (briefs.P.id,)
        )
    else:  # its try raised: its pass running still, its item given its next try
        await conn.execute(
            "UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL, "
            "not_before = now() + interval '30 minutes' WHERE kind = 'fulltext'"
        )
    assert await due()


async def test_a_deep_passs_change_does_not_make_the_night_due(conn: Session, db):
    """A Deep pass written, failed or deleted: no wait of the night reads it, so the nightly is
    not made due (review round 1 of P3c, item 12)."""
    parent, _ = await open_night(conn, db, dispatch=OPEN)
    await focus_paper(conn)
    async with db.write("test: a Deep pass") as unit:
        deep = await fulltext_store.queue(unit, briefs.P.id, 1, PassKind.DEEP, "focus", 0)
    await conn.execute("UPDATE work_items SET not_before = now() + interval '1 hour'")
    await conn.execute("UPDATE fulltext_passes SET state = 'failed' WHERE id = %s", (deep,))
    await conn.execute("DELETE FROM fulltext_passes WHERE id = %s", (deep,))
    (row,) = await rows(
        conn, "SELECT not_before <= now() AS due FROM work_items WHERE id = %s", parent.id
    )
    assert not row["due"]


@pytest.mark.parametrize("night_", ["started", "started, the owner's", "none"])
async def test_the_inline_command_claims_an_automatic_pass_only_while_no_night_has_started(
    conn: Session, db, night_
):
    """`litwatch fulltext` claims inline: while a night has started, it leaves P's automatic
    Brief to the night's dispatch (the `routed` need), even with the dispatch open; the
    owner's it claims at once, as it does with no night."""
    if night_ != "none":
        await open_night(conn, db, dispatch=OPEN)
    await queued_brief(conn)
    if night_ == "started, the owner's":
        async with db.write("test: Process") as unit:
            await fulltext_store.owners_first(unit, [briefs.P.id])
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    done = await fulltext.work(
        db, briefs.CONFIG, briefs.archive(fake), models=writer.gate(briefs.CONFIG)
    )
    (found,) = await rows(conn, "SELECT state, night_id FROM fulltext_passes WHERE kind <> 'deep'")
    if night_ == "started":
        assert done == {} and writer.asked == [] and found["state"] != "done"
    else:
        assert done["briefs_written"] == 1 and (found["state"], found["night_id"]) == ("done", None)


async def test_the_passes_step_retries_once_across_replay(conn: Session, db):
    """The passes step tried again after its dispatch opened: the retry sweep is not run twice,
    the count the first recorded is the one kept, added to the night's run once."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'failed', failed_runs = 1 WHERE id = %s", (pid,)
    )
    assert await opened(db, parent) == 1
    await conn.execute("UPDATE fulltext_passes SET state = 'failed' WHERE id = %s", (pid,))
    assert await opened(db, parent) == 1
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert found["state"] == "failed" and run["counts"]["fulltext_retried"] == 1


async def test_the_passes_step_counts_its_retries_once_they_commit(conn: Session, db, monkeypatch):
    """The unit that makes the failed passes ready again does not commit (the connection lost
    as it commits): the run counts no retry, as none was made ([retry-count]), and the step
    tried again makes it."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'failed', failed_runs = 1 WHERE id = %s", (pid,)
    )
    real = db.write

    @contextlib.asynccontextmanager
    async def write(name: str, *args: Any, **kwargs: Any):
        async with real(name, *args, **kwargs) as unit:
            yield unit
            if name == "text passes: retry, then dispatch":
                raise psycopg.OperationalError("the connection dropped as it committed")

    run = cast(Any, SimpleNamespace(run_id=run_id, add=lambda *args: None))
    with monkeypatch.context() as patched:
        patched.setattr(db, "write", write)
        with pytest.raises(psycopg.OperationalError):
            await steps.text_passes(db, CONFIG, run, night=steps.Night(parent.id, archived=True))
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert found["state"] == "failed" and "fulltext_retried" not in (counted["counts"] or {})
    await steps.text_passes(db, CONFIG, run, night=steps.Night(parent.id, archived=True))
    (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert counted["counts"]["fulltext_retried"] == 1


async def test_the_passes_step_takes_back_only_a_dead_runs_long_leases(conn: Session, db):
    """An image before batched the night's passes inline, holding each past its batch deadline:
    the passes step takes those leases back and counts them, as the base's nightly did; one its
    own dispatch claimed wide (a step tried again) it leaves to its try."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', tried_at = now(), "
        "lease_until = now() + interval '5 hours' WHERE id = %s",
        (pid,),
    )
    added: list[tuple[str, int]] = []
    run = cast(Any, SimpleNamespace(run_id=run_id, add=lambda *a: added.append(a)))
    tonight = steps.Night(parent.id, archived=False)
    await steps.text_passes(db, CONFIG, run, night=tonight)
    assert ("fulltext_taken_back", 1) in added
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', night_id = %s, tried_at = now(), "
        "lease_until = now() + interval '5 hours' WHERE id = %s",
        (parent.id, pid),
    )
    added.clear()
    await steps.text_passes(db, CONFIG, run, night=tonight)
    assert ("fulltext_taken_back", 0) in added


async def test_a_legacy_wide_claim_taken_back_is_the_nights_to_claim_afresh(conn: Session, db):
    """An image before's inline batching claim (no night's stamp), its run dead: the passes
    step takes it back to try again, its retry data kept, and the night's dispatch reserves it
    (review round 1 of P3c, item 8); a past night's wide claim keeps its stamp, its lease ended,
    for its item to take over on that night's run."""
    parent, _ = await open_night(conn, db)
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', tried_at = now() - interval '1 hour', "
        "unusable_runs = 1, last_error = 'no usable answer', "
        "lease_until = now() + interval '5 hours' WHERE id = %s",
        (pid,),
    )
    (before,) = await rows(conn, "SELECT tried_at FROM fulltext_passes WHERE id = %s", pid)
    run = cast(Any, SimpleNamespace(run_id=parent.run_id, add=lambda *a: None))
    await steps.text_passes(db, CONFIG, run, night=steps.Night(parent.id, archived=True))
    (found,) = await rows(
        conn, "SELECT state, lease_until, tried_at, unusable_runs, last_error, night_id "
        "FROM fulltext_passes WHERE id = %s", pid,
    )  # fmt: skip
    assert (found["state"], found["lease_until"], found["night_id"]) == ("ready", None, None)
    assert (found["tried_at"], found["unusable_runs"], found["last_error"]) == (
        before["tried_at"], 1, "no usable answer"
    )  # fmt: skip
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None and await reservation(conn, pid) == (True, parent.id)
    claimed = (await decided(db, pid)).claimed
    assert claimed is not None and claimed.night is not None and claimed.night.id == parent.id
    past = await submit(db, NIGHTLY, "a past fire", turns=True, lasting=True)
    await conn.execute(
        "UPDATE fulltext_passes SET night_id = %s, tried_at = now(), "
        "lease_until = now() + interval '5 hours' WHERE id = %s",
        (past.id, pid),
    )
    async with db.write("test: the passes step again", taxonomy="shared") as unit:
        assert await fulltext_store.take_back(unit, LEASE, parent.id) == 1
    (found,) = await rows(
        conn, "SELECT state, lease_until < now() AS lapsed, night_id FROM fulltext_passes "
        "WHERE id = %s", pid,
    )  # fmt: skip
    assert (found["state"], found["lapsed"], found["night_id"]) == ("running", True, past.id)


async def test_the_inline_command_never_takes_a_nights_claim_its_item_takes_over(conn: Session, db):
    """A night's try left running when its process died, the night ended since: `litwatch
    fulltext` leaves it, as a claim taken over keeps its night's stamp and its calls would go on
    another run; its item takes it over on the night's run (review round 1 of P3c, item 7). Nor
    does it take a pass reserved for a night."""
    parent, run_id = await open_night(conn, db, dispatch=OPEN)
    pid = await queued_brief(conn)
    await conn.execute("UPDATE fulltext_passes SET night_id = %s WHERE id = %s", (parent.id, pid))
    await lapsed(conn)
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (parent.id,)
    )
    async with db.write("test: the inline command") as unit:
        assert await fulltext_store.claim(unit, LEASE, 1) == []
    claimed = (await decided(db, pid)).claimed
    assert claimed is not None and claimed.night == fulltext_store.Night(parent.id, run_id, None)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'ready', lease_until = NULL, reserved = true "
        "WHERE id = %s",
        (pid,),
    )
    async with db.write("test: the inline command") as unit:
        assert await fulltext_store.claim(unit, LEASE, 1) == []


# -- V3: a mixed night, against the base's rules ---------------------------------------------------

OLDER = paper("2610.00078", title="Older, awaiting its text", abstract="Old.", version=1)
ALONE = paper("2610.00079", title="Tried alone first", abstract="Alone.", version=1)
OWNERS = paper("2610.00080", title="The owner's own", abstract="Owner.", version=1)


class FirstReadEmpty(FakeArchive):
    """The archive whose first fetch of `hidden`'s text finds none (its job pending), after
    which its text is there too."""

    def __init__(self, hidden: str) -> None:
        super().__init__()
        self.hidden, self.held = hidden, False

    def handle(self, req):
        if req.url.path == "/v1/jobs" and self.hidden.encode() in req.content and not self.held:
            self.held = True
            self.texts[self.hidden] = (1, briefs.BODY)  # there from the next read on
            return httpx.Response(202, json={"id": 99, "status": "pending"})
        return super().handle(req)


@pytest.mark.parametrize("variant", ["digests", "--no-digests", "--limit=1"])
async def test_a_mixed_night_tries_and_bills_its_passes_as_the_base_did(
    conn: Session, db, monkeypatch, variant
):
    """V3's mixed night: an older Brief awaiting its text; an automatic Focus Brief the grade
    step queues; the owner's Run now on another paper, during the night; a standalone try begun
    before the night that failed, which the night's retry sweep makes ready. As the base: the
    night tries the automatic ones on its run (its `--limit` spent on written and failed, the
    first in its order, a try finding no text freeing its place), the retry counted once; the
    owner's runs at once on a run of its own, as the failed try counted on its own; the digests
    wait for the passes queued since the night's first run, the owner's too, until the predicate
    reads none or the cutoff."""
    limited, digests = variant == "--limit=1", variant != "--no-digests"
    await seeded(conn)
    await central(conn, ALONE)
    failing = briefs.archive(FakeArchive(status="failed"))
    tried_alone = await fulltext.work(
        db, briefs.CONFIG, failing, models=briefs.Writer().gate(briefs.CONFIG), limit=1
    )
    assert tried_alone["fulltext_failed"] == 1
    older = await central(conn, OLDER)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'awaiting_text', tried_at = now() - interval '2 hours',"
        " queued_at = now() - interval '3 hours' WHERE id = %s",
        (older,),
    )
    await conn.execute(  # its item submitted by the passes step, as no Worker took it before
        "DELETE FROM work_items WHERE kind = 'fulltext' AND key = %s", (str(older),)
    )
    fake = FirstReadEmpty(briefs.P.id) if limited else FakeArchive()
    fake.texts.update({p.id: (1, briefs.BODY) for p in (OLDER, ALONE, OWNERS)})
    if not limited:
        briefs.ready(fake)
    soon = timedelta(milliseconds=200)
    monkeypatch.setattr(fulltext_store, "TEXT_WAIT", soon)
    monkeypatch.setattr(worker_module, "TEXT_WAIT", soon)
    monkeypatch.setattr(steps, "cutoff", lambda *_: datetime.now(UTC) + timedelta(seconds=4))
    real = steps.grade

    async def grading(*args: Any, **kwargs: Any):
        done = await real(*args, **kwargs)
        await briefs.graded(conn, "central")  # P's automatic Focus Brief
        await central(conn, OWNERS)
        async with db.write("test: Run now") as unit:
            await fulltext_store.owners_first(unit, [OWNERS.id])

        async def written() -> bool:  # at once, while the night runs
            found = await rows(conn, "SELECT 1 FROM fulltext_passes WHERE paper_id = %s "
                               "AND kind <> 'deep' AND state = 'done'", OWNERS.id)  # fmt: skip
            return bool(found)

        await until(written, "the owner's Brief")
        return done

    monkeypatch.setattr(steps, "grade", grading)
    writer = briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    workers = nightly_workers(db, briefs.CONFIG, models, briefs.archive(fake))
    # The automatic passes on the night's account alone, so none left over is claimed afresh
    # once the night ends, before the Workers stop: the night's tallies and stamps are read.
    workers["fulltext"] = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(fake), models, nights_only=True
    )
    run_id = await nightly_run(
        db, briefs.CONFIG, models=models, fetch=False, night=night(), with_digests=digests,
        limit=1 if limited else None, workers=workers,
    )  # fmt: skip
    (counts,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    tally_ = counts["counts"]
    stamped = {
        r["paper_id"]: (r["state"], r["night_id"] is not None)
        for r in await rows(conn, "SELECT paper_id, state, night_id FROM fulltext_passes "
                            "WHERE kind <> 'deep'")
    }  # fmt: skip
    own = [r["counts"] for r in await rows(conn, "SELECT counts FROM runs WHERE kind = 'fulltext' "
                                           "ORDER BY id")]  # fmt: skip
    assert tally_["fulltext_retried"] == 1  # the standalone try's failure, retried once
    assert stamped[OWNERS.id] == ("done", False)  # the owner's, at once, on its own run
    assert [c.get("briefs_written") for c in own] == [1]
    (parent,) = await rows(conn, "SELECT scope FROM work_items WHERE turns")
    if not limited:
        assert tally_["briefs_written"] == 3 and "fulltext_failed" not in tally_
        assert {stamped[p.id] for p in (briefs.P, OLDER, ALONE)} == {("done", True)}
        assert "digest_wait_ended" not in tally_
    else:
        assert parent["scope"]["dispatch"]["claimed"] == 1  # the first sweep's one
        assert tally_.get("briefs_written", 0) + tally_.get("fulltext_failed", 0) == 1
        assert tally_["awaiting_text"] >= 1  # the first read found no text: its place freed
        assert stamped[briefs.P.id][1]  # the base's first wave took P first
        p_waits = stamped[briefs.P.id][0] != "done"
        assert ("digest_wait_ended" in tally_) == p_waits
    waits = {
        r["name"]: r["released"]
        for r in await rows(conn, "SELECT * FROM work_waits")
        if r["name"] in ("tries", "texts", "drain")
    }
    assert waits["tries"] in ("children", "deadline")
    if digests:
        ended_ = "digest_wait_ended" in tally_
        assert waits["texts"] == ("deadline" if ended_ else "children")
        (step_,) = await rows(conn, "SELECT outcome FROM work_items WHERE kind = 'nightly:digests'")
        assert step_["outcome"] == "done"
    else:
        assert "texts" not in waits


@pytest.mark.parametrize("grading", ["done", "failed"])
async def test_a_nights_digest_cutoff_runs_from_its_grade_steps_end(
    conn: Session, db, monkeypatch, grading
):
    """A night that does not batch: its digests' cutoff is `wait_minutes` from the grade step's
    recorded end, a failed step's too, fixed in the parent's scope for its later turns."""
    await seeded(conn)
    if grading == "failed":

        async def broken(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("grading broke")

        monkeypatch.setattr(steps, "grade", broken)
    config = briefs.CONFIG.model_copy(update={"digests": Config().digests.model_copy(
        update={"wait_minutes": 7})})  # fmt: skip
    models = briefs.Writer().gate(config)
    await nightly_run(
        db, config, models=models, fetch=False, night=night(),
        workers=steps_only(db, config, models),
    )  # fmt: skip
    (parent,) = await rows(conn, "SELECT scope FROM work_items WHERE turns")
    (graded,) = await rows(
        conn, "SELECT outcome, ended_at FROM work_items WHERE kind = %s", night_step("grade").kind
    )
    assert graded["outcome"] == grading
    cutoff = datetime.fromisoformat(parent["scope"]["cutoff"])
    assert cutoff == graded["ended_at"] + timedelta(minutes=7)


# -- The CLI's nightly cancelled -----------------------------------------------------------------


@pytest.mark.parametrize("when", ["in a step", "between turns"])
async def test_the_clis_nightly_cancelled_ends_with_its_run_closed(conn: Session, db, when):
    """Ctrl-C's cancel reaches the CLI's nightly while its classify step runs, or while it
    waits between turns with the step not yet taken: the step stops, or ends unstarted, and
    only then does the parent's turn close its run with the cancel as its error and end it
    failed, no later step submitted."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [A])
    started = asyncio.Event()

    async def held(*_, **__) -> None:
        started.set()
        try:
            await asyncio.Event().wait()  # never set: stopped by the cancel
        finally:
            await asyncio.sleep(0.3)  # stopping takes a while: its cleanup, its run's close

    models = Scripted().gate(CONFIG)
    workers = steps_only(db, CONFIG, models)
    if when == "between turns":
        del workers[night_step("classify").kind]  # no Worker takes it: the nightly waits for it
    parent = await submit(
        db, NIGHTLY_COMMAND, "the night", turns=True,
        scope=nightly.scope(fetch=False, digests=False),
    )  # fmt: skip

    async def classify_open() -> bool:
        found = await rows(conn, "SELECT 1 FROM work_items WHERE kind = 'nightly:classify'")
        return bool(found) and (started.is_set() or when == "between turns")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(steps, "classify", held)
        async with serving(WorkGate(db), workers):
            await until(classify_open, "the classify step")
            async with db.write("test: Ctrl-C, cancelled") as unit:
                await queue.cancel(unit, parent.id)
            await until(ended(db, parent.id), "the nightly to end")
    (item,) = await rows(conn, "SELECT * FROM work_items WHERE id = %s", parent.id)
    assert (item["outcome"], item["error"]) == ("failed", queue.CANCELLED)
    (run,) = await rows(conn, "SELECT * FROM runs WHERE kind = 'nightly'")
    assert run["finished_at"] is not None and run["error"] == queue.CANCELLED
    (step_,) = await rows(conn, "SELECT * FROM work_items WHERE parent_id = %s", parent.id)
    assert step_["kind"] == "nightly:classify"
    assert (step_["outcome"], step_["error"]) == ("failed", queue.CANCELLED)
    assert step_["ended_at"] <= item["ended_at"]  # the parent ended with no step leased


# -- V3: one record when a Process job and the nightly race -------------------------------------


class Gathering(ScriptedProvider):
    """The scripted provider whose `classify` calls answer only once `together` have been
    asked, across every provider sharing `asked`: the calls race to record."""

    def __init__(self, name: str, respond, asked: list, arrived: asyncio.Event) -> None:
        super().__init__(name, respond)
        self.asked, self.arrived = asked, arrived

    async def complete(self, role, request):
        if role.model == CLASSIFY.model:
            self.asked.append(role.model)
            if len(self.asked) >= 2:
                self.arrived.set()
            await asyncio.wait_for(self.arrived.wait(), 10)
        return await super().complete(role, request)


async def test_a_process_job_and_the_nightly_on_one_paper_record_one_result_and_one_event(
    conn: Session, db
):
    """A Process job's chunk and the nightly's classify step classify A at once, each asking
    the model; the second to write finds, under A's lock, the first's classification, and
    records nothing: one classification, one event."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [A])
    models, asked, arrived = Scripted(), [], asyncio.Event()
    gates: list[ModelGate] = []

    def process() -> ModelGate:  # each its own: one gate asks an identical request once
        providers = {
            n: Gathering(n, models.respond, asked, arrived) for n in ("anthropic", "openrouter")
        }
        gates.append(ModelGate(CONFIG.models, providers, retry_delays=(0.0,)))
        return gates[-1]

    async def the_nightly() -> None:
        async with model_run(db, "nightly", models=process()) as run:
            await steps.classify(db, CONFIG, run, None)

    async def the_job() -> None:  # asked as the nightly waits for its answer
        while not asked:
            await asyncio.sleep(0.01)
        await in_write(conn, jobs_store.create, "process", {"papers": [A.id]}, 1, "queued")
        scheduled = CONFIG.model_copy(update={"schedule": QUIET})
        assert await step(worker.JobWorker(db, scheduled, process()))

    try:
        await asyncio.wait_for(asyncio.gather(the_nightly(), the_job()), 30)
    finally:
        for g in gates:
            await g.close()
    assert len(asked) == 2  # both asked the model
    assert len(await rows(conn, "SELECT 1 FROM classifications WHERE paper_id = %s", A.id)) == 1
    events = await rows(
        conn, "SELECT 1 FROM outbox WHERE type = 'paper.classified' AND paper_id = %s", A.id
    )
    assert len(events) == 1


# -- V4: routing -----------------------------------------------------------------------------------


async def test_job_chunks_go_to_their_kinds_lanes_and_none_takes_anothers_share(conn: Session, db):
    """A Process job's chunk and a digest's in the owner's lane, a re-run's and a replay's in
    the background, each under its kind's admission; the background full, a re-run older than
    a Process job waits and the Process job goes."""
    kinds = {"rerun": {"topic": "agents", "papers": []}, "process": {"papers": [A.id]},
             "digest": {"digest": 1}, "replay": {}}  # fmt: skip
    for kind, scope in kinds.items():  # the re-run first: the oldest
        await in_write(conn, jobs_store.create, kind, scope, 1, "queued", ceiling=1.0)
    found = await rows(
        conn,
        "SELECT j.kind, w.lane, w.admission FROM work_items w JOIN jobs j ON w.key = j.id::text "
        "WHERE w.kind = %s",
        jobs_store.WORK,
    )
    assert {r["kind"]: (r["lane"], r["admission"]) for r in found} == {
        "process": ("owner", "job:process"), "digest": ("owner", "digests"),
        "rerun": ("background", "job:rerun"), "replay": ("background", "job:replay"),
    }  # fmt: skip
    await conn.execute(  # the background lane full
        "INSERT INTO work_items (kind, key, admission, lane, state, lease_token, lease_until) "
        "SELECT 'busy', n::text, 'busy:' || n, 'background', 'running', gen_random_uuid(), "
        "now() + interval '1 hour' FROM generate_series(1, 2) n"
    )
    taken = await take(WorkGate(db), [jobs_store.WORK])
    assert taken is not None
    (row,) = await rows(conn, "SELECT lane FROM work_items WHERE id = %s", taken.id)
    assert row["lane"] == "owner"


async def test_deep_passes_go_to_the_lane_of_what_they_are_for(conn: Session, db):
    """A Deep pass the owner asked for in the owner's lane, an automatic one in the passes
    lane, a re-run's in the background."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")  # its Brief, and its automatic Deep pass
    (deep,) = await rows(conn, "SELECT id FROM fulltext_passes WHERE kind = 'deep'")
    lanes = []
    for priority in (0, 1, 2):  # the paper's one Deep pass, asked for each in turn
        await conn.execute("DELETE FROM work_items WHERE kind = 'deep'")
        await conn.execute(
            "UPDATE fulltext_passes SET priority = %s WHERE id = %s", (priority, deep["id"])
        )
        async with db.write("submit") as unit:
            await fulltext_store.submit(unit, deep["id"])
        (item,) = await rows(conn, "SELECT lane FROM work_items WHERE kind = 'deep'")
        lanes.append(item["lane"])
    assert lanes == ["owner", "passes", "background"]


# -- V4: holds, and background work during the night -----------------------------------------------


async def started_night(db) -> WorkItem:
    """A fire taken for its first turn and put back between turns: a started parent, holding
    what its class declares (`nightly`, `digests`) to its end."""
    parent = await submit(db, NIGHTLY, "a fire", turns=True, lasting=True)
    taken = await take(WorkGate(db), [NIGHTLY.kind])
    assert taken is not None and taken.id == parent.id
    async with db.write("test: its turn waits for a step") as unit:
        assert await queue.again(unit, taken, after=timedelta(hours=1), in_turn=True)
    return parent


async def test_background_work_is_taken_while_a_started_night_waits(conn: Session, db):
    """A re-run's chunk, background work, is taken while a nightly has started and waits
    between its turns: no barrier holds it back; it runs in the background lane at the lowest
    level (A3's P3)."""
    await started_night(db)
    scope = {"topic": "agents", "revision": 1, "scopes": ["members"], "papers": [A.id]}
    job = await in_write(conn, jobs_store.create, "rerun", scope, 1, "queued", ceiling=1.0)
    taken = await take(WorkGate(db), [jobs_store.WORK])
    assert taken is not None and taken.key == str(job)
    (row,) = await rows(conn, "SELECT lane, level FROM work_items WHERE id = %s", taken.id)
    assert (row["lane"], row["level"]) == ("background", Level.BACKGROUND)


@pytest.mark.parametrize(
    "writer", ["write again", "digests write", "intake", "intake-catalog", "intake-archive"]
)
async def test_a_digest_writer_or_intake_command_waits_for_a_started_nights_end(
    conn: Session, db, writer
):
    """A Write again's chunk and `litwatch digests write` hold `digests`, the intake commands
    `nightly`, both of which a started nightly holds to its end: none is taken while it waits
    between turns, so no digest is published before the night made its papers due
    ([digests-window]), and each is taken once it ends."""
    parent = await started_night(db)
    if writer == "write again":
        await in_write(conn, jobs_store.create, "digest", {"digest": 1}, 1, "queued")
        kind = jobs_store.WORK
    else:
        work = command("digests" if writer == "digests write" else writer)
        await submit(db, work, "the command")
        kind = work.kind
    gate = WorkGate(db)
    assert await take(gate, [kind]) is None
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (parent.id,)
    )
    assert await take(gate, [kind]) is not None


async def test_the_digests_step_runs_under_its_parents_digests_hold(conn: Session, db):
    """The night's digests step holds nothing of its own, so its parent's `digests` lets it
    run, while a `digests write` sent meanwhile still waits for the parent's end."""
    parent = await started_night(db)
    await submit(db, command("digests"), "the window")
    digests = night_step("digests")
    await submit(db, digests, f"{parent.id}:digests", parent=parent.id, lasting=True)
    gate = WorkGate(db)
    taken = await take(gate, [digests.kind])
    assert taken is not None and taken.parent == parent.id
    assert await take(gate, [command("digests").kind]) is None


@pytest.mark.parametrize(
    ("table", "params"),
    [
        ("classifications", (A.id, 1)),
        ("analyses", (A.id, 1)),
        ("verdicts", (A.id, "agents", 1)),
    ],
)
async def test_record_once_checks_plan_with_indexes(db, monkeypatch, table, params):
    """P26: each step's write rechecks under the paper's lock that the paper is still due, by
    an index."""
    from litwatch.store import analyses, classifications, verdicts  # noqa: PLC0415

    recorded = {"classifications": classifications, "analyses": analyses, "verdicts": verdicts}
    asked: list[tuple[LiteralString, Any]] = []
    execute = ReadUnit.execute

    async def recording(self: ReadUnit, query: Query, args: Any = None, **kwargs):
        asked.append((cast(LiteralString, query), args))
        return await execute(self, query, args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(ReadUnit, "execute", recording)
        async with db.read("recorded") as unit:
            await recorded[table].recorded(unit, *params)
    ((query, args),) = asked
    async with db.write("plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        found = await (await unit.execute(f"EXPLAIN {query}", args)).fetchall()
    plan = "\n".join(r["QUERY PLAN"] for r in found)
    assert f"Seq Scan on {table}" not in plan, plan


# -- Review round 1: counts, cancels, adoption and lanes -----------------------------------------


async def test_a_step_that_raises_keeps_what_it_counted_on_the_nights_run(
    conn: Session, db, monkeypatch
):
    """The classify step counts two papers, then raises: it ends failed with no result for the
    close to sum, so it adds its counts to the run itself, once; the run's error names it."""
    await settling.save_tree(conn, TREE)

    async def counted_then_broke(*args: Any, **kwargs: Any) -> None:
        args[2].add("classified", 2)  # its run
        raise RuntimeError("classify broke")

    monkeypatch.setattr(steps, "classify", counted_then_broke)
    run_id = await nightly_run(db, CONFIG, models=Scripted().gate(CONFIG), fetch=False, night=None)
    (run,) = await rows(conn, "SELECT counts, error FROM runs WHERE id = %s", run_id)
    assert run["counts"]["classified"] == 2
    assert run["error"].startswith("classify failed: RuntimeError: classify broke")


async def test_a_cancelled_nightly_put_back_waits_for_the_turn_that_closes_it(conn: Session, db):
    """The CLI's nightly taken with the owner's cancel asked: its turn sees it and waits for
    its steps to stop, put back (`again`) to look again. The parent stays pending for the turn
    that closes its run, not ended unclosed as a once-only command's item is."""
    kind = NIGHTLY_COMMAND.kind
    parent = await submit(
        db, NIGHTLY_COMMAND, "the night", turns=True, scope=nightly.scope(fetch=False)
    )
    async with db.write("test: Ctrl-C") as unit:
        await queue.cancel(unit, parent.id)
    taken = await take(WorkGate(db), [kind])
    assert taken is not None and taken.cancel_asked is not None
    async with db.write("test: its turn waits for its steps") as unit:
        assert await queue.again(unit, taken, after=timedelta(seconds=1), in_turn=True)
    (item,) = await rows(conn, "SELECT state, outcome FROM work_items WHERE id = %s", parent.id)
    assert (item["state"], item["outcome"]) == ("pending", None)


@pytest.mark.parametrize("then", ["tried again", "ended"])
async def test_a_deep_pass_asked_for_while_it_runs_in_the_background_moves_to_the_owners_lane(
    conn: Session, db, then
):
    """A re-run's Deep pass runs in the background lane when the owner asks for it: its next
    try (`again`), or the successor its end submits, is in the owner's lane, not held back with
    the background."""
    await submit(db, DEEP_BACKGROUND, "7")
    taken = await take(WorkGate(db), ["deep"])
    assert taken is not None
    await submit(db, DEEP_REQUEST, "7")  # the owner asks for it while it runs
    async with db.write(f"test: {then}") as unit:
        if then == "tried again":
            assert await queue.again(unit, taken)
        else:
            assert await queue.end(unit, taken, Outcome.DONE)
    (item,) = await rows(conn, "SELECT lane FROM work_items WHERE kind = 'deep' AND state = "
                         "'pending'")  # fmt: skip
    assert item["lane"] == "owner"


async def test_migration_0060_run_again_routes_what_the_image_before_left_open(conn: Session):
    """The upgrade again after a rollback: the image before left one re-run's chunk running and
    another's successor pending (`store.work.end` copies its route), both in the owner's lane
    under `job`. 0060 run again before `serve` starts gives the running one back first and
    routes both, holds included, so no item still running can carry the old route on to a
    successor."""
    from pathlib import Path  # noqa: PLC0415

    import litwatch.store as store_package  # noqa: PLC0415

    scope = {"topic": "agents", "revision": 1, "scopes": ["members"], "papers": [A.id]}
    running, successor = [
        await in_write(conn, jobs_store.create, "rerun", scope, 1, "queued") for _ in range(2)
    ]
    await conn.execute("UPDATE work_items SET lane = 'owner', admission = 'job' WHERE kind = 'job'")
    await conn.execute(
        "UPDATE work_items SET state = 'running', lease_token = gen_random_uuid(), "
        "lease_until = now() + interval '1 hour', attempts = 1 WHERE kind = 'job' AND key = %s",
        (str(running),),
    )
    path = Path(store_package.__file__).parent / "migrations" / "0060_nightly_steps.sql"
    await conn.execute(cast(LiteralString, path.read_text()))
    found = await rows(
        conn, "SELECT key, state, lane, admission FROM work_items WHERE kind = 'job' ORDER BY id"
    )
    assert [tuple(r.values()) for r in found] == [
        (str(running), "pending", "background", "job:rerun"),
        (str(successor), "pending", "background", "job:rerun"),
    ]
    held = await rows(
        conn, "SELECT h.resource, h.exclusive FROM work_holds h JOIN work_items w "
        "ON w.id = h.item_id WHERE w.kind = 'job' ORDER BY w.id",
    )  # fmt: skip
    assert [tuple(r.values()) for r in held] == [("job:rerun", True)] * 2


async def test_the_clis_nightly_with_a_failed_step_says_which(conn: Session, db, monkeypatch):
    """A step failed: the night still ends done, and what the CLI's command shows names the
    step and its error, beside the run's cost and counts."""
    await settling.save_tree(conn, TREE)

    async def broke(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("classify broke")

    monkeypatch.setattr(steps, "classify", broke)
    await nightly_run(db, CONFIG, models=Scripted().gate(CONFIG), fetch=False, night=None)
    (parent,) = await rows(conn, "SELECT outcome, result FROM work_items WHERE turns")
    said = [line["say"] for line in parent["result"] if "say" in line]
    assert parent["outcome"] == "done"
    assert said[1].startswith("classify failed: RuntimeError: classify broke")


async def test_a_runs_tally_counts_the_calls_sent_not_the_rows_a_killed_attempt_left(
    conn: Session, db
):
    """A step killed mid-call leaves rows opened and never sent nor answered (one naming a
    batch only staged); tried again, it asks on rows of its own. The run counts the calls that
    were answered, failed or batched, as its cost counts them."""
    async with db.write("test: the night's run") as unit:
        run_id = await runs.start(unit, "nightly")
    for answered, error, batch in (
        (True, None, None),  # answered
        (False, "refused", None),  # failed
        (False, None, "msgbatch_1"),  # out in a batch, not answered yet
        (False, None, "staged:ref-1"),  # left by the killed attempt
        (False, None, None),  # left by the killed attempt
    ):
        await conn.execute(
            "INSERT INTO inference_calls (run_id, operation, usage, error, batch_id, "
            "responded_at) VALUES (%s, 'judge', %s, %s, %s, "
            "CASE WHEN %s THEN now() END)",
            (run_id, Jsonb({"cost": 0.25 if answered else None}), error, batch, answered),
        )
    async with db.write("test: tally", locks=[("retally", run_id)]) as unit:
        await tally(unit, run_id)
    (run,) = await rows(conn, "SELECT cost, counts FROM runs WHERE id = %s", run_id)
    assert run["counts"]["calls"]["judge"] == {"calls": 3, "cost": 0.25}
    assert float(run["cost"]) == 0.25


async def test_an_intake_step_tried_again_adds_to_what_its_first_try_recorded(
    conn: Session, db, monkeypatch
):
    """The intake step stored its papers and recorded them, then was tried again: the second
    harvest finds them stored, and the run keeps what the first inserted and updated (review
    round 1 of the cap, item 1)."""
    from types import SimpleNamespace  # noqa: PLC0415

    harvests = iter(
        SimpleNamespace(fetched=10, inserted=i, updated=u, details={"try": n}, rewritten=[])
        for n, (i, u) in enumerate([(5, 2), (0, 0)])
    )

    async def collect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return next(harvests)

    monkeypatch.setattr(steps.intake, "collect", collect)
    monkeypatch.setattr(steps.archive_integration, "harvester", lambda config: None)
    async with db.write("test: the night's run") as unit:
        run_id = await runs.start(unit, "nightly")
    run = cast(Any, SimpleNamespace(run_id=run_id, add=lambda *args: None))
    for _ in range(2):
        await steps.collect(db, briefs.CONFIG, run, datetime.now(UTC))
    (found,) = await rows(
        conn, "SELECT fetched, inserted, updated, intake FROM runs WHERE id = %s", run_id
    )
    assert (found["fetched"], found["inserted"], found["updated"]) == (10, 5, 2)
    assert found["intake"] == {"try": 1}


# -- Review rounds: the night's passes, claims and accounts (D2) -----------------------------------


async def test_the_dispatchs_lookups_plan_with_indexes(conn: Session, db, monkeypatch):
    """P26: the take of a text pass's attempt, which reads whether a started night's dispatch
    claims it (its `routed` need, the night's sub-lane, its reservation), plans its reads of
    `work_items` and `fulltext_passes` with an index when sequential scans are off, among months
    of ended nightlies and steps, a `--limit` night's prefix too (review round 1 of P3c, item
    10: the prefix read once per statement, in the base's order, by index)."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, lane, state, outcome, ended_at, turns, "
        "lasting) SELECT 'nightly', 'fire ' || n, 'nightly', 'nightly', 'ended', 'done', now(), "
        "true, true FROM generate_series(1, 1500) n"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, lane, state, outcome, ended_at, lasting, "
        "parent_id) SELECT 'nightly:' || s, p.id || ':' || s, 'nightly:' || s, 'nightly', "
        "'ended', 'done', now(), true, p.id FROM work_items p, "
        "unnest(ARRAY['intake', 'classify', 'grade']) s WHERE p.kind = 'nightly'"
    )
    await open_night(conn, db, limit=1, dispatch=OPEN)
    await queued_brief(conn)
    await conn.execute("ANALYZE work_items")
    asked: list[tuple[LiteralString, Any]] = []
    execute = WriteUnit.execute

    async def recording(self: WriteUnit, query: Query, params: Any = None, **kwargs):
        if (
            isinstance(query, str)
            and query.startswith(("SELECT", "WITH"))
            and ("work_items" in query or "fulltext_passes" in query)
        ):
            asked.append((cast(LiteralString, query), params))
        return await execute(self, query, params, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(WriteUnit, "execute", recording)
        async with db.write("take") as unit:
            assert await queue.take(unit, ["fulltext"], timedelta(minutes=3)) is not None
    async with db.write("plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        for query, params in asked:
            found = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
            plan = "\n".join(r["QUERY PLAN"] for r in found)
            assert "Seq Scan on work_items" not in plan, plan
            assert "Seq Scan on fulltext_passes" not in plan, plan


async def test_a_cancel_after_the_take_ends_the_nightly_and_frees_its_automatic_passes(
    conn: Session, db
):
    """The owner's cancel commits after the gate took the CLI's nightly: its turn reads it
    under the parent's lock and takes the cancel's path, no step submitted; the night over, the
    automatic Brief its dispatch would have claimed is the regular queue's, claimed on no
    night's account."""
    kind = NIGHTLY_COMMAND.kind
    parent = await submit(
        db, NIGHTLY_COMMAND, "the night", turns=True,
        scope=nightly.scope(fetch=False, digests=False),
    )  # fmt: skip
    pid = await queued_brief(conn)
    taken = await take(WorkGate(db), [kind])
    assert taken is not None and taken.cancel_asked is None
    assert await take(WorkGate(db), ["fulltext"]) is None  # a night started, no dispatch open
    async with db.write("test: Ctrl-C") as unit:
        await queue.cancel(unit, parent.id)
    with working(Work(taken)):
        await nightly.worker(db, CONFIG, Scripted().gate(CONFIG))(taken)
    (item,) = await rows(conn, "SELECT outcome, error FROM work_items WHERE id = %s", parent.id)
    assert (item["outcome"], item["error"]) == ("failed", queue.CANCELLED)
    assert await rows(conn, "SELECT 1 FROM work_items WHERE kind LIKE 'nightly:%%'") == []
    assert await take(WorkGate(db), ["fulltext"]) is not None
    claimed = (await decided(db, pid)).claimed
    assert claimed is not None and claimed.night is None


@pytest.mark.parametrize("whose", ["automatic", "the owner's"])
async def test_with_the_schedule_off_an_automatic_pass_runs_only_on_a_nights_account(
    conn: Session, db, whose
):
    """With the schedule off only a CLI nightly runs the automatic passes: P's automatic Brief,
    its item taken with no night started, ends unrun, to be submitted again by a `serve` with
    the schedule on; the owner's is claimed at once wherever its Worker runs, as before."""
    pid = await queued_brief(conn)
    if whose == "the owner's":
        async with db.write("test: Process") as unit:
            await fulltext_store.owners_first(unit, [briefs.P.id])
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())),
        writer.gate(briefs.CONFIG), nights_only=True,
    )  # fmt: skip
    with working(Work(taken)):
        await w(taken)
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    if whose == "automatic":
        assert found["state"] != "done" and writer.asked == []
    else:
        assert found["state"] == "done" and len(writer.asked) == 1


async def test_a_night_without_digests_still_tries_each_due_pass_once(
    conn: Session, db, monkeypatch
):
    """`--no-digests` skips the digests' wait, not the passes' first tries: the passes step
    waits for the Brief its dispatch claimed to be tried by its item, on the night's run, before
    the night ends (with the schedule off, its Worker runs automatic passes only on a night's
    account: the night's is the one that tries it)."""
    await seeded(conn)
    await briefs.graded(conn, "central")  # its Brief queued
    wave = fulltext.wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the night's later turns
        await asyncio.sleep(0.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models, nights_only=True)
    async with serving(WorkGate(db), {"fulltext": passes}):
        run_id = await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=None, with_digests=False,
            workers=steps_only(db, briefs.CONFIG, models),
        )  # fmt: skip
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert run["counts"]["briefs_written"] == 1 and len(writer.asked) == 1
    (parent,) = await rows(conn, "SELECT id, ended_at FROM work_items WHERE turns")
    (brief,) = await rows(
        conn, "SELECT ended_at FROM work_items WHERE kind = 'fulltext' ORDER BY id DESC LIMIT 1"
    )  # the one the night tried
    assert brief["ended_at"] < parent["ended_at"]  # tried before the night ended
    assert await rows(conn, "SELECT 1 FROM work_waits WHERE name = 'texts'") == []


async def test_migration_0060_gives_an_open_automatic_attempt_its_nights_routing_need(
    conn: Session, db
):
    """An automatic Brief's attempt the image before submitted, with no need: 0060, on upgrade
    and run again on a re-upgrade, gives it `routed`, so while a night has started only its
    dispatch claims it; the owner's request needs nothing (review round 1, item 2)."""
    from pathlib import Path  # noqa: PLC0415

    import litwatch.store as store_package  # noqa: PLC0415

    await open_night(conn, db)
    await queued_brief(conn)
    await conn.execute("UPDATE work_items SET needs = '{}' WHERE kind = 'fulltext'")
    path = Path(store_package.__file__).parent / "migrations" / "0060_nightly_steps.sql"
    await conn.execute(cast(LiteralString, path.read_text()))
    (item,) = await rows(conn, "SELECT work_class, needs FROM work_items WHERE kind = 'fulltext'")
    assert (item["work_class"], item["needs"]) == (str(TEXT_AUTOMATIC), ["routed"])
    assert await take(WorkGate(db), ["fulltext"]) is None
    await conn.execute(
        "UPDATE fulltext_passes SET priority = %s WHERE kind <> 'deep'", (TEXT_REQUEST_PRIORITY,)
    )
    await conn.execute(cast(LiteralString, path.read_text()))
    (item,) = await rows(conn, "SELECT work_class, needs FROM work_items WHERE kind = 'fulltext'")
    assert (item["work_class"], item["needs"]) == ("fulltext/request", [])


async def test_an_older_due_pass_has_its_first_try_before_the_digests_compose(
    conn: Session, db, monkeypatch
):
    """A Brief queued before the night's first run is not one the digests wait for, but the
    night's dispatch claims it and its first try comes before the digests compose, as the
    nightly's first wave tried every due pass (review round 2, finding 3)."""
    await seeded(conn)
    await briefs.graded(conn, "central")  # its Brief queued
    await conn.execute("UPDATE fulltext_passes SET queued_at = now() - interval '2 hours'")
    await conn.execute("DELETE FROM work_items")  # its item submitted by the passes step
    wave = fulltext.wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the night's later turns
        await asyncio.sleep(0.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    workers = steps_only(db, briefs.CONFIG, models)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": passes}):
        run_id = await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=night(), workers=workers
        )
    (found,) = await rows(conn, "SELECT night_id FROM fulltext_passes WHERE kind <> 'deep'")
    (parent,) = await rows(conn, "SELECT id FROM work_items WHERE turns")
    (brief,) = await rows(conn, "SELECT ended_at FROM work_items WHERE kind = 'fulltext'")
    (digests,) = await rows(conn, "SELECT * FROM work_items WHERE kind = 'nightly:digests'")
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert found["night_id"] == parent["id"] and run["counts"]["briefs_written"] == 1
    assert brief["ended_at"] < digests["started_at"] and len(writer.asked) == 1


async def test_a_try_claimed_on_its_own_account_keeps_it_when_a_night_opens(
    conn: Session, db, monkeypatch
):
    """A Brief's try begins on a run of its own, and a night opens its dispatch meanwhile: the
    try keeps the account its claim stamped, counted on its own run alone (review round 2,
    finding 10)."""
    await queued_brief(conn)
    wave = fulltext.wave
    opened_on: list[int] = []

    async def night_meanwhile(*args: Any, **kwargs: Any):
        _, run_id = await open_night(conn, db, dispatch=OPEN)
        opened_on.append(run_id)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", night_meanwhile)
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), writer.gate(briefs.CONFIG)
    )
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    with working(Work(taken)):
        await w(taken)
    (night_run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", opened_on[0])
    (own,) = await rows(conn, "SELECT counts FROM runs WHERE kind = 'fulltext'")
    assert "briefs_written" not in (night_run["counts"] or {})
    assert own["counts"]["briefs_written"] == 1 and len(writer.asked) == 1


async def test_a_nights_try_ended_after_its_close_counts_on_its_run_once(
    conn: Session, db, monkeypatch
):
    """A try the night's dispatch claimed begins on the nightly's open run, and the night ends
    before the try writes (past the drain's bound, say): the outcome's unit adds what it wrote
    to the run's counts, the close's own kept, and its item retallies the run's calls."""
    parent, run_id = await open_night(conn, db, dispatch=OPEN)
    await queued_brief(conn)
    wave = fulltext.wave

    async def closed_first(*args: Any, **kwargs: Any):
        async with db.write("test: the nightly ends", locks=[("retally", run_id)]) as unit:
            await runs.finish(unit, run_id, counts={"graded": 1})
            await tally(unit, run_id)
            await unit.execute(
                "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s",
                (parent.id,),
            )
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", closed_first)
    writer = briefs.Writer()
    worker = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), writer.gate(briefs.CONFIG)
    )
    (item,) = await rows(conn, "SELECT id FROM work_items WHERE kind = 'fulltext'")
    async with serving(WorkGate(db), {"fulltext": worker}):
        await until(ended(db, item["id"]), "the Brief's item to end")
    (run,) = await rows(conn, "SELECT counts, cost FROM runs WHERE id = %s", run_id)
    counts = run["counts"]
    assert (counts["graded"], counts["briefs_written"]) == (1, 1)
    assert sum(c["calls"] for c in counts["calls"].values()) == len(writer.asked) == 1


async def rolled_back(conn: Session) -> None:
    """The plan's rollback step, its transaction the test's statement."""
    from pathlib import Path  # noqa: PLC0415

    plan = (Path(__file__).parents[1] / "docs/plans/a3-lanes.md").read_text()
    rollback = plan.split("<<'SQL'\n", 1)[1].split("\nSQL\n", 1)[0]
    statements = rollback.replace("BEGIN;\n", "").replace("COMMIT;", "")
    await conn.execute(cast(LiteralString, statements))


async def test_the_rollback_folds_the_nights_counts_into_its_run(conn: Session, db):
    """The rollback step closes a started night's run with what its steps counted, as its close
    sums them, each try's outcome already on it, once; retallies its calls from the journal, a
    try's ended after its last tally included (review round 1, item 12); and hands its open
    passes back in the queue's form, their account cleared. The started fire ends under a key of
    its own and is submitted again under its own key, due now, as the image before's plain
    item, whose scheduler's catch-up may be over (review round 1 of the cap, item 10)."""
    parent, run_id = await open_night(conn, db, dispatch=OPEN)
    pid = await queued_brief(conn)
    await conn.execute(
        'UPDATE runs SET counts = \'{"fetched": 5, "briefs_written": 1}\' WHERE id = %s',
        (run_id,),
    )  # a try's outcome, added as it committed
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', night_id = %s, tried_at = now(), "
        "lease_until = now() + interval '5 hours' WHERE id = %s",
        (parent.id, pid),
    )
    classify = night_step("classify")
    await submit(db, classify, f"{parent.id}:classify", parent=parent.id, lasting=True)
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done', result = %s "
        "WHERE kind = 'nightly:classify'",
        (Jsonb({"counts": {"classified": 2}, "started": "x"}),),
    )
    await conn.execute(  # a try's call that ended after the night's last tally
        "INSERT INTO inference_calls (run_id, operation, usage, responded_at) "
        "VALUES (%s, 'brief', %s, now())",
        (run_id, Jsonb({"cost": 0.25})),
    )
    await rolled_back(conn)
    (run,) = await rows(conn, "SELECT counts, error, cost FROM runs WHERE id = %s", run_id)
    calls = {"brief": {"calls": 1, "cost": 0.25}}
    assert run["counts"] == {
        "fetched": 5, "classified": 2, "briefs_written": 1, "calls": calls
    }  # fmt: skip
    assert float(run["cost"]) == 0.25
    assert run["error"] == "rolled back to the image before P3"
    (found,) = await rows(conn, "SELECT state, night_id FROM fulltext_passes WHERE id = %s", pid)
    assert (found["state"], found["night_id"]) == ("running", None)
    (old,) = await rows(conn, "SELECT * FROM work_items WHERE id = %s", parent.id)
    assert (old["state"], old["key"]) == ("ended", f"a fire (P3 {parent.id})")
    (again,) = await rows(
        conn, "SELECT * FROM work_items WHERE kind = 'nightly' AND state <> 'ended'"
    )
    assert (again["key"], again["state"], again["turns"], again["scope"]) == (
        "a fire", "pending", False, {}
    )  # fmt: skip
    assert again["not_before"] <= datetime.now(UTC) and again["run_id"] is None


async def test_after_the_rollback_the_image_before_takes_an_automatic_pass_held_for_routing(
    conn: Session, db, monkeypatch
):
    """An automatic Brief's attempt carries the `routed` need, which the image before does not
    know and refuses even by day: the rollback clears it, and that image's claim takes the
    attempt (review round 1, item 1)."""
    await open_night(conn, db)
    await queued_brief(conn)
    await rolled_back(conn)
    monkeypatch.setattr(queue, "NEEDS", {})  # the image before's needs: none
    assert await take(WorkGate(db), ["fulltext"]) is not None


async def test_a_word_change_and_a_pass_outcome_on_one_paper_take_their_locks_in_one_order(
    conn: Session, db
):
    """A change of the paper that submits its pass and the outcome of a try the night's
    dispatch claimed (counted on the night's run, its row locked as the unit commits, after the
    paper's lock), run together, several times: neither deadlocks, and each outcome is counted
    once, against the night's `--limit` too."""
    from dataclasses import replace  # noqa: PLC0415

    parent, run_id = await open_night(conn, db, dispatch=OPEN)
    pid = await queued_brief(conn)
    rules = word.rules(briefs.CONFIG)
    tonight = fulltext_store.Night(parent.id, run_id, None)

    async def change() -> None:
        async with word.change(
            db, briefs.P.id, cause=Cause.VERDICT, rules=rules, name="test: a change"
        ) as done:
            await fulltext_store.submit(done.unit, pid)

    for _ in range(5):
        await conn.execute("UPDATE fulltext_passes SET state = 'ready', lease_until = NULL")
        async with db.write("test: claim") as unit:
            (claimed,) = await fulltext_store.claim(unit, LEASE, 1, pass_id=pid)
        attempt = fulltext.Attempt(replace(claimed, night=tonight), error="no text", counts=True)
        await asyncio.wait_for(
            asyncio.gather(fulltext.record_in_change(db, attempt, rules), change(), change()),
            timeout=20,
        )
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert run["counts"] == {"fulltext_failed": 5}
    assert (await dispatch_of(conn, parent))["worked"] == 5


async def lapsed(conn: Session) -> None:
    """P's pass running when serve died: its claim and its item's lease lapsed."""
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', tried_at = now() - interval '1 hour', "
        "lease_until = now() - interval '1 minute'"
    )
    await conn.execute(
        "UPDATE work_items SET state = 'running', attempts = 1, lease_token = gen_random_uuid(), "
        "lease_until = now() - interval '1 minute' WHERE kind = 'fulltext'"
    )


async def test_a_night_waiting_no_minutes_claims_no_pass_past_its_cutoff(
    conn: Session, db, monkeypatch
):
    """`wait_minutes` 0: the cutoff is fixed as grading ends, before the passes step is
    submitted, which it is handed: the dispatch it opens is past it, and claims no pass (review
    round 1 of the cap, item 7)."""
    await seeded(conn)
    await briefs.graded(conn, "central")
    await conn.execute("UPDATE fulltext_passes SET queued_at = now() - interval '2 hours'")
    await conn.execute("DELETE FROM work_items")  # its item submitted by the passes step
    config = briefs.CONFIG.model_copy(update={"digests": Config().digests.model_copy(
        update={"wait_minutes": 0})})  # fmt: skip
    models = briefs.Writer().gate(config)
    fake = briefs.ready(FakeArchive())
    passes = TextPassWorker(db, config, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": passes}):
        await nightly_run(
            db, config, models=models, fetch=False, night=night(),
            workers=steps_only(db, config, models),
        )  # fmt: skip
    (step_,) = await rows(conn, "SELECT scope FROM work_items WHERE kind = 'nightly:passes'")
    (parent,) = await rows(conn, "SELECT scope FROM work_items WHERE turns")
    assert step_["scope"]["cutoff"] == parent["scope"]["cutoff"]
    (found,) = await rows(conn, "SELECT night_id FROM fulltext_passes WHERE kind <> 'deep'")
    assert found["night_id"] is None and parent["scope"]["dispatch"]["claimed"] == 0


async def test_without_digests_a_try_under_way_at_the_cutoff_is_drained_first(
    conn: Session, db, monkeypatch
):
    """`--no-digests`: the Brief queued in grading is still being written as the cutoff stops
    the wait for the first sweep's tries; the night drains it, as the digests path does, and
    ends only once its try has, so a `digests write` after it finds the Brief (review round 2 of
    the cap, item 11)."""
    await seeded(conn)
    quiet(monkeypatch, conn)
    monkeypatch.setattr(steps, "cutoff", lambda *_: datetime.now(UTC) + timedelta(seconds=0.3))
    wave = fulltext.wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the cutoff
        await asyncio.sleep(1.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    workers = steps_only(db, briefs.CONFIG, models)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": passes}):
        run_id = await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=night(), workers=workers,
            with_digests=False,
        )  # fmt: skip
    (parent,) = await rows(conn, "SELECT ended_at FROM work_items WHERE turns")
    (brief,) = await rows(conn, "SELECT ended_at FROM work_items WHERE kind = 'fulltext'")
    waits = {
        r["name"]: r["released"]
        for r in await rows(conn, "SELECT * FROM work_waits")
        if r["name"] in ("tries", "texts", "drain")
    }
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert waits == {"tries": "deadline", "drain": "children"}
    assert run["counts"]["briefs_written"] == 1
    assert brief["ended_at"] <= parent["ended_at"] and len(writer.asked) == 1


async def test_with_digests_an_older_try_under_way_at_the_cutoff_is_drained_first(
    conn: Session, db, monkeypatch
):
    """A Brief queued before the night's first run is not one the digests wait for, but its
    first try, claimed by the night's dispatch, is still being written as the cutoff stops the
    waits: the night drains every try of its own under way at the cutoff, this one too, and the
    digests compose only once it has ended (review round 1, item 6)."""
    await seeded(conn)
    await briefs.graded(conn, "central")  # its Brief queued
    await conn.execute("UPDATE fulltext_passes SET queued_at = now() - interval '2 hours'")
    await conn.execute("DELETE FROM work_items")  # its item submitted by the passes step
    monkeypatch.setattr(steps, "cutoff", lambda *_: datetime.now(UTC) + timedelta(seconds=0.3))
    wave = fulltext.wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the cutoff
        await asyncio.sleep(1.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": passes}):
        run_id = await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=night(),
            workers=steps_only(db, briefs.CONFIG, models),
        )  # fmt: skip
    (brief,) = await rows(conn, "SELECT ended_at FROM work_items WHERE kind = 'fulltext'")
    waits = {
        r["name"]: r["released"]
        for r in await rows(conn, "SELECT * FROM work_waits")
        if r["name"] in ("tries", "texts", "drain")
    }
    (digests,) = await rows(conn, "SELECT * FROM work_items WHERE kind = 'nightly:digests'")
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert waits == {"tries": "deadline", "texts": "deadline", "drain": "children"}
    assert "digest_wait_ended" not in run["counts"]  # it waits for none of the night's
    assert brief["ended_at"] < digests["started_at"] and len(writer.asked) == 1


# -- Review round 1 of P3c: the drain, the cutoff's count, unsent batches, the night's reads -------


async def a_turn(db, parent: WorkItem, name: str) -> WorkItem:
    """The parent's item as it stands, for a turn of it (waiting on `name`)."""
    async with db.read("test: the parent") as unit:
        item = await queue.get(unit, parent.id)
    assert item is not None
    return item


async def test_the_drain_waits_for_a_try_under_way_past_any_deadline(conn: Session, db):
    """The cutoff stopped the night's waits long ago (past the cutoff and the batches' drain), and
    a try of the night is still under way, its cancelled batch's calls handed to normal calls:
    the drain holds, with no deadline, until the try ends; one that failed and waits for a later
    retry releases it (review round 1 of P3c, item 6)."""
    parent, _ = await open_night(conn, db, dispatch=OPEN, cutoff=-timedelta(hours=2))
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', night_id = %s, tried_at = now(), "
        "lease_until = now() + interval '30 minutes' WHERE id = %s",
        (parent.id, pid),
    )
    await conn.execute(
        "UPDATE work_items SET state = 'running', attempts = 1, lease_token = gen_random_uuid(), "
        "lease_until = now() + interval '30 minutes' WHERE kind = 'fulltext'"
    )
    item = await a_turn(db, parent, "drain")
    async with db.write("test: the parent's turn") as unit:
        turn = await Turn.begin(unit, item)
        with pytest.raises(Wait) as waits:
            await nightly._drained(turn)
    assert waits.value.until is None
    (wait,) = await rows(conn, "SELECT deadline FROM work_waits WHERE name = 'drain'")
    assert wait["deadline"] is None
    await conn.execute(  # its try failed: the pass waits for a later retry
        "UPDATE fulltext_passes SET state = 'awaiting_text', lease_until = NULL WHERE id = %s",
        (pid,),
    )
    await conn.execute(
        "UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL, "
        "not_before = now() + interval '30 minutes' WHERE kind = 'fulltext'"
    )
    async with db.write("test: the parent's next turn") as unit:
        turn = await Turn.begin(unit, item)
        await nightly._drained(turn)
    (wait,) = await rows(conn, "SELECT released FROM work_waits WHERE name = 'drain'")
    assert wait["released"] == "children"


@pytest.mark.parametrize("close", ["cancelled", "rolled back"])
async def test_the_digests_cutoff_count_is_on_the_run_as_the_parent_fixes_it(
    conn: Session, db, close
):
    """The cutoff stopped the digests' wait with a Brief still to run: the turn that fixes how
    many (`wait_ended`) counts `digest_wait_ended` on the night's run in its unit, once across
    replay, so the night closed by its cancel or by the rollback keeps it (review round 1 of P3c,
    item 14)."""
    parent, run_id = await open_night(conn, db, dispatch=OPEN, cutoff=-timedelta(minutes=5))
    await queued_brief(conn)
    for name, released in (("tries", "deadline"), ("texts", "deadline")):
        await conn.execute(
            "INSERT INTO work_waits (parent_id, name, children, deadline, live, released, "
            "released_at) VALUES (%s, %s, '{}', now(), true, %s, now())",
            (parent.id, name, released),
        )
    night_ = {"digests": True, "first": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}
    item = await a_turn(db, parent, "texts")
    for _ in range(2):  # the turn, and a replay
        async with db.write("test: the parent's turn") as unit:
            turn = await Turn.begin(unit, item)
            await nightly._waited(turn, run_id, night_, datetime.now(UTC))
        item = await a_turn(db, parent, "texts")
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert run["counts"]["digest_wait_ended"] == 1
    if close == "cancelled":
        async with db.write("test: the cancel's turn", locks=nightly.locks(item)) as unit:
            await nightly.cancelled(await Turn.begin(unit, item))
    else:
        await rolled_back(conn)
    (run,) = await rows(conn, "SELECT counts, error FROM runs WHERE id = %s", run_id)
    assert run["error"] is not None and run["counts"]["digest_wait_ended"] == 1


async def test_a_batch_not_made_before_it_was_sent_counts_no_call(conn: Session, db):
    """A staged batch not made (its deadline passed, or no call waited on it) settles its rows
    unbilled, and its calls ask again as normal calls: the run's tally, at its close and in the
    rollback's retally, counts those normal calls and not the unsent rows; a batch whose making
    is unknown still counts (review round 1 of P3c, item 13)."""
    from litwatch.core.budget import MAY_HAVE_BEEN_MADE, NOT_MADE  # noqa: PLC0415

    parent, run_id = await open_night(conn, db, dispatch=OPEN)
    for error, batch, answered in (
        (NOT_MADE[0], "staged:ref-1", False),  # not made: past its deadline
        (NOT_MADE[1], None, False),  # not made: no call waits on it
        (None, None, True),  # the normal call asked instead
        (f"{MAY_HAVE_BEEN_MADE}: timeout", "staged:ref-2", False),  # unknown: counts
    ):
        await conn.execute(
            "INSERT INTO inference_calls (run_id, operation, usage, error, batch_id, "
            "responded_at) VALUES (%s, 'brief', %s, %s, %s, now())",
            (run_id, Jsonb({"cost": 0.25 if answered else None}), error, batch),
        )
    async with db.write("test: tally", locks=[("retally", run_id)]) as unit:
        await tally(unit, run_id)
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert run["counts"]["calls"]["brief"] == {"calls": 2, "cost": 0.25}
    await conn.execute(
        "UPDATE work_items SET attempts = 1, state = 'pending' WHERE id = %s", (parent.id,)
    )
    await rolled_back(conn)
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert run["counts"]["calls"]["brief"] == {"calls": 2, "cost": 0.25}


async def test_the_nights_reads_have_an_allowance_apart_from_the_workers(conn: Session, db):
    """The night's tries reading `CONCURRENCY` texts at once, more queued: the owner's try reads
    under its own allowance, never behind them (review round 1 of P3c, item 5)."""
    archive = briefs.archive(briefs.ready(FakeArchive()))
    nights = fulltext._reads(archive, night=True)
    for _ in range(fulltext.CONCURRENCY):
        await nights.acquire()
    owners = fulltext._reads(archive, night=False)
    assert nights.locked() and not owners.locked()
    assert fulltext._reads(archive, night=True) is nights
