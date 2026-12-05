"""Turns (docs/plans/a3-lanes.md, P2, V2): a parent run by a test Orchestrator in short turns.
Its children are submitted once; fan-in wakes it in the unit that ends the last child of its
current wait, two at once included; each release is recorded and replayed; a failed child lets
it go on; a kill at any turn boundary loses or repeats nothing; its run reads alive between
turns; and it holds its admission across turns while its children run. On real Postgres; where
two sessions meet, a test waits on what Postgres shows, never on time alone."""

import asyncio
from datetime import datetime
from typing import Any, LiteralString, cast

import pytest
from psycopg.abc import Params

from litwatch.core import work as work_core
from litwatch.core.work import NEVER, ItemState, Lane, Outcome, Release, Waited, WorkItem
from litwatch.gates.database import DatabaseGate, Query, WriteUnit
from litwatch.gates.work import Done, Settled, WorkGate
from litwatch.jobs.orchestrator import Body, OrchestratorWorker, Turn
from litwatch.store import runs
from litwatch.store import work as queue
from tests.sessions import Session, in_read, sibling, staged
from tests.working import (
    SHORT,
    WAIT,
    item,
    passed,
    serving,
    state_is,
    take,
    until,
    waiting_on_a_lock,
)

PARENT = "test:parent"
A, B = "test:a", "test:b"  # the children's kinds, each its own admission
# The statement with which the unit that ends a child waits for its parent's row (`_fan_in`).
FAN_IN = "SELECT 1 FROM work_items WHERE id = $1 FOR NO KEY UPDATE"


class Killed(Exception):  # noqa: N818 - a death, simulated
    """The process dies here: its unit rolls back, and its lease lapses."""


# -- the test Orchestrator's bodies ----------------------------------------------------------------


async def two_steps(turn: Turn) -> dict[str, Any]:
    a = await turn.step("a", {"n": 1}, kind=A)
    b = await turn.step("b", {"n": 2}, kind=B)
    return {"a": [a.outcome, a.result, a.error], "b": [b.outcome, b.result]}


async def both(turn: Turn) -> list[str | None]:
    a = await turn.submit("a", {}, kind=A)
    b = await turn.submit("b", {}, kind=B)
    return [c.outcome for c in await turn.wait("both", [a, b])]


def deadline(turn: Turn) -> datetime:
    return datetime.fromisoformat(turn.item.scope["deadline"])


async def first_then_next(turn: Turn) -> dict[str, str | None]:
    first = await turn.step("first", {}, kind=A, deadline=deadline(turn))
    then = await turn.step("then", {}, kind=B)
    return {"first": first.outcome, "then": then.outcome}


async def on_time_or_late(turn: Turn) -> str:
    a = await turn.step("a", {}, kind=A, deadline=deadline(turn))
    after = await turn.step("late" if a.outcome is None else "on time", {}, kind=B)
    return after.key


async def counted(turn: Turn) -> int:
    run_id = await turn.run("test")
    a = await turn.step("a", {}, kind=A)
    b = await turn.step("b", {}, kind=B)
    await runs.finish(turn.unit, run_id, counts={"papers": a.result["papers"] + b.result["papers"]})
    return run_id


# -- helpers ---------------------------------------------------------------------------------------


async def submit_parent(db: DatabaseGate, key: str = "1", **kwargs: Any) -> WorkItem:
    async with db.write("submit a parent") as unit:
        return await queue.submit(unit, PARENT, key, turns=True, **kwargs)


async def run_turn(gate: WorkGate, taken: WorkItem, body: Body) -> None:
    """A turn of `taken`, run as the gate runs a Worker."""
    assert isinstance(await gate._handle(taken, OrchestratorWorker(gate.db, body)), Settled)


async def turn(gate: WorkGate, body: Body) -> WorkItem:
    """The parent's next turn, taken and run as the gate takes and runs it."""
    taken = await take(gate, [PARENT])
    assert taken is not None
    await run_turn(gate, taken, body)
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
    """The run a parent opens is one run across its turns, alive while the parent has not
    ended, with no lease held between turns, and closed by its last turn with its steps'
    counts summed."""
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

    rows = await (await conn.execute("SELECT id, finished_at, counts FROM runs")).fetchall()
    assert len(rows) == 1 and rows[0]["finished_at"] is not None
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
    monkeypatch.setitem(work_core._LANES, PARENT, Lane.NIGHTLY)
    monkeypatch.setitem(work_core._LANES, A, Lane.NIGHTLY)

    async def one_step(turn: Turn) -> str | None:
        return (await turn.step("c", {}, kind=A)).outcome

    gate = WorkGate(db, lease=SHORT)
    kinds = [PARENT, A]
    first = await submit_parent(db, "first", admission="nightly")
    await turn(gate, one_step)
    second = await submit_parent(db, "second", admission="nightly", priority=-1)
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
    """A turn and a child's end run per item, however wide a step fans out: each of their
    statements on work items and waits reads by an index (P26), planned with sequential scans
    off on a table of mostly ended items, some of them children."""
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
