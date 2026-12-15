"""The Work gate (docs/plans/a2-work-gate.md, V1): submission, keys, `not_before`, admission,
leases and their take-back, the fence in write units, heartbeats, settling, stopping, and
waking by NOTIFY or the poll. On real Postgres; where two sessions meet (the fence, a takeover,
a heartbeat, a claim), a test waits on what Postgres shows (a backend waiting on a lock) or on
durable state, under a timeout, never on time alone."""

import asyncio
import contextlib
import functools
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from psycopg.abc import Params

from litwatch.core.work import Hold, ItemState, Mode, Outcome, WorkItem
from litwatch.gates.context import (
    Attribution,
    Work,
    attributed,
    attribution,
    current_work,
    working,
)
from litwatch.gates.database import (
    Cursor,
    DatabaseGate,
    LeaseLostError,
    PoolTimeoutError,
    Query,
    WriteUnit,
)
from litwatch.gates.work import SYSTEM, Done, Later, TerminalError, Worker, WorkGate
from litwatch.store import work as queue
from tests.sessions import Session, sibling, staged
from tests.working import (
    SHORT,
    WAIT,
    declared,
    item,
    passed,
    serving,
    state_is,
    take,
    until,
    waiting_on_a_lock,
)

LONG = timedelta(minutes=5)  # one that does not
# The statement of a claim that waits for another claim (`queue.take`).
CLAIM_LOCK = "SELECT 1 FROM work_claims"


async def submit(
    db: DatabaseGate, kind: str, key: str, *, holds: str | None = None, priority: int = 0,
    **kwargs,
) -> WorkItem:  # fmt: skip
    """Submit an item of a test class of `kind` that holds `holds` (by default its kind)
    exclusive, at `priority` in the owner's level."""
    async with db.write("submit") as unit:
        work = declared(kind, holds=holds, priority=priority)
        return await queue.submit(unit, work, key, **kwargs)


@pytest.fixture
async def probe(conn: Session):
    """A table for a work item's writes."""
    await conn.execute("CREATE TABLE probe (id int PRIMARY KEY)")


async def probed(conn: Session) -> list[int]:
    return [
        r["id"] for r in await (await conn.execute("SELECT id FROM probe ORDER BY id")).fetchall()
    ]


@pytest.fixture
async def other(conn: Session) -> AsyncGenerator[Session]:
    """A second session, as another process's, to hold a row or a claim open."""
    async with await sibling(conn) as session:
        yield session


def finished(event: asyncio.Event) -> Worker:
    """A Worker that sets `event` and is done."""

    async def worker(item: WorkItem) -> None:
        event.set()

    return worker


# -- submitting ------------------------------------------------------------------------------------


async def test_a_submission_commits_with_its_unit_or_not_at_all(conn: Session, db):
    with pytest.raises(RuntimeError, match="the caller's data failed"):
        async with db.write("rolled back") as unit:
            await queue.submit(unit, declared("fulltext"), "1")
            raise RuntimeError("the caller's data failed")
    assert (await (await conn.execute("SELECT count(*) AS n FROM work_items")).fetchone())["n"] == 0

    submitted = await submit(db, "fulltext", "1", scope={"pass": 1})
    assert await item(conn, submitted.id) == submitted
    assert submitted.state == ItemState.PENDING and submitted.scope == {"pass": 1}


async def test_an_open_key_is_the_same_item(conn: Session, db):
    gate = WorkGate(db)
    later = datetime.now(UTC) + timedelta(hours=1)
    first = await submit(db, "fulltext", "7", not_before=later)
    again = await submit(db, "fulltext", "7", not_before=later + timedelta(hours=1))
    assert again.id == first.id and again.not_before == first.not_before
    # Submitted sooner ("run it now"), the pending item is brought forward.
    sooner = await submit(db, "fulltext", "7")
    assert sooner.id == first.id and sooner.not_before < first.not_before

    taken = await take(gate, ["fulltext"])
    assert taken is not None and taken.id == first.id
    async with db.write("end") as unit:
        assert await queue.end(unit, taken, Outcome.DONE)
    assert (await submit(db, "fulltext", "7")).id != first.id  # ended, the key is free


async def test_due_items_are_taken_by_priority_then_by_how_long_they_waited(conn: Session, db):
    gate = WorkGate(db)
    past = datetime.now(UTC) - timedelta(minutes=5)
    await submit(db, "pass", "old", not_before=past, holds="a", priority=1)
    await submit(db, "pass", "urgent", holds="b")
    await submit(db, "pass", "newer", not_before=past + timedelta(minutes=1), holds="c", priority=1)
    await submit(db, "pass", "moved", not_before=past, holds="d", priority=2)
    # Submitted again more urgently (the owner's request), a pending item moves up, and keeps
    # its time; one later than it has keeps it too.
    soon = datetime.now(UTC) + timedelta(hours=1)
    moved = await submit(db, "pass", "moved", not_before=soon, priority=-1)
    assert (moved.priority, moved.not_before) == (-1, past)
    taken = [await take(gate, ["pass"]) for _ in range(4)]
    assert [t.key for t in taken if t] == ["moved", "urgent", "old", "newer"]

    # A resubmission while it runs is kept by the item that takes its key.
    running = taken[0]
    assert running is not None
    await submit(db, "pass", "moved", priority=-3)
    async with db.write("end") as unit:
        assert await queue.end(unit, running, Outcome.DONE)
    successor = await (
        await conn.execute(
            "SELECT priority FROM work_items WHERE key = 'moved' AND state = 'pending'"
        )
    ).fetchone()
    assert successor["priority"] == -3


# A resubmitted item ended done, and the item that took its key.
ENDED_THEN_NEXT = [("ended", "done", None, False), ("pending", None, None, False)]


async def records(conn: Session, key: str) -> list[tuple]:
    """Every item of the key, oldest first: its state, outcome, error and resubmission."""
    rows = await (
        await conn.execute(
            "SELECT state, outcome, error, resubmitted FROM work_items WHERE key = %s ORDER BY id",
            (key,),
        )
    ).fetchall()
    return [(r["state"], r["outcome"], r["error"], r["resubmitted"]) for r in rows]


async def test_a_resubmitted_item_that_ends_leaves_its_record_and_a_successor(conn: Session, db):
    gate = WorkGate(db)
    first = await submit(db, "fulltext", "7", scope={"pass": 7}, holds="text")
    taken = await take(gate, ["fulltext"])
    assert taken is not None
    # The owner's retry while it runs: the same item, marked.
    assert (await submit(db, "fulltext", "7")).id == first.id
    async with db.write("end") as unit:
        assert await queue.end(unit, taken, Outcome.FAILED, error="no text")
    assert await records(conn, "7") == [
        ("ended", "failed", "no text", False),
        ("pending", None, None, False),
    ]
    successor = await take(gate, ["fulltext"])
    assert successor is not None and successor.id != first.id
    assert (successor.scope, successor.attempts) == ({"pass": 7}, 1)
    held = await (
        await conn.execute("SELECT resource FROM work_holds WHERE item_id = %s", (successor.id,))
    ).fetchall()
    assert [h["resource"] for h in held] == ["text"]


async def test_a_resubmission_during_a_claim_marks_the_claimed_item(conn: Session, db, other):
    first = await submit(db, "fulltext", "7")
    async with other.transaction():
        # A claim in flight: the submitter, which finds the item pending, waits for it.
        claimed = await queue.take(staged(other), ["fulltext"], LONG)
        assert claimed is not None
        claimed = await queue.stamp(staged(other), claimed, LONG)
        submitting = asyncio.create_task(submit(db, "fulltext", "7"))
        await until(lambda: waiting_on_a_lock(conn, "SELECT id, kind"), "the submitter waits")
    async with asyncio.timeout(WAIT):
        found = await submitting
    assert (found.id, found.state) == (first.id, ItemState.RUNNING)
    async with db.write("end") as unit:
        assert await queue.end(unit, claimed, Outcome.DONE)
    assert await records(conn, "7") == ENDED_THEN_NEXT


async def test_a_resubmission_open_while_the_item_settles_is_not_lost(conn: Session, db, other):
    gate = WorkGate(db)
    first = await submit(db, "fulltext", "7")
    taken = await take(gate, ["fulltext"])
    assert taken is not None
    async with other.transaction():
        # The owner's retry, not yet committed, while the item's run settles.
        assert (await queue.submit(staged(other), declared("fulltext"), "7")).id == first.id
        settling = asyncio.create_task(
            gate._change("end", lambda u: queue.end(u, taken, Outcome.DONE))
        )
        await until(lambda: waiting_on_a_lock(conn, "SELECT 1 FROM work_items"), "settling waits")
    async with asyncio.timeout(WAIT):
        await settling
    assert await records(conn, "7") == ENDED_THEN_NEXT


