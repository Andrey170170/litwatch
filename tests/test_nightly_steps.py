"""The nightly as an Orchestrator of steps, and the lanes around it (docs/plans/a3-lanes.md, P3;
V3 and V4): one nightly at a time; the passes it takes on recorded before they run (D2), and
their records ending with them, which releases its digests' wait; one record per paper when a
Process job and the nightly race; jobs and Deep passes routed to their lanes; the holds that keep
digest writers and intake commands out of a started night, and background work running in it.
On real Postgres; models scripted (`tests.scripted`)."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg.types.json import Jsonb

from litwatch import fulltext
from litwatch.config import Config
from litwatch.core import Cause, Fit, Verdict
from litwatch.core.fulltext import LEASE, TEXT_PRIORITY, TEXT_REQUEST_PRIORITY, PassKind
from litwatch.core.work import (
    DEEP_BACKGROUND,
    DEEP_REQUEST,
    NIGHT_PASS,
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
from litwatch.gates.work import Done, Later, Settled, WorkGate
from litwatch.jobs import commands, nightly, scheduler, steps, worker
from litwatch.jobs.context import model_run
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
from tests.sessions import Session, in_read, in_write
from tests.working import QUIET, ended, nightly_run, served, serving, step, take, until

A = paper("2610.00001", title="Probes for hidden steps", abstract="Linear probes on activations.")
B = paper("2610.00077", title="Steering a reasoning trace", abstract="We steer traces.")


async def submit(db: DatabaseGate, work: WorkClass, key: str, **kwargs: Any) -> WorkItem:
    async with db.write("submit") as unit:
        return await queue.submit(unit, work, key, **kwargs)


ROUTED = {"routed": True}  # a night past its passes step's reconciling: its records lend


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


# -- V3: the night's passes, its records (D2) --------------------------------------------------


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
    """The nightly's parents and steps, no text passes' Worker: an adopted pass waits."""
    return {
        NIGHTLY_COMMAND.kind: nightly.worker(db, config, models),
        **nightly.step_workers(db, config, models, archived=True),
    }


async def test_a_pass_queued_during_grading_is_taken_on_before_it_runs(
    conn: Session, db, monkeypatch
):
    """The Brief the grade step queues has the night's record from its submission, before any
    Worker takes it, which holds the night's run and lends no batch deadline (the night does not
    batch); its item is a plain one of the passes lane. The digests' wait names the record, and
    released at its deadline (`wait_minutes` 0) leaves it open."""
    await seeded(conn)
    quiet(monkeypatch, conn)
    passes, before = steps.text_passes, []

    async def recorded_already(*args, **kwargs):  # the passes step takes on what is left
        before.extend(await records(conn))
        return await passes(*args, **kwargs)

    monkeypatch.setattr(steps, "text_passes", recorded_already)
    config = briefs.CONFIG.model_copy(update={"digests": Config().digests.model_copy(
        update={"wait_minutes": 0})})  # fmt: skip
    models = briefs.Writer().gate(config)
    run_id = await nightly_run(
        db,
        config,
        models=models,
        fetch=False,
        night=night(),
        workers=steps_only(db, config, models),
    )
    (record,) = before  # in grading, as the pass was queued
    (parent,) = await rows(conn, "SELECT id FROM work_items WHERE turns")
    assert record["key"] == f"{parent['id']}:pass:{await pass_id(conn)}"
    assert (record["parent_id"], record["run_id"]) == (parent["id"], run_id)
    assert record["scope"] == {"pass": await pass_id(conn), "charged": True}
    (item,) = await rows(conn, "SELECT * FROM work_items WHERE kind = 'fulltext'")
    assert (item["parent_id"], item["attempts"], item["state"], item["scope"]) == (
        None, 0, "pending", {}
    )  # fmt: skip
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    assert wait["children"] == [record["id"]] and wait["released"] == "deadline"


async def records(conn: Session) -> list[dict[str, Any]]:
    """The nightly's records of the passes it took on, by id."""
    return await rows(conn, "SELECT * FROM work_items WHERE kind = 'night_pass' ORDER BY id")


async def open_night(
    conn: Session,
    db,
    *,
    limit: int | None = None,
    batch_until: datetime | None = None,
    routed: bool = True,
) -> tuple[WorkItem, int]:
    """A fire taken, its run open, between its steps: open for passes, its first run an hour
    ago, and with `routed` past its passes step's reconciling (`store.fulltext.routed`). The
    fire, and its run."""
    parent = await submit(db, NIGHTLY, "a fire", turns=True, lasting=True)
    async with db.write("test: the night's run") as unit:
        run_id = await runs.start(unit, "nightly")
    inputs = {
        "first": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "limit": limit,
        "batch_until": None if batch_until is None else batch_until.isoformat(),
    }
    scope: dict[str, Any] = {"inputs": inputs} | ({"routed": True} if routed else {})
    await conn.execute(
        "UPDATE work_items SET attempts = 1, run_id = %s, scope = %s, "
        "not_before = now() + interval '1 hour' WHERE id = %s",
        (run_id, Jsonb(scope), parent.id),
    )
    return parent, run_id


async def recorded_brief(conn: Session, db, **night: Any) -> tuple[WorkItem, int, int]:
    """P's Brief queued (graded central) in an open night (`open_night`): the fire, its run, and
    the Brief's record."""
    parent, run_id = await open_night(conn, db, **night)
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    (record,) = await records(conn)
    return parent, run_id, record["id"]


async def pass_id(conn: Session) -> int:
    (found,) = await rows(conn, "SELECT id FROM fulltext_passes WHERE kind <> 'deep'")
    return found["id"]


