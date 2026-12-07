"""Turns (docs/plans/a3-lanes.md, P2, V2): a parent run by a test Orchestrator in short turns.
Its children are submitted once; fan-in wakes it in the unit that ends the last child of its
current wait, two at once included; each release is recorded and replayed; a failed child lets
it go on; a kill at any turn boundary loses or repeats nothing; its run reads alive between
turns; and it holds its admission across turns while its children run. On real Postgres; where
two sessions meet, a test waits on what Postgres shows, never on time alone."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg.abc import Params

from litwatch.core.work import (
    NEVER,
    Child,
    ItemState,
    Lane,
    Outcome,
    Release,
    Waited,
    WorkItem,
)
from litwatch.gates.database import DatabaseGate, Query, WriteUnit
from litwatch.gates.work import Done, Settled, TerminalError, WorkGate
from litwatch.jobs.orchestrator import Body, OrchestratorWorker, Turn
from litwatch.store import jobs as jobs_store
from litwatch.store import runs
from litwatch.store import work as queue
from tests.sessions import Session, in_read, sibling, staged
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

PARENT = "test:parent"
A, B = "test:a", "test:b"  # the children's kinds, each holding itself
PARENT_WORK, A_WORK, B_WORK = declared(PARENT), declared(A), declared(B)
# The statement with which the unit that ends a child waits for its parent's row (`_fan_in`).
FAN_IN = "SELECT 1 FROM work_items WHERE id = $1 FOR NO KEY UPDATE"
CLAIM_LOCK = "SELECT 1 FROM work_claims"  # a claim waiting for another (`queue.take`)
WINDOW = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC))  # a harvest's


class Killed(BaseException):  # noqa: N818 - a death, simulated
    """The process dies here: its unit rolls back, and its lease lapses. Not an `Exception`, so
    no Worker's handling of a failure (an Orchestrator's `finish`) runs after it."""


# -- the test Orchestrator's bodies ----------------------------------------------------------------


async def two_steps(turn: Turn) -> dict[str, Any]:
    a = await turn.step("a", {"n": 1}, work=A_WORK)
    b = await turn.step("b", {"n": 2}, work=B_WORK)
    return {"a": [a.outcome, a.result, a.error], "b": [b.outcome, b.result]}


async def both(turn: Turn) -> list[str | None]:
    a = await turn.submit("a", {}, work=A_WORK)
    b = await turn.submit("b", {}, work=B_WORK)
    return [c.outcome for c in await turn.wait("both", [a, b])]


def deadline(turn: Turn) -> datetime:
    return datetime.fromisoformat(turn.item.scope["deadline"])


async def first_then_next(turn: Turn) -> dict[str, str | None]:
    first = await turn.step("first", {}, work=A_WORK, deadline=deadline(turn))
    then = await turn.step("then", {}, work=B_WORK)
    return {"first": first.outcome, "then": then.outcome}


async def on_time_or_late(turn: Turn) -> str:
    a = await turn.step("a", {}, work=A_WORK, deadline=deadline(turn))
    after = await turn.step("late" if a.outcome is None else "on time", {}, work=B_WORK)
    return after.key


async def both_by(turn: Turn) -> list[str | None]:
    a = await turn.submit("a", {}, work=A_WORK)
    b = await turn.submit("b", {}, work=B_WORK)
    return [c.outcome for c in await turn.wait("both", [a, b], deadline=deadline(turn))]


async def in_flight_by(turn: Turn) -> list[list[Any]]:
    a = await turn.submit("a", {}, work=A_WORK)
    b = await turn.submit("b", {}, work=B_WORK)
    got = await turn.wait("both", [a, b], deadline=deadline(turn))
    return [[c.outcome, c.in_flight] for c in got]


async def looked_late(turn: Turn) -> str | None:
    """Looks again at `a`, ended, past a deadline that has passed already."""
    a = await turn.step("a", {}, work=A_WORK)
    (looked,) = await turn.wait("look", [a], deadline=deadline(turn))
    return looked.outcome


async def at_once(turn: Turn) -> str:
    a = await turn.step("a", {}, work=A_WORK)
    await turn.wait("nothing", [])
    await turn.wait("a again", [a])
    return "done"


async def adopting(turn: Turn) -> list[int]:
    """Waits on the parent's children of kind `A`, items adopted into it, not its steps."""
    adopted = [c for c in await queue.children(turn.unit, turn.item.id) if c.kind == A]
    return [c.id for c in await turn.wait("adopted", adopted)]


async def adopted_of(turn: Turn) -> list[Child]:
    """The parent's children of kind `A`, items adopted into it, not its steps."""
    return [c for c in await queue.children(turn.unit, turn.item.id) if c.kind == A]


async def done_inline(turn: Turn) -> str | None:
    """Does its adopted child's work inline, ending it in the turn, then waits on it."""
    (adopted,) = await adopted_of(turn)
    await queue.done_elsewhere(turn.unit, A, adopted.key)
    (got,) = await turn.wait("inline", [adopted])
    return got.outcome


async def probe(turn: Turn) -> list[list[Any]]:
    """Waits on the children of kind `A` still open as it reaches the wait: none, on a replay
    after `a` ended."""
    await turn.submit("a", {}, work=A_WORK)
    still_open = [
        c
        for c in await queue.children(turn.unit, turn.item.id)
        if c.kind == A and c.outcome is None
    ]
    got = await turn.wait("cutoff", still_open, deadline=deadline(turn))
    await turn.step("after", {}, work=B_WORK)
    return [[c.id, c.outcome] for c in got]


