"""Declared work (docs/plans/a3-lanes.md, "Declared work", P7, V9): every class of work's lane,
level, holds and needs come from one map (`core.work.DECLARED`), and a class without a
declaration cannot be submitted; `take` orders due items by level first, admits an item only
when nothing running holds what conflicts with its holds and its needs hold, keeps back one
that waits holding nothing, and claims one at a time under the claim lock. On real Postgres,
with test classes (`tests.working.declared`) and a test need; where two sessions meet, a test
waits on what Postgres shows, under a timeout."""

import ast
import asyncio
import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from litwatch.core import work as classes
from litwatch.core.fulltext import (
    AUTOMATIC_PRIORITY,
    BACKGROUND_PRIORITY,
    REQUEST_PRIORITY,
    TEXT_PRIORITY,
    TEXT_REQUEST_PRIORITY,
)
from litwatch.core.work import (
    DECLARED,
    NEVER,
    Hold,
    Lane,
    Level,
    Mode,
    Outcome,
    UndeclaredWorkError,
    WorkClass,
    WorkItem,
)
from litwatch.gates.database import DatabaseGate
from litwatch.gates.work import WorkGate
from litwatch.jobs import commands
from litwatch.store import work as queue
from tests.sessions import Session, sibling, staged
from tests.working import declared, take, until, waiting_on_a_lock

LONG = timedelta(minutes=5)
CLAIM_LOCK = "SELECT 1 FROM work_claims"  # a claim waiting for another (`queue.take`)
SRC = Path(__file__).parent.parent / "src" / "litwatch"


async def submit(db: DatabaseGate, work: WorkClass, key: str, **kwargs) -> WorkItem:
    async with db.write("submit") as unit:
        return await queue.submit(unit, work, key, **kwargs)


async def end(db: DatabaseGate, item: WorkItem) -> None:
    async with db.write("end") as unit:
        assert await queue.end(unit, item, Outcome.DONE)


async def keys(gate: WorkGate, kinds: list[str]) -> list[str | None]:
    """The keys of the gate's claims until it takes nothing, then None."""
    taken: list[str | None] = []
    while (found := await take(gate, kinds)) is not None:
        taken.append(found.key)
    return [*taken, None]


async def holds(conn: Session, item_id: int) -> dict[str, bool]:
    rows = await (
        await conn.execute(
            "SELECT resource, exclusive FROM work_holds WHERE item_id = %s", (item_id,)
        )
    ).fetchall()
    return {r["resource"]: r["exclusive"] for r in rows}


@pytest.fixture
async def probe(conn: Session):
    """A table a test need reads: the need holds once it has a row."""
    await conn.execute("CREATE TABLE probe (id int PRIMARY KEY)")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch, probe) -> str:
    """The test need `test-open`, holding once `probe` has a row."""
    monkeypatch.setitem(queue.NEEDS, "test-open", "EXISTS (SELECT 1 FROM probe)")
    return "test-open"


@pytest.fixture
async def other(conn: Session) -> AsyncGenerator[Session]:
    """A second session, as another process's, to hold a claim open."""
    async with await sibling(conn) as session:
        yield session


# -- the map ---------------------------------------------------------------------------------------


def _made_outside_the_map() -> list[str]:
    """Where `src` makes a class of work other than in `core.work`: a call of `WorkClass`."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if path == SRC / "core" / "work.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if name == "WorkClass":
                    found.append(f"{path.relative_to(SRC)}:{node.lineno}")
    return found


def test_every_submit_path_names_a_declared_class():
    """A submitter names a `WorkClass` (the type `submit` and `ensure` take), and none is made
    outside `core.work`: every one comes from its constants or its choosers, and each of those,
    over everything a submitter passes it, is declared."""
    assert _made_outside_the_map() == []
    named = [v for v in vars(classes).values() if isinstance(v, WorkClass)]
    named += [classes.command(name) for name in commands.HANDLERS]
    named += [classes.find(by_owner) for by_owner in (True, False)]
    for priority in (TEXT_REQUEST_PRIORITY, TEXT_PRIORITY, BACKGROUND_PRIORITY):
        named.append(classes.pass_work(False, priority))
    for priority in (REQUEST_PRIORITY, AUTOMATIC_PRIORITY, BACKGROUND_PRIORITY):
        named.append(classes.pass_work(True, priority))
    undeclared = sorted({str(w) for w in named} - {str(w) for w in DECLARED})
    assert undeclared == []


async def test_every_job_kind_names_a_declared_class(conn: Session):
    """Each kind of job the database allows has its chunks' class declared."""
    row = await (
        await conn.execute(
            "SELECT pg_get_constraintdef(oid) AS check FROM pg_constraint "
            "WHERE conname = 'jobs_kind_check'"
        )
    ).fetchone()
    kinds = [part.split("'")[1] for part in row["check"].split(",")]
    assert "process" in kinds
    assert [k for k in kinds if classes.job(k) not in DECLARED] == []