async def test_a_records_first_try_comes_before_the_wait_and_its_end_releases_it(
    conn: Session, db, monkeypatch
):
    """The Brief queued in grading awaits its text at its first try, which its record notes:
    the passes step goes on, and the digests wait for the record. Its text arrives; the try that
    writes it ends the record in its own unit, counted with what the first counted, and the wait
    is released by its children. Neither try comes before the passes step routed the night's
    records (`core.work.ROUTED`), so both count on the record."""
    await seeded(conn)
    quiet(monkeypatch, conn)
    soon = timedelta(milliseconds=200)
    monkeypatch.setattr(fulltext_store, "TEXT_WAIT", soon)
    monkeypatch.setattr(worker_module, "TEXT_WAIT", soon)
    fake, writer = FakeArchive(status="pending"), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    item = await submit(
        db, NIGHTLY_COMMAND, "the night", turns=True,
        scope={**nightly.scope(fetch=False), "night": [t.isoformat() for t in night()]},
    )  # fmt: skip

    async def waiting() -> bool:  # on the gate: `conn` is the grade step's (`quiet`) meanwhile
        async with db.read("test: the digests wait") as unit:
            found = "SELECT 1 FROM work_waits WHERE name = 'texts'"
            return await (await unit.execute(found)).fetchone() is not None

    asked, members = [], fulltext_store.waited

    async def counted(*args: Any) -> Any:  # the wait's members, found as it is recorded alone
        asked.append(args)
        return await members(*args)

    monkeypatch.setattr(fulltext_store, "waited", counted)
    workers = steps_only(db, briefs.CONFIG, models)
    workers["fulltext"] = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), workers):
        await until(waiting, "the digests to wait for the Brief")
        fake.status = "complete"
        briefs.ready(fake)
        await until(ended(db, item.id), "the nightly to end")
    assert len(asked) == 1  # not again on the turns that replay it (review round 1, item 14)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    (record,) = await records(conn)
    assert (wait["released"], wait["left_open"], wait["children"]) == (
        "children", [], [record["id"]]
    )  # fmt: skip
    counts = record["result"]["counts"]
    assert (record["outcome"], counts["briefs_written"]) == ("done", 1)
    assert counts["awaiting_text"] >= 1 and record["started_at"] is not None
    assert len(writer.asked) == 1


async def test_the_inline_command_leaves_a_pass_with_a_record_to_its_item(conn: Session, db):
    """`litwatch fulltext` claims passes inline: one a night took on is its item's, which
    tries it on the night's run (review round 2, nit 6)."""
    await recorded_brief(conn, db)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    assert await fulltext.work(db, briefs.CONFIG, briefs.archive(fake), models=models) == {}
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE kind <> 'deep'")
    assert found["state"] != "done" and writer.asked == []


@pytest.mark.parametrize("withdrawn", ["dismissed", "a new revision"])
async def test_a_recorded_pass_withdrawn_while_awaiting_its_text_leaves_the_wait_at_once(
    conn: Session, db, withdrawn
):
    """The digests wait for the record of a Brief awaiting its text, its next try an hour away.
    The settle that withdraws it (its paper dismissed; a new revision, which makes it stale) ends
    its item and its record in its own unit: the wait is released by its children, as the
    digests' own query stops counting the pass (`store.fulltext.WAITING`). A new revision's
    Brief, queued in that unit, is what the wait stands on before its release is decided, at
    commit: the wait holds for it."""
    parent, _, record = await recorded_brief(conn, db)
    async with db.write("test: waited for") as unit:
        await queue.record_wait(unit, parent.id, "texts", [record])
    await conn.execute("UPDATE fulltext_passes SET state = 'awaiting_text'")
    await conn.execute(
        "UPDATE work_items SET not_before = now() + interval '1 hour' WHERE kind = 'fulltext'"
    )
    if withdrawn == "dismissed":
        await conn.execute("UPDATE papers SET dismissed_at = now()")
    else:
        await conn.execute("UPDATE papers SET revision = revision + 1")
    withdrawn_pass = await pass_id(conn)
    await settling.settle(conn, briefs.P.id, cause=Cause.VERDICT)
    (item,) = await rows(
        conn, "SELECT * FROM work_items WHERE kind = 'fulltext' AND key = %s", str(withdrawn_pass)
    )
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    (found,) = await rows(conn, "SELECT state, outcome FROM work_items WHERE id = %s", record)
    assert (item["state"], item["outcome"], item["attempts"]) == ("ended", "done", 0)
    assert (found["state"], found["outcome"]) == ("ended", "done")
    if withdrawn == "dismissed":
        assert (wait["children"], wait["released"]) == ([record], "children")
    else:
        _, made = await records(conn)
        assert made["state"] == "pending"
        assert (wait["children"], wait["released"]) == ([made["id"]], None)


async def test_a_nights_limit_bounds_the_automatic_passes_it_takes_on(conn: Session, db):
    """`--limit 1`: of two Briefs queued in the night, the first has a record, charged and
    lending the night's batch deadline; the second none (the regular queue's, in the passes
    lane's ordinary capacity); submitted again (the passes step tried again), no more. The
    owner's request has its record, not charged and lending no deadline; and the first made the
    owner's (Process) keeps its charge, its deadline gone (review round 2, finding 5)."""
    await focus_paper(conn)
    await in_write(conn, papers_store.upsert, [B])
    ahead = datetime.now(UTC) + timedelta(hours=1)
    await open_night(conn, db, limit=1, batch_until=ahead)
    async with db.write("test: two Briefs queued") as unit:
        first, second = [
            await fulltext_store.queue(unit, p, 1, PassKind.BRIEF, "focus", TEXT_PRIORITY)
            for p in (briefs.P.id, B.id)
        ]
    for pass_id_ in (second, first):
        async with db.write("test: the step tried again") as unit:
            await fulltext_store.submit_open(unit, pass_id_)

    async def taken_on() -> list[tuple[int, bool, bool]]:
        return [
            (r["scope"]["pass"], r["scope"]["charged"], "batch_until" in r["scope"])
            for r in await records(conn)
        ]

    assert await taken_on() == [(first, True, True)]
    uncapped = f"SELECT {queue._uncapped('w')} AS u FROM work_items w WHERE kind = 'fulltext' " \
        "ORDER BY key::bigint"  # fmt: skip
    assert [r["u"] for r in await rows(conn, uncapped)] == [True, False]
    for pass_id_ in (second, first):
        await conn.execute(
            "UPDATE fulltext_passes SET priority = %s WHERE id = %s",
            (TEXT_REQUEST_PRIORITY, pass_id_),
        )
        async with db.write("test: the owner's") as unit:
            await fulltext_store.submit(unit, pass_id_)
    assert await taken_on() == [(first, True, False), (second, False, False)]
    assert [r["u"] for r in await rows(conn, uncapped)] == [False, False]