async def releasing(turn: Turn) -> str:
    await turn.step("a", {}, work=A_WORK)
    await jobs_store.release(turn.unit)  # the nightly's last turn, under its `tonight` lock
    return "released"


async def counted(turn: Turn) -> int:
    run_id = await turn.run("test", WINDOW)
    a = await turn.step("a", {}, work=A_WORK)
    b = await turn.step("b", {}, work=B_WORK)
    await runs.finish(turn.unit, run_id, counts={"papers": a.result["papers"] + b.result["papers"]})
    return run_id


async def breaking(turn: Turn) -> None:
    """Opens its run and steps `a`; once `a` ended, submits `b` and fails for good."""
    await turn.run("test", WINDOW)
    await turn.step("a", {}, work=A_WORK)
    await turn.submit("b", {}, work=B_WORK)
    raise TerminalError("the night cannot go on", cost=Decimal("0.25"))


async def finishing(turn: Turn, error: Exception) -> None:
    """The nightly's failed end: its run closed with the error, its `tonight` jobs released."""
    assert turn.run_id is not None
    await runs.finish(turn.unit, turn.run_id, error=str(error))
    await jobs_store.release(turn.unit)


# -- helpers ---------------------------------------------------------------------------------------


async def submit_parent(
    db: DatabaseGate,
    key: str = "1",
    *,
    admission: str | None = None,
    priority: int = 0,
    lane: Lane | None = None,
    **kwargs: Any,
) -> WorkItem:
    """Submit a parent of a test class that holds `admission` (by default its kind) exclusive,
    at `priority`, in `lane` (by default the owner's)."""
    work = declared(PARENT, holds=admission, priority=priority, lane=lane)
    async with db.write("submit a parent") as unit:
        return await queue.submit(unit, work, key, turns=True, **kwargs)


async def run_turn(gate: WorkGate, taken: WorkItem, body: Body, **kwargs: Any) -> None:
    """A turn of `taken`, run as the gate runs a Worker."""
    worker = OrchestratorWorker(gate.db, body, **kwargs)
    assert isinstance(await gate._handle(taken, worker), Settled)


async def turn(gate: WorkGate, body: Body, **kwargs: Any) -> WorkItem:
    """The parent's next turn, taken and run as the gate takes and runs it."""
    taken = await take(gate, [PARENT])
    assert taken is not None
    await run_turn(gate, taken, body, **kwargs)
    return taken


async def end_in(
    gate: WorkGate, child: WorkItem, outcome: Outcome = Outcome.DONE, **kwargs
) -> None:
    """End `child` as the gate settles it, in a unit of its own."""
    async with gate._write("end") as unit:
        assert await queue.end(unit, child, outcome, **kwargs)


async def run_child(
    gate: WorkGate, kind: str, outcome: Outcome = Outcome.DONE, **kwargs: Any
) -> WorkItem:
    child = await take(gate, [kind])
    assert child is not None
    await end_in(gate, child, outcome, **kwargs)
    return child


async def children_of(conn: Session, parent_id: int) -> list[tuple[str, str, str]]:
    rows = await (
        await conn.execute(
            "SELECT kind, key, state FROM work_items WHERE parent_id = %s ORDER BY id",
            (parent_id,),
        )
    ).fetchall()
    return [(r["kind"], r["key"], r["state"]) for r in rows]


async def children_of_ids(conn: Session, parent_id: int) -> list[int]:
    rows = await (
        await conn.execute(
            "SELECT id FROM work_items WHERE parent_id = %s ORDER BY id", (parent_id,)
        )
    ).fetchall()
    return [r["id"] for r in rows]


async def waits_of(conn: Session, parent_id: int) -> list[Waited]:
    return await in_read(conn, queue.waits, parent_id)


async def alive(conn: Session) -> bool:
    """Whether the newest run of the test's kind is alive."""
    latest = await in_read(conn, runs.latest, "test")
    assert latest is not None
    return latest["alive"]


async def due(conn: Session, item_id: int) -> bool:
    row = await (
        await conn.execute(
            "SELECT state = 'pending' AND not_before <= now() AS due FROM work_items WHERE id = %s",
            (item_id,),
        )
    ).fetchone()
    return row["due"]


async def wake(conn: Session, item_id: int) -> None:
    """Make the parent due before its wait is released, as a resubmission or a take-back
    can: an extra turn, which must change nothing."""
    await conn.execute("UPDATE work_items SET not_before = now() WHERE id = %s", (item_id,))


async def clock(conn: Session, seconds: float) -> datetime:
    """The database's clock, `seconds` from now."""
    row = await (
        await conn.execute("SELECT clock_timestamp() + make_interval(secs => %s) AS at", (seconds,))
    ).fetchone()
    return row["at"]


# -- V2 --------------------------------------------------------------------------------------------