async def test_a_resubmitted_item_that_runs_again_stays_one_item(conn: Session, db):
    gate = WorkGate(db, lease=SHORT)
    first = await submit(db, "fulltext", "7")
    soon = datetime.now(UTC) + timedelta(minutes=5)

    async def taken_and_resubmitted(wanted: datetime | None = None) -> WorkItem:
        taken = await take(gate, ["fulltext"])
        assert taken is not None and taken.id == first.id
        await submit(db, "fulltext", "7", not_before=wanted)
        return taken

    # It waits (`Later`): the sooner of the two times.
    taken = await taken_and_resubmitted()
    async with db.write("later") as unit:
        assert await queue.again(unit, taken, datetime.now(UTC) + timedelta(hours=1))
    assert await records(conn, "7") == [("pending", None, None, False)]
    assert (await item(conn, first.id)).not_before < soon

    # It is given back as the gate stops.
    taken = await taken_and_resubmitted()
    async with db.write("give back") as unit:
        assert await queue.again(unit, taken, live=False)
    assert await records(conn, "7") == [("pending", None, None, False)]

    # Its lease expires and it is taken back, a later wish brought forward to now.
    taken = await taken_and_resubmitted(datetime.now(UTC) + timedelta(hours=1))
    await until(lambda: passed(conn, taken.lease_until), "the lease lapsed")
    assert [t.id for t in await gate.take_back(["fulltext"])] == [first.id]
    assert await records(conn, "7") == [("pending", None, None, False)]
    assert (await item(conn, first.id)).not_before < soon
    assert (await take(gate, ["fulltext"])) is not None


async def test_a_scheduled_key_holds_after_its_item_ends(conn: Session, db):
    gate = WorkGate(db)
    # Pending, a submission at another time leaves it as it is.
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    next_fire = await submit(
        db, "nightly", "2026-11-25T02:00+00:00", not_before=tomorrow, lasting=True
    )
    again = await submit(db, "nightly", "2026-11-25T02:00+00:00", lasting=True)
    assert (again.id, again.state, again.not_before) == (next_fire.id, ItemState.PENDING, tomorrow)

    fire = await submit(db, "nightly", "2026-11-24T02:00+00:00", lasting=True)
    taken = await take(gate, ["nightly"])
    assert taken is not None
    assert (await submit(db, "nightly", "2026-11-24T02:00+00:00", lasting=True)).id == fire.id
    async with db.write("end") as unit:
        await queue.end(unit, taken, Outcome.DONE)
    again = await submit(db, "nightly", "2026-11-24T02:00+00:00", lasting=True)
    assert again.id == fire.id and again.state == ItemState.ENDED  # not run again
    assert await take(gate, ["nightly"]) is None


class PausingUnit(WriteUnit):
    """A submitter's unit on a session of its own, which stops before its second lookup of
    the key until `resume` is set, having set `paused`."""

    def __init__(self, conn: Session) -> None:
        super().__init__("submitter", conn, None)
        self.lookups = 0
        self.paused, self.resume = asyncio.Event(), asyncio.Event()

    async def execute(
        self,
        query: Query,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool = False,
    ) -> Cursor:
        if isinstance(query, str) and query.startswith("SELECT id, kind"):
            self.lookups += 1
            if self.lookups == 2:
                self.paused.set()
                await self.resume.wait()
        return await super().execute(query, params, prepare=prepare, binary=binary)


async def test_a_submission_follows_its_key_through_every_handoff(conn: Session, db, other):
    gate = WorkGate(db)
    first = await submit(db, "fulltext", "7")
    taken = await take(gate, ["fulltext"])
    assert taken is not None
    await submit(db, "fulltext", "7")  # resubmitted: its end hands the key to a successor
    async with await sibling(conn) as session:
        submitter = PausingUnit(session)

        async def submitting() -> WorkItem:
            async with session.transaction():
                return await queue.submit(submitter, declared("fulltext"), "7")

        async with other.transaction():
            # The first handoff: the item ends, and its successor takes the key, as the
            # submitter waits for the item's row.
            assert await queue.end(staged(other), taken, Outcome.DONE)
            found = asyncio.create_task(submitting())
            await until(lambda: waiting_on_a_lock(conn, "SELECT id, kind"), "the lookup waits")
        async with asyncio.timeout(WAIT):
            await submitter.paused.wait()  # its insert met the successor
        async with other.transaction():
            # The second: the successor is claimed, resubmitted and ends, as the submitter
            # waits for its row in turn.
            successor = await queue.take(staged(other), ["fulltext"], LONG)
            assert successor is not None and successor.id != first.id
            successor = await queue.stamp(staged(other), successor, LONG)
            await queue.submit(staged(other), declared("fulltext"), "7")
            assert await queue.end(staged(other), successor, Outcome.DONE)
            submitter.resume.set()
            await until(lambda: waiting_on_a_lock(conn, "SELECT id, kind"), "it waits again")
        async with asyncio.timeout(WAIT):
            last = await found
    assert last.state == ItemState.PENDING and last.id not in (first.id, successor.id)
    assert await records(conn, "7") == [ENDED_THEN_NEXT[0]] * 2 + [ENDED_THEN_NEXT[1]]


# -- admission -------------------------------------------------------------------------------------


async def test_items_wait_for_their_not_before(conn: Session, db):
    gate = WorkGate(db, poll=60)
    await submit(db, "fulltext", "later", not_before=datetime.now(UTC) + timedelta(hours=1))
    assert await take(gate, ["fulltext"]) is None

    # A gate asleep wakes when the next `not_before` comes, with no notification or poll.
    async with serving(gate, {"soon": finished(asyncio.Event())}):
        soon = await submit(db, "soon", "1", not_before=datetime.now(UTC) + timedelta(seconds=1))
        # The submission's own notification wakes the gate early; it then sleeps to the time.
        await until(state_is(conn, soon.id, ItemState.ENDED), "the item ran")
    row = await (
        await conn.execute(
            "SELECT started_at >= not_before AS ok FROM work_items WHERE id = %s", (soon.id,)
        )
    ).fetchone()
    assert row["ok"]  # claimed no earlier than its time


async def test_admission_is_one_per_kind(conn: Session, db):
    gate = WorkGate(db)
    await submit(db, "fulltext", "1")
    await submit(db, "fulltext", "2")
    await submit(db, "deep", "1")
    first = await take(gate, ["fulltext"])
    assert first is not None and first.key == "1"
    assert await take(gate, ["fulltext"]) is None
    assert (await take(gate, ["fulltext", "deep"])) is not None  # another kind runs beside it


async def test_admission_is_one_per_integration_for_deliveries(conn: Session, db):
    gate = WorkGate(db)
    await submit(db, "deliver", "webhook:1", holds="deliver:webhook")
    await submit(db, "deliver", "webhook:2", holds="deliver:webhook")
    await submit(db, "deliver", "zotero:1", holds="deliver:zotero")
    taken = [await take(gate, ["deliver"]) for _ in range(3)]
    assert [t.key if t else None for t in taken] == ["webhook:1", "zotero:1", None]


async def test_two_processes_claiming_for_one_admission_get_one(conn: Session, db, other):
    gate = WorkGate(db)
    await submit(db, "deliver", "webhook:1", holds="deliver:webhook")
    await submit(db, "deliver", "webhook:2", holds="deliver:webhook")
    waits = []
    db.observe = lambda gate, op, duration, outcome, detail: waits.append(detail["lock_ms"])
    async with other.transaction():
        # Another process's claim, made and not yet committed.
        mine = await queue.take(staged(other), ["deliver"], LONG)
        assert mine is not None and mine.key == "webhook:1"
        peer = asyncio.create_task(take(gate, ["deliver"]))
        await until(lambda: waiting_on_a_lock(conn, CLAIM_LOCK), "the peer waits")
    async with asyncio.timeout(WAIT):
        assert await peer is None
    assert waits and max(waits) > 0
    running = await (
        await conn.execute("SELECT key FROM work_items WHERE state = 'running'")
    ).fetchall()
    assert [r["key"] for r in running] == ["webhook:1"]


async def test_a_claim_kept_waiting_by_a_peer_starts_its_lease_when_it_wins(
    conn: Session, db, other
):
    gate = WorkGate(db, lease=SHORT)
    await submit(db, "deliver", "webhook:1", holds="deliver:webhook")
    await submit(db, "deliver", "webhook:2", holds="deliver:webhook")
    before = (await (await conn.execute("SELECT clock_timestamp() AS at")).fetchone())["at"]
    async with other.transaction():
        # A peer's claim, held open, then rolled back: the waiting claim, which decides only
        # once it has the claim lock, takes the first in line after it.
        assert await queue.take(staged(other), ["deliver"], LONG) is not None
        peer = asyncio.create_task(take(gate, ["deliver"]))
        await until(lambda: waiting_on_a_lock(conn, CLAIM_LOCK), "the claim waits")
        await until(lambda: passed(conn, before + SHORT), "a lease from before the wait lapsed")
        raise psycopg.Rollback()
    async with asyncio.timeout(WAIT):
        taken = await peer
    assert taken is not None and taken.key == "webhook:1"
    assert not await passed(conn, taken.lease_until)  # live as it starts


# -- lanes (docs/plans/a3-lanes.md, V1) ------------------------------------------------------------


async def running_in(conn: Session, lane: str) -> list[str]:
    rows = await (
        await conn.execute(
            "SELECT kind || ' ' || key AS item FROM work_items "
            "WHERE lane = %s AND state = 'running' ORDER BY id",
            (lane,),
        )
    ).fetchall()
    return [r["item"] for r in rows]