async def test_a_pass_begun_on_the_nights_run_and_ended_after_its_close_counts_on_it_once(
    conn: Session, db, monkeypatch
):
    """A recorded Brief's try begins on the nightly's open run, and the night ends before the
    try writes (past the drain's bound, say): the outcome's unit adds what it wrote to the run's
    counts, the close's own kept, and its item retallies the run's calls."""
    parent, run_id, _ = await recorded_brief(conn, db)
    wave = fulltext.read_wave

    async def closed_first(*args: Any, **kwargs: Any):
        async with db.write("test: the nightly ends", locks=[("retally", run_id)]) as unit:
            await runs.finish(unit, run_id, counts={"graded": 1})
            await tally(unit, run_id)
            await queue.forgo(unit, parent.id, NIGHT_PASS)
            await unit.execute(
                "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s",
                (parent.id,),
            )
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "read_wave", closed_first)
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


async def test_the_records_lookups_plan_with_indexes(conn: Session, db, monkeypatch):
    """P26: the take of a text pass's attempt, which reads whether an open record lends it the
    uncapped sub-lane, and a record's key lookup each plan their reads of `work_items` with an
    index when sequential scans are off, among months of ended nightlies, steps and records."""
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
    await conn.execute(  # months of the nights' records, ended
        "INSERT INTO work_items (kind, key, admission, lane, state, outcome, ended_at, lasting, "
        "parent_id, scope) SELECT 'night_pass', p.id || ':pass:' || n, 'night_pass', 'passes', "
        "'ended', 'done', now(), true, p.id, jsonb_build_object('pass', n, 'charged', true) "
        "FROM work_items p, generate_series(1, 3) n WHERE p.kind = 'nightly'"
    )
    fire = await submit(db, NIGHTLY, "a fire", turns=True, lasting=True,
                        not_before=datetime.now(UTC) + timedelta(hours=1))  # fmt: skip
    await submit(db, TEXT_AUTOMATIC, "9")
    await conn.execute("ANALYZE work_items")
    asked: list[tuple[LiteralString, Any]] = []
    execute = WriteUnit.execute

    async def recording(self: WriteUnit, query: Query, params: Any = None, **kwargs):
        if isinstance(query, str) and query.startswith("SELECT") and "work_items" in query:
            asked.append((cast(LiteralString, query), params))
        return await execute(self, query, params, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(WriteUnit, "execute", recording)
        async with db.write("take") as unit:
            assert await queue.take(unit, ["fulltext"], timedelta(minutes=3)) is not None
        async with db.write("a record, under the nightly's lock") as unit:  # review round 2 of
            # the cap, item 3: its key looked up among the ended ones
            await queue.hold(unit, fire.id)
            record = {"pass": 9, "charged": True}
            assert await queue.oblige(unit, fire.id, NIGHT_PASS, f"{fire.id}:pass:9", record)
    async with db.write("plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        for query, params in asked:
            found = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
            plan = "\n".join(r["QUERY PLAN"] for r in found)
            assert "Seq Scan on work_items" not in plan, plan
            if query.startswith("SELECT id FROM work_items WHERE kind = %s AND key = %s"):
                assert "work_items_key" in plan, plan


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


async def test_a_cancel_after_the_take_ends_the_nightly_and_frees_its_pending_passes(
    conn: Session, db
):
    """The owner's cancel commits after the gate took the CLI's nightly: its turn reads it
    under the parent's lock and takes the cancel's path, no step submitted; and the Brief it
    took on, still pending, loses the night's run and batch deadline, back to the passes
    lane's ordinary capacity: its record ended with the cancel."""
    kind = NIGHTLY_COMMAND.kind
    parent = await submit(
        db, NIGHTLY_COMMAND, "the night", turns=True,
        scope=nightly.scope(fetch=False, digests=False),
    )  # fmt: skip
    ahead = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    async with db.write("test: taken on") as unit:
        await queue.oblige(
            unit, parent.id, NIGHT_PASS, f"{parent.id}:pass:{await pass_id(conn)}",
            {"pass": await pass_id(conn), "charged": True, "batch_until": ahead},
        )  # fmt: skip
    taken = await take(WorkGate(db), [kind])
    assert taken is not None and taken.cancel_asked is None
    async with db.write("test: Ctrl-C") as unit:
        await queue.cancel(unit, parent.id)
    with working(Work(taken)):
        await nightly.worker(db, CONFIG, Scripted().gate(CONFIG))(taken)
    (item,) = await rows(conn, "SELECT outcome, error FROM work_items WHERE id = %s", parent.id)
    assert (item["outcome"], item["error"]) == ("failed", queue.CANCELLED)
    assert await rows(conn, "SELECT 1 FROM work_items WHERE kind LIKE 'nightly:%%'") == []
    (brief,) = await rows(conn, "SELECT state FROM work_items WHERE kind = 'fulltext'")
    (record,) = await records(conn)
    assert (brief["state"], record["outcome"], record["error"]) == (
        "pending", "failed", queue.CANCELLED
    )  # fmt: skip
    attempt = await in_read(conn, queue.find, "fulltext", str(await pass_id(conn)))
    assert attempt is not None
    assert await in_write(conn, fulltext_store.standing, attempt) is None


async def test_with_the_schedule_off_a_pass_runs_only_on_an_open_record(conn: Session, db):
    """With the schedule off only the passes a night took on run: a Brief taken before the
    night took it on is tried on its record, read as it claims the pass; one whose record the
    owner's cancel ended ends unrun, an attempt back from a try included (review round 2,
    finding 9)."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    parent = await submit(db, NIGHTLY_COMMAND, "the night", turns=True, scope=ROUTED)
    async with db.write("test: taken on") as unit:
        run_id = await runs.start(unit, "nightly")
        await queue.oblige(
            unit, parent.id, NIGHT_PASS, f"{parent.id}:pass:{taken.key}",
            {"pass": int(taken.key), "charged": True}, run_id=run_id,
        )  # fmt: skip
    writer, fetching = briefs.Writer(), briefs.archive(FakeArchive(status="pending"))
    w = TextPassWorker(db, briefs.CONFIG, fetching, writer.gate(briefs.CONFIG), adopted_only=True)
    with working(Work(taken)):
        assert isinstance(await w(taken), Later)  # awaiting its text: the archive fetches it
    async with db.write("test: back to pending") as unit:
        assert await queue.again(unit, taken)
    async with db.write("test: Ctrl-C") as unit:
        await queue.cancel(unit, parent.id)
    again = await take(WorkGate(db), ["fulltext"])
    assert again is not None and again.id == taken.id
    with working(Work(again)):
        await w(again)
    (item,) = await rows(conn, "SELECT state, outcome FROM work_items WHERE id = %s", taken.id)
    assert (item["state"], item["outcome"]) == ("ended", "done")
    (record,) = await records(conn)
    assert record["started_at"] is not None and record["result"]["counts"] == {"awaiting_text": 1}
    assert writer.asked == []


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


async def test_a_night_without_digests_still_tries_each_due_pass_once(
    conn: Session, db, monkeypatch
):
    """`--no-digests` skips the digests' wait, not the passes' first tries: the passes step
    waits for the Brief it took on to be tried by its item, on the night's run, before the
    night ends (its Worker works only passes with a record: the night's is the one that tries
    it)."""
    await seeded(conn)
    await briefs.graded(conn, "central")  # its Brief queued
    wave = fulltext.read_wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the night's later turns
        await asyncio.sleep(0.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "read_wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models, adopted_only=True)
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


async def test_migration_0060_gives_an_open_automatic_attempt_its_nights_routing_need(
    conn: Session, db
):
    """An automatic Brief's attempt the image before submitted, with no need: 0060, on upgrade
    and run again on a re-upgrade, gives it `routed`, so a night that took its pass on routes it
    before it is taken; the owner's request needs nothing (review round 1, item 2)."""
    from pathlib import Path  # noqa: PLC0415

    import litwatch.store as store_package  # noqa: PLC0415

    await recorded_brief(conn, db, routed=False)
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


# -- Review round 2: the night's passes as records (D2) -----------------------------------------


async def test_an_older_due_pass_has_its_first_try_before_the_digests_compose(
    conn: Session, db, monkeypatch
):
    """A Brief queued before the night's first run is not one the digests wait for, but the
    night takes it on and its first try comes before the digests compose, as the nightly's first
    wave tried every due pass (review round 2, finding 3)."""
    await seeded(conn)
    await briefs.graded(conn, "central")  # its Brief queued
    await conn.execute("UPDATE fulltext_passes SET queued_at = now() - interval '2 hours'")
    await conn.execute("DELETE FROM work_items")  # its item submitted by the passes step
    wave = fulltext.read_wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the night's later turns
        await asyncio.sleep(0.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "read_wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    workers = steps_only(db, briefs.CONFIG, models)
    workers["fulltext"] = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": workers.pop("fulltext")}):
        await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=night(), workers=workers
        )
    (record,) = await records(conn)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    (digests,) = await rows(conn, "SELECT * FROM work_items WHERE kind = 'nightly:digests'")
    assert wait["children"] == []  # not one the digests wait for
    assert record["ended_at"] is not None and record["ended_at"] < wait["waited_at"]
    assert record["result"]["counts"] == {"briefs_written": 1} and len(writer.asked) == 1
    assert record["ended_at"] < digests["started_at"]


async def test_a_pass_the_owners_label_queues_in_an_open_night_joins_its_wait_batched(
    conn: Session, db
):
    """While the night's digests wait, the owner's label queues a Brief (a settle outside any of
    the night's steps): the submission's unit takes it on, its record lending the night's batch
    deadline, and it joins the unreleased wait (models.md, the owner's actions; review round 2,
    finding 4)."""
    ahead = datetime.now(UTC) + timedelta(hours=1)
    parent, run_id = await open_night(conn, db, batch_until=ahead)
    async with db.write("test: the digests wait") as unit:
        await queue.record_wait(unit, parent.id, "texts", [], deadline=ahead)
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")  # the owner's label makes it central
    (record,) = await records(conn)
    assert (record["parent_id"], record["run_id"]) == (parent.id, run_id)
    assert record["scope"]["batch_until"] == ahead.isoformat() and record["scope"]["charged"]
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    assert (wait["children"], wait["released"]) == ([record["id"]], None)
    async with db.write("test: its standing") as unit:
        attempt = await queue.find(unit, "fulltext", str(record["scope"]["pass"]))
        assert attempt is not None
        standing = await fulltext_store.standing(unit, attempt)
    assert standing == fulltext_store.Standing(record["id"], parent.id, run_id, ahead)


async def test_a_pass_running_on_its_own_run_when_taken_on_is_counted_once(
    conn: Session, db, monkeypatch
):
    """A Brief's try begins on a run of its own, and the night takes the pass on meanwhile:
    its outcome ends the record, which counts nothing, the try counted on its own run alone
    (review round 2, finding 10)."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    wave = fulltext.read_wave
    taken_on: list[int] = []

    async def night_meanwhile(*args: Any, **kwargs: Any):
        _, run_id = await open_night(conn, db)
        taken_on.append(run_id)
        async with db.write("test: the passes step") as unit:
            await fulltext_store.submit_open(unit, await pass_id(conn))
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "read_wave", night_meanwhile)
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), writer.gate(briefs.CONFIG)
    )
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    with working(Work(taken)):
        await w(taken)
    (record,) = await records(conn)
    assert (record["outcome"], record["result"]) == ("done", {"counts": {}})
    (night_run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", taken_on[0])
    (own,) = await rows(conn, "SELECT counts FROM runs WHERE kind = 'fulltext'")
    assert "briefs_written" not in night_run["counts"]
    assert own["counts"]["briefs_written"] == 1 and len(writer.asked) == 1


async def rolled_back(conn: Session) -> None:
    """The plan's rollback step, its transaction the test's statement."""
    from pathlib import Path  # noqa: PLC0415

    plan = (Path(__file__).parents[1] / "docs/plans/a3-lanes.md").read_text()
    rollback = plan.split("<<'SQL'\n", 1)[1].split("\nSQL\n", 1)[0]
    statements = rollback.replace("BEGIN;\n", "").replace("COMMIT;", "")
    await conn.execute(cast(LiteralString, statements))


async def test_the_rollback_folds_the_nights_counts_into_its_run(conn: Session, db):
    """The rollback step closes a started night's run with what its children counted, as its
    close sums them: each ended step's result and each record's, and ends the records (review
    round 2, finding 10), and retallies its calls, a try's ended after its last tally included
    (review round 1, item 12). The started fire ends under a key of its own, its records with
    it, and is submitted again under its own key, due now, as the image before's plain item,
    whose scheduler's catch-up may be over (review round 1 of the cap, item 10)."""
    parent, run_id, record = await recorded_brief(conn, db)
    await conn.execute("UPDATE runs SET counts = '{\"fetched\": 5}' WHERE id = %s", (run_id,))
    await conn.execute(
        "UPDATE work_items SET result = %s WHERE id = %s",
        (Jsonb({"counts": {"briefs_written": 1, "awaiting_text": 2}}), record),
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
        "fetched": 5, "classified": 2, "briefs_written": 1, "awaiting_text": 2, "calls": calls
    }  # fmt: skip
    assert float(run["cost"]) == 0.25
    assert run["error"] == "rolled back to the image before P3"
    (found,) = await records(conn)
    assert (found["state"], found["parent_id"]) == ("ended", parent.id)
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
    """A Brief taken on before its night routed it carries the `routed` need, which the image
    before does not know and refuses even by day: the rollback clears it, and that image's
    claim takes the attempt (review round 1, item 1)."""
    await recorded_brief(conn, db, routed=False)
    await rolled_back(conn)
    monkeypatch.setattr(queue, "NEEDS", {})  # the image before's needs: none
    assert await take(WorkGate(db), ["fulltext"]) is not None


async def test_a_word_change_and_a_pass_outcome_on_one_paper_take_their_locks_in_one_order(
    conn: Session, db
):
    """A change of the paper that submits its pass (taking the nightly's row after the paper's
    lock) and the pass's outcome (counted on its record under the nightly's row, after the
    paper's lock), run together, several times: neither deadlocks, and the outcome is counted
    once."""
    from dataclasses import replace  # noqa: PLC0415

    from litwatch.feedback import word  # noqa: PLC0415

    _, _, record = await recorded_brief(conn, db)
    rules = word.rules(briefs.CONFIG)
    pid = await pass_id(conn)

    async def change() -> None:
        async with word.change(
            db, briefs.P.id, cause=Cause.VERDICT, rules=rules, name="test: a change"
        ) as done:
            await fulltext_store.submit(done.unit, pid)

    for _ in range(5):
        await conn.execute("UPDATE fulltext_passes SET state = 'ready', lease_until = NULL")
        async with db.write("test: claim") as unit:
            (claimed,) = await fulltext_store.claim(unit, LEASE, 1, pass_id=pid)
        attempt = fulltext.Attempt(replace(claimed, night=record), error="no text", counts=True)
        await asyncio.wait_for(
            asyncio.gather(fulltext.record_in_change(db, attempt, rules), change(), change()),
            timeout=20,
        )
    (found,) = await records(conn)
    assert (found["state"], found["result"]["counts"]) == ("ended", {"fulltext_failed": 5})


# -- Review round 1 of the cap --------------------------------------------------------------------


async def waited_for(conn: Session, db) -> tuple[WorkItem, int]:
    """P's Brief in an open night (`recorded_brief`), its record in the digests' wait: the fire
    and the record."""
    parent, _, record = await recorded_brief(conn, db)
    async with db.write("test: waited for") as unit:
        await queue.record_wait(unit, parent.id, "texts", [record])
    return parent, record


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


async def test_a_running_passs_record_ends_when_the_owner_dismisses_its_paper(conn: Session, db):
    """The night's pass is running when serve dies; the owner dismisses its paper, whose settle
    withdraws only a waiting pass: the record ends in that settle all the same, and the wait is
    released (review round 1 of the cap, item 5)."""
    _, record = await waited_for(conn, db)
    await lapsed(conn)
    await conn.execute("UPDATE papers SET dismissed_at = now()")
    await settling.settle(conn, briefs.P.id, cause=Cause.VERDICT)
    (found,) = await rows(conn, "SELECT state, outcome FROM work_items WHERE id = %s", record)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    assert (found["state"], found["outcome"], wait["released"]) == ("ended", "done", "children")


async def test_an_attempt_taken_back_with_nothing_to_do_ends_with_its_record(conn: Session, db):
    """The night's pass is running when serve dies, and its paper is dropped with no settle
    reaching its record: the item taken back finds nothing to do, and ends in the unit that ends
    the record, which releases the wait (review round 1 of the cap, item 5)."""
    _, record = await waited_for(conn, db)
    await lapsed(conn)
    await conn.execute("UPDATE papers SET dismissed_at = now()")  # no settle
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(FakeArchive()), briefs.Writer().gate(briefs.CONFIG)
    )
    async with db.write("test: taken back") as unit:
        assert await queue.take_back(unit, ["fulltext"])
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    with working(Work(taken)):
        await w(taken)
    (item,) = await rows(conn, "SELECT state FROM work_items WHERE id = %s", taken.id)
    (found,) = await rows(conn, "SELECT state FROM work_items WHERE id = %s", record)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    assert (item["state"], found["state"], wait["released"]) == ("ended", "ended", "children")


@pytest.mark.parametrize("towards", ["revised", "focus"])
async def test_a_relabelled_pass_leaves_or_joins_the_digests_wait(conn: Session, db, towards):
    """A pass relabelled leaves the digests' wait once it is not one they wait for (a Focus
    Brief made a revised paper's: the wait, its last member gone, released), and joins it once
    it is (the other way); its record stays open for what it counts (review round 1 of the cap,
    item 6)."""
    parent, _, record = await recorded_brief(conn, db)
    before = [record] if towards == "revised" else []
    if towards == "focus":
        await conn.execute("UPDATE fulltext_passes SET reason = 'revised'")
    async with db.write("test: the digests wait") as unit:
        await queue.record_wait(unit, parent.id, "texts", before)
    async with db.write("test: relabelled", taxonomy="shared") as unit:
        await fulltext_store.relabel(unit, await pass_id(conn), PassKind.BRIEF, towards)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    (found,) = await records(conn)
    if towards == "revised":
        assert (wait["children"], wait["released"]) == ([], "children")
    else:
        assert (wait["children"], wait["released"]) == ([record], None)
    assert found["state"] == "pending"


async def test_a_night_waiting_no_minutes_takes_on_no_pass_past_its_cutoff(
    conn: Session, db, monkeypatch
):
    """`wait_minutes` 0: the cutoff is fixed as grading ends, before the passes step is
    submitted, which it is handed: the passes open from before that the step submits are past
    it, and none has a record (review round 1 of the cap, item 7)."""
    await seeded(conn)
    await briefs.graded(conn, "central")
    await conn.execute("UPDATE fulltext_passes SET queued_at = now() - interval '2 hours'")
    await conn.execute("DELETE FROM work_items")  # its item submitted by the passes step
    config = briefs.CONFIG.model_copy(update={"digests": Config().digests.model_copy(
        update={"wait_minutes": 0})})  # fmt: skip
    models = briefs.Writer().gate(config)
    await nightly_run(
        db,
        config,
        models=models,
        fetch=False,
        night=night(),
        workers=steps_only(db, config, models),
    )
    (step_,) = await rows(conn, "SELECT scope FROM work_items WHERE kind = 'nightly:passes'")
    (parent,) = await rows(conn, "SELECT scope FROM work_items WHERE turns")
    assert step_["scope"]["cutoff"] == parent["scope"]["cutoff"]
    assert await records(conn) == []


async def test_an_owners_pass_submitted_past_the_cutoff_is_not_taken_on(conn: Session, db):
    """The owner's submission began before the night's cutoff and reaches the night's row after
    it: the check reads the clock after the lock, not its transaction's start (review round 1 of
    the cap, item 7)."""
    from tests.sessions import sibling, staged  # noqa: PLC0415

    parent, _ = await open_night(conn, db)
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    async with await sibling(conn) as owner, owner.transaction():
        await owner.execute("SELECT now()")  # its transaction's clock, before the cutoff
        soon = datetime.now(UTC) + timedelta(milliseconds=200)
        await conn.execute(
            "UPDATE work_items SET scope = scope || %s WHERE id = %s",
            (Jsonb({"cutoff": soon.isoformat()}), parent.id),
        )
        await asyncio.sleep(0.5)
        await fulltext_store.queue(
            staged(owner), briefs.P.id, 1, PassKind.BRIEF, "focus", TEXT_PRIORITY
        )
    assert await records(conn) == []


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


# -- Review round 2 of the cap --------------------------------------------------------------------


async def test_a_unit_ending_one_record_and_making_another_releases_on_what_it_commits(
    conn: Session, db
):
    """The digests wait for A's record. One unit (a taxonomy save) withdraws A and queues B, one
    they wait for: the wait's release is decided as the unit commits, after its members were
    derived again with B's record, so it holds for B, rather than released between the two
    writes with B left out (review round 2 of the cap, item 2)."""
    _, record = await waited_for(conn, db)
    a = await pass_id(conn)
    await in_write(conn, papers_store.upsert, [B])
    await conn.execute("UPDATE papers SET dismissed_at = now() WHERE id = %s", (briefs.P.id,))
    async with db.write("test: a taxonomy save", taxonomy="exclusive") as unit:
        await fulltext_store.withdraw(unit, [{"id": a, "kind": PassKind.BRIEF.value}])
        await fulltext_store.queue(unit, B.id, 1, PassKind.BRIEF, "focus", TEXT_PRIORITY)
    ended, made = await records(conn)
    (wait,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    assert (ended["id"], ended["state"], made["state"]) == (record, "ended", "pending")
    assert (wait["children"], wait["released"]) == ([made["id"]], None)


async def test_a_process_papers_pass_settled_beside_an_automatic_one_holds_no_charge(
    conn: Session, db
):
    """`--limit 1`: one taxonomy save settles a Process job's paper, then an automatic one, and
    queues both their Briefs. The Process paper's is the owner's from its queueing, its record
    uncharged and lending no deadline, so the night's one charge is the automatic Brief's, not
    refused for a charge the owner's held for a moment (review round 2 of the cap, item 9)."""
    await focus_paper(conn)
    await in_write(conn, papers_store.upsert, [B])
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model) VALUES (%s, 1, 'x', 'interpretability', 'm')",
        (B.id,),
    )
    for paper_id in (briefs.P.id, B.id):
        await briefs.analysed(conn, "solid", paper_id)
        await in_write(conn, verdicts.add, Verdict(
            paper_id=paper_id, topic=briefs.FAITH.slug, topic_version="v", fit=Fit.CENTRAL,
            reason="r", opinions={},
        ))  # fmt: skip
    await in_write(conn, jobs_store.create, "process", {"papers": [briefs.P.id]}, 1, "queued")
    ahead = datetime.now(UTC) + timedelta(hours=1)
    await open_night(conn, db, limit=1, batch_until=ahead)
    async with db.write("test: a taxonomy save", taxonomy="exclusive") as unit:
        await word.settle_many(
            unit, [briefs.P.id, B.id], cause=Cause.TAXONOMY, rules=settling.RULES
        )
    owner, automatic = await records(conn)
    passes = await rows(
        conn, "SELECT id, priority FROM fulltext_passes WHERE kind <> 'deep' ORDER BY paper_id"
    )
    assert [p["priority"] for p in passes] == [TEXT_REQUEST_PRIORITY, TEXT_PRIORITY]
    assert owner["scope"] == {"pass": passes[0]["id"], "charged": False}
    assert automatic["scope"] == {
        "pass": passes[1]["id"], "charged": True, "batch_until": ahead.isoformat()
    }  # fmt: skip