async def test_a_turn_submits_each_child_once(conn: Session, db):
    """Replayed from the top each turn, woken early or not, the body submits each step's child
    once: an open child is waited on again, an ended one returns its outcome."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, two_steps)
    await wake(conn, parent.id)
    await turn(gate, two_steps)  # `a` still open: waits again
    assert await children_of(conn, parent.id) == [(A, f"{parent.id}:a", "pending")]

    await run_child(gate, A, result={"n": 1})
    await turn(gate, two_steps)  # `a` ended: `b` submitted
    await wake(conn, parent.id)
    await turn(gate, two_steps)
    await run_child(gate, B, result={"n": 2})
    await turn(gate, two_steps)

    found = await item(conn, parent.id)
    assert (found.state, found.outcome) == (ItemState.ENDED, Outcome.DONE)
    assert found.result == {"a": ["done", {"n": 1}, None], "b": ["done", {"n": 2}]}
    assert await children_of(conn, parent.id) == [
        (A, f"{parent.id}:a", "ended"),
        (B, f"{parent.id}:b", "ended"),
    ]


async def test_fan_in_wakes_the_parent_in_the_unit_that_ends_the_last_child_of_its_wait(
    conn: Session, db
):
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, both)
    assert (await item(conn, parent.id)).not_before == NEVER  # its wait has no deadline
    await run_child(gate, A)
    assert not await due(conn, parent.id)  # `b` is still open

    b = await take(gate, [B])
    assert b is not None
    async with gate._write("end the last child") as unit:
        assert await queue.end(unit, b, Outcome.DONE)
        woken = await (
            await unit.execute(
                "SELECT not_before <= now() AS due FROM work_items WHERE id = %s", (parent.id,)
            )
        ).fetchone()
        assert woken is not None and woken["due"]  # in that unit
        assert not await due(conn, parent.id)  # and only once it commits
    assert await due(conn, parent.id)
    assert [(w.name, w.released) for w in await waits_of(conn, parent.id)] == [
        ("both", Release.CHILDREN)
    ]

    await turn(gate, both)
    assert (await item(conn, parent.id)).result == ["done", "done"]


async def test_two_children_ending_at_once_wake_the_parent_once_and_never_miss_it(
    conn: Session, db
):
    """Another process ends `a` and has not committed; `b`'s end waits for the parent's row,
    then sees `a` ended and releases the wait. Without that wait, each end would see the other
    child still open, and the parent would never wake."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, both)
    a, b = await take(gate, [A]), await take(gate, [B])
    assert a is not None and b is not None
    async with await sibling(conn) as other:
        async with other.transaction():
            assert await queue.end(staged(other), a, Outcome.DONE)
            held = await (
                await other.execute(
                    "SELECT released FROM work_waits WHERE parent_id = %s", (parent.id,)
                )
            ).fetchone()
            assert held["released"] is None  # `a`'s end saw `b` open
            ending = asyncio.create_task(end_in(gate, b))
            await until(lambda: waiting_on_a_lock(conn, FAN_IN), "b's end waits on the parent")
            assert not ending.done()
        async with asyncio.timeout(WAIT):
            await ending
    assert await due(conn, parent.id)
    assert [(w.name, w.released) for w in await waits_of(conn, parent.id)] == [
        ("both", Release.CHILDREN)
    ]


async def test_a_child_a_released_wait_left_open_holds_up_no_later_wait(conn: Session, db):
    gate = WorkGate(db)
    parent = await submit_parent(db, scope={"deadline": (await clock(conn, -60)).isoformat()})
    # Its first step's deadline passed already: `first` is left open, `then` submitted.
    await turn(gate, first_then_next)
    await run_child(gate, B)
    assert await due(conn, parent.id)  # though `first` is still open
    await turn(gate, first_then_next)

    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (Outcome.DONE, {"first": None, "then": "done"})
    assert [state for _, _, state in await children_of(conn, parent.id)] == ["pending", "ended"]


async def test_each_release_is_recorded_and_replayed(conn: Session, db):
    """The deadline passes with `a` open: that turn records the release and takes the late
    branch. `a` ends after; the replay reads the release and takes the late branch again,
    never submitting the other."""
    gate = WorkGate(db)
    at = await clock(conn, 1.5)
    parent = await submit_parent(db, scope={"deadline": at.isoformat()})
    await turn(gate, on_time_or_late)
    assert (await item(conn, parent.id)).not_before == at  # due again at its wait's deadline
    await until(lambda: passed(conn, at), "the deadline passed")
    await turn(gate, on_time_or_late)  # releases `a`'s wait by its deadline

    a = await run_child(gate, A)
    assert not await due(conn, parent.id)  # `a` is in no current wait
    await run_child(gate, B)
    await turn(gate, on_time_or_late)

    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (Outcome.DONE, f"{parent.id}:late")
    assert [key for _, key, _ in await children_of(conn, parent.id)] == [
        f"{parent.id}:a",
        f"{parent.id}:late",
    ]
    assert [(w.name, w.released, w.left_open) for w in await waits_of(conn, parent.id)] == [
        ("a", Release.DEADLINE, frozenset({a.id})),
        ("late", Release.CHILDREN, frozenset()),
    ]


async def test_a_failed_child_lets_the_parent_go_on(conn: Session, db):
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, two_steps)
    await run_child(gate, A, Outcome.FAILED, error="it broke")
    assert await due(conn, parent.id)
    await turn(gate, two_steps)
    await run_child(gate, B, result={"n": 2})
    await turn(gate, two_steps)

    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (
        Outcome.DONE,
        {"a": ["failed", None, "it broke"], "b": ["done", {"n": 2}]},
    )