async def test_a_lane_admits_up_to_its_capacity_and_its_admissions_hold_inside_it(
    conn: Session, db
):
    """The passes lane runs four items at once, whichever their admissions: two items of one
    admission still run one at a time, and a full lane holds back no other lane."""
    gate = WorkGate(db)
    await submit(db, "fulltext", "1", holds="fulltext:shared")
    await submit(db, "fulltext", "2", holds="fulltext:shared")
    for n in range(3, 7):
        await submit(db, "fulltext", str(n), holds=f"fulltext:{n}")
    await submit(db, "deliver", "webhook:1", holds="deliver:webhook")
    kinds = ["fulltext", "deliver"]
    taken = [await take(gate, kinds) for _ in range(5)]
    assert [f"{t.kind} {t.key}" if t else None for t in taken] == [
        "fulltext 1",
        "fulltext 3",  # `fulltext 2` waits for `fulltext 1`'s admission
        "fulltext 4",
        "fulltext 5",
        "deliver webhook:1",  # another lane's, though passes is full
    ]
    assert await take(gate, kinds) is None
    assert await running_in(conn, "passes") == [
        "fulltext 1",
        "fulltext 3",
        "fulltext 4",
        "fulltext 5",
    ]

    ended = taken[0]
    assert ended is not None
    async with db.write("end") as unit:
        assert await queue.end(unit, ended, Outcome.DONE)
    again = await take(gate, kinds)  # the lane has room, and `fulltext 2`'s admission is free
    assert again is not None and (again.kind, again.key) == ("fulltext", "2")
    assert await take(gate, kinds) is None


async def test_two_processes_claiming_in_one_lane_never_exceed_its_capacity(
    conn: Session, db, other
):
    """Three passes run; another process claims the fourth and this one claims at once: this
    claim waits for the lane, then finds it full and takes nothing."""
    gate = WorkGate(db)
    for n in range(1, 6):
        await submit(db, "fulltext", str(n), holds=f"fulltext:{n}")
    for _ in range(3):
        assert await take(gate, ["fulltext"]) is not None
    async with other.transaction():
        # Another process's claim, made and not yet committed.
        peers = await queue.take(staged(other), ["fulltext"], LONG)
        assert peers is not None and peers.key == "4"
        mine = asyncio.create_task(take(gate, ["fulltext"]))
        await until(lambda: waiting_on_a_lock(conn, CLAIM_LOCK), "the claim waits for the lane")
    async with asyncio.timeout(WAIT):
        assert await mine is None
    assert await running_in(conn, "passes") == [f"fulltext {n}" for n in range(1, 5)]


async def test_a_gate_waits_for_a_full_lanes_items_as_for_a_taken_admission(conn: Session, db):
    """Due items a full lane holds back are not due to the gate (`wait_seconds`): it sleeps
    until a lease could lapse, rather than looking again every second while the lane is full."""
    gate = WorkGate(db, lease=LONG)
    for n in range(1, 6):
        await submit(db, "fulltext", str(n), holds=f"fulltext:{n}")
    for _ in range(4):
        assert await take(gate, ["fulltext"]) is not None
    async with db.read("next wait") as unit:
        seconds = await queue.wait_seconds(unit, ["fulltext"])
    assert seconds is not None and seconds > LONG.total_seconds() - 60


async def test_the_take_reads_by_its_indexes(conn: Session, db, monkeypatch):
    """`take` runs for every claim, and the gate claims again whenever an item ends, however
    wide a step fans out: its statement must read by an index, not walk the table of every item
    ever run or every hold ever written (P26, R7). Planned with sequential scans off, so the
    plan says which index its predicates allow, on tables as production's stand: mostly ended
    items and their holds, every one of them holding one resource too (an integration's turns
    hold `deliver:archive`, night after night), some pending and running in several lanes, one
    running holding `deliver:archive` exclusive, which keeps the pending ones holding it back,
    and one declaring a need, admitted. Both of the claim's statements, its decision and its
    decision again once the candidate is locked, are planned and run as they stood: what they
    read of the holds is what is held now, not their history."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, outcome, ended_at) "
        "SELECT 'fulltext', n::text, 'passes', 'ended', 'done', now() "
        "FROM generate_series(1, 3000) n"
    )
    await conn.execute(
        "INSERT INTO work_holds (item_id, resource, exclusive) "
        "SELECT id, 'fulltext:' || key, true FROM work_items UNION ALL "
        "SELECT id, 'deliver:archive', false FROM work_items"
    )
    monkeypatch.setitem(
        queue.NEEDS,
        "test-quiet",
        "NOT EXISTS (SELECT 1 FROM work_items n WHERE n.kind = 'test:busy' AND n.state <> 'ended')",
    )
    repeated = declared(
        "fulltext", holds=[Hold("fulltext:{key}"), Hold("deliver:archive", Mode.SHARED)]
    )
    for n in range(3001, 3011):
        async with db.write("submit") as unit:
            await queue.submit(unit, repeated, str(n))
    async with db.write("submit") as unit:
        await queue.submit(unit, declared("fulltext", needs=["test-quiet"]), "needy")
    await submit(db, "job", "1")
    await submit(db, "test:holder", "1", holds="deliver:archive")
    gate = WorkGate(db)
    assert await take(gate, ["job"]) is not None
    assert await take(gate, ["test:holder"]) is not None
    await conn.execute("ANALYZE work_items")
    await conn.execute("ANALYZE work_holds")

    asked: list[tuple[LiteralString, Params | None]] = []
    execute = WriteUnit.execute

    async def recording(self: WriteUnit, query: Query, params: Params | None = None, **kwargs):
        if isinstance(query, str) and query.startswith("WITH"):
            asked.append((cast(LiteralString, query), params))
        return await execute(self, query, params, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(WriteUnit, "execute", recording)
        async with db.write("take") as unit:
            taken = await queue.take(unit, ["fulltext"], LONG)
    assert taken is not None and taken.key == "needy"
    (decided, decided_with), (again, again_with) = asked  # under the claim lock, then locked
    assert "test:busy" in decided and "test:busy" in again  # the need is read
    await conn.execute(  # pending again, as both statements found it
        "UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL "
        "WHERE id = %s",
        (taken.id,),
    )
    for query, params, indexes in (
        (
            decided,
            decided_with,
            (
                "work_items_line",  # the due items, in line
                "work_holds_pkey",  # what each holds, by item
                "work_items_lane_running",  # the running items, and how many of a lane's run
                "work_items_started",  # the parents between turns
                "work_items_key",  # the need's open items of a kind
            ),
        ),
        (
            again,
            again_with,
            (
                "work_items_pkey",  # the candidate, by its id
                "work_holds_pkey",
                "work_items_lane_running",
                "work_items_started",
                "work_items_key",
            ),
        ),
    ):
        async with db.write("plan") as unit:
            await unit.execute("SET LOCAL enable_seqscan = off")
            rows = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
            plan = "\n".join(r["QUERY PLAN"] for r in rows)
        for index in indexes:
            assert index in plan, plan
        assert "Seq Scan on work_items" not in plan, plan
        assert "Seq Scan on work_holds" not in plan, plan
        async with db.write("run") as unit:
            rows = await (
                await unit.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params)
            ).fetchall()
        run = rows[0]["QUERY PLAN"][0]["Plan"]
        assert 0 < _read_of(run, "work_holds") < 100  # the holders' holds, looked up


def _read_of(node: dict, table: str) -> float:
    """The rows a plan's nodes read of `table`, those its filters dropped included (each given
    per loop)."""
    read = 0.0
    if node.get("Relation Name") == table:
        per_loop = sum(
            node.get(count, 0)
            for count in ("Actual Rows", "Rows Removed by Filter", "Rows Removed by Index Recheck")
        )
        read += node.get("Actual Loops", 0) * per_loop
    return read + sum(_read_of(child, table) for child in node.get("Plans", []))


def _compared(node: dict) -> float:
    """The rows a plan's nodes produced or dropped, all tables and loops: what it walked."""
    per_loop = sum(
        node.get(count, 0)
        for count in (
            "Actual Rows", "Rows Removed by Filter", "Rows Removed by Join Filter",
            "Rows Removed by Index Recheck",
        )
    )  # fmt: skip
    return node.get("Actual Loops", 0) * per_loop + sum(
        _compared(child) for child in node.get("Plans", [])
    )