async def test_without_digests_an_attempt_under_way_at_the_cutoff_is_drained_first(
    conn: Session, db, monkeypatch
):
    """`--no-digests`: the Brief queued in grading is still being written as the cutoff stops
    the passes step's look at first tries; the night drains it, as the digests path does, and
    ends only once its record has, so a `digests write` after it finds the Brief (review round
    2 of the cap, item 11)."""
    await seeded(conn)
    quiet(monkeypatch, conn)
    monkeypatch.setattr(steps, "cutoff", lambda *_: datetime.now(UTC) + timedelta(seconds=0.3))
    wave = fulltext.read_wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the cutoff
        await asyncio.sleep(1.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "read_wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    workers = steps_only(db, briefs.CONFIG, models)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": passes}):
        await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=night(), workers=workers,
            with_digests=False,
        )  # fmt: skip
    (record,) = await records(conn)
    (parent,) = await rows(conn, "SELECT ended_at FROM work_items WHERE turns")
    (drain,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'drain'")
    assert (drain["children"], drain["released"]) == ([record["id"]], "children")
    assert record["result"]["counts"] == {"briefs_written": 1}
    assert record["ended_at"] <= parent["ended_at"] and len(writer.asked) == 1


async def test_with_digests_an_older_attempt_under_way_at_the_cutoff_is_drained_first(
    conn: Session, db, monkeypatch
):
    """A Brief queued before the night's first run is not one the digests wait for, but its
    first try, taken on by the night, is still being written as the cutoff stops the wait for
    first tries: the night drains every attempt under way at the cutoff, this one too, and the
    digests compose only once its record has ended (review round 1, item 6)."""
    await seeded(conn)
    await briefs.graded(conn, "central")  # its Brief queued
    await conn.execute("UPDATE fulltext_passes SET queued_at = now() - interval '2 hours'")
    await conn.execute("DELETE FROM work_items")  # its item submitted by the passes step
    monkeypatch.setattr(steps, "cutoff", lambda *_: datetime.now(UTC) + timedelta(seconds=0.3))
    wave = fulltext.read_wave

    async def slow(*args: Any, **kwargs: Any):  # the try outlasts the cutoff
        await asyncio.sleep(1.5)
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "read_wave", slow)
    fake, writer = briefs.ready(FakeArchive()), briefs.Writer()
    models = writer.gate(briefs.CONFIG)
    passes = TextPassWorker(db, briefs.CONFIG, briefs.archive(fake), models)
    async with serving(WorkGate(db), {"fulltext": passes}):
        await nightly_run(
            db, briefs.CONFIG, models=models, fetch=False, night=night(),
            workers=steps_only(db, briefs.CONFIG, models),
        )  # fmt: skip
    (record,) = await records(conn)
    (texts,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'texts'")
    (drain,) = await rows(conn, "SELECT * FROM work_waits WHERE name = 'drain'")
    (digests,) = await rows(conn, "SELECT * FROM work_items WHERE kind = 'nightly:digests'")
    assert texts["children"] == [] and drain["children"] == [record["id"]]
    assert record["ended_at"] < digests["started_at"] and len(writer.asked) == 1


@pytest.mark.parametrize("known", ["batch_until", "night_deadline"])
async def test_a_night_still_grading_past_its_known_deadline_takes_on_no_pass(
    conn: Session, db, known
):
    """A CLI nightly, the schedule off, still grading past its batch deadline (or, batching
    not, the night's): the Brief the owner's label queues has no record, so no adopted-only
    Worker writes it on the night's standing; it waits for a later command (review round 2 of
    the cap, item 4)."""
    past = datetime.now(UTC) - timedelta(minutes=1)
    parent, _ = await open_night(conn, db, batch_until=past if known == "batch_until" else None)
    if known == "night_deadline":
        await conn.execute(
            "UPDATE work_items SET scope = jsonb_set(scope, '{inputs,night_deadline}', %s) "
            "WHERE id = %s",
            (Jsonb(past.isoformat()), parent.id),
        )
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    assert len(await rows(conn, "SELECT 1 FROM fulltext_passes WHERE kind <> 'deep'")) == 1
    assert await records(conn) == []


@pytest.mark.parametrize("adopted_only", [True, False])
async def test_a_try_whose_night_was_cancelled_as_it_read_sends_no_call_on_that_night(
    conn: Session, db, monkeypatch, adopted_only
):
    """A recorded Brief's try reads its text, and the owner's Ctrl-C ends its record as the
    archive answers. With the schedule off its pass is given back unrun; with it on, the try
    writes as an ordinary one, on a `fulltext` run of its own, not on the cancelled night's
    (review round 2 of the cap, item 5)."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    parent = await submit(db, NIGHTLY_COMMAND, "the night", turns=True, scope=ROUTED)
    async with db.write("test: taken on") as unit:
        run_id = await runs.start(unit, "nightly")
        await queue.oblige(
            unit, parent.id, NIGHT_PASS, f"{parent.id}:pass:{taken.key}",
            {"pass": int(taken.key), "charged": True}, run_id=run_id,
        )  # fmt: skip
    read_wave = fulltext.read_wave

    async def cancelled_as_it_read(*args: Any, **kwargs: Any):
        found = await read_wave(*args, **kwargs)
        async with db.write("test: Ctrl-C") as unit:
            await queue.cancel(unit, parent.id)
        return found

    monkeypatch.setattr(fulltext, "read_wave", cancelled_as_it_read)
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())),
        writer.gate(briefs.CONFIG), adopted_only=adopted_only,
    )  # fmt: skip
    with working(Work(taken)):
        result = await w(taken)
    (record,) = await records(conn)
    assert record["error"] == queue.CANCELLED
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE kind <> 'deep'")
    fulltext_runs = await rows(conn, "SELECT id FROM runs WHERE kind = 'fulltext'")
    if adopted_only:
        assert isinstance(result, Settled) and writer.asked == []
        assert found["state"] == "awaiting_text" and fulltext_runs == []
    else:
        assert isinstance(result, Done) and len(writer.asked) == 1
        assert found["state"] == "done" and len(fulltext_runs) == 1
    assert await rows(conn, "SELECT 1 FROM inference_calls WHERE run_id = %s", run_id) == []


async def test_the_passes_step_counts_its_retries_once_they_commit(conn: Session, db, monkeypatch):
    """The unit that makes the failed passes ready again does not commit (the connection lost
    as it commits): the run counts no retry, as none was made ([retry-count])."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'failed', failed_runs = 1 WHERE kind <> 'deep'"
    )
    real = db.write

    @contextlib.asynccontextmanager
    async def write(name: str, *args: Any, **kwargs: Any):
        async with real(name, *args, **kwargs) as unit:
            yield unit
            if name == "retry failed text passes":
                raise psycopg.OperationalError("the connection dropped as it committed")

    monkeypatch.setattr(db, "write", write)
    tonight = steps.Night(parent=0, archived=False)
    async with model_run(db, "nightly", models=Scripted().gate(CONFIG)) as run:
        with pytest.raises(psycopg.OperationalError):
            await steps.text_passes(db, CONFIG, run, night=tonight)
        assert "fulltext_retried" not in run.tally()
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE kind <> 'deep'")
    assert found["state"] == "failed"