async def test_a_class_without_a_declaration_cannot_be_submitted(conn: Session, db):
    with pytest.raises(UndeclaredWorkError):
        await submit(db, WorkClass("test:undeclared"), "1")
    with pytest.raises(UndeclaredWorkError):  # nor one needing a condition no one names
        await submit(db, declared("test:needy", needs=["test-nowhere"]), "1")
    assert (await (await conn.execute("SELECT count(*) AS n FROM work_items")).fetchone())["n"] == 0


# -- levels ----------------------------------------------------------------------------------------


async def test_due_items_go_by_level_then_priority_then_how_long_they_waited(conn: Session, db):
    """In one lane, the owner's items go before the nightly's and those before background's,
    whatever their priorities and however long they waited; within a level, by priority."""
    gate = WorkGate(db)
    past = datetime.now(UTC) - timedelta(minutes=5)
    for n, (key, level, priority) in enumerate(
        [
            ("background", Level.BACKGROUND, -9),
            ("nightly", Level.NIGHTLY, -5),
            ("owner later", Level.OWNER, 1),
            ("owner", Level.OWNER, 0),
        ]
    ):
        work = declared("test:levels", holds=key, level=level, priority=priority)
        await submit(db, work, key, not_before=past + timedelta(minutes=n))
    assert await keys(gate, ["test:levels"]) == [
        "owner",
        "owner later",
        "nightly",
        "background",
        None,
    ]


async def test_a_freed_hold_shared_across_lanes_goes_to_the_highest_level_waiting(
    conn: Session, db
):
    """Two lanes' classes share one exclusive hold (as Deep passes share `deep` whatever their
    purpose): while one runs, the others wait, and once it ends the owner's goes before the
    nightly's that waited longer, at a lower priority, in another lane."""
    gate = WorkGate(db)
    past = datetime.now(UTC) - timedelta(minutes=5)
    running = declared("test:deep", holds="deep", lane=Lane.PASSES)
    automatic = declared("test:deep", holds="deep", lane=Lane.PASSES, level=Level.NIGHTLY)
    request = declared("test:deep", holds="deep", level=Level.OWNER, priority=5)
    await submit(db, running, "running", not_before=past)
    first = await take(gate, ["test:deep"])
    assert first is not None and first.key == "running"
    await submit(db, automatic, "automatic", not_before=past)
    await submit(db, request, "request")
    assert await take(gate, ["test:deep"]) is None
    await end(db, first)
    assert await keys(gate, ["test:deep"]) == ["request", None]


# -- holds -----------------------------------------------------------------------------------------