async def test_a_claim_walks_what_is_held_now_and_the_line_up_to_its_pick(
    conn: Session, db, monkeypatch
):
    """P26 at a batching night's width (review round 1, item 1): 100,000 items ever run, those
    holding a shared resource (`deep`, `deliver:archive`) among them, 1,100 text passes running
    batched and 1,100 pending, one running Deep pass holding `deep`, so the 1,100 pending Deep
    passes ahead of the text passes in the line are held back. The claim's decision, its
    decision again once locked and the gate's wait each look up what is held now by resource
    and walk the line only up to what they pick: their rows walked stay far below one
    comparison of every held-back item with every running one."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, outcome, ended_at) "
        "SELECT CASE WHEN n % 2 = 0 THEN 'fulltext' ELSE 'deep' END, 'old ' || n, "
        "'passes', 'ended', "
        "'done', now() FROM generate_series(1, 100000) n"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, lease_token, lease_until, "
        "batch_until, level, priority, work_class) SELECT 'fulltext', 'run ' || n, "
        "'passes', 'running', gen_random_uuid(), now() + interval '1 hour', "
        "now() + interval '2 hours', 1, 0, 'fulltext/automatic' FROM generate_series(1, 1100) n"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, state, lease_token, lease_until, "
        "level, work_class) VALUES ('deep', 'reading', 'passes', 'running', "
        "gen_random_uuid(), now() + interval '1 hour', 1, 'deep/automatic')"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, level, priority, work_class, "
        "not_before) SELECT 'deep', 'held ' || n, 'passes', 1, 0, 'deep/automatic', "
        "now() - interval '1 day' FROM generate_series(1, 1100) n"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, lane, level, priority, work_class, "
        "not_before) SELECT 'fulltext', 'due ' || n, 'passes', 1, 0, "
        "'fulltext/automatic', now() - interval '1 minute' * n FROM generate_series(1, 1100) n"
    )
    await conn.execute(
        "INSERT INTO work_holds (item_id, resource, exclusive) "
        "SELECT id, CASE WHEN kind = 'deep' THEN 'deep' ELSE 'fulltext:' || key END, true "
        "FROM work_items UNION ALL "
        "SELECT id, 'deliver:archive', false FROM work_items WHERE kind = 'deep'"
    )
    await conn.execute(
        "WITH i AS (INSERT INTO work_items (kind, key, lane, turns, attempts, not_before, scope, "
        "level) VALUES ('nightly', 'a fire', 'nightly', true, 1, "
        "now() + interval '1 hour', jsonb_build_object('inputs', jsonb_build_object("
        "'batch_until', now() + interval '2 hours', 'passes_batch_until', "
        "now() + interval '2 hours')), 1) RETURNING id) "
        "INSERT INTO work_holds (item_id, resource, exclusive) "
        "SELECT id, r, true FROM i, unnest(ARRAY['nightly', 'digests']) r"
    )
    await conn.execute("ANALYZE work_items")
    await conn.execute("ANALYZE work_holds")

    asked: list[tuple[LiteralString, Params | None]] = []
    execute = WriteUnit.execute

    async def recording(self: WriteUnit, query: Query, params: Params | None = None, **kwargs):
        if isinstance(query, str) and query.startswith("WITH"):
            asked.append((cast(LiteralString, query), params))
        return await execute(self, query, params, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(WriteUnit, "execute", recording)
        async with db.write("take") as unit:
            taken = await queue.take(unit, ["fulltext", "deep"], LONG)
        async with db.write("wait") as unit:
            await queue.wait_seconds(unit, ["fulltext", "deep"])
    assert taken is not None and taken.key == "due 1100"  # waited longest
    await conn.execute(  # pending again, as the statements found it
        "UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL, "
        "batch_until = NULL WHERE id = %s",
        (taken.id,),
    )
    assert len(asked) == 3  # decided, decided again, the wait
    walks = []
    for query, params in asked:
        async with db.write("run") as unit:
            rows = await (
                await unit.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params)
            ).fetchall()
        run = rows[0]["QUERY PLAN"][0]
        walked = _compared(run["Plan"])
        print(f"walked {walked:.0f} in {run['Execution Time']:.1f} ms")  # noqa: T201
        walks.append(walked)
    assert max(walks) < 20_000, walks  # 1,100 x 1,100 is 1,210,000


# -- the pool's shares (docs/plans/a3-lanes.md, V1) ------------------------------------------------


@contextlib.asynccontextmanager
async def holding(opens: Sequence[Callable[[], contextlib.AbstractAsyncContextManager]]):
    """Each of `opens` opened in a task of its own, all held open for the block; the first that
    fails to open is raised."""
    leave = asyncio.Event()
    entered = [asyncio.Event() for _ in opens]

    async def hold(opening, entered: asyncio.Event) -> None:
        async with opening():
            entered.set()
            await leave.wait()

    tasks = [asyncio.create_task(hold(o, e)) for o, e in zip(opens, entered, strict=True)]
    try:
        for task, e in zip(tasks, entered, strict=True):
            waiting = asyncio.create_task(e.wait())
            await asyncio.wait({waiting, task}, timeout=WAIT, return_when=asyncio.FIRST_COMPLETED)
            waiting.cancel()
            if task.done():
                task.result()
            assert e.is_set(), "a unit did not open"
        yield
    finally:
        leave.set()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_with_the_workers_share_in_use_the_gates_own_units_and_requests_still_open(
    conn: Session,
):
    """Eight units of work items' tasks hold the Workers' whole share: a ninth waits toward the
    timeout, while the Work gate renews a lease and takes an item at once, and four requests'
    units are open beside them (docs/plans/a3-lanes.md: 2, 8 and 4 of a pool of 14)."""
    async with DatabaseGate(conn.test_dsn, conn.test_schema, timeout=0.5) as small:
        gate = WorkGate(small)
        await submit(small, "fulltext", "1")
        await submit(small, "deliver", "webhook:1", holds="deliver:webhook")
        running = await take(gate, ["fulltext"])
        assert running is not None

        @contextlib.asynccontextmanager
        async def a_workers(n: int) -> AsyncGenerator[None]:
            with working(Work(running)), attributed(Attribution.work(running.id)):
                async with small.read(f"worker {n}"):
                    yield

        @contextlib.asynccontextmanager
        async def a_requests(n: int) -> AsyncGenerator[None]:
            with attributed(Attribution.request(f"GET /{n}")):
                async with small.read(f"request {n}"):
                    yield

        workers = [functools.partial(a_workers, n) for n in range(8)]
        requests = [functools.partial(a_requests, n) for n in range(4)]
        async with holding(workers), holding(requests):
            with pytest.raises(PoolTimeoutError, match="unit 'worker 8' waited 0.5s"):
                async with holding([functools.partial(a_workers, 8)]):
                    pass
            async with asyncio.timeout(WAIT):
                renewed, taken = await asyncio.gather(gate.renew(running), take(gate, ["deliver"]))
            assert renewed and taken is not None and taken.key == "webhook:1"


# -- leases ----------------------------------------------------------------------------------------


async def test_a_worker_that_fails_for_good_after_spending_ends_its_item_with_the_cost(
    conn: Session, db
):
    async def worker(item: WorkItem) -> Done:
        raise TerminalError("the service broke", cost=Decimal("0.25"))

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item failed")
    row = await (
        await conn.execute(
            "SELECT outcome, error, cost FROM work_items WHERE id = %s", (submitted.id,)
        )
    ).fetchone()
    assert row == {
        "outcome": "failed",
        "error": "TerminalError: the service broke",
        "cost": Decimal("0.25"),
    }


async def test_an_expired_lease_is_taken_back_and_the_item_tried_again(conn: Session, db):
    dead = WorkGate(db, lease=SHORT)
    submitted = await submit(db, "fulltext", "1")
    assert await take(dead, ["fulltext"]) is not None  # and its process dies

    seen: list[int] = []

    async def worker(item: WorkItem) -> Done:
        seen.append(item.attempts)
        return Done()

    async with serving(WorkGate(db, lease=SHORT, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "taken back and run")
    found = await item(conn, submitted.id)
    assert (found.outcome, found.attempts, seen) == (Outcome.DONE, 2, [2])


async def test_a_write_under_a_lost_lease_fails(conn: Session, db, probe):
    gate = WorkGate(db, lease=SHORT)
    await submit(db, "fulltext", "1")
    held = await take(gate, ["fulltext"])
    assert held is not None and held.lease_until is not None
    with working(Work(held)):
        async with db.write("held") as unit:
            await unit.execute("INSERT INTO probe VALUES (1)")

    await until(lambda: passed(conn, held.lease_until), "the lease lapsed")
    with working(Work(held)), pytest.raises(LeaseLostError):  # expired, not yet taken back
        async with db.write("lapsed") as unit:
            await unit.execute("INSERT INTO probe VALUES (2)")

    assert [t.id for t in await gate.take_back(["fulltext"])] == [held.id]
    again = await take(gate, ["fulltext"])
    assert again is not None and again.id == held.id
    with working(Work(held)), pytest.raises(LeaseLostError):  # a peer holds it now
        async with db.write("taken over") as unit:
            await unit.execute("INSERT INTO probe VALUES (3)")
    assert await probed(conn) == [1]


async def test_a_fence_kept_waiting_past_the_lease_fails(conn: Session, db, other, probe):
    gate = WorkGate(db, lease=SHORT)
    await submit(db, "fulltext", "1")
    held = await take(gate, ["fulltext"])
    assert held is not None and held.lease_until is not None
    async with other.transaction():
        await other.execute("SELECT 1 FROM work_items WHERE id = %s FOR UPDATE", (held.id,))

        async def write() -> None:
            with working(Work(held)):
                async with db.write("held") as unit:
                    await unit.execute("INSERT INTO probe VALUES (1)")

        writing = asyncio.create_task(write())
        await until(lambda: waiting_on_a_lock(conn, "SELECT 1 FROM work_items"), "the fence waits")
        await until(lambda: passed(conn, held.lease_until), "the lease lapsed")
    with pytest.raises(LeaseLostError):
        async with asyncio.timeout(WAIT):
            await writing
    assert await probed(conn) == []


async def test_a_unit_holding_an_item_keeps_it_from_a_takeover(conn: Session, db, probe):
    gate = WorkGate(db, lease=SHORT)
    await submit(db, "fulltext", "1")
    await submit(db, "deep", "1")
    held = await take(gate, ["fulltext"])
    assert held is not None and held.lease_until is not None
    inside, finish = asyncio.Event(), asyncio.Event()

    async def writing() -> None:
        with working(Work(held)):
            async with db.write("held") as unit:
                await unit.execute("INSERT INTO probe VALUES (1)")
                inside.set()
                await finish.wait()

    unit = asyncio.create_task(writing())
    try:
        async with asyncio.timeout(WAIT):
            await inside.wait()
        await until(lambda: passed(conn, held.lease_until), "the lease lapsed")
        # Not taken back while the unit holds it, and the queue goes on meanwhile.
        async with asyncio.timeout(WAIT):
            assert await gate.take_back(["fulltext", "deep"]) == []
        started = await take(gate, ["fulltext", "deep"])
        assert started is not None and started.kind == "deep"
    finally:  # a failure here must not leave the unit open while the schema is dropped
        finish.set()
        async with asyncio.timeout(WAIT):
            await unit
    assert [t.id for t in await gate.take_back(["fulltext"])] == [held.id]
    assert await probed(conn) == [1]  # the unit's write, under its lease, committed


async def test_a_heartbeat_renews_the_lease_through_a_unit_fenced_on_the_item(conn: Session, db):
    """A unit fenced on the item (its Worker's, which may wait on a lock of its own) holds the
    row `FOR KEY SHARE`; the beat renews the lease beside it, waiting for it no more than for
    its connection."""
    attempts: list[int] = []
    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        attempts.append(item.attempts)
        started.set()
        await asyncio.Event().wait()

    submitted = await submit(db, "fulltext", "1")
    # A short lease, renewed every second: the unit outlasts it.
    async with serving(WorkGate(db, lease=timedelta(seconds=3), poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        held = await item(conn, submitted.id)
        assert held.lease_until is not None
        inside, finish = asyncio.Event(), asyncio.Event()

        async def writing() -> None:
            with working(Work(held)):
                async with db.write("held"):
                    inside.set()
                    await finish.wait()

        unit = asyncio.create_task(writing())
        async with asyncio.timeout(WAIT):
            await inside.wait()
        leases = [held.lease_until]

        async def extended_twice() -> bool:
            now = await item(conn, submitted.id)
            assert (now.state, now.lease_token) == (ItemState.RUNNING, held.lease_token)
            assert now.lease_until is not None
            if now.lease_until != leases[-1]:
                leases.append(now.lease_until)
            return len(leases) == 3

        try:
            await until(extended_twice, "the lease renewed twice while the unit is open")
        finally:
            finish.set()  # its transaction ends whatever the outcome
            async with asyncio.timeout(WAIT):
                await unit
        assert leases == sorted(leases) and attempts == [1]  # one lease, one run, extended


async def test_a_write_waiting_on_a_paper_lock_does_not_deadlock_a_submitter(conn: Session, db):
    gate = WorkGate(db)
    submitted = await submit(db, "fulltext", "1")
    held = await take(gate, ["fulltext"])
    assert held is not None
    paper = f"{uuid4().hex}.paper"
    locked, finish = asyncio.Event(), asyncio.Event()

    async def producing() -> None:
        # Settling a paper, it asks for the item's work again.
        async with db.write("producer", taxonomy="shared", papers=[paper]) as unit:
            locked.set()
            await finish.wait()
            await queue.submit(unit, declared("fulltext"), "1")

    async def working_on_it() -> None:
        # The item's own write, for the same paper: its fence holds the item's row.
        with working(Work(held)):
            async with db.write("worker", taxonomy="shared", papers=[paper]):
                pass

    producer = asyncio.create_task(producing())
    async with asyncio.timeout(WAIT):
        await locked.wait()
    worker = asyncio.create_task(working_on_it())
    await until(lambda: waiting_on_a_lock(conn, "SELECT pg_advisory_xact_lock"), "the worker waits")
    finish.set()
    async with asyncio.timeout(WAIT):
        await producer
        await worker
    async with db.write("end") as unit:
        assert await queue.end(unit, held, Outcome.DONE)
    assert [r[0] for r in await records(conn, submitted.key)] == ["ended", "pending"]  # asked again


async def test_a_renewal_that_fails_cancels_the_items_task(conn: Session, db, monkeypatch):
    started, cancelled = asyncio.Event(), asyncio.Event()
    clock = asyncio.get_running_loop().time
    lease = timedelta(seconds=3)
    failed: list[float] = []
    cancelled_at: list[float] = []

    async def worker(item: WorkItem) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled_at.append(clock())
            cancelled.set()
            raise

    async def renew_lost(*args, **kwargs) -> bool:
        failed.append(clock())
        raise psycopg.OperationalError("the connection is lost")

    monkeypatch.setattr(queue, "renew", renew_lost)
    await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, lease=lease, poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
            await cancelled.wait()
    assert len(failed) == 1  # the first failure, not the lease's end
    # Cancelled at the failure, not when the lease would end, two seconds later.
    assert cancelled_at[0] - failed[0] < lease.total_seconds() / 3


async def test_a_worker_stopped_for_its_lease_finishes_its_cleanup_as_the_gate_stops(
    conn: Session, db
):
    started, cleaning, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await asyncio.sleep(0.5)  # its cleanup awaits, and the gate stops meanwhile
            cleaned.set()
            raise

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, lease=SHORT, poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        # A peer takes the item over: the next heartbeat stops the Worker.
        await conn.execute(
            "UPDATE work_items SET lease_token = gen_random_uuid(), lease_until = now() + "
            "interval '1 hour' WHERE id = %s",
            (submitted.id,),
        )
        async with asyncio.timeout(WAIT):
            await cleaning.wait()
    assert cleaned.is_set()


async def test_a_renewal_waits_for_no_unit_holding_its_item(conn: Session, db, other):
    """A unit fenced on the item (`FOR KEY SHARE`) is renewed beside; one holding its row for a
    change makes the renewal say so at once, its Work gate connection given back, not wait for
    it; once the row is free, the renewal confirms the lease."""
    gate = WorkGate(db)
    await submit(db, "fulltext", "1")
    item = await take(gate, ["fulltext"])
    assert item is not None
    for lock, renewed in (("FOR KEY SHARE", True), ("FOR UPDATE", None)):
        async with other.transaction():
            await other.execute(f"SELECT 1 FROM work_items WHERE id = %s {lock}", (item.id,))
            async with asyncio.timeout(5):
                assert await gate.renew(item) is renewed
    assert await gate.renew(item) is True


async def test_an_upkeep_that_fails_holds_back_no_claim(conn: Session, db):
    started = asyncio.Event()

    async def failing() -> None:
        raise psycopg.OperationalError("the connection is lost")

    await submit(db, "fulltext", "1")
    gate = WorkGate(db, poll=60)
    task = asyncio.create_task(gate.run({"fulltext": finished(started)}, upkeep=[failing]))
    try:
        async with asyncio.timeout(WAIT):
            await started.wait()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_stopping_gate_returns_once_a_renewal_in_flight_has_ended(
    conn: Session, db, monkeypatch
):
    gate = WorkGate(db, lease=timedelta(seconds=3), poll=60)
    renewing, unwound = asyncio.Event(), asyncio.Event()

    async def stuck(item: WorkItem, **kwargs) -> bool:
        # A renewal whose unit hangs, and takes a while to unwind once cancelled.
        try:
            async with gate._write("renew") as unit:
                await unit.execute("SELECT 1")
                renewing.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0.5)
        finally:
            unwound.set()  # its transaction is over
        return True

    monkeypatch.setattr(gate, "renew", stuck)
    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        await asyncio.Event().wait()

    await submit(db, "fulltext", "1")
    running = asyncio.create_task(gate.run({"fulltext": worker}))
    async with asyncio.timeout(WAIT):
        await started.wait()
        await renewing.wait()
    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        async with asyncio.timeout(WAIT):
            await running
    assert unwound.is_set()


async def test_a_failed_heartbeat_cancels_the_items_task(conn: Session, db):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, lease=SHORT, poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        # A peer takes the item over: the next heartbeat finds the lease gone.
        await conn.execute(
            "UPDATE work_items SET lease_token = gen_random_uuid(), lease_until = now() + "
            "interval '1 hour' WHERE id = %s",
            (submitted.id,),
        )
        async with asyncio.timeout(WAIT):
            await cancelled.wait()
    found = await item(conn, submitted.id)
    assert found.state == ItemState.RUNNING  # still the peer's: the loser recorded nothing


async def test_a_heartbeat_kept_waiting_past_the_lease_cancels_and_revives_nothing(
    conn: Session, db, other
):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, lease=SHORT, poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        held = await item(conn, submitted.id)
        async with other.transaction():
            # A unit holds the row: the renewal waits behind it, past the lease's end.
            await other.execute("SELECT 1 FROM work_items WHERE id = %s FOR SHARE", (held.id,))
            async with asyncio.timeout(WAIT):
                await cancelled.wait()
    # Read once the gate has stopped, which waits for the cut-off renewal to end.
    row = await (
        await conn.execute(
            "SELECT lease_token = %s AND lease_until > %s AS revived FROM work_items WHERE id = %s",
            (held.lease_token, held.lease_until, held.id),
        )
    ).fetchone()
    assert not row["revived"]


async def test_a_lost_pooled_connection_leaves_the_item_to_be_tried_again(conn: Session, db):
    async def worker(item: WorkItem) -> Done:
        if item.attempts == 1:
            async with db.write("cut off") as unit:
                await unit.execute("SELECT pg_terminate_backend(pg_backend_pid())")
        return Done()

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item tried again")
    found = await item(conn, submitted.id)
    assert (found.outcome, found.attempts) == (Outcome.DONE, 2)


def _session_ended(code: str) -> Exception:
    return psycopg.errors.lookup(code)("the session ended")


@pytest.mark.parametrize(
    ("raised", "outcome"),
    [
        (lambda: _session_ended("25P03"), None),
        (lambda: _session_ended("25P04"), None),
        (lambda: ExceptionGroup("both", [psycopg.OperationalError("lost")] * 2), None),
        (
            lambda: ExceptionGroup("mixed", [psycopg.OperationalError("lost"), ValueError("bad")]),
            Outcome.FAILED,
        ),
        (lambda: psycopg.errors.QueryCanceled("statement timeout"), Outcome.FAILED),
        (lambda: psycopg.errors.DeadlockDetected("deadlock detected"), None),
        (lambda: psycopg.errors.SerializationFailure("could not serialize"), None),
    ],
    ids=[
        "idle-timeout",
        "transaction-timeout",
        "all-lost",
        "mixed",
        "statement-timeout",
        "deadlock",
        "serialization",
    ],
)
async def test_only_a_lost_database_or_a_lost_conflict_tries_an_item_again(
    conn: Session, db, raised, outcome
):
    async def worker(item: WorkItem) -> None:
        if item.attempts == 1:
            raise raised()

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item settled")
    found = await item(conn, submitted.id)
    if outcome is None:
        assert (found.outcome, found.attempts) == (Outcome.DONE, 2)
    else:
        assert (found.outcome, found.attempts) == (outcome, 1)


async def test_an_item_tried_again_in_a_row_waits_longer_each_time_and_says_so(
    conn: Session, db, caplog
):
    """Tried again after a lost database, an item waits 2 s, doubling each retry in a row up to
    5 minutes, from its give-back, and is never failed for it; from the third retry in a row it
    is logged as an error, with its cause. Settled any other way (here, `Later`), its count
    starts over. Each wait is cut short by a resubmission, the owner's "run it now"."""
    waits = [2, 4, 8, 16, 32, 64, 128, 256, 300, 300]  # seconds, retries 1 to 10 in a row
    tries = len(waits)
    raised: dict[int, datetime] = {}

    async def worker(item: WorkItem) -> Done | Later:
        if item.attempts == tries + 1:
            return Later(datetime.now(UTC))
        if item.attempts == tries + 3:
            return Done()
        raised[item.attempts] = datetime.now(UTC)
        raise PoolTimeoutError("no connection from the pool")

    async def given_back(attempts: int) -> tuple[datetime, datetime]:
        """The item's `not_before` once it is pending after `attempts`, and when it was seen so;
        then brought forward."""

        async def pending() -> bool:
            found = await item(conn, submitted.id)
            return found.state == ItemState.PENDING and found.attempts == attempts

        await until(pending, f"the item pending after attempt {attempts}")
        seen = datetime.now(UTC)
        found = await item(conn, submitted.id)
        await submit(db, "fulltext", "1")
        return found.not_before, seen

    caplog.set_level("WARNING", logger="litwatch.gates.work")
    submitted = await submit(db, "fulltext", "1")
    slack = timedelta(milliseconds=100)  # the test's clock against the database's
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        for attempt in [*range(1, tries + 1), tries + 2]:  # attempt tries + 1 waits (`Later`)
            wait = timedelta(seconds=waits[attempt - 1 if attempt <= tries else 0])
            not_before, seen = await given_back(attempt)
            # Given back after the worker raised and before the test saw it pending.
            assert raised[attempt] + wait - slack <= not_before <= seen + wait + slack, attempt
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item done")
    found = await item(conn, submitted.id)
    assert (found.outcome, found.attempts) == (Outcome.DONE, tries + 3)

    tried = [r for r in caplog.records if "is tried again" in r.getMessage()]
    assert [r.levelname for r in tried] == ["WARNING"] * 2 + ["ERROR"] * 8 + ["WARNING"]
    assert all(r.exc_info for r in tried if r.levelname == "ERROR")


async def test_a_worker_that_exits_while_its_last_write_fails_leaves_its_item(
    conn: Session, db, monkeypatch
):
    real_end, failed = queue.end, asyncio.Event()

    async def end_lost(*args, **kwargs) -> bool:
        failed.set()
        raise psycopg.OperationalError("the connection is lost")

    runs: list[int] = []

    async def worker(item: WorkItem) -> Done:
        runs.append(item.attempts)
        return Done()

    submitted = await submit(db, "fulltext", "1")
    monkeypatch.setattr(queue, "end", end_lost)
    async with serving(WorkGate(db, lease=SHORT, poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await failed.wait()
    # The process is gone; its item still holds its lease, until it lapses.
    assert (await item(conn, submitted.id)).state == ItemState.RUNNING
    monkeypatch.setattr(queue, "end", real_end)

    async with serving(WorkGate(db, lease=SHORT, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "taken back and run")
    assert runs == [1, 2]
    assert (await item(conn, submitted.id)).outcome == Outcome.DONE


# -- stopping --------------------------------------------------------------------------------------


async def test_a_stopping_gate_gives_its_items_back(conn: Session, db):
    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        await asyncio.Event().wait()

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
    found = await item(conn, submitted.id)
    assert (found.state, found.attempts) == (ItemState.PENDING, 1)


async def test_a_gate_stopped_as_its_claim_commits_gives_it_back(conn: Session, db, monkeypatch):
    gate = WorkGate(db, poll=60)
    take, committed, handed = gate._take, asyncio.Event(), asyncio.Event()

    async def slow_take(
        kinds: list[str], workers: Mapping[str, Worker]
    ) -> tuple[WorkItem, float] | None:
        claimed = await take(kinds, workers)
        if claimed is not None:
            committed.set()
            await handed.wait()  # committed, not yet handed to the runner
        return claimed

    monkeypatch.setattr(gate, "_take", slow_take)
    ran = asyncio.Event()
    running = asyncio.create_task(gate.run({"fulltext": finished(ran)}))
    submitted = await submit(db, "fulltext", "1")
    async with asyncio.timeout(WAIT):
        await committed.wait()
    running.cancel()
    handed.set()
    with contextlib.suppress(asyncio.CancelledError):
        async with asyncio.timeout(WAIT):
            await running
    found = await item(conn, submitted.id)
    assert (found.state, found.attempts, ran.is_set()) == (ItemState.PENDING, 1, False)


async def test_a_gate_stopped_while_settling_finishes_the_settling(conn: Session, db, other):
    started, release = asyncio.Event(), asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        await release.wait()

    gate = WorkGate(db, poll=60)
    submitted = await submit(db, "fulltext", "1")
    running = asyncio.create_task(gate.run({"fulltext": worker}))
    async with asyncio.timeout(WAIT):
        await started.wait()
    async with other.transaction():
        # The item's row is held as it settles: its end waits for the row.
        await other.execute("SELECT 1 FROM work_items WHERE id = %s FOR SHARE", (submitted.id,))
        release.set()
        await until(lambda: waiting_on_a_lock(conn, "SELECT 1 FROM work_items"), "the end waits")
        running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        async with asyncio.timeout(WAIT):
            await running
    found = await item(conn, submitted.id)
    assert (found.state, found.outcome) == (ItemState.ENDED, Outcome.DONE)


# -- what an item runs under -----------------------------------------------------------------------


async def test_an_item_runs_under_its_lease_and_attribution(conn: Session, db):
    seen: list[tuple] = []

    async def worker(item: WorkItem) -> Later | Done:
        work = current_work()
        assert work is not None
        seen.append((work.item.id, work.item.lease_token, attribution()))
        if item.attempts == 1:
            return Later(datetime.now(UTC))
        return Done()

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        row = await (await conn.execute("SELECT kinds FROM workers")).fetchone()
        assert row["kinds"] == ["fulltext"]
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item run twice")
    assert [(i, a) for i, _, a in seen] == [(submitted.id, Attribution.work(submitted.id))] * 2
    assert seen[0][1] != seen[1][1]  # a lease of its own each time
    assert (await (await conn.execute("SELECT count(*) AS n FROM workers")).fetchone())["n"] == 0
    assert current_work() is None and attribution() == Attribution.system("test")  # the test's


async def test_a_worker_that_waits_runs_again_no_sooner_than_it_asked(conn: Session, db):
    asked: list[datetime] = []

    async def worker(item: WorkItem) -> Later | Done:
        if item.attempts == 1:
            asked.append(datetime.now(UTC) + timedelta(seconds=1.5))
            return Later(asked[0])
        return Done()

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item run twice")
    row = await (
        await conn.execute(
            "SELECT attempts, not_before, started_at FROM work_items WHERE id = %s",
            (submitted.id,),
        )
    ).fetchone()
    assert (row["attempts"], row["not_before"]) == (2, asked[0])
    assert row["started_at"] >= asked[0]


async def test_the_gates_own_work_is_attributed_to_it(conn: Session, db, monkeypatch):
    seen: set[tuple[str, object]] = set()
    write, read = db.write, db.read

    def watched(opener):
        def open_unit(name: str, **kwargs):
            seen.add((name, attribution()))
            return opener(name, **kwargs)

        return open_unit

    monkeypatch.setattr(db, "write", watched(write))
    monkeypatch.setattr(db, "read", watched(read))
    ran = asyncio.Event()
    async with serving(WorkGate(db, poll=60), {"fulltext": finished(ran)}):
        await submit(db, "fulltext", "1")
        async with asyncio.timeout(WAIT):
            await ran.wait()
    gates = {who for name, who in seen if name.startswith("work: ")}
    assert gates == {SYSTEM}


async def test_a_raising_worker_fails_its_item(conn: Session, db):
    async def worker(item: WorkItem) -> None:
        raise ValueError("no such pass")

    submitted = await submit(db, "fulltext", "1")
    async with serving(WorkGate(db, poll=60), {"fulltext": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item failed")
    found = await item(conn, submitted.id)
    assert (found.outcome, found.error) == (Outcome.FAILED, "ValueError: no such pass")


async def test_a_lost_database_while_registering_is_waited_out(conn: Session, db, monkeypatch):
    register, tries = queue.register, []

    async def flaky(*args, **kwargs) -> int:
        tries.append(1)
        if len(tries) == 1:
            raise psycopg.OperationalError("the connection is lost")
        return await register(*args, **kwargs)

    monkeypatch.setattr(queue, "register", flaky)
    ran = asyncio.Event()
    async with serving(WorkGate(db, poll=60), {"fulltext": finished(ran)}):
        await submit(db, "fulltext", "1")
        async with asyncio.timeout(WAIT):
            await ran.wait()
    assert len(tries) == 2


# -- waking ----------------------------------------------------------------------------------------


async def test_notify_wakes_the_gate_on_commit_not_on_rollback(conn: Session, db):
    async with db.listen(queue.CHANNEL) as notes:
        with contextlib.suppress(RuntimeError):
            async with db.write("rolled back") as unit:
                await queue.submit(unit, declared("rolled-back"), "1")
                raise RuntimeError
        await submit(db, "committed", "1")
        async with asyncio.timeout(WAIT):
            assert await anext(notes) == "committed"

    # A gate asleep for its whole poll (`serving` waits for it to sleep) runs a committed
    # submission at once.
    ran = asyncio.Event()
    async with serving(WorkGate(db, poll=60), {"fulltext": finished(ran)}):
        await submit(db, "fulltext", "1")
        async with asyncio.timeout(WAIT):
            await ran.wait()


async def test_the_poll_takes_over_after_the_listener_drops(conn: Session, db, monkeypatch):
    listen, calls = db.listen, []

    @contextlib.asynccontextmanager
    async def first_only(channel: str):
        calls.append(channel)
        if len(calls) > 1:
            await asyncio.Event().wait()  # never back
        async with listen(channel) as notes:
            yield notes

    monkeypatch.setattr(db, "listen", first_only)
    ran = asyncio.Event()
    gate = WorkGate(db, poll=0.5)
    async with serving(gate, {"fulltext": finished(ran)}):
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND query LIKE 'LISTEN %'"
        )

        async def dropped() -> bool:
            return not gate.listening.is_set()

        await until(dropped, "the listener dropped")
        await submit(db, "fulltext", "1")
        async with asyncio.timeout(WAIT):
            await ran.wait()


async def test_a_cancelled_command_finishes_its_run_cleanup_under_its_claim_then_ends(
    conn: Session, db
):
    """The owner cancels a running command's item (`store.work.cancel`, at Ctrl-C): a request,
    which wakes the gate owning it. The gate stops its Worker, whose cleanup (its run closed,
    in a unit fenced on the item's lease) commits under the claim it still holds, and only then
    ends the item failed."""
    from litwatch.jobs.context import run_record  # noqa: PLC0415

    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        async with run_record(db, "intake"):
            started.set()
            await asyncio.Event().wait()

    submitted = await submit(db, "command:test", "1")
    async with serving(WorkGate(db, lease=LONG, poll=60), {"command:test": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        async with db.write("test: cancel") as unit:
            asked = await queue.cancel(unit, submitted.id)
        assert asked is not None and asked.state == ItemState.RUNNING and asked.cancel_asked
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the cancelled item to end")
    ended = await item(conn, submitted.id)
    assert (ended.outcome, ended.error) == (Outcome.FAILED, queue.CANCELLED)
    (run,) = await (
        await conn.execute("SELECT * FROM runs WHERE work_id = %s", (submitted.id,))
    ).fetchall()
    # Closed by its Worker, under the claim, with why it stopped.
    assert run["finished_at"] is not None and run["error"] == queue.CANCELLED


async def test_only_a_commands_item_is_cancelled_and_a_pending_one_at_once(conn: Session, db):
    other = await submit(db, "fulltext", "1")
    pending = await submit(db, "command:test", "2")
    async with db.write("test: cancel") as unit:
        assert await queue.cancel(unit, other.id) is None  # no command's: `serve`'s own
        ended = await queue.cancel(unit, pending.id)
    assert ended is not None and (ended.state, ended.error) == (ItemState.ENDED, queue.CANCELLED)
    assert (await item(conn, other.id)).state == ItemState.PENDING


async def test_a_stopping_gate_retires_its_worker_row_before_its_items_drain(conn: Session, db):
    """As the gate stops, it takes no more work: its `workers` row goes first, so no command is
    accepted for a kind no one will run while its items finish their cleanup."""
    started, rows = asyncio.Event(), []

    async def worker(item: WorkItem) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            found = await (await conn.execute("SELECT count(*) AS n FROM workers")).fetchone()
            rows.append(found["n"])
            raise

    await submit(db, "command:test", "1")
    async with serving(WorkGate(db, lease=LONG, poll=60), {"command:test": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        assert (await (await conn.execute("SELECT count(*) AS n FROM workers")).fetchone())["n"]
    assert rows == [0]


# -- a command's one attempt -----------------------------------------------------------------------


async def test_a_commands_item_gets_one_attempt_however_its_serve_stops(conn: Session, db):
    """A command's item is never run again (`store.work.once`): stopped with its gate, its
    lease lapsed and taken back, or cut off by a lost database, it ends failed saying `serve`
    stopped (`STOPPED`), where `serve`'s own items are given back or tried again. Its command
    submits a fresh one."""
    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        await asyncio.Event().wait()

    stopped = await submit(db, "command:test", "stopped")
    async with serving(WorkGate(db, lease=LONG, poll=60), {"command:test": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
    found = await item(conn, stopped.id)
    assert (found.state, found.outcome, found.error) == (
        ItemState.ENDED, Outcome.FAILED, queue.STOPPED
    )  # fmt: skip

    lapsed = await submit(db, "command:test", "lapsed")
    assert await take(WorkGate(db, lease=SHORT), ["command:test"]) is not None  # and it dies
    async with serving(WorkGate(db, lease=SHORT, poll=0.5), {"command:test": worker}):
        await until(state_is(conn, lapsed.id, ItemState.ENDED), "the lapsed item ended")
    found = await item(conn, lapsed.id)
    assert (found.outcome, found.error, found.attempts) == (Outcome.FAILED, queue.STOPPED, 1)

    async def cut_off(item: WorkItem) -> None:
        raise psycopg.OperationalError("the connection is lost")

    lost = await submit(db, "command:test", "lost")
    async with serving(WorkGate(db, poll=60), {"command:test": cut_off}):
        await until(state_is(conn, lost.id, ItemState.ENDED), "the cut-off item ended")
    found = await item(conn, lost.id)
    assert found.attempts == 1 and found.error is not None
    assert found.error.startswith(f"{queue.STOPPED}: OperationalError")


async def test_a_gate_stopping_while_a_cancel_cleans_up_lets_the_cleanup_finish(
    conn: Session, db, monkeypatch
):
    """The owner cancels a command's item and `serve` stops while its cleanup runs: the Worker is
    not cancelled a second time, so its cleanup ends (its run closed) and the item ends as the
    owner asked (`CANCELLED`), not given back."""
    from litwatch.jobs.context import run_record  # noqa: PLC0415

    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleaned: list[bool] = []

    async def worker(item: WorkItem) -> None:
        async with run_record(db, "intake"):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()  # a second cancel would cut it off here
                cleaned.append(True)
                raise

    submitted = await submit(db, "command:test", "1")
    gate = WorkGate(db, lease=LONG, poll=60)
    running = asyncio.create_task(gate.run({"command:test": worker}))
    async with asyncio.timeout(WAIT):
        await started.wait()
    async with db.write("test: cancel") as unit:
        await queue.cancel(unit, submitted.id)
    async with asyncio.timeout(WAIT):
        await cleaning.wait()
    from litwatch.gates import work as work_gate  # noqa: PLC0415

    real, stopping = work_gate._stop, asyncio.Event()

    def stop(handler: asyncio.Task, why: str) -> None:
        real(handler, why)
        if why == queue.STOPPED:
            stopping.set()  # the supervisor has handled the gate's stop

    monkeypatch.setattr(work_gate, "_stop", stop)
    running.cancel()  # `serve` stops
    async with asyncio.timeout(WAIT):
        await stopping.wait()
    release.set()
    with contextlib.suppress(asyncio.CancelledError):
        async with asyncio.timeout(WAIT):
            await running
    assert cleaned == [True]
    ended = await item(conn, submitted.id)
    assert (ended.outcome, ended.error) == (Outcome.FAILED, queue.CANCELLED)
    (run,) = await (
        await conn.execute("SELECT * FROM runs WHERE work_id = %s", (submitted.id,))
    ).fetchall()
    assert run["finished_at"] is not None


async def test_a_submission_and_a_retirement_have_an_order_and_serve_supersedes_every_row(
    conn: Session, db, other
):
    """The serving check is made in the submit unit on the `workers` row, locked: a `serve`
    retiring its row waits for a submission that saw it, and one that comes after is refused.
    A `serve` registering replaces every earlier row (D4: one `serve`), a killed one's among
    them, whatever host name it ran under (a container recreated)."""
    async with db.write("test: a killed serve, under another host name") as unit:
        dead = await queue.register(unit, "old-container:1", ["command:deep"])
    async with db.write("test: its replacement") as unit:
        await queue.register(unit, "new-container:1", ["fulltext"], supersede=True)
    found = await (await conn.execute("SELECT name FROM workers ORDER BY name")).fetchall()
    assert [r["name"] for r in found] == ["new-container:1"]
    async with db.write("test: is deep served") as unit:
        assert not await queue.served_here(unit, "command:deep", LONG)

    async with db.write("test: one serving") as unit:
        live = await queue.register(unit, "host:1", ["command:test"])
    async with db.write("test: a submission") as unit:
        assert await queue.served_here(unit, "command:test", LONG)
        retiring = asyncio.create_task(other_retire(other, live))
        await until(
            lambda: waiting_on_a_lock(conn, "DELETE FROM workers"), "the retirement to wait"
        )
        assert not retiring.done()
        await queue.submit(unit, declared("command:test"), "1")
    await retiring
    async with db.write("test: after it retired") as unit:
        assert not await queue.served_here(unit, "command:test", LONG)
    assert dead != live


async def other_retire(other: Session, worker_id: int) -> None:
    async with other.transaction():
        await other.execute("DELETE FROM workers WHERE id = %s", (worker_id,))


async def test_a_cancel_committed_first_holds_however_the_item_stops(conn: Session, db):
    """The owner's cancel committed before the gate read it: the item, stopped with its gate or
    its lease lapsed and taken back, ends `CANCELLED`, not `STOPPED`, so its command does not
    submit it again. A Worker that finished keeps its outcome."""
    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        await asyncio.Event().wait()

    async def asked(item_id: int) -> None:  # committed, its notification not yet acted on
        await conn.execute("UPDATE work_items SET cancel_asked = now() WHERE id = %s", (item_id,))

    stopped = await submit(db, "command:test", "stopped")
    async with serving(WorkGate(db, lease=LONG, poll=60), {"command:test": worker}):
        async with asyncio.timeout(WAIT):
            await started.wait()
        await asked(stopped.id)
    assert (await item(conn, stopped.id)).error == queue.CANCELLED

    lapsed = await submit(db, "command:test", "lapsed")
    assert await take(WorkGate(db, lease=SHORT), ["command:test"]) is not None  # and it dies
    await asked(lapsed.id)
    async with serving(WorkGate(db, lease=SHORT, poll=0.5), {"command:test": worker}):
        await until(state_is(conn, lapsed.id, ItemState.ENDED), "the lapsed item ended")
    assert (await item(conn, lapsed.id)).error == queue.CANCELLED

    done = await submit(db, "command:test", "done")
    held = await take(WorkGate(db, lease=LONG), ["command:test"])
    assert held is not None
    await asked(done.id)
    async with db.write("test: it finished") as unit:
        assert await queue.end(unit, held, Outcome.DONE)
    assert (await item(conn, done.id)).outcome == Outcome.DONE


async def test_a_command_that_waits_after_its_owner_cancelled_it_ends_cancelled(conn: Session, db):
    """A command's item that waits (`Later`, the run lock taken) while its owner's cancel has
    committed ends `CANCELLED` as it settles, not parked as pending work."""

    async def worker(item: WorkItem) -> Later:
        await conn.execute("UPDATE work_items SET cancel_asked = now() WHERE id = %s", (item.id,))
        return Later(datetime.now(UTC) + timedelta(seconds=30))

    submitted = await submit(db, "command:test", "1")
    async with serving(WorkGate(db, lease=LONG, poll=60), {"command:test": worker}):
        await until(state_is(conn, submitted.id, ItemState.ENDED), "the item ended")
    found = await item(conn, submitted.id)
    assert (found.outcome, found.error) == (Outcome.FAILED, queue.CANCELLED)


async def test_a_stopping_gate_does_not_wait_on_a_submission_holding_its_row(
    conn: Session, db, other, monkeypatch
):
    """A command's submit unit holds the `workers` row (`served_here`, FOR SHARE) as `serve`
    stops: retiring the row waits for it at most `RETIRE_WAIT`, so the supervisors are still
    cancelled and the running command ends `STOPPED`; the row stays, to age out."""
    from litwatch.gates import work as work_gate  # noqa: PLC0415

    monkeypatch.setattr(work_gate, "RETIRE_WAIT", timedelta(milliseconds=200))
    started = asyncio.Event()

    async def worker(item: WorkItem) -> None:
        started.set()
        await asyncio.Event().wait()

    submitted = await submit(db, "command:test", "1")
    gate = WorkGate(db, lease=LONG, poll=60)
    running = asyncio.create_task(gate.run({"command:test": worker}))
    async with asyncio.timeout(WAIT):
        await started.wait()
    async with other.transaction():
        await other.execute("SELECT id FROM workers FOR SHARE")
        running.cancel()  # `serve` stops while the submission holds its row
        with contextlib.suppress(asyncio.CancelledError):
            async with asyncio.timeout(WAIT):
                await running
        ended = await item(conn, submitted.id)
        assert (ended.outcome, ended.error) == (Outcome.FAILED, queue.STOPPED)
    assert len(await (await conn.execute("SELECT id FROM workers")).fetchall()) == 1


async def test_an_older_claims_supervisor_leaves_a_newer_claims_cancel_listener(db, monkeypatch):
    """A step's item is tried again (a lost database), and taken again while the supervisor of
    its first claim is still exiting: that supervisor removes its own cancel listener, not the
    one the newer claim put in place, so the owner's cancel still reaches the newer run."""
    from litwatch.gates import work as work_gate  # noqa: PLC0415

    monkeypatch.setattr(work_gate, "RETRY_FIRST", timedelta(milliseconds=10))
    found = await submit(db, "nightly:grade", "1:grade")
    gate, tries, second = WorkGate(db, poll=0.05), [], asyncio.Event()

    async def grading(_: WorkItem) -> None:
        tries.append(1)
        if len(tries) == 1:
            raise psycopg.OperationalError("the server closed the connection unexpectedly")
        second.set()
        await asyncio.Event().wait()  # runs until stopped

    real = WorkGate._settle

    async def settle(self, item_, handler, retries) -> None:
        await real(self, item_, handler, retries)
        if len(tries) == 1:  # still exiting as the item is taken again
            await asyncio.wait_for(second.wait(), WAIT)

    runs, older = WorkGate._run, asyncio.Event()

    async def run(self, *args) -> None:
        first = not older.is_set() and len(tries) == 0
        try:
            await runs(self, *args)
        finally:
            if first:
                older.set()  # the first claim's supervisor, its cleanup done

    monkeypatch.setattr(WorkGate, "_settle", settle)
    monkeypatch.setattr(WorkGate, "_run", run)
    async with serving(gate, {"nightly:grade": grading}):
        await asyncio.wait_for(older.wait(), WAIT)
        assert second.is_set() and found.id in gate._running


async def test_a_cancel_and_a_steps_end_take_their_rows_in_one_order(conn: Session, db, other):
    """Ctrl-C on the CLI's nightly as one of its steps ends: the end holds the step's row, then
    the parent's for fan-in (`store.work.end`); the cancel takes the parent's open steps first,
    then the parent's, so the two take turns rather than deadlock (review round 1 of the cap,
    item 2)."""
    parent = await submit(db, "command:nightly", "the night", holds="nightly", turns=True)
    child = await submit(
        db, "nightly:classify", f"{parent.id}:classify", parent=parent.id, lasting=True
    )
    await conn.execute(
        "UPDATE work_items SET state = 'running', attempts = 1, lease_token = gen_random_uuid(), "
        "lease_until = now() + interval '1 hour' WHERE id = %s",
        (child.id,),
    )

    async def ctrl_c() -> WorkItem | None:
        async with db.write("test: Ctrl-C") as unit:
            return await queue.cancel(unit, parent.id)

    async with other.transaction():  # the step's end, between its two locks
        await other.execute("SELECT 1 FROM work_items WHERE id = %s FOR UPDATE", (child.id,))
        cancelling = asyncio.create_task(ctrl_c())
        await asyncio.sleep(0.3)
        await other.execute("SET LOCAL lock_timeout = '5s'")
        await other.execute(
            "SELECT 1 FROM work_items WHERE id = %s FOR NO KEY UPDATE", (parent.id,)
        )
    cancelled = await asyncio.wait_for(cancelling, 10)
    assert cancelled is not None and cancelled.cancel_asked is not None