@pytest.mark.parametrize("boundary", ["turn before its end", "turn after its end", "child end"])
async def test_a_kill_at_any_turn_boundary_loses_or_repeats_nothing(
    conn: Session, db, monkeypatch, boundary: str
):
    """Killed between a turn's submission and its end, the turn leaves nothing: its parent is
    taken back once its lease lapses, and the turn run again submits its child once. Killed
    after its end commits, the gate's give-back changes nothing. A child killed as it ends
    leaves its parent waiting, and ends it when run again."""
    gate = WorkGate(db, lease=SHORT)
    parent = await submit_parent(db)

    async def killed(*args: Any, **kwargs: Any) -> bool:
        raise Killed

    if boundary == "turn before its end":
        taken = await take(gate, [PARENT])
        assert taken is not None and taken.lease_until is not None
        with monkeypatch.context() as patched:
            patched.setattr(queue, "again", killed)
            with pytest.raises(Killed):
                await run_turn(gate, taken, two_steps)
        assert await children_of(conn, parent.id) == []
        await until(lambda: passed(conn, taken.lease_until), "the turn's lease lapsed")
        assert [t.id for t in await gate.take_back([PARENT])] == [parent.id]
        await turn(gate, two_steps)
    elif boundary == "turn after its end":
        taken = await turn(gate, two_steps)
        await gate._give_back(taken)  # as a gate stopping with the claim does
        assert (await item(conn, parent.id)).not_before == NEVER
    else:
        await turn(gate, two_steps)
        a = await take(gate, [A])
        assert a is not None and a.lease_until is not None
        with monkeypatch.context() as patched:
            patched.setattr(queue, "_fan_in", killed)
            with pytest.raises(Killed):
                await end_in(gate, a)
        assert not await due(conn, parent.id)
        await until(lambda: passed(conn, a.lease_until), "the child's lease lapsed")
        assert [t.id for t in await gate.take_back([A])] == [a.id]
    assert await children_of(conn, parent.id) == [(A, f"{parent.id}:a", "pending")]

    await run_child(gate, A, result={"n": 1})
    assert await due(conn, parent.id)
    await turn(gate, two_steps)
    await run_child(gate, B, result={"n": 2})
    await turn(gate, two_steps)
    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (
        Outcome.DONE,
        {"a": ["done", {"n": 1}, None], "b": ["done", {"n": 2}]},
    )
    assert await children_of(conn, parent.id) == [
        (A, f"{parent.id}:a", "ended"),
        (B, f"{parent.id}:b", "ended"),
    ]


