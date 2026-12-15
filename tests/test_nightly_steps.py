"""The nightly as an Orchestrator of steps, and the lanes around it (docs/plans/a3-lanes.md, P3;
V3 and V4): one nightly at a time; the night's passes as queue work (D2), an automatic try
taken while the night batches sent in its batches outside the lane's slots, each try on a run
of its own, and the digests' wait on a timer; the digests withheld when the night's judging
failed (D8); one record per paper when a Process job and the nightly race; jobs and Deep passes
routed to their lanes; the holds that keep digest writers and intake commands out of a started
night, and background work running in it. On real Postgres; models scripted
(`tests.scripted`)."""

import asyncio
import contextlib
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, LiteralString, cast

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from litwatch import fulltext
from litwatch.archive import ArchiveClient
from litwatch.config import Config, Models, RoleConfig, Schedule
from litwatch.core import Cause, Fit, Verdict
from litwatch.core.fulltext import LEASE
from litwatch.core.work import (
    DEEP_BACKGROUND,
    DEEP_REQUEST,
    NIGHTLY,
    NIGHTLY_COMMAND,
    Level,
    Outcome,
    WorkClass,
    WorkItem,
    command,
)
from litwatch.core.work import step as night_step
from litwatch.fulltext import worker as worker_module
from litwatch.fulltext.worker import TextPassWorker
from litwatch.gates.context import Work, working
from litwatch.gates.database import DatabaseGate, Query, ReadUnit, WriteUnit
from litwatch.gates.work import TryAgain, WorkGate
from litwatch.intake.collect import missed
from litwatch.jobs import commands, nightly, scheduler, steps, worker
from litwatch.jobs.context import model_run
from litwatch.jobs.orchestrator import Turn, Wait
from litwatch.llm import ModelGate
from litwatch.llm import context as llm_context
from litwatch.llm.batches import DRAIN
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import runs, verdicts
from litwatch.store import work as queue
from litwatch.store.calls import tally
from tests import briefs, settling
from tests.conftest import TREE, paper
from tests.fakes import FAST, BatchingProvider, ScriptedProvider
from tests.fakes_http import FakeArchive, mock
from tests.scripted import CLASSIFY, CONFIG, Scripted
from tests.sessions import Session, in_write
from tests.working import (
    QUIET,
    ended,
    nightly_run,
    nightly_workers,
    rollback_from,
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
        "INSERT INTO work_items (kind, key, lane, lasting, not_before) VALUES "
        "('nightly', '2026-12-05T08:00:00+00:00', 'nightly', true, "
        "now() + interval '1 hour')"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, attempts, not_before) VALUES "
        "('command:nightly', 'k', 'owner', 1, now() + interval '1 hour')"
    )
    async with served(db, Config(), models=Scripted().gate(CONFIG)):
        found = await rows(
            conn, "SELECT kind, turns, lane, attempts FROM work_items "
            "WHERE kind IN ('nightly', 'command:nightly') ORDER BY id",
        )  # fmt: skip
        held = await rows(
            conn, "SELECT w.kind, array_agg(h.resource ORDER BY h.resource) AS held "
            "FROM work_items w JOIN work_holds h ON h.item_id = w.id "
            "WHERE w.kind IN ('nightly', 'command:nightly') AND h.exclusive "
            "GROUP BY w.id, w.kind ORDER BY w.id",
        )  # fmt: skip
    assert [tuple(r.values()) for r in found] == [
        ("nightly", True, "nightly", 0),
        ("command:nightly", True, "nightly", 0),
    ]
    assert [tuple(r.values()) for r in held] == [
        ("nightly", ["digests", "nightly"]), ("command:nightly", ["digests", "nightly"])
    ]  # fmt: skip


async def test_serve_starts_afresh_two_nightlies_a_hard_stop_left_claimed(conn: Session, db):
    """A fire and a CLI nightly, each claimed under a hold of its own by the image before P3
    when `serve` was hard-stopped: made parents, both would hold `nightly` at once. Each goes
    back to pending, unclaimed, with no turn run nor run of its own, before it takes the shared
    hold (review round 1, item 3)."""
    for kind in ("nightly", "command:nightly"):
        await conn.execute(
            "WITH i AS (INSERT INTO work_items (kind, key, lane, state, attempts, lease_token, "
            "lease_until, not_before) VALUES (%s, 'k', 'owner', 'running', 1, "
            "gen_random_uuid(), now() - interval '1 minute', now() - interval '1 hour') "
            "RETURNING id) INSERT INTO work_holds (item_id, resource, exclusive) "
            "SELECT id, %s, true FROM i",
            (kind, kind),
        )
    async with db.write("test: serve starts") as unit:
        assert await queue.earlier_nightlies(unit) == 2
    found = await rows(
        conn, "SELECT w.state, w.attempts, w.lease_token, w.run_id, "
        "array_agg(h.resource ORDER BY h.resource) AS held FROM work_items w "
        "JOIN work_holds h ON h.item_id = w.id GROUP BY w.id ORDER BY w.id",
    )  # fmt: skip
    assert [tuple(r.values()) for r in found] == [
        ("pending", 0, None, None, ["digests", "nightly"])
    ] * 2