async def test_an_automatic_pass_the_night_took_on_waits_until_the_night_routes_it(
    conn: Session, db
):
    """A Brief queued during grading has its record at once, but its attempt is not taken until
    the night's passes step has reconciled the queue (`store.fulltext.routed`): taken before, it
    would run as a normal call on a run of its own, outside the night's batches. Routed, it is
    taken, with the night's standing."""
    parent, run_id, record = await recorded_brief(conn, db, routed=False)
    gate = WorkGate(db)
    assert await take(gate, ["fulltext"]) is None
    async with db.write("test: the passes step routes the night") as unit:
        await fulltext_store.routed(unit, parent.id)
    taken = await take(gate, ["fulltext"])
    assert taken is not None
    async with db.write("test: its standing") as unit:
        standing = await fulltext_store.standing(unit, taken)
    assert standing is not None and (standing.record, standing.run_id) == (record, run_id)


async def test_an_owners_pass_promoted_before_the_night_routes_it_runs_with_the_schedule_off(
    conn: Session, db
):
    """The night took on a Brief, and the owner's Process makes it theirs before the passes
    step has routed the night's records: its attempt, the owner's, is taken at once, and with
    the schedule off it runs, as an ordinary try, rather than end with nothing done and leave
    its record open (review round 1, item 4)."""
    await recorded_brief(conn, db, routed=False)
    async with db.write("test: Process") as unit:
        await fulltext_store.owners_first(unit, [briefs.P.id])
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())),
        writer.gate(briefs.CONFIG), adopted_only=True,
    )  # fmt: skip
    with working(Work(taken)):
        assert isinstance(await w(taken), Done)
    (record,) = await records(conn)
    assert record["outcome"] == "done" and len(writer.asked) == 1


