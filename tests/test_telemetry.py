"""A4 P2: only route templates leave the request, and lost detail is visible."""

import asyncio
import json
import logging

import httpx
import pytest
from psycopg_pool import PoolTimeout

from litwatch.api import recorder as recording
from litwatch.api.monitor import create_monitor
from litwatch.api.recorder import Recorder
from litwatch.config import Config
from litwatch.core import work as classes
from litwatch.gates.context import Work, current_work, journal_context, working
from litwatch.gates.database import DatabaseGate, PoolTimeoutError, Shares, WriteUnit
from litwatch.gates.work import WorkGate
from litwatch.store import telemetry, work
from litwatch.store.calls import CallJournal
from tests.sessions import Session
from tests.working import TOKEN, command, served, take, until


async def test_requests_keep_the_route_and_status_without_the_input(
    db: DatabaseGate, conn: Session, tmp_path, monkeypatch
):
    # The built SPA's catch-all would precede the test route registered below.
    monkeypatch.setattr("litwatch.api.app.WEB", tmp_path)
    async with served(db, Config()) as app:

        @app.get("/api/test/{private}")
        async def example(private: str):
            async with db.read("example") as unit:
                await unit.execute("SELECT 1")
            return {"ok": True}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            assert (await c.get("/api/test/hidden-canary?secret=hidden-canary")).status_code == 200
            assert (await c.get("/api/papers/hidden-canary")).status_code == 401
            monkeypatch.setattr("litwatch.api.recorder.SLOW_REQUEST_MS", 0)
            response = await c.get(
                "/api/test/hidden-canary", headers={"Authorization": f"Bearer {TOKEN}"}
            )
            assert response.status_code == 200

    recent = await command(conn, tmp_path, monkeypatch, "work", "events", "--gate", "api")
    assert recent.exit_code == 0, recent.output
    assert "hidden-canary" not in recent.output
    assert {e["detail"]["status"] for e in json.loads(recent.output)} == {200, 401}
    stats = await command(conn, tmp_path, monkeypatch, "work", "stats", "--gate", "api")
    assert stats.exit_code == 0, stats.output
    assert "hidden-canary" not in stats.output
    assert {e["operation"]: e["count"] for e in json.loads(stats.output)} == {
        "GET /api/test/{private}": 2,
        "GET /api/papers/{paper_id:path}": 1,
    }


async def test_flush_replay_is_idempotent_and_preserves_drops(db: DatabaseGate, monkeypatch):
    monkeypatch.setattr(recording, "MAX_BYTES", 512)
    recorder = Recorder(db)
    recorder.observe("api", "GET /api/summary", 1234, "ok", {"status": 200})
    recorder.observe("api", "too large", 0, "ok", {"example": "x" * 1024})
    assert recorder.queued == 1 and recorder.dropped == 1
    batch = recorder.batch()
    assert batch
    async with db.write("first") as unit:
        await telemetry.flush(unit, batch)
    async with db.write("replay") as unit:
        await telemetry.flush(unit, batch)
    async with db.read("count") as unit:
        rows = await telemetry.stats(unit, gate="api")
        assert len(rows) == 1 and rows[0]["count"] == 1
        assert len(await telemetry.events(unit, gate="api")) == 1
        [losses] = await telemetry.stats(unit, gate="telemetry")
        assert losses["count"] == 1
    monkeypatch.setattr(recording, "MAX_BYTES", 0)
    recorder.observe("api", "GET /api/summary", 2, "ok", {})
    assert recorder.queued == 0 and recorder.dropped == 2
    async with recorder.running():
        pass
    async with db.read("updated count") as unit:
        [losses] = await telemetry.stats(unit, gate="telemetry")
        assert losses["count"] == 2