async def test_serve_gives_open_rows_the_level_of_their_kind_and_priority(conn: Session, db):
    """Rows the image before declared work left (a re-run's chunk with no class) and a Deep
    pass that image made the owner's (its priority raised, its class kept): as `serve` starts,
    each stands at the level of its kind and priority (`core.work.level_of`), the re-run's
    chunk in the background's, the owner's Deep pass in the owner's, a fire in the nightly's."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, priority, work_class, level) VALUES "
        "('job', '1', 'owner', 1, NULL, 0), "
        "('deep', '2', 'passes', 0, 'deep/automatic', 1), "
        "('nightly', 'a fire', 'nightly', 0, NULL, 0)"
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


async def test_a_nightly_with_no_archive_waits_for_no_pass_before_its_digests(
    conn: Session, db, monkeypatch
):
    """No archive reads the passes' texts, so none can run: the parent does not wait for the
    Brief its grade step queued, and the digests go on at once, the wait recorded on their
    step's result with none left (D2)."""
    await seeded(conn)
    quiet(monkeypatch, conn)
    models = briefs.Writer().gate(briefs.CONFIG)
    run_id = await nightly_run(
        db, briefs.CONFIG, models=models, fetch=False, night=night(),
        workers=nightly_workers(db, briefs.CONFIG, models),
    )  # fmt: skip
    (step_,) = await rows(conn, "SELECT result FROM work_items WHERE kind = 'nightly:digests'")
    (brief,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE kind <> 'deep'")
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    waited = step_["result"]["waited"]
    assert waited["left"] == 0 and waited["seconds"] < 30 and brief["state"] != "done"
    assert "digest_wait_ended" not in run["counts"]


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


# -- V3: the night's passes (D2): queue work, batched by the open night --------------------------


OLDER = paper("2610.00078", title="Older, awaiting its text", abstract="Old.", version=1)
ALONE = paper("2610.00079", title="Tried alone first", abstract="Alone.", version=1)
OWNERS = paper("2610.00080", title="The owner's own", abstract="Owner.", version=1)


async def open_night(
    conn: Session, db, *, batch_until: datetime | None = None
) -> tuple[WorkItem, int]:
    """A fire taken, its run open, between its steps: its night begun an hour ago, batching to
    `batch_until` when given. The fire, and its run."""
    parent = await submit(db, NIGHTLY, "a fire", turns=True, lasting=True)
    async with db.write("test: the night's run") as unit:
        run_id = await runs.start(unit, "nightly")
    inputs = {
        "first": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "batch_until": None if batch_until is None else batch_until.isoformat(),
        "passes_batch_until": None if batch_until is None else batch_until.isoformat(),
        "archived": True,
        "digests": True,
        "today": TODAY.isoformat(),
    }
    await conn.execute(
        "UPDATE work_items SET attempts = 1, run_id = %s, scope = %s, "
        "not_before = now() + interval '1 hour' WHERE id = %s",
        (run_id, Jsonb({"inputs": inputs}), parent.id),
    )
    return parent, run_id


async def queued_brief(conn: Session) -> int:
    """P's automatic Brief queued (graded central on the Focus topic), its item pending: its
    pass."""
    await focus_paper(conn)
    await briefs.analysed(conn, "solid")
    await briefs.graded(conn, "central")
    return await pass_id(conn)


async def due_tonight(conn: Session, paper_id: str = briefs.P.id) -> None:
    """The paper, graded central on the Focus topic, a member of its class and listed on the
    night's day (`TODAY`): due in tonight's daily."""
    await conn.execute(
        "INSERT INTO memberships (paper_id, class, member, source, class_version, "
        "paper_revision) VALUES (%s, %s, true, 'classifier', 'x', 1)",
        (paper_id, briefs.FAITH.slug),
    )
    await conn.execute("UPDATE papers SET announced = %s WHERE id = %s", (TODAY, paper_id))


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


async def decided(db, pass_: int, **kwargs: Any) -> fulltext_store.Decision:
    async with db.write("test: an item decides") as unit:
        return await fulltext_store.decide(unit, pass_, LEASE, **kwargs)


def batching(writer: briefs.Writer) -> ModelGate:
    """The `brief` role scripted by `writer` on a provider that batches, as a try sent in a
    night's batches needs: it sends no normal call outside the lane's slots."""
    providers = {
        "anthropic": BatchingProvider("anthropic", writer.respond),
        "openrouter": ScriptedProvider("openrouter", writer.respond),
    }
    return ModelGate(briefs.CONFIG.models, providers, retry_delays=(0.0,), batch_options=FAST)


async def lane_full(conn: Session) -> None:
    """The passes lane's four slots taken by tries running normal calls."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, lease_token, lease_until) "
        "SELECT 'busy', n::text, 'passes', 'running', gen_random_uuid(), "
        "now() + interval '1 hour' FROM generate_series(1, 4) n"
    )


async def a_slot_freed(conn: Session) -> None:
    await conn.execute("DELETE FROM work_items WHERE kind = 'busy' AND key = '1'")


@pytest.mark.parametrize("night_", ["batching", "not batching", "cancelled", "the owner's"])
async def test_an_automatic_try_taken_while_a_night_batches_runs_to_its_deadline_in_no_slot(
    conn: Session, db, night_
):
    """The passes lane's slots full of normal calls: P's automatic Brief, taken while a started
    night batches, is admitted batched, its lease carrying the night's batch deadline, and takes
    no slot, so the owner's Run now on another paper takes the next one freed. A night not
    batching, or one whose cancel is asked, or the owner's own pass: a normal call, which waits
    for a slot (D2, as amended)."""
    deadline = datetime.now(UTC) + timedelta(hours=2)
    parent, _ = await open_night(
        conn, db, batch_until=None if night_ == "not batching" else deadline
    )
    if night_ == "cancelled":
        await conn.execute("UPDATE work_items SET cancel_asked = now() WHERE id = %s", (parent.id,))
    pid = await queued_brief(conn)
    if night_ == "the owner's":
        async with db.write("test: Run now") as unit:
            await fulltext_store.owners_first(unit, [briefs.P.id])
    await lane_full(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    if night_ != "batching":
        assert taken is None
        await a_slot_freed(conn)
        taken = await take(gate, ["fulltext"])
        assert taken is not None and taken.key == str(pid) and taken.batch_until is None
        return
    assert taken is not None and taken.key == str(pid) and taken.batch_until == deadline
    owners = await central(conn, OWNERS)
    async with db.write("test: Run now") as unit:
        await fulltext_store.owners_first(unit, [OWNERS.id])
    assert await take(gate, ["fulltext"]) is None  # the slots still full
    await a_slot_freed(conn)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.key == str(owners) and taken.batch_until is None


async def test_a_batched_try_taken_back_keeps_its_deadline_and_its_next_try_decides_afresh(
    conn: Session, db
):
    """P's automatic Brief taken batched; its process dies and the night ends: taken back once
    its lease lapsed and taken again, or given back as its `serve` stops, it keeps the deadline
    its take gave it, so its Worker finds the batch the first left. Its next try (`again`: its
    text awaited, say) is decided afresh: with no night batching, a normal call."""
    deadline = datetime.now(UTC) + timedelta(hours=2)
    parent, _ = await open_night(conn, db, batch_until=deadline)
    await queued_brief(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.batch_until == deadline
    await conn.execute(
        "UPDATE work_items SET lease_until = now() - interval '1 minute' WHERE id = %s",
        (taken.id,),
    )
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (parent.id,)
    )
    async with db.write("test: lapsed leases") as unit:
        assert [w.id for w in await queue.take_back(unit, ["fulltext"])] == [taken.id]
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == taken.id and again.batch_until == deadline
    async with db.write("test: serve stops") as unit:
        assert await queue.again(unit, again, live=False)
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == taken.id and again.batch_until == deadline
    async with db.write("test: its next try") as unit:
        assert await queue.again(unit, again, after=timedelta(0))
    last = await take(gate, ["fulltext"])
    assert last is not None and last.id == taken.id and last.batch_until is None


@pytest.mark.parametrize("brief_on", ["anthropic", "openrouter"])
async def test_a_night_admits_passes_to_its_batches_only_when_the_briefs_route_batches(
    conn: Session, db, brief_on
):
    """Anthropic batches and serves the night's other roles; the Brief routed to it, or only to
    OpenRouter, which does not batch: the night batches either way, but only with the first are
    its automatic Briefs admitted to its batches, outside the passes lane's slots. A Brief sent
    as a normal call waits for a slot like any other (review round 1, item 20)."""
    config = Config(models=Models(brief=RoleConfig(provider=brief_on, model="test-brief")))
    providers = {
        "anthropic": BatchingProvider("anthropic", lambda *_: "{}"),
        "openrouter": ScriptedProvider("openrouter", lambda *_: "{}"),
    }
    models = ModelGate(config.models, providers)
    start, end = datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC) + timedelta(hours=2)
    parent, _ = await open_night(conn, db)
    async with db.write("test: the first turn") as unit:
        turn = cast(Any, SimpleNamespace(
            unit=unit, item=SimpleNamespace(scope={"night": [start.isoformat(), end.isoformat()]})
        ))  # fmt: skip
        inputs = await nightly._inputs(turn, config, models)
    assert inputs["batch_until"] == end.isoformat()
    await conn.execute(
        "UPDATE work_items SET scope = %s WHERE id = %s", (Jsonb({"inputs": inputs}), parent.id)
    )
    pid = await queued_brief(conn)
    await lane_full(conn)
    taken = await take(WorkGate(db), ["fulltext"])
    if brief_on == "anthropic":
        assert taken is not None and taken.key == str(pid) and taken.batch_until == end
    else:
        assert inputs["passes_batch_until"] is None and taken is None


@pytest.mark.parametrize("when", ["taken", "taken back"])
async def test_the_owners_request_voids_a_batched_admission_not_yet_started(
    conn: Session, db, when
):
    """P's automatic Brief admitted to the night's batches, the passes lane's slots full; the
    owner asks for P before its try claims the pass: taken, its Worker claims nothing and has it
    admitted again (the gate's `Later`), as the owner's; taken back after its process died, the
    request redeclares it pending. Either way its deadline goes, and it waits for a normal slot
    (review round 1, item 2)."""
    deadline = datetime.now(UTC) + timedelta(hours=2)
    await open_night(conn, db, batch_until=deadline)
    pid = await queued_brief(conn)
    await lane_full(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.batch_until == deadline
    if when == "taken back":
        await conn.execute(
            "UPDATE work_items SET lease_until = now() - interval '1 minute' WHERE id = %s",
            (taken.id,),
        )
        async with db.write("test: lapsed leases") as unit:
            await queue.take_back(unit, ["fulltext"])
    async with db.write("test: the owner asks") as unit:
        await fulltext_store.owners_first(unit, [briefs.P.id])
    if when == "taken":
        writer = briefs.Writer()
        w = TextPassWorker(
            db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), batching(writer)
        )
        with working(Work(taken)):
            later = await w(taken)
        assert later is not None and writer.asked == []
        async with db.write("test: the gate puts it back") as unit:
            assert await queue.again(unit, taken, later.at)
    (item,) = await rows(
        conn, "SELECT state, batch_until, work_class FROM work_items WHERE id = %s", taken.id
    )
    assert (item["state"], item["batch_until"]) == ("pending", None)
    assert item["work_class"] == "fulltext/request"
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    assert found["state"] != "running"
    assert await take(gate, ["fulltext"]) is None  # no slot
    await a_slot_freed(conn)
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == taken.id and again.batch_until is None


async def test_a_batched_try_that_would_make_a_normal_call_takes_the_lanes_admission_first(
    conn: Session, db
):
    """P's automatic Brief is admitted to the night's batches, the passes lane's slots full;
    its route makes a normal call (its provider does not batch). Its try sends nothing, gives
    its pass back and is put back to take a slot of the lane, its calls normal while the night
    still batches; once a slot frees, it writes the Brief (review round 2 of P3e, item 10)."""
    deadline = datetime.now(UTC) + timedelta(hours=2)
    await open_night(conn, db, batch_until=deadline)
    pid = await queued_brief(conn)
    await lane_full(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.batch_until == deadline
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), writer.gate(briefs.CONFIG)
    )
    with working(Work(taken)):
        later = await w(taken)
    assert later is not None and writer.asked == []
    async with db.write("test: the gate puts it back") as unit:
        assert await queue.again(unit, taken, later.at)
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    assert found["state"] != "running"
    assert await take(gate, ["fulltext"]) is None  # no slot
    await a_slot_freed(conn)
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == taken.id and again.batch_until is None
    with working(Work(again)):
        await w(again)
    assert len(writer.asked) == 1
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    assert found["state"] == "done"


@pytest.mark.parametrize("started", [True, False])
async def test_with_the_schedule_off_a_started_try_resumes_after_its_night(
    conn: Session, db, started
):
    """The schedule off: a CLI night's batched try of P's Brief claimed the pass, and its
    `serve` died; the night ended meanwhile. Taken back and taken again, it resumes and writes
    the Brief. A try that never claimed its pass, with no night, does nothing (`nights_only`
    gates fresh automatic work only; review round 1, item 12)."""
    deadline = datetime.now(UTC) + timedelta(hours=2)
    parent, _ = await open_night(conn, db, batch_until=deadline)
    pid = await queued_brief(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None
    if started:
        await conn.execute(
            "UPDATE fulltext_passes SET state = 'running', tried_at = now() - interval '3 hours', "
            "lease_until = now() - interval '1 minute' WHERE id = %s",
            (pid,),
        )
    await conn.execute(
        "UPDATE work_items SET lease_until = now() - interval '1 minute' WHERE id = %s",
        (taken.id,),
    )
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done' WHERE id = %s", (parent.id,)
    )
    async with db.write("test: lapsed leases") as unit:
        await queue.take_back(unit, ["fulltext"])
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == taken.id
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), batching(writer),
        nights_only=True,
    )  # fmt: skip
    with working(Work(again)):
        await w(again)
    assert len(writer.asked) == (1 if started else 0)


@pytest.mark.parametrize("batched", [True, False])
async def test_the_worker_sends_a_batched_try_to_its_deadline_on_a_run_of_its_own(
    conn: Session, db, monkeypatch, batched
):
    """The Worker reads the lease, not the night: P's Brief taken batched claims its pass past
    the deadline and the batches' drain, and is tried under the deadline (`llm.context`), its
    reads under the batched tries' allowance; taken as a normal call, it claims for `LEASE`,
    under no deadline. Either way the try bills a `fulltext` run of its own, not the night's."""
    deadline = datetime.now(UTC) + timedelta(hours=2)
    _, run_id = await open_night(conn, db, batch_until=deadline if batched else None)
    pid = await queued_brief(conn)
    seen: list[tuple[datetime | None, bool, timedelta]] = []
    wave = fulltext.wave

    async def watched(*args: Any, **kwargs: Any):
        (claim,) = await rows(
            conn, "SELECT lease_until - tried_at AS lease FROM fulltext_passes WHERE id = %s", pid
        )
        seen.append((llm_context.current().deadline, kwargs["batched"], claim["lease"]))
        return await wave(*args, **kwargs)

    monkeypatch.setattr(fulltext, "wave", watched)
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), batching(writer)
    )
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None
    with working(Work(taken)):
        await w(taken)
    ((until_, sent_batched, lease),) = seen
    if batched:
        assert (until_, sent_batched) == (deadline, True)
        assert lease > timedelta(hours=2) + DRAIN
    else:
        assert (until_, sent_batched, lease) == (None, False, LEASE)
    (night_run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    (own,) = await rows(conn, "SELECT counts FROM runs WHERE kind = 'fulltext'")
    assert "briefs_written" not in (night_run["counts"] or {})
    assert own["counts"]["briefs_written"] == 1 and len(writer.asked) == 1


async def test_the_passes_step_counts_its_reconcile_and_retries_once_across_replay(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch
):
    """The passes step shows progress during its sweeps, then counts them once on the step
    and the run. A replay reconciles again and leaves a pass the night has since failed."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    for candidate in (OLDER, ALONE, OWNERS):
        await central(conn, candidate)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'failed', failed_runs = 1 WHERE id = %s", (pid,)
    )
    kind = night_step("passes")
    item = await submit(
        db, kind, f"{parent.id}:passes", parent=parent.id, lasting=True,
        scope={"run_id": run_id, "night": {"deadline": None, "limit": None}},
    )  # fmt: skip
    worker = nightly.StepWorker(db, CONFIG, Scripted().gate(CONFIG), "passes", archived=False)
    write = db.write
    observed: list[tuple[str, datetime | None]] = []
    first: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def observe(name: str, *args: Any, **kwargs: Any):
        async with write(name, *args, **kwargs) as unit:
            yield unit
        if name in {"settle papers", "text passes: items"}:
            (progress,) = await rows(
                conn, "SELECT progress_at FROM work_items WHERE id = %s", item.id
            )
            observed.append((name, progress["progress_at"]))

    async def attempt(taken: WorkItem):
        result = await worker(taken)
        if not first:
            (record,) = await rows(
                conn, "SELECT progress, progress_at FROM work_items WHERE id = %s", item.id
            )
            (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
            first.update(record, **counted)
            await conn.execute("UPDATE fulltext_passes SET state = 'failed' WHERE id = %s", (pid,))
            raise TryAgain("test: retry after the sweep committed")
        return result

    monkeypatch.setattr(db, "write", observe)
    monkeypatch.setattr(steps.word, "CHUNK", 2)
    monkeypatch.setattr(steps, "_PASS_PROGRESS_CHUNK", 2)
    async with serving(WorkGate(db), {kind.kind: attempt}):
        await until(ended(db, item.id), "the passes step finishes after replay")

    (finished,) = await rows(
        conn, "SELECT progress, attempts, outcome, result FROM work_items WHERE id = %s", item.id
    )
    (second,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    counts = {"fulltext_reconciled": 4, "fulltext_retried": 1}
    assert first["progress"] == finished["progress"] == counts
    assert first["counts"] == counts
    assert second["counts"] == first["counts"] and found["state"] == "failed"
    assert (finished["outcome"], finished["attempts"], finished["result"]["counts"]) == (
        "done", 2, {},
    )  # fmt: skip
    names, stamps = zip(*observed[:5], strict=True)
    assert names == ("settle papers",) * 2 + ("text passes: items",) * 3
    reconciled_first, reconciled_last, submitted_one, submitted_chunk, submitted_last = stamps
    assert reconciled_last == submitted_one
    assert reconciled_first is not None and reconciled_last is not None
    assert submitted_chunk is not None and submitted_last is not None
    assert reconciled_first < reconciled_last < submitted_chunk < submitted_last
    assert submitted_last < first["progress_at"]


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
            if name == "text passes: retry":
                raise psycopg.OperationalError("the connection dropped as it committed")

    run = cast(Any, SimpleNamespace(run_id=run_id, add=lambda *args: None))
    with monkeypatch.context() as patched:
        patched.setattr(db, "write", write)
        with pytest.raises(psycopg.OperationalError):
            await steps.text_passes(db, CONFIG, run, night=parent.id)
    (found,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert found["state"] == "failed" and "fulltext_retried" not in (counted["counts"] or {})
    await steps.text_passes(db, CONFIG, run, night=parent.id)
    (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert counted["counts"]["fulltext_retried"] == 1


async def test_the_passes_step_takes_back_an_earlier_images_long_claims_not_a_batched_try(
    conn: Session, db, monkeypatch
):
    """An image before batched the night's passes inline, claiming each past its batch
    deadline with no item running it: the passes step ends those claims, counted on the night's
    run as they end, so the step failing after and tried again counts them once, their retry
    data kept, and the pass's item takes it over. A try of this image sent in a night's
    batches, its item running, it leaves to its try."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'running', tried_at = now() - interval '1 hour', "
        "unusable_runs = 1, last_error = 'no usable answer', "
        "lease_until = now() + interval '5 hours' WHERE id = %s",
        (pid,),
    )
    run = cast(Any, SimpleNamespace(run_id=run_id, add=lambda *a: None))
    candidates = steps.fulltext_store.candidates

    async def dropped(*args: Any, **kwargs: Any) -> Any:
        raise psycopg.OperationalError("the connection dropped")

    with monkeypatch.context() as patched:
        patched.setattr(steps.fulltext_store, "candidates", dropped)
        with pytest.raises(psycopg.OperationalError):
            await steps.text_passes(db, CONFIG, run, night=parent.id, archived=False)
    assert steps.fulltext_store.candidates is candidates
    await steps.text_passes(db, CONFIG, run, night=parent.id, archived=False)
    (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert counted["counts"]["fulltext_taken_back"] == 1
    taken = await take(WorkGate(db), ["fulltext"])
    assert taken is not None and taken.key == str(pid)
    assert (await decided(db, pid)).claimed is not None  # its item takes it over
    (found,) = await rows(
        conn, "SELECT unusable_runs, last_error FROM fulltext_passes WHERE id = %s", pid
    )
    assert (found["unusable_runs"], found["last_error"]) == (1, "no usable answer")
    await conn.execute(  # claimed as a batched try is, its item running
        "UPDATE fulltext_passes SET tried_at = now(), lease_until = now() + interval '5 hours' "
        "WHERE id = %s",
        (pid,),
    )
    await steps.text_passes(db, CONFIG, run, night=parent.id, archived=False)
    (counted,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert counted["counts"]["fulltext_taken_back"] == 1


@pytest.mark.parametrize("whose", ["automatic, no night", "automatic, a night", "the owner's"])
async def test_with_the_schedule_off_an_automatic_pass_runs_only_while_a_nightly_runs(
    conn: Session, db, whose
):
    """With the schedule off only a CLI nightly runs, and the automatic passes with it: P's
    automatic Brief, its item taken with no nightly started, ends unrun, to be submitted again
    by the next nightly's passes step; with one started it is tried. The owner's is tried at
    once wherever its Worker runs."""
    if whose == "automatic, a night":
        await open_night(conn, db)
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
    if whose == "automatic, no night":
        assert found["state"] != "done" and writer.asked == []
    else:
        assert found["state"] == "done" and len(writer.asked) == 1


# -- V3: the digests' wait, on a timer (D2) -------------------------------------------------------


async def a_turn(db, parent: WorkItem) -> WorkItem:
    """The parent's item as it stands, for a turn of it."""
    async with db.read("test: the parent") as unit:
        item = await queue.get(unit, parent.id)
    assert item is not None
    return item


async def looked(db, parent: WorkItem, run_id: int, cutoff: datetime) -> dict[str, Any] | Wait:
    """One turn of the parent's wait for the digests' passes against `cutoff`, in a unit of its
    own that commits: what it fixed, or the `Wait` it raised to look again."""
    item = await a_turn(db, parent)
    async with db.write("test: the parent's turn", taxonomy="shared") as unit:
        turn = await Turn.begin(unit, item)
        try:
            return await nightly._waited(turn, run_id, item.scope["inputs"], cutoff)
        except Wait as exc:
            return exc


async def test_the_digests_wait_looks_again_until_the_passes_it_waits_for_have_run(
    conn: Session, db
):
    """P's Brief, queued since the night's first run, still to run: the parent looks again
    after `WAIT_TICK`, never past the cutoff. Once it has run, the wait ends with none left,
    fixed for every later turn, and nothing counted on the run (D2)."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await due_tonight(conn)
    cutoff = datetime.now(UTC) + timedelta(hours=1)
    first = await looked(db, parent, run_id, cutoff)
    assert isinstance(first, Wait) and first.until is not None
    assert first.until <= datetime.now(UTC) + nightly.WAIT_TICK
    near = datetime.now(UTC) + timedelta(seconds=5)
    capped = await looked(db, parent, run_id, near)
    assert isinstance(capped, Wait) and capped.until == near
    await conn.execute("UPDATE fulltext_passes SET state = 'done' WHERE id = %s", (pid,))
    over = await looked(db, parent, run_id, cutoff)
    assert isinstance(over, dict) and over["left"] == 0 and over["seconds"] >= 0
    await conn.execute("UPDATE fulltext_passes SET state = 'ready' WHERE id = %s", (pid,))
    assert await looked(db, parent, run_id, cutoff) == over  # a replay reads what was fixed
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert "digest_wait_ended" not in (run["counts"] or {})


@pytest.mark.parametrize(
    "pass_", ["still to start", "running", "started after the cutoff", "running past the drain"]
)
async def test_past_the_cutoff_the_digests_wait_only_for_passes_already_running(
    conn: Session, db, pass_
):
    """Past the cutoff the parent waits no longer for a pass still to start, nor for one whose
    try started after the cutoff: the digests go on, with it counted left and
    `digest_wait_ended` on the run. One running at the cutoff it waits for, looking again, for
    at most `DRAIN` past the cutoff (D2; review round 1, item 16)."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await due_tonight(conn)
    ago = timedelta(minutes=1) + (DRAIN if pass_ == "running past the drain" else timedelta(0))
    cutoff = datetime.now(UTC) - ago
    if pass_ != "still to start":
        tried = cutoff + (timedelta(seconds=30) if pass_ == "started after the cutoff" else -ago)
        await conn.execute(
            "UPDATE fulltext_passes SET state = 'running', tried_at = %s, "
            "lease_until = now() + interval '30 minutes' WHERE id = %s",
            (tried, pid),
        )
    found = await looked(db, parent, run_id, cutoff)
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    if pass_ == "running":
        assert isinstance(found, Wait) and found.until is not None
        assert datetime.now(UTC) < found.until <= cutoff + DRAIN
        assert "digest_wait_ended" not in (run["counts"] or {})
        return
    assert isinstance(found, dict) and found["left"] == 1
    assert run["counts"]["digest_wait_ended"] == 1


@pytest.mark.parametrize(
    "claimed", ["before the cutoff", "before it, queued 8 days ago", "after it"]
)
async def test_past_the_cutoff_the_wait_keeps_a_batched_pass_given_back_for_normal_calls(
    conn: Session, db, claimed
):
    """P's automatic Brief, tried in the night's batches, would make a normal call, so its try
    gives the pass back, ready, its text read, to take the lane's admission. Claimed before the
    cutoff, the parent still waits for it past the cutoff, given back and claimed again alike,
    until it ends, however long ago it was queued; one first claimed after the cutoff it does
    not wait for (PR #210, bot round 1, and the review after it, item 2)."""
    parent, run_id = await open_night(conn, db, batch_until=datetime.now(UTC) + timedelta(hours=2))
    pid = await queued_brief(conn)
    await due_tonight(conn)
    if claimed == "before it, queued 8 days ago":
        await conn.execute(
            "UPDATE fulltext_passes SET queued_at = now() - interval '8 days' WHERE id = %s", (pid,)
        )
    early = datetime.now(UTC) - timedelta(seconds=1)
    await lane_full(conn)
    gate = WorkGate(db)
    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.batch_until is not None
    writer = briefs.Writer()
    w = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(briefs.ready(FakeArchive())), writer.gate(briefs.CONFIG)
    )
    with working(Work(taken)):
        later = await w(taken)
    assert later is not None and writer.asked == []
    async with db.write("test: the gate puts it back") as unit:
        assert await queue.again(unit, taken, later.at)
    (given,) = await rows(conn, "SELECT state FROM fulltext_passes WHERE id = %s", pid)
    assert given["state"] == "ready"
    cutoff = early if claimed == "after it" else datetime.now(UTC)
    found = await looked(db, parent, run_id, cutoff)
    if claimed == "after it":
        assert isinstance(found, dict) and found["left"] == 1
        return
    assert isinstance(found, Wait)
    await conn.execute(  # its next try, admitted as the lane's, claims it after the cutoff
        "UPDATE fulltext_passes SET state = 'running', tried_at = now(), "
        "lease_until = now() + interval '30 minutes' WHERE id = %s",
        (pid,),
    )
    assert isinstance(await looked(db, parent, run_id, cutoff), Wait)
    await conn.execute("UPDATE fulltext_passes SET state = 'done' WHERE id = %s", (pid,))
    over = await looked(db, parent, run_id, cutoff)
    assert isinstance(over, dict) and over["left"] == 0


@pytest.mark.parametrize("image", ["this", "an earlier"])
async def test_past_the_cutoff_the_wait_keeps_a_pass_taken_over_from_a_try_begun_before_it(
    conn: Session, db, image
):
    """P's Brief claimed before the cutoff by a try whose `serve` then died: taken over after
    the cutoff once its claim lapsed, the try goes on as the same attempt, begun before the
    cutoff, so the parent still waits for it (PR #210, the review after bot round 1, item 1).
    A claim by an image before `attempt_at` began the attempt at its `tried_at` (the fix check
    on f3e5a921)."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await due_tonight(conn)
    assert (await decided(db, pid)).claimed is not None
    cutoff = datetime.now(UTC)
    await conn.execute(
        "UPDATE fulltext_passes SET lease_until = now() - interval '1 second', "
        "attempt_at = CASE WHEN %s THEN attempt_at END WHERE id = %s",
        (image == "this", pid),
    )
    assert (await decided(db, pid)).claimed is not None  # taken over after the cutoff
    assert isinstance(await looked(db, parent, run_id, cutoff), Wait)


async def test_past_the_cutoff_the_wait_leaves_a_pass_whose_new_attempt_began_after_it(
    conn: Session, db
):
    """P's Brief, tried before the cutoff, found no text and waits for it: that attempt ended.
    Claimed again after the cutoff, its new attempt began after it, so the parent does not
    wait for it (PR #210, the fix check after the review after bot round 1)."""
    parent, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    await due_tonight(conn)
    first = (await decided(db, pid)).claimed
    assert first is not None
    async with db.write("test: no text yet") as unit:
        await fulltext_store.awaiting(unit, first)
    cutoff = datetime.now(UTC)
    assert (await decided(db, pid)).claimed is not None  # its text arrived: tried again
    found = await looked(db, parent, run_id, cutoff)
    assert isinstance(found, dict) and found["left"] == 1


async def test_a_pass_reclaimed_after_its_claim_lapsed_is_held_by_its_new_claim(conn: Session, db):
    """A served `litwatch fulltext` command claims P's Brief whose earlier claim, made long
    ago, lapsed with a hard stop: its claim is a fresh one, of a lease's length, so neither
    the pass's own item nor the nightly's take-back, both looking while the command reads the
    text, takes it over as an abandoned batch claim, and the command writes the Brief
    (PR #210, the fix check after the review after bot round 1)."""
    _, run_id = await open_night(conn, db)
    pid = await queued_brief(conn)
    assert (await decided(db, pid)).claimed is not None
    await conn.execute(
        "UPDATE fulltext_passes SET tried_at = now() - interval '2 hours', "
        "attempt_at = now() - interval '2 hours', lease_until = now() - interval '1 second' "
        "WHERE id = %s",
        (pid,),
    )
    fake, looked_meanwhile = briefs.ready(FakeArchive()), []

    async def reading(request: httpx.Request) -> httpx.Response:
        if not looked_meanwhile:  # claimed by the command, not recorded yet
            found = await decided(db, pid)
            async with db.write("test: the night's take-back", taxonomy="shared") as unit:
                taken_back = await fulltext_store.take_back(unit, LEASE, run_id)
            looked_meanwhile.append((found.claimed, found.held_until is not None, taken_back))
        return fake.handle(request)

    archive = ArchiveClient("http://archive.test", "archive-token", http=mock(reading))
    s = commands.Serving(db, briefs.CONFIG, briefs.Writer().gate(briefs.CONFIG), archive)
    item = await submit(db, command("fulltext"), "the command", scope={"limit": None, "wait": 0})
    taken = await take(WorkGate(db), [command("fulltext").kind])
    assert taken is not None and taken.id == item.id

    class Out:
        async def data(self, data: Any) -> None:
            pass

    with working(Work(taken)):
        done = await commands._fulltext(s, taken, cast(Any, Out()))
    assert looked_meanwhile == [(None, True, 0)]
    assert done.result == [{"data": {"briefs_written": 1}}]
    (b,) = await rows(conn, "SELECT pass_id, text FROM briefs")
    assert (b["pass_id"], b["text"]) == (pid, briefs.BRIEF)


# -- V3: a mixed night, against the base's rules ---------------------------------------------------


@pytest.mark.parametrize("variant", ["digests", "--no-digests"])
async def test_a_mixed_night_tries_its_passes_as_queue_work_each_on_a_run_of_its_own(
    conn: Session, db, monkeypatch, variant
):
    """V3's mixed night: an older Brief awaiting its text; an automatic Focus Brief the grade
    step queues; the owner's Run now on another paper, during the night; a standalone try begun
    before the night that failed, which the night's retry sweep makes ready, counted once on the
    night's run. Each pass is worked by its item, each try on a `fulltext` run of its own, the
    owner's at once; the digests wait for the passes of the papers they take, listed on the
    night's day, whenever queued, the owner's too, and go on once they have run. Without
    digests the night does not wait."""
    digests = variant == "digests"
    await seeded(conn)
    await central(conn, ALONE)
    today = datetime.now(briefs.CONFIG.schedule.zone).date()
    await conn.execute(
        "UPDATE papers SET announced = %s WHERE id = ANY(%s)",
        (today, [briefs.P.id, ALONE.id, OLDER.id, OWNERS.id]),
    )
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
    fake = briefs.ready(FakeArchive())
    fake.texts.update({p.id: (1, briefs.BODY) for p in (OLDER, ALONE, OWNERS)})
    soon = timedelta(milliseconds=200)
    monkeypatch.setattr(fulltext_store, "TEXT_WAIT", soon)
    monkeypatch.setattr(worker_module, "TEXT_WAIT", soon)
    monkeypatch.setattr(nightly, "WAIT_TICK", soon)
    monkeypatch.setattr(steps, "cutoff", lambda *_: datetime.now(UTC) + timedelta(seconds=20))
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
    # The automatic passes only while a nightly runs, so none is tried once the night ends,
    # before the Workers stop: what the night's waits saw is what is read.
    workers["fulltext"] = TextPassWorker(
        db, briefs.CONFIG, briefs.archive(fake), models, nights_only=True
    )
    run_id = await nightly_run(
        db, briefs.CONFIG, models=models, fetch=False, night=night(), with_digests=digests,
        workers=workers,
    )  # fmt: skip
    (counts,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    tally_ = counts["counts"]
    assert tally_["fulltext_retried"] == 1  # the standalone try's failure, retried once
    assert "briefs_written" not in tally_  # each try on a run of its own
    own = [r["counts"] for r in await rows(conn, "SELECT counts FROM runs WHERE kind = 'fulltext'")]
    assert all(c.get("briefs_written", 0) <= 1 for c in own)
    passes = await rows(conn, "SELECT paper_id, state FROM fulltext_passes WHERE kind <> 'deep'")
    states = {r["paper_id"]: r["state"] for r in passes}
    assert states[OWNERS.id] == "done"
    found = await rows(conn, "SELECT result, started_at FROM work_items "
                       "WHERE kind = 'nightly:digests'")  # fmt: skip
    if not digests:
        assert found == []
        return
    (step_,) = found
    assert step_["result"]["waited"]["left"] == 0 and "digest_wait_ended" not in tally_
    assert {states[p.id] for p in (briefs.P, ALONE, OWNERS)} == {"done"}
    # Finished, as the wait reads it, before the digests step began: the pass's own end, which
    # commits before its item's.
    tried = await rows(
        conn, "SELECT finished_at FROM fulltext_passes WHERE paper_id = ANY(%s) "
        "AND kind <> 'deep'", [briefs.P.id, ALONE.id],
    )  # fmt: skip
    assert tried and all(t["finished_at"] < step_["started_at"] for t in tried)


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
    the background, each under a hold of its kind's; the background full, a re-run older than
    a Process job waits and the Process job goes."""
    kinds = {"rerun": {"topic": "agents", "papers": []}, "process": {"papers": [A.id]},
             "digest": {"digest": 1}, "replay": {}}  # fmt: skip
    for kind, scope in kinds.items():  # the re-run first: the oldest
        await in_write(conn, jobs_store.create, kind, scope, 1, "queued", ceiling=1.0)
    found = await rows(
        conn,
        "SELECT j.kind, w.lane, h.resource FROM work_items w JOIN jobs j ON w.key = j.id::text "
        "JOIN work_holds h ON h.item_id = w.id AND h.exclusive WHERE w.kind = %s",
        jobs_store.WORK,
    )
    assert {r["kind"]: (r["lane"], r["resource"]) for r in found} == {
        "process": ("owner", "job:process"), "digest": ("owner", "digests"),
        "rerun": ("background", "job:rerun"), "replay": ("background", "job:replay"),
    }  # fmt: skip
    await conn.execute(  # the background lane full
        "INSERT INTO work_items (kind, key, lane, state, lease_token, lease_until) "
        "SELECT 'busy', n::text, 'background', 'running', gen_random_uuid(), "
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
    await conn.execute(rollback_from("P6"))  # `admission` back, as the chain runs before this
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


# -- V3: the digests withheld when the night's judging failed (D8) --------------------------------


TODAY = date(2026, 12, 8)  # a Tuesday: its dailies, and last week's weeklies if none yet


async def a_quiet_listing(conn: Session) -> None:
    """A paper listed on `TODAY` and dismissed: the day is released, so each active Focus and
    Area topic gets a daily digest, nothing new, without a call; no step has work."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [A])
    await conn.execute("UPDATE papers SET announced = %s, dismissed_at = now()", (TODAY,))


async def judging(db, run: Any, gradings: list[tuple[str, str, bool]]) -> None:
    """What a grade step records with its results: each (paper, topic, failed) of the run's
    grading, in `judged` (D8's evidence), and nothing in the run's counts."""
    async with db.write("test: graded") as unit:
        for paper, topic, failed in gradings:
            await runs.judged(unit, run.run_id, "grade", paper, failed=failed, topic=topic)


GRADINGS = {
    "failed for 2 of 10": [(f"p{n}", "t", n < 2) for n in range(10)],
    "failed for 1 of 10": [(f"p{n}", "t", n < 1) for n in range(10)],
    # one of five papers, graded on two topics each: 1 of 10 gradings, but 1 of 5 papers
    "failed for 1 of 5": [(f"p{n}", t, n == 0 and t == "a") for n in range(5) for t in "ab"],
}


@pytest.mark.parametrize(
    ("grading", "withheld"),
    [
        ("failed", True),
        ("failed for 2 of 10", True),
        ("failed for 1 of 10", False),
        ("failed for 1 of 5", True),
    ],
)
async def test_a_night_whose_grading_failed_writes_no_digests(
    conn: Session, db, monkeypatch, grading, withheld
):
    """The grade step ended failed, or failed on more than 10% of the papers it graded, each
    paper once however many topics it was graded on: the night writes and records no digest,
    runs no digests step, and ends done, its error naming the step and its share. At 10% the bar
    holds and the digests are written (D8). The share is read from what the step recorded with
    its results, not from the run's counts, which it leaves alone here."""
    await a_quiet_listing(conn)

    async def grade(*args: Any, **kwargs: Any) -> None:
        if grading == "failed":
            raise RuntimeError("grading broke")
        await judging(db, args[2], GRADINGS[grading])

    monkeypatch.setattr(steps, "grade", grade)
    run_id = await nightly_run(
        db, CONFIG, models=Scripted().gate(CONFIG), fetch=False, night=None, today=TODAY
    )
    (parent,) = await rows(conn, "SELECT outcome FROM work_items WHERE turns")
    (run,) = await rows(conn, "SELECT error FROM runs WHERE id = %s", run_id)
    found = await rows(conn, "SELECT period, day, state FROM digests")
    stepped = await rows(conn, "SELECT 1 FROM work_items WHERE kind = 'nightly:digests'")
    assert parent["outcome"] == "done"
    if not withheld:
        last_week = TODAY - timedelta(days=TODAY.weekday() + 7)  # none yet: written now
        assert {(d["period"], d["day"], d["state"]) for d in found} == {
            ("day", TODAY, "nothing_new"), ("week", last_week, "nothing_new")
        }  # fmt: skip
        assert run["error"] is None and stepped
        return
    assert found == [] and stepped == []
    share = {
        "failed": "grade failed",
        "failed for 2 of 10": "grade failed for 2 of 10 papers (20%)",
        "failed for 1 of 5": "grade failed for 1 of 5 papers (20%)",
    }[grading]
    assert share in run["error"] and "no digests written" in run["error"]


@pytest.mark.parametrize(("regraded", "withheld"), [(False, True), (True, False)])
async def test_the_share_counts_each_paper_as_its_latest_try_ended(
    conn: Session, db, monkeypatch, regraded, withheld
):
    """The grade step fails on two papers, then loses the database and is tried again, grading
    eight more: two of ten is over the bar, though the second try failed none, so no digest is
    written. When the second try grades one of the two again, and it holds, that paper counts
    once, as graded: one of ten, and the digests are written (D8)."""
    await a_quiet_listing(conn)
    tries = iter([True, False])

    async def grade(*args: Any, **kwargs: Any) -> None:
        if next(tries):
            await judging(db, args[2], [("p0", "t", True), ("p1", "t", True)])
            raise psycopg.OperationalError("the connection dropped")
        again = [("p0", "t", False)] if regraded else []
        await judging(db, args[2], again + [(f"p{n}", "t", False) for n in range(2, 10)])

    monkeypatch.setattr(steps, "grade", grade)
    run_id = await nightly_run(
        db, CONFIG, models=Scripted().gate(CONFIG), fetch=False, night=None, today=TODAY
    )
    (run,) = await rows(conn, "SELECT error FROM runs WHERE id = %s", run_id)
    if withheld:
        assert "grade failed for 2 of 10 papers (20%)" in run["error"]
        assert await rows(conn, "SELECT 1 FROM digests") == []
    else:
        assert run["error"] is None
        assert await rows(conn, "SELECT 1 FROM digests") != []


# A category harvested in part whose live feed was fetched and archived (`intake.collect`).
LIVE: dict[str, Any] = {"complete": False, "source": "atom", "feed_archived": True}


def test_a_weekend_day_has_no_listing_to_miss():
    """arXiv lists nothing on a Saturday or a Sunday: no category's listing of one is missed,
    whatever intake held (D8)."""
    unavailable = {"categories": {"cs.CL": {"complete": False, "source": "unavailable"}}}
    assert missed(unavailable, date(2026, 12, 12)) == []
    assert missed(unavailable, date(2026, 12, 13)) == []
    assert missed(unavailable, date(2026, 12, 11)) == ["cs.CL"]


@pytest.mark.parametrize(
    ("category", "withheld"),
    [
        ({"complete": False, "source": "unavailable", "cached_feed_dates": []}, True),
        ({"complete": False, "source": "atom-cache", "cached_feed_dates": ["2026-12-07"]}, True),
        ({"complete": False, "source": "atom-cache", "cached_feed_dates": ["2026-12-08"]}, False),
        (LIVE | {"feed_dates": ["2026-12-07"], "cached_feed_dates": ["2026-12-07"]}, True),
        (LIVE | {"feed_dates": ["2026-12-08"], "cached_feed_dates": ["2026-12-08"]}, False),
        (LIVE | {"feed_dates": [], "cached_feed_dates": ["2026-12-07"]}, False),
        ({"complete": True}, False),
    ],
)
async def test_a_night_whose_intake_may_have_missed_the_listing_writes_no_digests(
    conn: Session, db, monkeypatch, category, withheld
):
    """Intake harvested cs.CL only in part, and holds no feed, live or cached, of the night's
    day (none, a cache of the day before, a live feed fetched before the day's announcement):
    what arrived is still judged, but the night writes no digest, its error naming the day and
    the category. A feed of that day, cached or live, an empty live feed (a quiet day: arXiv
    announced nothing) or a complete harvest covers it, and the digests are written (D8)."""
    from types import SimpleNamespace  # noqa: PLC0415

    await a_quiet_listing(conn)

    async def collect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        details = {"status": "partial", "categories": {"cs.CL": category}}
        return SimpleNamespace(fetched=0, inserted=0, updated=0, details=details, rewritten=[])

    monkeypatch.setattr(steps.intake, "collect", collect)
    monkeypatch.setattr(steps.archive_integration, "harvester", lambda config: None)
    run_id = await nightly_run(
        db, CONFIG, models=Scripted().gate(CONFIG), fetch=True, night=None, today=TODAY
    )
    (run,) = await rows(conn, "SELECT error FROM runs WHERE id = %s", run_id)
    kinds = {r["kind"] for r in await rows(conn, "SELECT kind FROM work_items")}
    assert {"nightly:classify", "nightly:grade"} <= kinds
    if withheld:
        assert "intake may have missed 2026-12-08's listing of cs.CL" in run["error"]
        assert await rows(conn, "SELECT 1 FROM digests") == []
        assert "nightly:digests" not in kinds
    else:
        assert run["error"] is None
        assert await rows(conn, "SELECT 1 FROM digests") != []


# -- Review rounds: the night's passes, its close and its records ---------------------------------


async def test_a_takes_lookups_plan_with_indexes_while_a_night_batches(
    conn: Session, db, monkeypatch
):
    """P26: the take of a text pass's attempt while a night batches, which reads the started
    nightly's batch deadline and the lane's normal calls, plans its reads of `work_items` and
    `fulltext_passes` with an index when sequential scans are off, among months of ended
    nightlies and steps."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, outcome, ended_at, turns, "
        "lasting) SELECT 'nightly', 'fire ' || n, 'nightly', 'ended', 'done', now(), "
        "true, true FROM generate_series(1, 1500) n"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, outcome, ended_at, lasting, "
        "parent_id) SELECT 'nightly:' || s, p.id || ':' || s, 'nightly', "
        "'ended', 'done', now(), true, p.id FROM work_items p, "
        "unnest(ARRAY['intake', 'classify', 'grade']) s WHERE p.kind = 'nightly'"
    )
    await open_night(conn, db, batch_until=datetime.now(UTC) + timedelta(hours=2))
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
            taken = await queue.take(unit, ["fulltext"], timedelta(minutes=3))
            assert taken is not None and taken.batch_until is not None
    async with db.write("plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        for query, params in asked:
            found = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
            plan = "\n".join(r["QUERY PLAN"] for r in found)
            assert "Seq Scan on work_items" not in plan, plan
            assert "Seq Scan on fulltext_passes" not in plan, plan


async def test_a_cancel_after_the_take_ends_the_nightly_with_no_step(conn: Session, db):
    """The owner's cancel commits after the gate took the CLI's nightly: its turn reads it
    under the parent's lock and takes the cancel's path, no step submitted."""
    kind = NIGHTLY_COMMAND.kind
    parent = await submit(
        db, NIGHTLY_COMMAND, "the night", turns=True,
        scope=nightly.scope(fetch=False, digests=False),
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


async def rolled_back(conn: Session) -> None:
    """The plan's rollback past P3, as the chain back to the image before A3 runs it: P6's
    statement, which gives items their `admission` again, then P3's."""
    await conn.execute(rollback_from("P6"))
    await conn.execute(rollback_from("P3"))


async def test_the_rollback_folds_the_nights_counts_into_its_run(conn: Session, db):
    """The rollback step closes a started night's run with what its steps counted, as its close
    sums them, once; retallies its calls from the journal, one ended after its last tally
    included (review round 1, item 12); and clears the batch deadline a batched try's item
    carries, which the image before does not read. The started fire ends under a key of its own
    and is submitted again under its own key, due now, as the image before's plain item, whose
    scheduler's catch-up may be over (review round 1 of the cap, item 10)."""
    parent, run_id = await open_night(conn, db, batch_until=datetime.now(UTC) + timedelta(hours=2))
    await queued_brief(conn)
    batched = await take(WorkGate(db), ["fulltext"])
    assert batched is not None and batched.batch_until is not None
    await conn.execute("UPDATE runs SET counts = '{\"fetched\": 5}' WHERE id = %s", (run_id,))
    classify = night_step("classify")
    await submit(db, classify, f"{parent.id}:classify", parent=parent.id, lasting=True)
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done', result = %s "
        "WHERE kind = 'nightly:classify'",
        (Jsonb({"counts": {"classified": 2}, "started": "x"}),),
    )
    await conn.execute(  # a call that ended after the night's last tally
        "INSERT INTO inference_calls (run_id, operation, usage, responded_at) "
        "VALUES (%s, 'classify', %s, now())",
        (run_id, Jsonb({"cost": 0.25})),
    )
    await rolled_back(conn)
    (run,) = await rows(conn, "SELECT counts, error, cost FROM runs WHERE id = %s", run_id)
    calls = {"classify": {"calls": 1, "cost": 0.25}}
    assert run["counts"] == {"fetched": 5, "classified": 2, "calls": calls}
    assert float(run["cost"]) == 0.25
    assert run["error"] == "rolled back to the image before P3"
    (item,) = await rows(conn, "SELECT batch_until FROM work_items WHERE id = %s", batched.id)
    assert item["batch_until"] is None
    (old,) = await rows(conn, "SELECT * FROM work_items WHERE id = %s", parent.id)
    assert (old["state"], old["key"]) == ("ended", f"a fire (P3 {parent.id})")
    (again,) = await rows(
        conn, "SELECT * FROM work_items WHERE kind = 'nightly' AND state <> 'ended'"
    )
    assert (again["key"], again["state"], again["turns"], again["scope"]) == (
        "a fire", "pending", False, {queue.EARLIER_ATTEMPT: True}
    )  # fmt: skip
    assert again["not_before"] <= datetime.now(UTC) and again["run_id"] is None


@pytest.mark.parametrize("close", ["cancelled", "rolled back"])
async def test_the_digests_cutoff_count_is_on_the_run_as_the_parent_fixes_it(
    conn: Session, db, close
):
    """The cutoff stopped the digests' wait with a Brief still to run: the turn that fixes the
    wait counts `digest_wait_ended` on the night's run in its unit, once across replay, so the
    night closed by its cancel or by the rollback keeps it (review round 1 of P3c, item 14)."""
    parent, run_id = await open_night(conn, db)
    await queued_brief(conn)
    await due_tonight(conn)
    for _ in range(2):  # the turn, and a replay
        found = await looked(db, parent, run_id, datetime.now(UTC) - timedelta(minutes=5))
        assert isinstance(found, dict) and found["left"] == 1
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE id = %s", run_id)
    assert run["counts"]["digest_wait_ended"] == 1
    item = await a_turn(db, parent)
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

    parent, run_id = await open_night(conn, db)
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


# -- Review round 2 of P3: the upgrade's marker, the run's live parents ----------------------------


async def test_an_upgraded_fire_the_image_before_attempted_is_not_dropped_as_too_late(
    conn: Session, db
):
    """A fire the image before P3 had taken (an attempt counted) seven hours ago: made a parent
    on upgrade, it keeps a marker, and its first turn's catch-up check does not end it unrun as
    too late, as it ends a fire never attempted (review round 2, item 10)."""
    fired = (datetime.now(UTC) - timedelta(hours=7)).replace(second=0, microsecond=0)
    for at, attempts in ((fired, 1), (fired - timedelta(days=1), 0)):
        await conn.execute(
            "INSERT INTO work_items (kind, key, lane, lasting, attempts, not_before) "
            "VALUES ('nightly', %s, 'nightly', true, %s, %s)",
            (at.isoformat(), attempts, at),
        )
    async with db.write("test: serve starts") as unit:
        assert await queue.earlier_nightlies(unit) == 2
    found = await rows(conn, "SELECT id, scope FROM work_items ORDER BY id")
    assert [queue.EARLIER_ATTEMPT in r["scope"] for r in found] == [True, False]
    schedule = Schedule(enabled=True, timezone="UTC", nightly=f"{fired.minute} {fired.hour} * * *")
    check = scheduler.unserved(CONFIG.model_copy(update={"schedule": schedule}))
    said = []
    for r in found:
        item = await a_turn(db, cast(Any, SimpleNamespace(id=r["id"])))
        async with db.write("test: the fire's first claim") as unit:
            said.append(await check(unit, item))
    assert said[0] is None and said[1] == f"due more than {scheduler.CATCH_UP} ago"


async def test_with_the_schedule_off_an_upgraded_fire_the_image_before_started_goes_on(
    conn: Session, db
):
    """The schedule is off, and the image before P3 had taken a fire due an hour ago: made a
    parent on upgrade, with its marker, neither the startup sweep ends it unrun nor its first
    claim's check, as for a fire this image started (review round 2 of P3e, item 12)."""
    fired = (datetime.now(UTC) - timedelta(hours=1)).replace(second=0, microsecond=0)
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, lasting, attempts, not_before) "
        "VALUES ('nightly', %s, 'nightly', true, 1, %s)",
        (fired.isoformat(), fired),
    )
    async with db.write("test: serve starts") as unit:
        assert await queue.earlier_nightlies(unit) == 1
        assert await queue.end_unstarted(unit, NIGHTLY.kind, [{"say": "not run"}]) == 0
    (r,) = await rows(conn, "SELECT id, state FROM work_items")
    assert r["state"] == "pending"
    schedule = Schedule(enabled=False, timezone="UTC", nightly=f"{fired.minute} {fired.hour} * * *")
    check = scheduler.unserved(CONFIG.model_copy(update={"schedule": schedule}))
    item = await a_turn(db, cast(Any, SimpleNamespace(id=r["id"])))
    async with db.write("test: the fire's first claim") as unit:
        assert await check(unit, item) is None