async def test_a_parents_run_reads_alive_between_turns(conn: Session, db):
    """The run a parent opens is one run across its turns, over the window its first turn
    gave, alive while the parent has not ended, with no lease held between turns, and closed by
    its last turn with its steps' counts summed."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, counted)
    assert (await item(conn, parent.id)).lease_token is None
    latest = await in_read(conn, runs.latest, "test")
    assert latest is not None and (latest["alive"], latest["work_id"]) == (True, parent.id)
    await wake(conn, parent.id)
    await turn(gate, counted)
    await run_child(gate, A, result={"papers": 2})
    await turn(gate, counted)
    assert await alive(conn)
    await run_child(gate, B, result={"papers": 3})
    await turn(gate, counted)

    rows = await (
        await conn.execute("SELECT id, finished_at, counts, window_from, window_to FROM runs")
    ).fetchall()
    assert len(rows) == 1 and rows[0]["finished_at"] is not None
    assert (rows[0]["window_from"], rows[0]["window_to"]) == WINDOW
    assert rows[0]["counts"] == {"papers": 5}
    assert (await item(conn, parent.id)).result == rows[0]["id"]
    assert not await alive(conn)


async def test_a_parent_holding_its_admission_across_turns_blocks_a_second_while_its_children_run(
    conn: Session, db, monkeypatch
):
    """Two parents of one admission in the nightly lane (capacity one), the second more urgent:
    the first, once started, holds the admission between its turns and through a restart, so
    its child runs in the lane and the second waits until the first has ended. A parent
    between turns takes no room in its lane."""
    nightly_child = declared(A, lane=Lane.NIGHTLY)

    async def one_step(turn: Turn) -> str | None:
        return (await turn.step("c", {}, work=nightly_child)).outcome

    gate = WorkGate(db, lease=SHORT)
    kinds = [PARENT, A]
    first = await submit_parent(db, "first", admission="nightly", lane=Lane.NIGHTLY)
    await turn(gate, one_step)
    second = await submit_parent(db, "second", admission="nightly", priority=-1, lane=Lane.NIGHTLY)
    child = await take(gate, kinds)
    assert child is not None and child.kind == A
    assert await take(gate, kinds) is None  # the lane is full; the second is held back anyway
    await end_in(gate, child)

    killed = await take(gate, kinds)  # the first's last turn, whose process dies
    assert killed is not None and killed.id == first.id and killed.lease_until is not None
    await until(lambda: passed(conn, killed.lease_until), "the turn's lease lapsed")
    assert [t.id for t in await gate.take_back(kinds)] == [first.id]
    resumed = await take(gate, kinds)
    assert resumed is not None and resumed.id == first.id
    await run_turn(gate, resumed, one_step)
    assert (await item(conn, first.id)).outcome == Outcome.DONE

    after = await take(gate, kinds)
    assert after is not None and after.id == second.id


async def test_a_gate_runs_a_parent_in_turns_woken_by_its_children(conn: Session, db):
    async def child(item: WorkItem) -> Done:
        return Done(result=item.scope)

    parent = await submit_parent(db)
    workers = {PARENT: OrchestratorWorker(db, two_steps), A: child, B: child}
    async with serving(WorkGate(db, poll=60), workers):
        await until(state_is(conn, parent.id, ItemState.ENDED), "the parent ran its turns")
    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (
        Outcome.DONE,
        {"a": ["done", {"n": 1}, None], "b": ["done", {"n": 2}]},
    )


async def test_turns_read_by_their_indexes(conn: Session, db, monkeypatch):
    """A turn and a child's end run per item, however wide a step fans out: each statement
    they ran here on work items and waits (a two-step turn's first, and its first child's end)
    reads by an index (P26), planned with sequential scans off on a table of mostly ended
    items, some of them children."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, state, outcome, ended_at) "
        "SELECT 'fulltext', n::text, 'fulltext:' || n, 'ended', 'done', now() "
        "FROM generate_series(1, 3000) n"
    )
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, state, outcome, ended_at, parent_id) "
        "SELECT 'test:old', n::text, 'test:old', 'ended', 'done', now(), 1 "
        "FROM generate_series(1, 300) n"
    )
    await conn.execute("ANALYZE work_items")
    gate = WorkGate(db)
    parent = await submit_parent(db)

    asked: list[tuple[LiteralString, Params | None]] = []
    execute = WriteUnit.execute

    async def recording(self: WriteUnit, query: Query, params: Params | None = None, **kwargs):
        if (
            isinstance(query, str)
            and query.startswith(("SELECT", "UPDATE"))
            and any(table in query for table in ("work_items", "work_waits"))
        ):
            asked.append((cast(LiteralString, query), params))
        return await execute(self, query, params, **kwargs)

    taken = await take(gate, [PARENT])
    assert taken is not None
    with monkeypatch.context() as patched:
        patched.setattr(WriteUnit, "execute", recording)
        await run_turn(gate, taken, two_steps)
        await run_child(gate, A)
    assert await due(conn, parent.id)

    async with db.write("plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        plans = []
        for query, params in asked:
            rows = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
            plans.append((query, "\n".join(r["QUERY PLAN"] for r in rows)))
    for query, plan in plans:
        assert "Seq Scan on work_items" not in plan, (query, plan)
        assert "Seq Scan on work_waits" not in plan, (query, plan)
    (read,) = [plan for query, plan in plans if "WHERE parent_id = %s ORDER BY id" in query]
    assert "work_items_parent" in read, read


# -- late ends, records, successors, locks and races -----------------------------------------------


async def test_a_child_ending_past_the_deadline_before_the_parents_turn_has_ended(
    conn: Session, db
):
    """`a` ends after its wait's deadline, before the parent's turn at it: the wait is released
    as things stand then, by its children, and the parent takes the on-time branch."""
    gate = WorkGate(db)
    at = await clock(conn, 1.5)
    parent = await submit_parent(db, scope={"deadline": at.isoformat()})
    await turn(gate, on_time_or_late)
    a = await take(gate, [A])
    assert a is not None
    await until(lambda: passed(conn, at), "the deadline passed")
    await end_in(gate, a)
    assert [(w.name, w.released, w.left_open) for w in await waits_of(conn, parent.id)] == [
        ("a", Release.CHILDREN, frozenset())
    ]
    assert await due(conn, parent.id)
    await turn(gate, on_time_or_late)
    await run_child(gate, B)
    await turn(gate, on_time_or_late)
    assert (await item(conn, parent.id)).result == f"{parent.id}:on time"


async def test_a_wait_whose_children_ended_before_it_is_reached_past_its_deadline_has_ended(
    conn: Session, db
):
    """`a` ends after the deadline, which has passed when the wait on it is first reached: the
    wait is released by its children, `a` with its outcome."""
    gate = WorkGate(db)
    parent = await submit_parent(db, scope={"deadline": (await clock(conn, -60)).isoformat()})
    await turn(gate, looked_late)
    await run_child(gate, A)
    await turn(gate, looked_late)
    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (Outcome.DONE, "done")
    assert [(w.name, w.released) for w in await waits_of(conn, parent.id)] == [
        ("a", Release.CHILDREN),
        ("look", Release.CHILDREN),
    ]


async def test_a_deadline_release_marks_the_children_running_at_it_in_flight(conn: Session, db):
    """At the deadline `a` runs and `b` has not started: both are left open, `a` in flight, on
    the record and on the answer; `a` ending after changes neither."""
    gate = WorkGate(db)
    at = await clock(conn, 1.5)
    parent = await submit_parent(db, scope={"deadline": at.isoformat()})
    await turn(gate, in_flight_by)
    a = await take(gate, [A])
    assert a is not None
    await until(lambda: passed(conn, at), "the deadline passed")
    await turn(gate, in_flight_by)
    await end_in(gate, a)

    b = (await children_of_ids(conn, parent.id))[1]
    assert [(w.released, w.left_open, w.in_flight) for w in await waits_of(conn, parent.id)] == [
        (Release.DEADLINE, frozenset({a.id, b}), frozenset({a.id}))
    ]
    assert (await item(conn, parent.id)).result == [[None, True], [None, False]]


async def test_a_childs_end_past_the_deadline_leaves_the_deadline_release_to_the_parent(
    conn: Session, db
):
    """`b` ends past the deadline with `a` still open: its end releases nothing, and the
    parent's turn, due at the deadline, releases the wait by it, as things stand then."""
    gate = WorkGate(db)
    at = await clock(conn, 1.5)
    parent = await submit_parent(db, scope={"deadline": at.isoformat()})
    await turn(gate, both_by)
    await until(lambda: passed(conn, at), "the deadline passed")
    await run_child(gate, B)
    assert [w.released for w in await waits_of(conn, parent.id)] == [None]
    await turn(gate, both_by)
    a = (await children_of_ids(conn, parent.id))[0]
    assert [(w.released, w.left_open) for w in await waits_of(conn, parent.id)] == [
        (Release.DEADLINE, frozenset({a}))
    ]
    assert (await item(conn, parent.id)).result == [None, "done"]


async def test_a_deadline_release_is_decided_at_the_instant_of_its_snapshot(
    conn: Session, db, monkeypatch
):
    """The parent's turn, early, reads its children before the deadline, and its statement is
    held there while `a` starts running and the deadline passes. Decided by the clock read
    after, the wait would be released by its deadline with `a` missing from `in_flight`; decided
    at its statement's start, it holds, and the turn at the deadline marks `a` in flight."""
    await conn.execute("CREATE TABLE pause (id int PRIMARY KEY)")
    await conn.execute("INSERT INTO pause VALUES (1)")
    execute = WriteUnit.execute

    async def paused(self: WriteUnit, query: Query, params: Params | None = None, **kwargs):
        if isinstance(query, str) and query.startswith("SELECT w.name") and "ARRAY(" in query:
            # The pause comes after the statement's snapshot, before its select list is read.
            query = cast(
                LiteralString,
                query.replace(
                    "FROM work_waits w",
                    "FROM (SELECT id FROM pause FOR UPDATE) held, work_waits w",
                ),
            )
        return await execute(self, query, params, **kwargs)

    gate = WorkGate(db)
    at = await clock(conn, 2)
    parent = await submit_parent(db, scope={"deadline": at.isoformat()})
    await turn(gate, in_flight_by)
    await wake(conn, parent.id)
    early = await take(gate, [PARENT])
    assert early is not None
    async with await sibling(conn) as other:
        async with other.transaction():
            await other.execute("SELECT id FROM pause FOR UPDATE")
            with monkeypatch.context() as patched:
                patched.setattr(WriteUnit, "execute", paused)
                turning = asyncio.create_task(run_turn(gate, early, in_flight_by))
                await until(lambda: waiting_on_a_lock(conn, "SELECT w.name"), "the turn reads")
                a = await take(gate, [A])
                assert a is not None
                await until(lambda: passed(conn, at), "the deadline passed")
        async with asyncio.timeout(WAIT):
            await turning
    assert [w.released for w in await waits_of(conn, parent.id)] == [None]

    await turn(gate, in_flight_by)
    assert [(w.released, w.in_flight) for w in await waits_of(conn, parent.id)] == [
        (Release.DEADLINE, frozenset({a.id}))
    ]
    assert (await item(conn, parent.id)).result == [[None, True], [None, False]]


async def test_a_wait_over_when_first_reached_is_recorded_released(conn: Session, db):
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, at_once)
    await run_child(gate, A)
    await turn(gate, at_once)
    assert (await item(conn, parent.id)).outcome == Outcome.DONE
    assert [(w.name, w.released) for w in await waits_of(conn, parent.id)] == [
        ("a", Release.CHILDREN),
        ("a again", Release.CHILDREN),
        ("nothing", Release.CHILDREN),
    ]