async def test_journal_keeps_the_claim_id_without_its_lease(db: DatabaseGate, monkeypatch):
    async with db.write("submit") as unit:
        item = await work.submit(unit, classes.RECHECK, "hidden-canary")
    claim = await take(WorkGate(db), [item.kind])
    assert claim

    async def lookup():
        assert current_work() is None
        await CallJournal(db).lookup(["hidden-canary"], None)

    async with Recorder(db, debug=True).running():
        with working(Work(claim)):
            await asyncio.create_task(lookup(), context=journal_context())

            async def timeout(*args, **kwargs):
                raise PoolTimeout("hidden-canary")

            with monkeypatch.context() as patch, pytest.raises(PoolTimeoutError):
                patch.setattr(db._pool, "getconn", timeout)
                await asyncio.create_task(lookup(), context=journal_context())
    async with db.read("inspect") as unit:
        failed, event = await telemetry.events(unit, work_id=item.id)
        assert failed["outcome"] == "timeout"
        assert event["attempt"] == claim.attempts and event["system_name"] == "model gate"
        assert event["operation"] == "journal: lookup" and "hidden-canary" not in str(event)
    async with (
        served(db, Config()) as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://app",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        response = await client.get(f"/api/activity/items/{item.id}")
        timeout_event = response.json()["events"][0]
        assert timeout_event["outcome"] == "timeout"
        assert timeout_event["detail"]["share"] == "workers"
        assert timeout_event["detail"]["kind"] == "read"
        assert "hidden-canary" not in response.text


async def test_monitor_observes_a_journal_queue_even_without_database_facts(
    conn: Session, monkeypatch, caplog
):
    monkeypatch.setattr("litwatch.api.monitor.DATABASE_SECONDS", 0.2)
    caplog.set_level(logging.WARNING)
    async with (
        DatabaseGate(conn.test_dsn, conn.test_schema, shares=Shares(1, 2, 1)) as gate,
        served(gate, Config()) as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_monitor(app)), base_url="http://monitor"
        ) as c,
    ):
        release = asyncio.Event()

        async def hold(bounded: bool):
            async with gate.write("hold for pressure", bounded=bounded):
                await release.wait()

        journal = CallJournal(gate)
        async with asyncio.TaskGroup() as tasks:
            holder = tasks.create_task(hold(True))
            await asyncio.sleep(0)
            # Queue a real flush behind the same bound. It should keep its place
            # even if the wait exceeds the writer's entire SQL retry budget.
            recorder = app.state.recorder
            recorder.observe("api", "GET /api/summary", 2, "ok", {})
            recorder.wake.set()
            for number in range(1100):
                tasks.create_task(journal.lookup([f"key-{number}"], None))

            async def alarm():
                pressure = gate.pressure()
                return pressure.bounded.waiters >= 1100 and pressure.oldest_wait_ms >= 5000

            await until(alarm, "lookups reach five seconds at bounded admission")
            assert not holder.done()
            status = (await c.get("/status")).json()
            assert any(
                x["id"] == "database" and x["status"] == "degraded" for x in status["components"]
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://app",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as client:
                assert (await client.get("/api/activity/attention")).json() == 0
                local = (await client.get("/api/activity/pressure")).json()
                assert local["waiters"] >= 1100 and local["oldest_seconds"] >= 5
            tasks.create_task(hold(False))

            async def no_facts():
                return "litwatch_monitor_database_available 0" in (await c.get("/metrics")).text

            await until(no_facts, "monitor falls back to local pressure")
            status = (await c.get("/status")).json()
            assert len(status["components"]) == 1
            assert "unavailable" in status["components"][0]["reason"]
            assert "waiting for connections" in status["components"][0]["reason"]
            release.set()
        assert recorder.dropped == 0
        assert any("waiting, oldest" in r.message for r in caplog.records)
        assert "litwatch_monitor_database_available 1" in (await c.get("/metrics")).text
        status = (await c.get("/status")).json()
        assert any(x["id"] == "database" and x["status"] == "healthy" for x in status["components"])


async def test_a_full_queue_sheds_debug_first_and_records_loss(db: DatabaseGate, monkeypatch):
    monkeypatch.setattr(recording, "MAX_ENTRIES", 2)
    recorder = Recorder(db)
    recorder.observe("database", "extra", 1, "ok", {}, debug=True)
    for _ in range(3):
        recorder.observe("api", "GET /api/summary", 2, "error", {"status": 500})
    assert not recorder.debug and recorder.queued == 2 and recorder.dropped == 2
    async with recorder.running():
        pass
    assert recorder.size == 0
    async with db.read("observations") as unit:
        assert len(await telemetry.events(unit, gate="api")) == 2
        [gap] = await telemetry.gaps(unit, 10)
        assert gap["dropped"] == 2 and gap["interrupted"] is False
        [losses] = await telemetry.stats(unit, gate="telemetry", hourly=True)
        assert losses["count"] == 2 and losses["outcome"] == "dropped"


async def test_writer_deadline_and_unclean_restart(db: DatabaseGate, monkeypatch):
    first = Recorder(db)
    cleanup = asyncio.Event()
    async with first.running():

        async def started():
            return first._started

        await until(started, "first session durable")
        blocked = asyncio.Event()

        async def hang(*args):
            blocked.set()
            try:
                await asyncio.Event().wait()
            finally:
                # Driver cleanup after cancellation can itself wait.
                async with asyncio.timeout(1):
                    await cleanup.wait()

        monkeypatch.setattr(telemetry, "flush", hang)
        monkeypatch.setattr(recording, "DRAIN_SECONDS", 0.1)
        first.observe("api", "GET /api/summary", 2, "ok", {})
        first.wake.set()
        await asyncio.wait_for(blocked.wait(), 2)
        async with db.read("requests still run") as unit:
            assert await (await unit.execute("SELECT 1 AS ready")).fetchone() == {"ready": 1}
        started_at = asyncio.get_running_loop().time()
    cleanup.set()
    assert asyncio.get_running_loop().time() - started_at < 0.6
    monkeypatch.undo()
    async with Recorder(db).running():
        pass
    async with db.read("gaps") as unit:
        [row] = await telemetry.gaps(unit, 10)
        assert row["interrupted"] and row["dropped"] == 0


async def test_third_failure_warns_through_restart_and_recovery_stays_in_history(
    db: DatabaseGate, conn: Session, tmp_path, monkeypatch
):
    async with db.write("submit test work") as unit:
        item = await work.submit(unit, classes.RECHECK, "private-canary")
    gate = WorkGate(db)

    async def incident():
        # Schedule disabled. This service only observes the unserved re-check.
        async with (
            served(db, Config()) as app,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_monitor(app)), base_url="http://monitor"
            ) as c,
        ):
            status = (await c.get("/status")).json()
            metrics = (await c.get("/metrics")).text
            current = next(x for x in status["components"] if x["id"] == "work")
            assert "private-canary" not in str(current) + metrics
            expected = int(current["status"] == "degraded")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://app",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as client:
                assert (await client.get("/api/activity/attention")).json() == expected
                page = (await client.get("/api/activity?view=attention")).json()
                assert "private-canary" not in str(page) and len(page["groups"]) == expected
                detail = (await client.get(f"/api/activity/items/{item.id}")).json()
                assert bool(detail["incident"]) == bool(expected)
                if expected:
                    assert page["groups"][0]["incident"]["work_id"] == item.id
                    assert detail["history"]["details"][-1]["reason"] == "pool_timeout"
                if detail["history"]["outcome"] == "done":
                    assert detail["history"]["recovered_at"]
            assert f'litwatch_work_incidents{{reason="failures"}} {expected}.0' in metrics
            return expected

    for n in range(3):
        claim = await take(gate, [item.kind])
        assert claim
        async with db.write("simulate timeout") as unit:
            assert await work.again(unit, claim, reason="pool_timeout", failed=True)
        assert await incident() == int(n == 2)
    assert await incident() == 1
    claim = await take(WorkGate(db), [item.kind])
    assert claim
    async with db.write("settle claim") as unit:
        assert await work.end(unit, claim, classes.Outcome.DONE)
    assert await incident() == 0
    result = await command(conn, tmp_path, monkeypatch, "work", "history", str(item.id))
    assert result.exit_code == 0 and "private-canary" not in result.output
    history = json.loads(result.output)
    assert history["consecutive_failures"] == 0 and history["recovered_at"]
    assert [d["reason"] for d in history["details"]] == ["pool_timeout"] * 3 + [None]
    async with db.read("check counters") as unit:
        rows = await telemetry.stats(unit, gate="work")
        assert {r["outcome"]: r["count"] for r in rows if r["operation"] == item.kind} == {
            "retry": 3,
            "done": 1,
        }