async def test_an_exclusive_hold_waits_for_every_hold_and_shared_ones_run_together(
    conn: Session, db
):
    """Shared holds of one resource run together; an exclusive one waits for them all, and
    while it runs, holds of any mode wait for it. An item holding two resources is admitted
    only once both are free, and then holds both."""
    gate = WorkGate(db)
    past = datetime.now(UTC) - timedelta(minutes=5)
    shared = declared("test:r", holds=[Hold("r", Mode.SHARED)])
    exclusive = declared("test:r", holds="r")
    both = declared("test:r", holds=[Hold("r", Mode.SHARED), Hold("s")])
    await submit(db, shared, "shared 1", not_before=past)
    await submit(db, exclusive, "exclusive", not_before=past + timedelta(minutes=1))
    await submit(db, shared, "shared 2", not_before=past + timedelta(minutes=2))
    s1, s2 = await take(gate, ["test:r"]), await take(gate, ["test:r"])
    assert s1 is not None and s2 is not None and (s1.key, s2.key) == ("shared 1", "shared 2")
    assert await take(gate, ["test:r"]) is None  # the exclusive one waits for both
    await end(db, s1)
    assert await take(gate, ["test:r"]) is None
    await end(db, s2)
    e = await take(gate, ["test:r"])
    assert e is not None and e.key == "exclusive"
    await submit(db, shared, "shared 3")
    await submit(db, both, "both")
    assert await take(gate, ["test:r"]) is None  # neither mode beside an exclusive hold
    await end(db, e)
    assert await keys(gate, ["test:r"]) == ["shared 3", "both", None]
    found = await (
        await conn.execute("SELECT id FROM work_items WHERE key = 'both' AND state = 'running'")
    ).fetchone()
    assert await holds(conn, found["id"]) == {"r": False, "s": True}

    s_only = declared("test:r", holds="s")
    await submit(db, s_only, "s only")
    assert await take(gate, ["test:r"]) is None  # `both` holds `s` too, all at once


async def test_two_takers_in_different_lanes_racing_for_one_resource_get_one(
    conn: Session, db, other
):
    """Another process claims an item of the owner lane holding `r` exclusive, and this one
    claims at once an item of the passes lane holding `r` shared: this claim waits for the
    claim lock, then sees the other's claim and takes nothing. Their admissions differ, so
    only the claim lock keeps the second out."""
    gate = WorkGate(db)
    owner = declared("test:race", holds="r")
    passes = declared("test:race", holds=[Hold("r", Mode.SHARED), Hold("t")], lane=Lane.PASSES)
    await submit(db, owner, "owner")
    await submit(db, passes, "passes")
    async with other.transaction():
        peers = await queue.take(staged(other), ["test:race"], LONG)
        assert peers is not None and peers.key == "owner"
        mine = asyncio.create_task(take(gate, ["test:race"]))
        await until(lambda: waiting_on_a_lock(conn, CLAIM_LOCK), "the claim waits")
    async with asyncio.timeout(10):
        assert await mine is None
    running = await (
        await conn.execute("SELECT key FROM work_items WHERE state = 'running'")
    ).fetchall()
    assert [r["key"] for r in running] == ["owner"]


async def claim_timed(session: Session, kinds: list[str]) -> tuple[WorkItem | None, float]:
    """A claim in a unit of its own, committed, and how long it took, its wait included."""
    began = time.perf_counter()
    async with session.transaction():
        found = await queue.take(staged(session), kinds, LONG)
    return found, time.perf_counter() - began


def ms(times: list[float], at: float) -> str:
    return f"{sorted(times)[int(len(times) * at)] * 1000:.1f} ms"


async def test_a_burst_of_claims_by_eight_takers(conn: Session, db):
    """100 items, each holding its own resource, claimed and ended by 8 takers at once, each a
    process of its own: each item is claimed once and the lane never runs more than its
    capacity. Printed (R7, claims queue on one lock): the burst's time, a claim's time in it,
    its wait for the others included, and a claim's time with no one else claiming."""
    work = declared("test:burst", holds=[Hold("burst:{key}")])
    for n in range(100):
        await submit(db, work, str(n))
    claimed: list[int] = []
    claims: list[float] = []
    most = 0

    async def taker() -> None:
        nonlocal most
        async with await sibling(conn) as session:
            while True:
                found, took = await claim_timed(session, ["test:burst"])
                if found is None:
                    return
                claims.append(took)
                claimed.append(found.id)
                running = await (
                    await session.execute(
                        "SELECT count(*) AS n FROM work_items "
                        "WHERE lane = 'owner' AND state = 'running'"
                    )
                ).fetchone()
                most = max(most, running["n"])
                async with session.transaction():
                    assert await queue.end(staged(session), found, Outcome.DONE)

    started = time.perf_counter()
    async with asyncio.timeout(60):
        await asyncio.gather(*(taker() for _ in range(8)))
    elapsed = time.perf_counter() - started
    assert len(claimed) == len(set(claimed)) == 100
    assert most <= 8  # the owner lane's capacity
    attempts = await (
        await conn.execute("SELECT DISTINCT attempts, state FROM work_items")
    ).fetchall()
    assert [(r["attempts"], r["state"]) for r in attempts] == [(1, "ended")]

    alone: list[float] = []
    for n in range(100, 120):
        await submit(db, work, str(n))
    async with await sibling(conn) as session:
        for _ in range(20):
            found, took = await claim_timed(session, ["test:burst"])
            assert found is not None
            alone.append(took)
            async with session.transaction():
                assert await queue.end(staged(session), found, Outcome.DONE)
    print(
        f"\nV9 burst: 100 claims by 8 takers, each claimed and ended, in {elapsed:.3f}s; "
        f"a claim in it {ms(claims, 0.5)} at the median, {ms(claims, 0.95)} at the 95th "
        f"percentile; a claim alone {ms(alone, 0.5)} at the median"
    )