async def test_a_parent_resubmitted_while_its_turn_runs_keeps_turns_in_its_successor(
    conn: Session, db
):
    """A parent asked for again while a turn runs ends as itself, and its successor runs in
    turns too: it holds its admission between turns as the parent did."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    taken = await take(gate, [PARENT])
    assert taken is not None
    async with db.write("asked again") as unit:
        await queue.submit(unit, PARENT_WORK, parent.key, turns=True)
    await end_in(gate, taken)
    row = await (
        await conn.execute(
            "SELECT turns FROM work_items WHERE kind = %s AND key = %s AND state = 'pending'",
            (PARENT, parent.key),
        )
    ).fetchone()
    assert row is not None and row["turns"]


async def test_a_child_adopted_during_the_turn_that_first_waits_on_it_is_answered(
    conn: Session, db
):
    """A child adopted while a turn runs, after its children were read, and waited on in that
    turn past the wait's deadline, comes back left open, not as an error."""
    gate = WorkGate(db)
    parent = await submit_parent(db)

    async def adopting_late(turn: Turn) -> list[int]:
        await queue.submit(turn.unit, A_WORK, "late", parent=turn.item.id)
        adopted = [c for c in await queue.children(turn.unit, turn.item.id) if c.kind == A]
        past = datetime.now(UTC) - timedelta(hours=1)
        return [c.id for c in await turn.wait("late", adopted, deadline=past)]

    await turn(gate, adopting_late)
    ended = await item(conn, parent.id)
    assert (ended.state, ended.outcome) == (ItemState.ENDED, Outcome.DONE)
    (adopted,) = [
        r["id"]
        for r in await (
            await conn.execute("SELECT id FROM work_items WHERE kind = %s", (A,))
        ).fetchall()
    ]
    assert ended.result == [adopted]