async def test_expiry_removes_only_old_detail_and_keeps_totals(db: DatabaseGate, conn: Session):
    recorder = Recorder(db)
    recorder.observe("api", "GET /api/papers", 12, "ok", {}, debug=True)
    recorder.observe("api", "GET /api/papers", 21, "error", {}, debug=True)
    batch = recorder.batch()
    assert batch is not None
    async with db.write("stored") as unit:
        await telemetry.flush(unit, batch)
    rows = await (
        await conn.execute("SELECT outcome,expires_at-at AS kept FROM gate_events")
    ).fetchall()
    assert {r["outcome"]: r["kept"].days for r in rows} == {"ok": 7, "error": 30}
    await conn.execute(
        "UPDATE gate_events SET expires_at=now()-interval '1 day' WHERE outcome='ok'"
    )
    async with served(db, Config()):

        async def cleaned():
            return (
                await (
                    await conn.execute("SELECT count(*) AS n FROM gate_events WHERE gate='api'")
                ).fetchone()
            )["n"] == 1

        await until(cleaned, "hourly cleanup runs on startup")
    async with db.read("inspect") as unit:
        [kept] = await telemetry.events(unit, gate="api")
        assert kept["outcome"] == "error"
        stats = await telemetry.stats(unit, gate="api")
        assert sum(r["count"] for r in stats) == 2
        assert {r["outcome"]: (r["details"], r["expired"]) for r in stats} == {
            "ok": (1, 1),
            "error": (1, 0),
        }


