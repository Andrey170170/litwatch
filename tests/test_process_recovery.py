"""Process counts follow committed judgments across chunk attempts."""

import pytest

from litwatch.gates.database import DatabaseGate
from litwatch.jobs import steps, worker
from litwatch.store import jobs, papers
from tests import settling
from tests.conftest import TREE
from tests.scripted import CONFIG, A, Scripted, decision, rows
from tests.sessions import Session, in_write
from tests.working import items_of, job_of, killed, work_out


@pytest.fixture
async def process(conn: Session) -> int:
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [A])
    return await in_write(conn, jobs.create, "process", {"papers": [A.id]}, 1, "queued")


@pytest.mark.parametrize("before", ["analyse", "grade"])
async def test_process_recovers_counts_after_losing_its_chunk(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch, before: str, process: int
):
    models = Scripted()
    models.decisions[A.title] = decision("agents", agents=0.9)

    async with models.gate(CONFIG) as gate:
        gone = worker.JobWorker(db, CONFIG, gate)

        async def stop(*args, **kwargs):
            await gone._finish({"id": process}, "never")  # the stop point for killed()

        with monkeypatch.context() as patch:
            patch.setattr(steps, before, stop)
            await killed(gone, patch, "_finish")

        assert (await job_of(conn, process))["done"] == 0
        assert await rows(conn, "SELECT 1 FROM classifications WHERE paper_id = %s", A.id)
        if before == "grade":
            assert await rows(conn, "SELECT 1 FROM analyses WHERE paper_id = %s", A.id)

        await work_out(worker.JobWorker(db, CONFIG, gate))
        await gone.close(RuntimeError("test: interrupted"))

    finished = await job_of(conn, process)
    assert (finished["state"], finished["done"]) == ("done", 1)
    assert finished["counts"] == {"classified": 1, "analysed": 1, "graded": 1}
    assert models.asked.count(("classify", A.title)) == 1
    assert models.asked.count(("analyse", A.title)) == 1
    (chunk,) = await items_of(conn, jobs.WORK, str(process))
    assert chunk["attempts"] == 2
    assert chunk["progress"] == finished["counts"]


async def test_process_failure_keeps_counts_until_the_owner_requeues_it(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch, process: int
):
    models = Scripted()
    models.analyses[A.title] = {"broken": True}

    async def stop(*args, **kwargs):
        raise RuntimeError("test: failure after analysis, token=private-canary")

    async with models.gate(CONFIG) as gate:
        w = worker.JobWorker(db, CONFIG, gate)
        with monkeypatch.context() as patch:
            patch.setattr(steps, "grade", stop)
            await work_out(w)

        failed = await job_of(conn, process)
        assert (failed["state"], failed["done"]) == ("failed", 0)
        assert failed["counts"] == {"classified": 1, "analysis_failed": 1}
        del models.analyses[A.title]
        requeued = await in_write(conn, jobs.move, process, ("failed",), "queued")
        assert requeued is not None and requeued["counts"] == {}
        await work_out(w)

    finished = await job_of(conn, process)
    assert (finished["state"], finished["done"], finished["counts"]) == ("done", 1, {"analysed": 1})
    old, new = await items_of(conn, jobs.WORK, str(process))
    assert old["progress"] == failed["counts"] | {"service_failures": 1}
    assert new["progress"] == finished["counts"]
    assert old["service_error"] == "[private detail withheld]"
    assert new["service_error"] is None
    (attempt,) = await rows(
        conn, "SELECT service_error FROM work_attempts WHERE work_id=%s", old["id"]
    )
    assert attempt["service_error"] == old["service_error"]


async def test_process_count_updates_both_rows_by_primary_key(db: DatabaseGate):
    params = {"job": 1, "item": 1, "counter": "analysed", "failed": False}
    async with db.write("test: plan Process count") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        plan_rows = await (await unit.execute(f"EXPLAIN {jobs._PROCESS_COUNT}", params)).fetchall()
    plan = "\n".join(row["QUERY PLAN"] for row in plan_rows)
    assert "jobs_pkey" in plan and "work_items_pkey" in plan, plan