# -- needs -----------------------------------------------------------------------------------------


async def test_a_need_holds_an_item_back_until_it_holds(conn: Session, db, opened):
    """An item needing a condition waits while it does not hold, not due to the gate either, so
    the gate sleeps rather than looks again every second; once it holds, the item is taken.
    One needing a condition this image does not name (another image's) waits too."""
    gate = WorkGate(db)
    item = await submit(db, declared("test:need", needs=[opened]), "1")
    assert await take(gate, ["test:need"]) is None
    async with db.read("next wait") as unit:
        assert await queue.wait_seconds(unit, ["test:need"]) is None
    await conn.execute("INSERT INTO probe VALUES (1)")
    taken = await take(gate, ["test:need"])
    assert taken is not None and taken.id == item.id

    stranger = await submit(db, declared("test:need", holds="other"), "2")
    await conn.execute(
        "UPDATE work_items SET needs = '{test-elsewhere}' WHERE id = %s", (stranger.id,)
    )
    assert await take(gate, ["test:need"]) is None


async def test_an_item_waiting_on_a_need_leaves_its_holds_to_others(conn: Session, db, opened):
    """An item that waits for a need holds nothing meanwhile: a later, lower item holding the
    same resource runs; once the need holds, the first waits for it, then runs."""
    gate = WorkGate(db)
    past = datetime.now(UTC) - timedelta(minutes=5)
    needy = declared("test:need", holds="r", needs=[opened])
    plain = declared("test:need", holds="r", level=Level.BACKGROUND)
    await submit(db, needy, "needy", not_before=past)
    await submit(db, plain, "plain")
    ran = await take(gate, ["test:need"])
    assert ran is not None and ran.key == "plain"
    await conn.execute("INSERT INTO probe VALUES (1)")
    assert await take(gate, ["test:need"]) is None  # `plain` holds `r`
    await end(db, ran)
    assert await keys(gate, ["test:need"]) == ["needy", None]


# -- through a parent's life, and before declared work ---------------------------------------------


async def test_a_parent_between_turns_keeps_its_holds_and_resumes(conn: Session, db):
    """A parent run in turns holds its resource from its first claim to its end: between turns,
    pending, it keeps another item out, while its own resumed claims are not held back by it.
    A parent not yet claimed holds nothing."""
    gate = WorkGate(db)
    past = datetime.now(UTC) - timedelta(minutes=5)
    parent = declared("test:parent", holds="r")
    beside = declared("test:beside", holds=[Hold("r", Mode.SHARED)])
    kinds = ["test:parent", "test:beside"]
    await submit(db, parent, "p", turns=True, not_before=past)
    await submit(db, beside, "b")
    turn = await take(gate, kinds)
    assert turn is not None and turn.key == "p"
    async with db.write("a turn ends, its parent waits") as unit:
        assert await queue.again(unit, turn)  # due again at once: a child ended
    resumed = await take(gate, kinds)
    assert resumed is not None and resumed.key == "p"
    async with db.write("a turn ends, its parent waits") as unit:
        assert await queue.again(unit, resumed, NEVER)
    assert await take(gate, kinds) is None  # `b` waits for the parent's end
    await conn.execute("UPDATE work_items SET not_before = now() WHERE key = 'p'")
    last = await take(gate, kinds)
    assert last is not None and last.key == "p"
    await end(db, last)
    assert await keys(gate, kinds) == ["b", None]

    await submit(db, parent, "p2", turns=True, not_before=datetime.now(UTC) + LONG)
    await submit(db, beside, "b2")
    assert await keys(gate, kinds) == ["b2", None]  # `p2`, never claimed, holds nothing