async def test_hourly_and_expiry_queries_use_their_indexes(db: DatabaseGate, monkeypatch):
    original = WriteUnit.execute
    plans = []

    async def explain(self, query, params=None):
        rows = await (await original(self, "EXPLAIN (COSTS OFF) " + query, params)).fetchall()
        plans.extend(r["QUERY PLAN"] for r in rows)
        return await original(self, query, params)

    async with db.write("plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan=off")
        with monkeypatch.context() as patch:
            patch.setattr(WriteUnit, "execute", explain)
            await telemetry.summarize_work(unit)
            await telemetry.queues(unit)
            await telemetry.expire(unit)
    plan = "\n".join(plans)
    assert "work_items_line" in plan or "work_items_pending" in plan, plan
    for index in (
        "work_attempts_unsummarized",
        "gate_events_expiry",
        "telemetry_flushes_age",
    ):
        assert index in plan, plan


async def test_monitor_answers_even_when_driver_cleanup_hangs(db: DatabaseGate, monkeypatch):
    from litwatch.api import monitor

    cleanup = asyncio.Event()
    entered = asyncio.Event()
    attempts = 0

    async def blocked(*args):
        nonlocal attempts
        attempts += 1
        try:
            await asyncio.Event().wait()
        finally:
            entered.set()
            async with asyncio.timeout(2):
                await cleanup.wait()

    monkeypatch.setattr(monitor, "_read", blocked)
    monkeypatch.setattr(monitor, "DATABASE_SECONDS", 0.1)
    monkeypatch.setattr(monitor, "PROBE_SECONDS", 0.1)
    async with (
        served(db, Config()) as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_monitor(app)), base_url="http://monitor"
        ) as c,
    ):
        try:
            async with asyncio.timeout(1):
                status = (await c.get("/status")).json()
                assert "unavailable" in status["components"][0]["reason"]
                await entered.wait()
                assert "litwatch_monitor_database_available 0" in (await c.get("/metrics")).text
                assert attempts == 1
        finally:
            cleanup.set()


async def test_clean_gap_and_loss_before_first_batch_remain_visible(db: DatabaseGate, monkeypatch):
    async with Recorder(db).running():
        pass
    async with db.write("simulate time on older writer") as unit:
        await unit.execute(
            "UPDATE telemetry_sessions SET started_at=started_at-interval '1 day', "
            "ended_at=ended_at-interval '1 day'"
        )
    blocked = asyncio.Event()

    async def stuck(*args):
        blocked.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "flush", stuck)
        patch.setattr(recording, "DRAIN_SECONDS", 0.1)
        async with Recorder(db).running():
            await asyncio.wait_for(blocked.wait(), 2)
    async with Recorder(db).running(), db.read("check interruption before further flushes") as unit:
        assert any(row["interrupted"] for row in await telemetry.gaps(unit, 10))
    async with db.read("coverage gaps") as unit:
        rows = await telemetry.gaps(unit, 10)
        [gap] = [r for r in rows if r["interrupted"]]
        assert (gap["started_at"] - gap["previous_end"]).days == 1


async def test_work_gate_operations_remain_distinct(db: DatabaseGate):
    async with db.write("submit") as unit:
        item = await work.submit(unit, classes.RECHECK, "test")
    async with Recorder(db).running():
        gate = WorkGate(db)
        claim = await take(gate, [item.kind])
        assert claim and await gate.renew(claim)
    async with db.read("operations") as unit:
        names = {r["operation"] for r in await telemetry.stats(unit, gate="database")}
        assert {"work: take", "work: renew"} <= names


async def test_first_flush_repairs_a_missed_session_marker(db: DatabaseGate, monkeypatch):
    previous = Recorder(db)
    async with db.write("interrupted session") as unit:
        await telemetry.start(unit, previous.session, previous.started)
    start = telemetry.start
    failed = False

    async def unavailable_once(*args):
        nonlocal failed
        if not failed:
            failed = True
            raise TimeoutError
        await start(*args)

    monkeypatch.setattr(telemetry, "start", unavailable_once)
    async with Recorder(db).running():
        pass
    async with db.read("gaps") as unit:
        assert failed and any(g["interrupted"] for g in await telemetry.gaps(unit, 10))


async def test_status_reads_new_failures_while_an_earlier_probe_is_pending(db: DatabaseGate):
    entered, release = asyncio.Event(), asyncio.Event()

    class Archive:
        async def indexed(self):
            if not entered.is_set():
                entered.set()
                await release.wait()

    async with (
        served(db, Config()) as app,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_monitor(app)), base_url="http://monitor"
        ) as c,
    ):
        app.state.archive = Archive()
        first = asyncio.create_task(c.get("/metrics"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            async with db.write("test: a new failure") as unit:
                item = await work.submit(
                    unit, classes.RECHECK, "during probe", not_before=classes.NEVER
                )
                await unit.execute(
                    "UPDATE work_items SET consecutive_failures=3, failure_since=now() WHERE id=%s",
                    (item.id,),
                )
            status = (await c.get("/status")).json()
            assert any(
                x["id"] == "work" and x["status"] == "degraded" for x in status["components"]
            )
        finally:
            release.set()
            await first
            app.state.archive = None