@pytest.mark.parametrize("later", ["past its catch-up", "after the schedule changed"])
async def test_a_fire_claimed_in_time_runs_on_a_try_after_a_restart(
    conn: Session, db, monkeypatch, later
):
    """A fire due five hours ago is claimed, and its process dies before its first turn
    commits. Its next try comes past its catch-up, or after the schedule changed: it reads the
    decision its claim kept and runs, where deciding again would end it unrun (review round 1
    of P3e, item 11)."""
    fired = (datetime.now(UTC) - timedelta(hours=5)).replace(second=0, microsecond=0)
    schedule = Schedule(enabled=True, timezone="UTC", nightly=f"{fired.minute} {fired.hour} * * *")
    config = CONFIG.model_copy(update={"schedule": schedule})
    async with db.write("test: the fire") as unit:
        fire = await scheduler._submit(unit, NIGHTLY, fired)
    worker = scheduler.nightly_worker(db, config, Scripted().gate(config))
    taken = await take(WorkGate(db), [NIGHTLY.kind], {NIGHTLY.kind: worker})
    assert taken is not None and taken.id == fire.id
    assert (await a_turn(db, taken)).scope[nightly.UNRUN] == ""  # kept with the claim
    if later == "past its catch-up":
        monkeypatch.setattr(scheduler, "CATCH_UP", timedelta(hours=1))
    else:
        other = (fired.hour + 3) % 24
        config = config.model_copy(
            update={"schedule": schedule.model_copy(update={"nightly": f"0 {other} * * *"})}
        )
    body = nightly.body(config, Scripted().gate(config), scheduler.unserved(config))
    item = await a_turn(db, taken)
    async with db.write("test: the next try", taxonomy="shared") as unit:
        with pytest.raises(Wait):  # it runs: its first step submitted, waited on
            await body(await Turn.begin(unit, item))