async def test_a_wait_first_reached_after_its_turn_ended_the_child_answers_it_ended(
    conn: Session, db
):
    """The turn ends its adopted child itself, then first reaches the wait on it: the wait is
    released by its children, and answers the child as it ended, as a replay would."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    async with db.write("adopt") as unit:
        await queue.submit(unit, A_WORK, "pass", parent=parent.id)
    await turn(gate, done_inline)
    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (Outcome.DONE, "done")


async def test_a_wait_held_when_its_turn_began_is_released_by_the_child_that_turn_ends(
    conn: Session, db
):
    """The wait holds when the turn begins; the turn ends its child, which releases the wait
    in the turn's own unit; the wait then answers, rather than leaving the parent to wait for
    good."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    async with db.write("adopt") as unit:
        await queue.submit(unit, A_WORK, "pass", parent=parent.id)

    async def waits_first(turn: Turn) -> str | None:
        (adopted,) = await adopted_of(turn)
        (got,) = await turn.wait("inline", [adopted])
        return got.outcome

    await turn(gate, waits_first)
    assert [w.released for w in await waits_of(conn, parent.id)] == [None]
    await wake(conn, parent.id)
    await turn(gate, done_inline)
    found = await item(conn, parent.id)
    assert (found.state, found.outcome, found.result) == (ItemState.ENDED, Outcome.DONE, "done")


async def test_a_turn_settles_beside_a_unit_adopting_one_child_and_ending_another(
    conn: Session, db
):
    """While a turn holds the parent, another unit adopts a child (its key share on the
    parent) and ends the child the turn waits on (waiting for the parent's row). The turn
    settles beside that key share, without waiting on it, and that unit then releases the
    wait: neither is aborted as a deadlock."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    async with db.write("adopt") as unit:
        await queue.submit(unit, A_WORK, "first", parent=parent.id)
    await turn(gate, adopting)
    first = await take(gate, [A])
    assert first is not None
    await wake(conn, parent.id)
    inside, go = asyncio.Event(), asyncio.Event()

    async def held(turn: Turn) -> list[int]:
        inside.set()
        await go.wait()
        return await adopting(turn)

    async def produce() -> None:
        async with gate._write("adopt and end") as unit:
            await queue.submit(unit, A_WORK, "second", parent=parent.id)
            assert await queue.end(unit, first, Outcome.DONE)

    turning = asyncio.create_task(turn(gate, held))
    async with asyncio.timeout(WAIT):
        await inside.wait()
    producing = asyncio.create_task(produce())
    await until(lambda: waiting_on_a_lock(conn, FAN_IN), "the end waits for the parent")
    go.set()
    async with asyncio.timeout(WAIT):
        await asyncio.gather(turning, producing)
    assert [(w.children, w.released) for w in await waits_of(conn, parent.id)] == [
        ((first.id,), Release.CHILDREN)
    ]
    assert await due(conn, parent.id)


async def test_a_wait_follows_an_adopted_child_resubmitted_while_it_runs(conn: Session, db):
    """The adopted item ends, before the wait on it is released, with a resubmission open: its
    successor is the parent's child, in its place in the wait, so the wait holds until the
    successor ends, and the release records the successor."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    async with db.write("adopt") as unit:
        await queue.submit(unit, A_WORK, "pass", parent=parent.id)
    await turn(gate, adopting)
    first = await take(gate, [A])
    assert first is not None
    async with db.write("asked again") as unit:
        await queue.submit(unit, A_WORK, "pass")
    await end_in(gate, first)
    (successor,) = [
        r["id"]
        for r in await (
            await conn.execute(
                "SELECT id FROM work_items WHERE parent_id = %s AND state = 'pending'",
                (parent.id,),
            )
        ).fetchall()
    ]
    assert [(w.children, w.released) for w in await waits_of(conn, parent.id)] == [
        ((successor,), None)
    ]
    assert not await due(conn, parent.id)

    await run_child(gate, A)
    assert await due(conn, parent.id)
    await turn(gate, adopting)
    assert (await item(conn, parent.id)).result == [successor]
    assert [(w.children, w.released) for w in await waits_of(conn, parent.id)] == [
        ((successor,), Release.CHILDREN)
    ]


async def test_a_released_waits_replay_answers_from_its_record(conn: Session, db):
    """The deadline leaves `a` open and the parent goes on; `a` ends; the replay, whose call
    now names no child, answers as the release did: `a`, with no outcome."""
    gate = WorkGate(db)
    parent = await submit_parent(db, scope={"deadline": (await clock(conn, -60)).isoformat()})
    await turn(gate, probe)
    a = await run_child(gate, A)
    assert not await due(conn, parent.id)
    await run_child(gate, B)
    await turn(gate, probe)
    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (Outcome.DONE, [[a.id, None]])


