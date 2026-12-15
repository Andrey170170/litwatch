"""The Database gate exposes pre-checkout pressure and records completed units."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import Context, copy_context

import pytest

from litwatch.gates import database, pressure
from litwatch.gates.context import Attribution, attributed, attribution, bookkeeping
from litwatch.gates.database import DatabaseGate, PoolTimeoutError, Shares
from litwatch.gates.pressure import DatabasePressure
from litwatch.store.calls import GATE, CallJournal
from tests.sessions import Session

WAIT = 10
type Detail = dict[str, int | float | str]
type Observation = tuple[str, str, float, str, Detail, Attribution | None]


@pytest.fixture
def observations() -> tuple[list[Observation], database.Observer]:
    events: list[Observation] = []

    def observe(
        gate: str, operation: str, duration_ms: float, outcome: str, detail: Detail
    ) -> None:
        events.append((gate, operation, duration_ms, outcome, detail, attribution()))

    return events, observe


async def waiting(
    db: DatabaseGate, is_ready: Callable[[DatabasePressure], bool]
) -> DatabasePressure:
    async with asyncio.timeout(WAIT):
        while True:
            state = db.pressure()
            if is_ready(state):
                return state
            await asyncio.sleep(0)


async def test_journal_fanout_is_visible_before_checkout_and_reserves_stay_free(
    conn: Session, observations
):
    events, observe = observations
    async with DatabaseGate(conn.test_dsn, conn.test_schema, shares=Shares(1, 2, 1)) as db:
        db.observe = observe
        journal = CallJournal(db)
        owner_open = asyncio.Event()
        release = asyncio.Event()

        async def owner():
            async with db.write("journal owner", bounded=True):
                owner_open.set()
                await release.wait()

        async def check_reserve(*, work_gate: bool):
            async with db.read("reserve check", work_gate=work_gate) as unit:
                row = await (await unit.execute("SELECT 1 AS ready")).fetchone()
                assert row == {"ready": 1}

        async with asyncio.timeout(WAIT), asyncio.TaskGroup() as tasks:
            tasks.create_task(owner())
            await owner_open.wait()
            lookups = [
                tasks.create_task(journal.lookup([f"synthetic lookup {i}"], None))
                for i in range(1_100)
            ]
            state = await waiting(db, lambda p: p.waiters == 1_100)
            assert state.bounded.waiters == 1_100
            assert state.oldest_wait_ms == state.bounded.oldest_wait_ms > 0
            assert all(queue.waiters == 0 for queue in state.share.values())
            assert all(queue.waiters == 0 for queue in state.checkout.values())
            assert events == []

            await asyncio.gather(check_reserve(work_gate=True), check_reserve(work_gate=False))
            for lookup in lookups[:100]:
                lookup.cancel()
            await asyncio.gather(*lookups[:100], return_exceptions=True)
            assert db.pressure().bounded.waiters == 1_000
            release.set()

        assert all(lookup.result() for lookup in lookups[100:])
        assert db.pressure().waiters == 0
        journal_events = [event for event in events if event[1] == "journal: lookup"]
        assert len(journal_events) == 1_100
        assert sum(event[3] == "cancelled" for event in journal_events) == 100
        assert sum(event[3] == "ok" for event in journal_events) == 1_000
        assert all(event[5] == Attribution.system(GATE) for event in journal_events)
        assert all(event[4]["bounded_ms"] > 0 for event in journal_events)
        assert all(
            event[4]["share_ms"] == event[4]["checkout_ms"] == 0
            for event in journal_events
            if event[3] == "cancelled"
        )


async def test_continuous_age_survives_queue_transitions_and_checkout_cancellation(
    conn: Session, monkeypatch, observations
):
    events, observe = observations
    now = 10.0

    def clock() -> float:
        return now

    monkeypatch.setattr(database, "monotonic", clock)
    monkeypatch.setattr(pressure, "monotonic", clock)

    async with DatabaseGate(conn.test_dsn, conn.test_schema, shares=Shares(1, 1, 1)) as db:
        db.observe = observe
        turn_owned, share_owned, release_turn, release_share = (asyncio.Event() for _ in range(4))
        check_started, check_release = asyncio.Event(), asyncio.Event()

        async def owner(held: asyncio.Event, release: asyncio.Event, *, bounded: bool):
            async with db.read("permit owner", bounded=bounded, work_gate=not bounded):
                held.set()
                await release.wait()

        async def moving():
            async with db.read("moving lookup", bounded=True, work_gate=True):
                pytest.fail("checkout was supposed to be cancelled")

        async with asyncio.timeout(WAIT), asyncio.TaskGroup() as tasks:
            tasks.create_task(owner(turn_owned, release_turn, bounded=True))
            tasks.create_task(owner(share_owned, release_share, bounded=False))
            await asyncio.gather(turn_owned.wait(), share_owned.wait())
            moving_task = tasks.create_task(moving())
            await waiting(db, lambda p: p.bounded.waiters == 1)
            now += 6
            assert db.pressure().oldest_wait_ms == 6_000
            release_turn.set()
            state = await waiting(db, lambda p: p.share["work_gate"].waiters == 1)
            assert state.waiters == 1
            assert state.oldest_wait_ms == state.share["work_gate"].oldest_wait_ms == 6_000
            assert state.share["work_gate"].oldest_stage_ms == 0

            getconn = db._pool.getconn

            async def checkout(timeout: float | None = None) -> database.Connection:
                check_started.set()
                await check_release.wait()
                return await getconn(timeout)

            monkeypatch.setattr(db._pool, "getconn", checkout)
            now += 2
            release_share.set()
            await check_started.wait()
            state = db.pressure()
            assert state.waiters == 1
            assert state.oldest_wait_ms == state.checkout["work_gate"].oldest_wait_ms == 8_000
            assert state.checkout["work_gate"].oldest_stage_ms == 0

            now += 1
            moving_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await moving_task
            assert db.pressure().waiters == 0
            assert db.pressure().oldest_wait_ms == 0

            (event,) = [event for event in events if event[1] == "moving lookup"]
            assert event[2:4] == (9_000, "cancelled")
            assert event[4] == {
                "kind": "read",
                "share": "work_gate",
                "bounded": 1,
                "bounded_ms": 6_000,
                "share_ms": 2_000,
                "checkout_ms": 1_000,
                "lock_ms": 0,
                "open_ms": 0,
                "slow": 0,
            }
            check_release.set()
            async with db.read("after cancellation", bounded=True, work_gate=True):
                pass


async def test_share_timeout_reports_elapsed_wait(conn: Session, observations):
    events, observe = observations
    async with DatabaseGate(
        conn.test_dsn, conn.test_schema, shares=Shares(1, 1, 1), timeout=0.1
    ) as db:
        db.observe = observe

        async def starved():
            async with db.read("request starved"):
                pytest.fail("the share was full")

        outside = copy_context()
        async with db.read("request owner"):
            with pytest.raises(PoolTimeoutError):
                await asyncio.create_task(starved(), context=outside)

        (event,) = [event for event in events if event[1] == "request starved"]
        assert event[3] == "timeout"
        assert event[4]["share_ms"] > 0
        assert event[4]["checkout_ms"] == event[4]["open_ms"] == 0
        assert db.pressure().waiters == 0


async def test_lock_delay_is_observed_with_slow_failed_unit_and_safe_labels(
    db: DatabaseGate, conn: Session, monkeypatch, caplog, observations
):
    from tests.test_database_gate import REPLAY, waiters

    events, observe = observations
    now = 0.0

    def clock() -> float:
        return now

    monkeypatch.setattr(database, "monotonic", clock)
    monkeypatch.setattr(pressure, "monotonic", clock)
    db.observe = observe
    who = Attribution.request("POST /test")
    private = "synthetic private detail"

    async def edited(label: str):
        with attributed(who):
            async with db.write(f"edit {label}", locks=["replay"]):
                raise RuntimeError(label)

    outside = copy_context()
    async with asyncio.timeout(WAIT):
        async with db.write("replay lock owner", locks=["replay"]):
            task = asyncio.create_task(edited(private), context=outside)
            await waiters(conn, REPLAY)
            assert db.pressure().waiters == 0
            assert events == []
            now = 6.0
        with pytest.raises(RuntimeError, match=private):
            await task

    ((gate, operation, duration, outcome, detail, observed_who),) = [
        event for event in events if event[3] == "error"
    ]
    assert gate == "database"
    assert operation.endswith(".<locals>.edited")
    assert duration == detail["open_ms"] == detail["lock_ms"] == 6_000
    assert outcome == "error" and detail["slow"] == 1 and observed_who == who
    assert private not in repr(events) and private not in caplog.text


async def test_the_recorder_cannot_observe_itself_or_change_a_units_result(
    db: DatabaseGate, monkeypatch, caplog, observations
):
    events, observe = observations
    db.observe = observe
    with bookkeeping("telemetry"):
        async with db.write("flush diagnostics", bounded=True):
            pass

    async def unattributed():
        async with db.read("unattributed check"):
            pass

    monkeypatch.delenv(database.STRICT_ENV)
    await asyncio.create_task(unattributed(), context=Context())
    assert events == []

    def broken(*args):
        raise RuntimeError("synthetic credential in recorder error")

    db.observe = broken
    async with db.read("observer failure", bounded=True):
        pass
    with pytest.raises(ValueError, match="original failure"):
        async with db.write("failed despite observer failure", bounded=True):
            raise ValueError("original failure")
    assert "database observer failed" in caplog.text
    assert "synthetic credential" not in caplog.text
    assert db.pressure().waiters == 0