async def test_a_parent_keeps_alive_only_the_run_it_owns_now(conn: Session, db):
    """A nightly an earlier image opened a run for, made a parent since, and on a run of its own
    now: while it has not ended it keeps that run alive (`runs.ALIVE`), not the earlier one,
    which a dead image left open (review round 2, item 12)."""
    parent, run_id = await open_night(conn, db)
    async with db.write("test: the earlier image's run") as unit:
        earlier = await runs.start(unit, "nightly")
    await conn.execute(
        "UPDATE runs SET work_id = %s WHERE id = ANY(%s)", (parent.id, [run_id, earlier])
    )
    found = await rows(
        conn, f"SELECT r.id FROM runs r WHERE r.id = ANY(%s) AND {runs.ALIVE}", [run_id, earlier]
    )
    assert [r["id"] for r in found] == [run_id]


async def test_sweep_and_cancel_lock_the_step_before_the_parent(conn: Session, db):
    from tests.working import waiting_on_a_lock

    parent, _ = await open_night(conn, db)
    await conn.execute(
        "UPDATE work_items SET kind=%s WHERE id=%s", (NIGHTLY_COMMAND.kind, parent.id)
    )
    step_item = await submit(db, night_step("passes"), "sweep", parent=parent.id)
    ready = asyncio.Event()

    async def sweep():
        await ready.wait()
        async with db.write("sweep", taxonomy="shared") as unit:
            await fulltext_store.night_swept(
                unit, parent.id, reconciled=1, runs=3, step_id=step_item.id
            )

    async def waiting():
        return await waiting_on_a_lock(conn, "SELECT 1 FROM work_items") or await waiting_on_a_lock(
            conn, "UPDATE work_items SET progress"
        )

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(sweep())
        async with db.write("cancel") as unit:
            # Pause cancellation after its first lock while the sweep starts.
            await unit.execute(
                "SELECT 1 FROM work_items WHERE id=%s FOR NO KEY UPDATE", (step_item.id,)
            )
            ready.set()
            await until(waiting, "sweep blocked on the step")
            cancelled = await queue.cancel(unit, parent.id)
            assert cancelled and cancelled.cancel_asked
    (row,) = await rows(conn, "SELECT progress FROM work_items WHERE id=%s", step_item.id)
    assert row["progress"]["fulltext_reconciled"] == 1