async def test_an_item_without_hold_rows_holds_its_admission_exclusive(conn: Session, db):
    """Items written before declared work, or by the image before it after a rollback, have no
    hold rows: they hold their admission exclusive, as that image admits them, both ways. An
    item written now keeps writing its admission, its first exclusive hold."""
    gate = WorkGate(db)
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, state, lease_token, lease_until, attempts) "
        "VALUES ('test:old', '1', 'deep', 'running', gen_random_uuid(), now() + interval '1 hour', "
        "1)"
    )
    deep = await submit(db, classes.DEEP_AUTOMATIC, "7")
    assert deep.admission == "deep" and await holds(conn, deep.id) == {"deep": True}
    assert await take(gate, ["deep"]) is None

    await submit(db, declared("test:new", holds=[Hold("x", Mode.SHARED)]), "1")
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission) VALUES ('test:old', '2', 'x')"
    )
    taken = await take(gate, ["test:new", "test:old"])
    assert taken is not None and taken.kind == "test:new"
    assert await take(gate, ["test:new", "test:old"]) is None  # the old one waits for `x`


async def test_a_resubmission_that_changes_an_items_class_redeclares_it(conn: Session, db):
    """The owner's request of a queued automatic Deep read makes its item the owner's: its
    level and priority. A more urgent class moves a pending item's lane and holds with it; a
    running one keeps what it holds until it ends, and its successor takes the new class. A
    less urgent class changes nothing."""
    queued = await submit(db, classes.DEEP_AUTOMATIC, "7")
    asked = await submit(db, classes.DEEP_REQUEST, "7")
    assert asked.id == queued.id
    assert (asked.level, asked.priority) == (Level.OWNER, REQUEST_PRIORITY)
    assert (await submit(db, classes.DEEP_AUTOMATIC, "7")).level == Level.OWNER  # kept

    gate = WorkGate(db)
    slow = declared("test:moves", holds="x", level=Level.BACKGROUND)
    fast = declared("test:moves", holds="y", lane=Lane.PASSES)
    pending = await submit(db, slow, "pending")
    moved = await submit(db, fast, "pending")
    lane = await (
        await conn.execute("SELECT lane, work_class FROM work_items WHERE id = %s", (moved.id,))
    ).fetchone()
    assert moved.id == pending.id and moved.admission == "y"
    assert (lane["lane"], lane["work_class"]) == ("passes", str(fast))
    assert await holds(conn, moved.id) == {"y": True}

    running = await submit(db, slow, "running")
    taken = await take(gate, ["test:moves"])
    assert taken is not None and taken.key == "pending"  # the more urgent first
    taken = await take(gate, ["test:moves"])
    assert taken is not None and taken.id == running.id
    await submit(db, fast, "running")
    assert await holds(conn, running.id) == {"x": True}  # what it holds until it ends
    other = await submit(db, declared("test:moves", holds="x"), "other")
    assert await take(gate, ["test:moves"]) is None  # `x` is still held
    await end(db, taken)
    successor = await (
        await conn.execute(
            "SELECT id, lane, level FROM work_items WHERE key = 'running' AND state = 'pending'"
        )
    ).fetchone()
    assert (successor["lane"], successor["level"]) == ("passes", Level.OWNER)
    assert await holds(conn, successor["id"]) == {"y": True}
    assert other.id != successor["id"]


async def test_a_child_cannot_hold_what_its_parent_holds(conn: Session, db):
    """A parent holds what it holds to its end, so a child holding the same would wait for it
    forever: such a child is refused."""
    parent = await submit(db, declared("test:parent", holds="r"), "p", turns=True)
    with pytest.raises(ValueError, match="which it holds"):
        await submit(
            db, declared("test:child", holds=[Hold("r", Mode.SHARED)]), "c", parent=parent.id
        )
    child = await submit(db, declared("test:child", holds="s"), "c", parent=parent.id)
    assert child.state == "pending"