async def test_a_turn_opens_with_the_locks_its_orchestrator_declares(conn: Session, db):
    """The last turn releases the `tonight` jobs in the unit that ends the parent, which needs
    the `tonight` lock the Orchestrator declares."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    await turn(gate, releasing, locks=["tonight"])
    await run_child(gate, A)
    await turn(gate, releasing, locks=["tonight"])
    found = await item(conn, parent.id)
    assert (found.outcome, found.result) == (Outcome.DONE, "released")


async def test_a_turn_failing_for_good_ends_the_parent_through_its_finish(conn: Session, db):
    """The turn after `a` ended fails for good: what it wrote rolls back (`b`), and the parent
    ends failed, with the error's cost, in the unit where its Orchestrator's `finish` closes the
    run and releases the `tonight` jobs, under the lock it declares."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    kwargs: dict[str, Any] = {"locks": ["tonight"], "finish": finishing}
    await turn(gate, breaking, **kwargs)
    await run_child(gate, A)
    await turn(gate, breaking, **kwargs)

    found = await item(conn, parent.id)
    assert (found.state, found.outcome) == (ItemState.ENDED, Outcome.FAILED)
    assert found.error == "TerminalError: the night cannot go on"
    cost = await (
        await conn.execute("SELECT cost FROM work_items WHERE id = %s", (parent.id,))
    ).fetchone()
    assert cost["cost"] == Decimal("0.25")
    assert [key for _, key, _ in await children_of(conn, parent.id)] == [f"{parent.id}:a"]
    (run,) = await (await conn.execute("SELECT finished_at, error FROM runs")).fetchall()
    assert run["finished_at"] is not None and run["error"] == "the night cannot go on"
    assert not await alive(conn)


async def test_a_turn_failing_retryably_is_given_back_without_its_finish(conn: Session, db):
    """A turn that lost a deadlock leaves the parent to the gate, which tries it again: no
    `finish`, no end."""
    finished: list[Exception] = []

    async def deadlocked(turn: Turn) -> None:
        await turn.run("test")
        raise psycopg.errors.DeadlockDetected("lost a deadlock")

    async def noting(turn: Turn, error: Exception) -> None:
        finished.append(error)

    gate = WorkGate(db)
    parent = await submit_parent(db)
    taken = await take(gate, [PARENT])
    assert taken is not None
    with pytest.raises(psycopg.errors.DeadlockDetected):
        await gate._handle(taken, OrchestratorWorker(db, deadlocked, finish=noting))
    assert finished == []
    assert (await item(conn, parent.id)).state == ItemState.RUNNING
    assert await (await conn.execute("SELECT id FROM runs")).fetchall() == []


async def test_a_claim_racing_a_parents_first_turn_fails_once_that_parent_holds_its_admission(
    conn: Session, db
):
    """Another process claims parent `first` and, in the same transaction, sends it back to
    pending, as its first turn does; this claim waits for the claim lock, then finds what
    `first` holds held, between its turns, and claims nothing."""
    gate = WorkGate(db)
    first = await submit_parent(db, "first", admission="once")
    second = await submit_parent(db, "second", admission="once")
    async with await sibling(conn) as other:
        async with other.transaction():
            peers = await queue.take(staged(other), [PARENT], SHORT)
            assert peers is not None and peers.id == first.id
            assert await queue.again(staged(other), peers, NEVER)
            mine = asyncio.create_task(take(gate, [PARENT]))
            await until(lambda: waiting_on_a_lock(conn, CLAIM_LOCK), "the claim waits")
        async with asyncio.timeout(WAIT):
            assert await mine is None
    found = await item(conn, second.id)
    assert (found.state, found.attempts) == (ItemState.PENDING, 0)


# -- P2 turns, as P3 gives them production callers (docs/plans/a3-lanes.md, P3 notes) ------------


async def test_a_pending_parent_made_more_urgent_takes_no_hold_its_children_hold(conn: Session, db):
    """A parent not yet started has a child attached holding `r`; resubmitted under a class
    that would hold `r` too, it is refused, as a new child holding what its parent holds is: one
    of the two would wait for the other forever."""
    parent = await submit_parent(db, admission="p")
    async with db.write("a child") as unit:
        await queue.submit(unit, declared(A, holds="r"), "c", parent=parent.id)
    with pytest.raises(ValueError, match="its child"):
        async with db.write("made more urgent") as unit:
            await queue.submit(
                unit, declared(PARENT, holds="r", priority=-1), parent.key, turns=True
            )


async def test_a_started_parents_resubmission_keeps_its_own_time_for_its_successor(
    conn: Session, db
):
    """A parent asked for again, for two hours from now, while its turn runs: its successor,
    made as it ends, is due then, the time the resubmission asked for, not the parent's next
    turn's nor now."""
    gate = WorkGate(db)
    parent = await submit_parent(db)
    taken = await take(gate, [PARENT])
    assert taken is not None
    later = datetime.now(UTC) + timedelta(hours=2)
    async with db.write("asked again, for later") as unit:
        await queue.submit(unit, PARENT_WORK, parent.key, turns=True, not_before=later)
    await end_in(gate, taken)
    row = await (
        await conn.execute(
            "SELECT not_before FROM work_items WHERE kind = %s AND key = %s AND state = 'pending'",
            (PARENT, parent.key),
        )
    ).fetchone()
    assert row is not None and row["not_before"] == later


async def test_a_child_declaring_no_hold_is_checked_by_the_admission_it_holds(conn: Session, db):
    """A child whose class declares no hold holds its `kind:key` admission as it is claimed
    (`store.work._holds_of`): one whose parent holds that resource is refused at submission,
    compared by what it holds, not by what it declares."""
    parent = await submit_parent(db, admission=f"{A}:c")
    with pytest.raises(ValueError, match="which it holds"):
        async with db.write("a child") as unit:
            await queue.submit(unit, declared(A, holds=()), "c", parent=parent.id)