async def past_the_cutoff(conn: Session, parent: WorkItem) -> None:
    await conn.execute(
        "UPDATE work_items SET scope = scope || %s WHERE id = %s",
        (Jsonb({"cutoff": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}), parent.id),
    )


@pytest.mark.parametrize("routed", [True, False])
async def test_a_fresh_attempt_past_the_cutoff_is_the_regular_queues(conn: Session, db, routed):
    """A Brief the night took on during grading, whose cutoff passed before (or as) the passes
    step routed it: a fresh attempt is taken, the routing need no longer holding it, and the
    night lends it nothing, as the night started no fresh try past its cutoff (review round 1,
    item 5)."""
    parent, _, _ = await recorded_brief(conn, db, routed=routed)
    await past_the_cutoff(conn, parent)
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    assert await in_write(conn, fulltext_store.standing, taken) is None


async def test_an_attempt_taken_back_past_the_cutoff_keeps_the_routing_its_claim_was_given(
    conn: Session, db
):
    """An attempt claims its pass before the cutoff, given the night's run and batch deadline,
    which it keeps; serve dies with its try under way, and the cutoff passes. Taken back, it
    keeps that standing, so it looks for the batch its try left on the night's run; a fresh
    attempt then would have none (review round 1, items 4-6)."""
    ahead = datetime.now(UTC) + timedelta(hours=1)
    parent, run_id, record = await recorded_brief(conn, db, batch_until=ahead)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None
    async with db.write("test: its claim") as unit:
        given = await fulltext_store.standing(unit, taken)
        assert await fulltext_store.decide(unit, int(taken.key), LEASE) is not None
        await fulltext_store.attribute(unit, taken.id, given)
    assert given == fulltext_store.Standing(record, parent.id, run_id, ahead)
    (item,) = await rows(conn, "SELECT scope FROM work_items WHERE id = %s", taken.id)
    assert item["scope"]["night"]["record"] == record
    await past_the_cutoff(conn, parent)
    await lapsed(conn)
    assert await gate.take_back(["fulltext"])
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == taken.id
    assert await in_write(conn, fulltext_store.standing, again) == given
    await conn.execute("UPDATE fulltext_passes SET state = 'ready'")  # a fresh try's pass
    assert await in_write(conn, fulltext_store.standing, again) is None
