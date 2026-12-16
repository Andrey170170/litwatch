"""Work history through the gate, with only the database clock advanced by the tests."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from litwatch.core import work
from litwatch.core.work import Outcome, WorkItem
from litwatch.gates.context import Work, working
from litwatch.gates.database import PoolTimeoutError
from litwatch.gates.work import Later, WorkGate
from litwatch.jobs.orchestrator import OrchestratorWorker, Turn
from litwatch.store import db as migrations
from litwatch.store import night_progress, telemetry
from litwatch.store import work as queue
from litwatch.store import work_history as records
from tests.conftest import gate_on
from tests.sessions import Session, in_read, in_write, schema
from tests.working import ended, serving, take, until


async def test_failures_survive_restart_and_takeback_until_progress(conn: Session, db, monkeypatch):
    monkeypatch.setattr("litwatch.gates.work.RETRY_FIRST", timedelta(0))
    async with db.write("submit") as unit:
        item = await queue.submit(unit, work.step("analyse"), "private")

    running = asyncio.Event()

    async def timeout(claim: WorkItem) -> None:
        if claim.attempts <= 3:
            raise PoolTimeoutError("private")
        running.set()
        await asyncio.Event().wait()

    async with serving(WorkGate(db), {item.kind: timeout}):
        async with asyncio.timeout(5):
            await running.wait()
        await failures(conn, item)
    # Shutdown and a lease left by a killed process both preserve the streak.
    gate = WorkGate(db)
    abandoned = await take(gate, [item.kind])
    assert abandoned is not None
    await conn.execute("UPDATE work_items SET lease_until = now() - interval '1 minute'")
    await gate.take_back([item.kind])
    await failures(conn, item)
    current = await take(gate, [item.kind])
    assert current is not None
    assert not await in_write(conn, queue.end, abandoned, Outcome.DONE, live=False)
    await failures(conn, item)
    await conn.execute(
        """UPDATE work_items SET progress_at = now(),
            progress = '{"analysed": 1, "private": 2}' WHERE id = %s""",
        (item.id,),
    )
    assert await in_read(conn, records.incidents) == []
    assert await in_write(conn, queue.end, current, Outcome.DONE, cost=Decimal(0))
    history = await in_read(conn, records.history, item.id)
    assert history is not None and "private" not in repr(history)
    assert history.progress == {"analysed": 1} and history.recovered_at is not None
    assert history.consecutive_failures == 0 and history.failures == 3
    assert history.interruptions == 2 and history.cost == 0
    assert [(d.outcome, d.reason) for d in history.details] == [
        *([("retry", "pool_timeout")] * 3),
        ("interrupted", "stopped"),
        ("interrupted", "lease_expired"),
        ("done", None),
    ]
    assert history.queue_seconds >= 0 and history.running_seconds > 0


async def failures(conn: Session, item: WorkItem) -> None:
    (issue,) = await in_read(conn, records.incidents)
    assert (issue.work_id, issue.kind, issue.code) == (item.id, item.kind, "failures")
    assert issue.age >= 0
    history = await in_read(conn, records.history, item.id)
    assert history is not None and history.consecutive_failures == 3
    assert history.recovered_at is None


async def test_archive_failures_and_ordinary_polls_are_distinct(conn: Session, db):
    async def check(claim: WorkItem) -> Later:
        at = datetime.now(UTC)
        if claim.attempts >= 4:
            at += timedelta(hours=1)
        if claim.key == "error":
            return Later(at, reason="archive", failed=True)
        return Later(at, reason="poll")

    for key in ("error", "healthy"):
        await in_write(conn, queue.submit, work.TEXT_REQUEST, key)

    async def waiting() -> bool:
        row = await (
            await conn.execute(
                "SELECT bool_and(state = 'pending' AND attempts = 4) AS waiting FROM work_items"
            )
        ).fetchone()
        return row["waiting"]

    async with serving(WorkGate(db), {"fulltext": check}):
        await until(waiting, "four consecutive checks")
    assert await in_read(conn, records.incidents) == []
    await conn.execute("""
        UPDATE work_items SET submitted_at = now() - interval '2 hours',
            archive_since = archive_since - interval '30 minutes',
            failure_since = failure_since - interval '30 minutes'
    """)
    (issue,) = await in_read(conn, records.incidents)
    assert issue.code == "archive" and issue.age >= 1800
    history = await in_read(conn, records.history, issue.work_id)
    assert history is not None and history.wait_reason == "archive"
    assert history.details[-1].next_at == history.not_before


async def test_parent_turn_waits_for_child_then_finishes(conn: Session, db):
    async def body(turn: Turn) -> None:
        await turn.step("intake", {}, work=work.step("intake"))

    parent = await in_write(conn, queue.submit, work.NIGHTLY, "turn", turns=True)
    workers = {parent.kind: OrchestratorWorker(db, body)}
    async with serving(WorkGate(db), workers):

        async def waiting() -> bool:
            history = await in_read(conn, records.history, parent.id)
            return history is not None and history.wait_reason == "children"

        await until(waiting, "parent waiting")
        assert await in_read(conn, records.incidents) == []
        child = await take(WorkGate(db), ["nightly:intake"])
        assert child is not None
        assert await in_write(conn, queue.end, child, Outcome.DONE)
        await until(ended(db, parent.id), "final parent turn")
    history = await in_read(conn, records.history, parent.id)
    assert history is not None and history.failures == 0
    assert [(d.outcome, d.reason) for d in history.details] == [
        ("turn", "children"),
        ("done", None),
    ]


async def test_eligible_time_excludes_holds_lane_capacity_and_future_schedules(conn: Session, db):
    gate = WorkGate(db)
    await in_write(
        conn,
        queue.register,
        "test",
        ["deep", "link check", "fulltext", "deliver"],
        {"deliver": ["enabled"]},
    )
    await in_write(conn, queue.submit, work.DEEP_REQUEST, "request")
    running = await take(gate, ["deep"])
    assert running is not None
    held = await in_write(conn, queue.submit, work.DEEP_AUTOMATIC, "held")
    await conn.execute("UPDATE lanes SET capacity = 1 WHERE name = 'owner'")
    lane = await in_write(conn, queue.submit, work.RECHECK, "lane")
    queued = await in_write(conn, queue.submit, work.TEXT_REQUEST, "due")
    await in_write(conn, queue.submit, work.PUBLICATIONS, "future", not_before=work.NEVER)
    await conn.execute("""
        UPDATE work_items SET submitted_at = submitted_at - interval '2 hours',
            not_before = not_before - interval '5 minutes' WHERE state = 'pending'
    """)
    for item, reason in [(held, "hold"), (lane, "lane")]:
        history = await in_read(conn, records.history, item.id)
        assert history is not None and history.wait_reason == reason
    (issue,) = await in_read(conn, records.incidents)
    assert issue.work_id == queued.id and issue.code == "queued" and issue.age >= 300
    assert await in_write(conn, queue.end, running, Outcome.DONE)
    (still,) = await in_read(conn, records.incidents)
    assert still.work_id == queued.id  # both newly unblocked items get five minutes
    for item, reason in [(held, "hold"), (lane, "lane"), (queued, "schedule")]:
        claimed = await take(gate, [item.kind])
        assert claimed is not None and claimed.id == item.id
        assert await in_write(conn, queue.end, claimed, Outcome.DONE)
        history = await in_read(conn, records.history, item.id)
        assert history is not None and history.details[0].admitted_after == reason
        assert (history.recovered_at is not None) == (item == queued)


async def test_promoting_a_retried_pass_preserves_when_it_released_deep(conn: Session, db):
    gate = WorkGate(db)
    await in_write(conn, queue.register, "test", ["deep"], {})
    first = await in_write(conn, queue.submit, work.DEEP_AUTOMATIC, "first")
    assert await take(gate, ["deep"])
    other = await in_write(conn, queue.submit, work.DEEP_REQUEST, "other")
    await conn.execute(
        "UPDATE work_items SET submitted_at=now()-interval '20 minutes', "
        "not_before=now()-interval '20 minutes' WHERE id=%s",
        (other.id,),
    )
    await conn.execute(
        "UPDATE work_items SET lease_until=now()-interval '1 second' WHERE id=%s", (first.id,)
    )
    [returned] = await gate.take_back(["deep"])
    assert returned.id == first.id
    assert not await in_read(conn, records.incidents)
    promoted = await in_write(conn, queue.submit, work.DEEP_REQUEST, first.key)
    assert promoted.id == first.id
    assert not await in_read(conn, records.incidents)
    claim = await take(gate, ["deep"])
    assert claim and claim.id == other.id
    history = await in_read(conn, records.history, other.id)
    assert history and history.details[0].admitted_after == "hold"


async def test_unserved_queue_is_quiet_without_hiding_operational_failures(conn: Session):
    await in_write(conn, queue.register, "test", ["deliver"], {"deliver": ["enabled"]})
    for kind, key in [(work.DELIVERY, "disabled"), (work.RECHECK, "future")]:
        await in_write(conn, queue.submit, kind, key)
    await conn.execute("""
        UPDATE work_items SET submitted_at = now() - interval '1 hour',
            not_before = now() - interval '30 minutes'
    """)
    assert await in_read(conn, records.incidents) == []
    await conn.execute("UPDATE work_items SET consecutive_failures=3, failure_since=now()")
    assert len(await in_read(conn, records.incidents)) == 2


async def test_batch_eligibility_is_not_a_wait_and_recovery_matches_the_alarm(conn: Session, db):
    item = await in_write(conn, queue.submit, work.TEXT_REQUEST, "example")
    claim = await take(WorkGate(db), [item.kind])
    assert claim
    await conn.execute("""UPDATE work_items SET active_since=now()-interval '1 hour',
        batch_until=now()+interval '5 hours'""")
    (issue,) = await in_read(conn, records.incidents)
    assert issue.code == "stalled" and issue.age >= 3600
    await conn.execute("UPDATE work_items SET progress_at=now()")
    assert await in_read(conn, records.incidents) == []
    summary = await in_read(conn, records.history, item.id)
    assert summary and summary.recovered_at


async def test_batch_settlement_is_visible_through_renewal_and_drain(conn: Session, db):
    from tests.test_batches import ask, batching

    deadline = datetime.now(UTC) + timedelta(hours=1)
    gw, provider, _, _ = batching(hold=True, deadline=deadline)
    send = asyncio.create_task(gw.ask("brief", ask(1)))

    async def submitted():
        return bool(provider.submitted)

    await until(submitted, "another worker's batch opens")
    item = await in_write(conn, queue.submit, work.step("digests"), "night")

    async def settle(claim):
        await gw.settle()

    async def observed():
        row = await in_read(conn, records.history, item.id)
        return row and row.deadline == deadline

    try:
        async with serving(WorkGate(db, lease=timedelta(seconds=3)), {item.kind: settle}):
            await asyncio.wait_for(until(observed, "batch wait reported"), 4)
            await conn.execute(
                "UPDATE work_items SET active_since=now()-interval '1 hour', "
                "provider_until=now()-interval '20 minutes'"
            )
            assert await in_read(conn, records.incidents) == []
            await conn.execute("UPDATE work_items SET provider_until=now()-interval '31 minutes'")
            (issue,) = await in_read(conn, records.incidents)
            assert issue.code == "stalled"
            provider.end("msgbatch_1")
            await until(ended(db, item.id), "digest finishes")
    finally:
        provider.end("msgbatch_1")
        await send
        await gw.close()


async def test_upgrade_keeps_the_old_writers_open_lease_and_claim_count(conn: Session, monkeypatch):
    old = [m for m in migrations._migrations() if m[0] <= 65]
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "_migrations", lambda: old)
        async with schema(conn.test_dsn) as before:
            await before.execute("""
                INSERT INTO work_items(kind, key, state, attempts, started_at, lease_token,
                                       lease_until, scope)
                VALUES ('settle', 'queue', 'running', 4, now(), gen_random_uuid(),
                        now() + interval '1 hour', '{"failures": 2}')
            """)
            patch.undo()
            await migrations.migrate(before)
            async with gate_on(before) as gate:
                restarted = WorkGate(gate)
                assert await restarted.take_back(["settle"]) == []
                assert await take(restarted, ["settle"]) is None
                await before.execute("UPDATE work_items SET lease_until = now() - interval '1s'")
                (taken,) = await restarted.take_back(["settle"])
                current = await take(restarted, ["settle"])
                assert current and current.id == taken.id and current.scope == {"failures": 2}
                assert await in_write(before, queue.end, current, Outcome.DONE)
            history = await in_read(before, records.history, taken.id)
            assert history and history.missing == 4 and history.attempts == 5
            assert history.details[0].attempt == 5 and history.failures == 0


async def test_legacy_gaps_and_expired_claims_leave_the_summary(conn: Session, db):
    item = await in_write(conn, queue.submit, work.SETTLE, "private", scope={"private": "secret"})
    # Rollback writer takes it and gives it back using only P1 columns.
    await conn.execute("""
        UPDATE work_items SET state = 'running', lease_until = now(),
            lease_token = gen_random_uuid(), attempts = attempts + 1, started_at = now()
    """)
    await conn.execute("""
        UPDATE work_items SET state = 'pending', lease_until = NULL, lease_token = NULL
    """)
    gate = WorkGate(db)
    for _ in range(2):
        claim = await take(gate, [item.kind])
        assert claim is not None
        assert await in_write(conn, queue.again, claim, reason="secret", failed=True)
    claim = await take(gate, [item.kind])
    assert claim is not None
    assert await in_write(conn, queue.end, claim, Outcome.DONE)
    original = await in_read(conn, records.history, item.id)
    assert original is not None and "secret" not in repr(original)
    assert original.missing == 1 and original.expired == 0 and original.attempts == 4
    assert original.failures == 2 and original.recovered_at is None
    await conn.execute("""
        UPDATE work_attempts SET ended_at = now() - interval '30 days' WHERE attempt < 4
    """)
    assert await in_write(conn, records.expire) == 0
    assert await in_write(conn, telemetry.summarize_work) == 3
    assert await in_write(conn, records.expire, 1) == 1
    assert await in_write(conn, records.expire, 500) == 1
    assert await in_write(conn, records.expire) == 0
    after = await in_read(conn, records.history, item.id)
    assert after is not None and after.missing == 1 and after.expired == 2
    assert after.details == original.details[-1:]
    assert after.failures == original.failures and after.recovered_at == original.recovered_at
    assert (
        after.running_seconds == original.running_seconds
        and after.queue_seconds == original.queue_seconds
    )


async def test_history_reads_only_current_work_and_indexed_attempts(conn: Session):
    item = await in_write(conn, queue.submit, work.DEEP_AUTOMATIC, "indexed")
    await conn.execute("""
        WITH old AS (
            INSERT INTO work_items (kind, key, state, outcome, ended_at)
            SELECT 'links', n::text, 'ended', 'done', now() FROM generate_series(1, 10000) n
            RETURNING id, ended_at
        )
        INSERT INTO work_attempts (work_id, attempt, due_at, eligible_at, started_at,
                                   ended_at, outcome, summarized)
        SELECT id, 1, now(), now(), now(), ended_at, 'done', true FROM old
    """)
    await conn.execute("""
        INSERT INTO work_items (kind, key, submitted_at, not_before)
        SELECT 'fulltext', n::text, now() - interval '6 minutes', now() - interval '6 minutes'
        FROM generate_series(1, 100) n
    """)
    await conn.execute("ANALYZE work_items, work_attempts, lanes")
    await conn.execute("SET jit = off")
    await conn.execute("SET enable_seqscan = off")
    for query, params, indexes in [
        (
            records._incidents(),
            (),
            (
                "work_items_lane_running",
                "work_holds_released",
                "work_attempts_freed",
            ),
        ),
        (
            queue._PASSES_ELIGIBLE,
            (datetime.now(UTC),),
            ("work_items_lane_running", "work_attempts_freed"),
        ),
        (
            queue._SERVICE_FAILURE,
            {"id": item.id, "lease": uuid4(), "error": "invalid", "attempt_only": False},
            ("work_items_pkey", "work_attempts_pkey"),
        ),
        (
            queue._SERVICE_RECOVERY,
            {"id": item.id, "lease": uuid4(), "resolved": False},
            ("work_items_pkey",),
        ),
        (records._RETAINED, (1, 10, 100), ("work_attempts_pkey",)),
        (records._EXPIRE, (500,), ("work_attempts_ended",)),
        (queue._REMOVE_OBSOLETE_HOLDS, (item.id, ["deep"]), ("work_holds_pkey",)),
        (queue._SET_HOLDS, (item.id, ["deep"], [True]), ("work_holds_pkey",)),
    ]:
        rows = await (
            await conn.execute("EXPLAIN (ANALYZE, COSTS OFF) " + query, params)
        ).fetchall()
        plan = "\n".join(r["QUERY PLAN"] for r in rows)
        if not params:
            assert "work_items_line" in plan or "work_items_pending" in plan, plan
        for name in indexes:
            assert name in plan, plan


async def test_only_ending_a_valid_wait_restarts_the_stall_clock(conn: Session, db):
    gate = WorkGate(db)
    step = work.step("analyse")
    await in_write(conn, queue.submit, step, "example")
    claim = await take(gate, [step.kind])
    assert claim
    for minutes, stalled in [(20, False), (31, True), (None, True)]:
        await conn.execute(
            """UPDATE work_items SET started_at=now()-interval '1 hour',
                   active_since=now()-interval '1 hour', consecutive_failures=2,
                   provider_until=now() - %s::integer * interval '1 minute'""",
            (minutes,),
        )
        assert await gate.renew(claim)
        assert bool(await in_read(conn, records.incidents)) == stalled
        history = await in_read(conn, records.history, claim.id)
        assert history and not history.recovered_at and history.consecutive_failures == 2


async def test_recording_a_terminal_failure_is_not_a_recovery(conn: Session, db):
    item = await in_write(conn, queue.submit, work.RECHECK, "test")
    gate = WorkGate(db)
    for _ in range(3):
        claim = await take(gate, [item.kind])
        assert claim and await in_write(conn, queue.again, claim, reason="provider", failed=True)
    claim = await take(gate, [item.kind])
    assert claim
    await in_write(conn, queue.put_result, claim, {"failed": "Deep job failed"})
    await failures(conn, item)
    assert await in_write(conn, queue.end, claim, Outcome.FAILED)
    record = await in_read(conn, records.history, item.id)
    assert record and record.recovered_at is None and record.failures == 4


async def test_item_history_links_all_runs_and_pages_only_retained_attempts(conn: Session, db):
    item = await in_write(conn, queue.submit, work.RECHECK, "example")
    gate = WorkGate(db)
    for _ in range(4):
        claim = await take(gate, [item.kind])
        assert claim
        await in_write(conn, queue.again, claim, reason="poll")
    await conn.execute(
        "INSERT INTO runs(kind,work_id) VALUES ('publications',%s),('publications',%s)",
        (item.id, item.id),
    )
    record = await in_read(conn, records.history, item.id, limit=2)
    assert record and len(record.run_ids) == 2 and record.run_id == record.run_ids[-1]
    assert [a.attempt for a in record.details] == [3, 4] and record.omitted == 2
    earlier = await in_read(conn, records.history, item.id, limit=2, before_attempt=3)
    assert earlier and earlier.missing == earlier.expired == 0
    assert [a.attempt for a in earlier.details] == [1, 2]


async def test_scanning_the_same_passes_before_retry_does_not_clear_failures(conn: Session, db):
    step = await in_write(conn, queue.submit, work.step("passes"), "sweep")
    gate = WorkGate(db)
    for _ in range(3):
        claim = await take(gate, [step.kind])
        assert claim
        with working(Work(claim)):
            async with db.write("repeated chunk") as unit:
                night_progress.record_progress(unit)
        assert await in_write(conn, queue.again, claim, reason="database_lost", failed=True)
    await failures(conn, step)
    claim = await take(gate, [step.kind])
    assert claim
    assert await in_write(conn, queue.end, claim, Outcome.DONE)
    record = await in_read(conn, records.history, step.id)
    assert record and record.recovered_at and not record.consecutive_failures


async def test_pass_scan_can_clear_a_stall_without_clearing_a_retry(conn: Session, db):
    step = await in_write(conn, queue.submit, work.step("passes"), "slow sweep")
    gate = WorkGate(db)
    claim = await take(gate, [step.kind])
    assert claim and await in_write(conn, queue.again, claim, reason="database_lost", failed=True)
    claim = await take(gate, [step.kind])
    assert claim
    await conn.execute("UPDATE work_items SET active_since=now()-interval '16 minutes'")
    [alarm] = await in_read(conn, records.incidents)
    assert alarm.code == "stalled"
    with working(Work(claim)):
        async with db.write("reconcile") as unit:
            night_progress.record_progress(unit)
    record = await in_read(conn, records.history, step.id)
    assert record and record.consecutive_failures == 1 and record.recovered_at
    assert not await in_read(conn, records.incidents)


@pytest.mark.parametrize("full", [True, False])
async def test_a_new_batch_window_only_releases_a_lane_blocked_pass(conn: Session, db, full):
    gate = WorkGate(db)
    await in_write(conn, queue.register, "test", ["fulltext"], {})
    await conn.execute("UPDATE lanes SET capacity=%s WHERE name='passes'", (1 if full else 2,))
    await in_write(conn, queue.submit, work.TEXT_REQUEST, "busy")
    assert await take(gate, ["fulltext"])
    due = await in_write(conn, queue.submit, work.TEXT_AUTOMATIC, "due")
    await conn.execute(
        "UPDATE work_items SET submitted_at=now()-interval '1 hour', "
        "not_before=now()-interval '1 hour' WHERE id=%s",
        (due.id,),
    )
    assert bool(await in_read(conn, records.incidents)) == (not full)
    now = datetime.now(UTC)
    inputs = {
        "passes_eligible": await in_read(conn, queue.passes_eligible, now),
        "passes_batch_until": (now + timedelta(hours=1)).isoformat(),
    }
    await in_write(conn, queue.submit, work.NIGHTLY, "night", scope={"inputs": inputs}, turns=True)
    assert await take(gate, ["nightly"])
    if not full:
        await in_write(conn, queue.submit, work.TEXT_REQUEST, "owner")
        extra = await take(gate, ["fulltext"])
        assert extra and extra.key == "owner"
        assert await in_read(conn, records.incidents)
        assert await in_write(conn, queue.end, extra, Outcome.DONE)
    assert bool(await in_read(conn, records.incidents)) == (not full)
    claim = await take(gate, ["fulltext"])
    assert claim and claim.id == due.id
    assert await in_write(conn, queue.end, claim, Outcome.DONE)
    history = await in_read(conn, records.history, due.id)
    assert history and (history.recovered_at is None) == full
    assert (history.details[0].eligible_at == now) == full


async def test_three_failed_attempts_still_warn_after_partial_results(conn: Session, db):
    gate = WorkGate(db)
    item = await in_write(conn, queue.submit, work.step("analyse"), "partial")
    for count in range(1, 4):
        claim = await take(gate, [item.kind])
        assert claim
        await conn.execute(
            "UPDATE work_items SET progress_at=clock_timestamp(), "
            "progress=jsonb_build_object('analysed',%s::int) WHERE id=%s",
            (count, item.id),
        )
        assert await in_write(conn, queue.again, claim, reason="pool_timeout", failed=True)
    await failures(conn, item)
    record = await in_read(conn, records.history, item.id)
    assert record and record.progress == {"analysed": 3}


async def test_restarted_chunk_keeps_shared_run_and_observed_wait(conn: Session, db):
    from litwatch.store import runs

    gate = WorkGate(db)
    item = await in_write(conn, queue.submit, work.job("rerun"), "42")
    previous = await in_write(conn, runs.start, "job")
    claim = await take(gate, [item.kind])
    assert claim
    await in_write(conn, queue.link_run, claim, previous)
    deadline = datetime.now(UTC) + timedelta(hours=1)
    assert await gate.renew(claim, provider_until=deadline)
    assert await gate.renew(claim)
    await conn.execute("UPDATE work_items SET lease_until=now()-interval '1 second'")
    await gate.take_back([item.kind])
    retried = await take(gate, [item.kind])
    assert retried
    with working(Work(retried)):
        async with db.write("open replacement run") as unit:
            current = await runs.start(unit, "job")
            await queue.link_run(unit, retried, current)
    assert await in_write(conn, queue.end, retried, Outcome.DONE)
    record = await in_read(conn, records.history, item.id)
    assert record and record.run_id == current and record.run_ids == (previous, current)
    assert record.deadline is None and record.details[0].provider_until == deadline
    assert record.details[1].provider_until is None
