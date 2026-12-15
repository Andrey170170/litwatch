"""Nightly step counters survive losing the worker that committed them."""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import pytest

from litwatch import analysis, classification, digests, grading
from litwatch.core.digests import DigestPeriod, DigestState
from litwatch.core.work import NIGHTLY_COMMAND, command, job
from litwatch.core.work import step as step_class
from litwatch.gates.context import Work, working
from litwatch.gates.database import DatabaseGate
from litwatch.gates.work import TryAgain, WorkGate
from litwatch.intake import atom, batch, catalog, oai
from litwatch.intake.http import XmlClient
from litwatch.jobs import nightly, steps
from litwatch.jobs.context import model_run
from litwatch.store import checkpoints, night_progress, papers, runs, work_history
from litwatch.store import work as queue
from tests import settling
from tests.conftest import TREE, started
from tests.fakes import unavailable
from tests.fakes_http import FakeArchive
from tests.scripted import CONFIG, A, B, Scripted, decision
from tests.sessions import Session, in_read, in_write
from tests.test_intake import canonical
from tests.test_intake_catalog import TODAY, Arxiv, archive
from tests.working import ended, nightly_workers, serving, take, until


async def submit_night(db: DatabaseGate, *, fetch: bool = False, digests: bool = False) -> int:
    scope = {**nightly.scope(fetch=fetch, digests=digests), "night": None}
    async with db.write("test: submit a night") as unit:
        item = await queue.submit(unit, NIGHTLY_COMMAND, "progress", scope=scope, turns=True)
    return item.id


async def row(conn: Session, sql: LiteralString, *args: Any) -> dict[str, Any]:
    found = await (await conn.execute(sql, args)).fetchone()
    assert found is not None
    return found


async def child(conn: Session, parent: int, name: str) -> dict[str, Any]:
    return await row(
        conn,
        "SELECT * FROM work_items WHERE parent_id = %s AND key = %s",
        parent,
        f"{parent}:{name}",
    )


async def expire(conn: Session, step_id: int) -> None:
    wrote = await conn.execute(
        "UPDATE work_items SET lease_until = now() - interval '1 second' "
        "WHERE id = %s AND state = 'running'",
        (step_id,),
    )
    assert wrote.rowcount == 1


def killed(gate: WorkGate, patch: pytest.MonkeyPatch) -> None:
    """Lose the process before any of its error or shutdown bookkeeping can commit."""

    async def nothing(*_args: Any) -> None:
        pass

    patch.setattr(gate, "_give_back", nothing)
    patch.setattr(nightly.StepWorker, "_kept", nothing)


@pytest.mark.parametrize(
    ("module", "step", "key", "role", "transition"),
    [
        (classification, "classify", "classified", "classify", "restart"),
        (analysis, "analyse", "analysed", "analyse", "restart"),
        (grading, "grade", "graded", "field_grade", "restart"),
        (analysis, "analyse", "analysed", "analyse", "cancel"),
        (analysis, "analyse", "analysed", "analyse", "retry"),
        (analysis, "analyse", "analysed", "analyse", "upgrade"),
        (analysis, "analyse", "analysed", "analyse", "upgrade with counts"),
    ],
)
async def test_nightly_recovers_judging_counters(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch,
    module, step: str, key: str, role: str, transition: str,
):  # fmt: skip
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [A, B])
    models = Scripted()
    models.decisions = {p.title: decision("agents", agents=0.9) for p in (A, B)}
    parent = await submit_night(db)
    gate = WorkGate(db)
    start = asyncio.Event()
    retry = asyncio.Event()
    original = getattr(module, step)
    upgrade = transition.startswith("upgrade")
    restart = transition == "restart" or upgrade

    async def legacy_judged(unit, _item, run_id, step, paper_id, _counter, **facts):
        await runs.judged(unit, run_id, step, paper_id, **facts)

    @asynccontextmanager
    async def pause_after_one(*args, **kwargs):
        async with original(*args, **kwargs) as results:
            if start.is_set():
                yield results
                return

            async def results_then_stop():
                yield await anext(results)
                # The first result has committed. The remaining answers are journalled,
                # with their results still unwritten.
                pending = [answer async for answer in results]
                assert pending
                start.set()
                await retry.wait()
                if transition == "retry":
                    raise TryAgain("test: interrupt before recording the second result")
                for answer in pending:
                    yield answer

            yield results_then_stop()

    with monkeypatch.context() as patch:
        patch.setattr(module, step, pause_after_one)
        if restart:
            killed(gate, patch)
        if upgrade:
            patch.setattr(night_progress, "judged", legacy_judged)
        async with serving(gate, nightly_workers(db, CONFIG, models.gate(CONFIG))):
            async with asyncio.timeout(10):
                await start.wait()
            partial = await child(conn, parent, step)
            run_id = partial["scope"]["run_id"]
            assert (
                await row(conn, "SELECT count(*) AS n FROM judged WHERE run_id=%s AND step=%s",
                          run_id, step)
            )["n"] == 1  # fmt: skip
            if transition == "cancel":
                async with db.write("test: cancel the night") as unit:
                    await queue.cancel(unit, parent)
            elif transition == "retry":
                retry.set()
            if not restart:
                await until(ended(db, parent), "the original night ends")

    if upgrade:
        # P1 left a claim counter and a judgment without the new telemetry fields.
        await conn.execute("DELETE FROM work_attempts WHERE work_id = %s", (partial["id"],))
        await conn.execute(
            "UPDATE work_items SET recorded_attempts = 0 WHERE id = %s", (partial["id"],)
        )
        if transition == "upgrade with counts":
            # A prior writer may also have kept the result via its error cleanup.
            await in_write(conn, runs.add_counts, run_id, {key: 1})
    if restart:
        await expire(conn, partial["id"])
        async with serving(WorkGate(db), nightly_workers(db, CONFIG, models.gate(CONFIG))):
            await until(ended(db, parent), "the restarted night ends")

    # B's keywords reach the Focus in addition to both papers' Field.
    expected = 1 if transition == "cancel" else 3 if step == "grade" else 2
    run = await in_read(conn, runs.get, run_id)
    assert run is not None and run["finished_at"] is not None
    assert (
        await row(
            conn, "SELECT count(*) AS n FROM judged WHERE run_id=%s AND step=%s", run_id, step
        )
    )["n"] == expected
    records: dict[str, LiteralString] = {
        "classify": "SELECT count(*) AS n FROM classifications",
        "analyse": "SELECT count(*) AS n FROM analyses",
        "grade": "SELECT count(*) AS n FROM verdicts",
    }
    assert (await row(conn, records[step]))["n"] == expected
    assert Counter(title for asked, title in models.asked if asked == role) == {
        A.title: 1, B.title: 1,
    }  # fmt: skip
    assert len(models.asked) == len(set(models.asked))
    assert run["counts"]["calls"][role]["calls"] == 2
    assert run["counts"][key] == expected
    assert (run["error"] == queue.CANCELLED) == (transition == "cancel")
    finished = await child(conn, parent, step)
    assert finished["id"] == partial["id"]
    assert finished["attempts"] == (1 if transition == "cancel" else 2)
    assert partial["progress"] == ({} if upgrade else {key: 1})
    assert (partial["progress_at"] is None) == upgrade
    assert finished["progress"] == {key: expected - int(upgrade)}
    assert finished["progress_at"] is not None
    if not upgrade:
        assert finished["progress_at"] >= partial["progress_at"]


async def test_process_results_clear_a_stall_without_recording_nightly_judgments(
    conn: Session, db: DatabaseGate
):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [A])
    models = Scripted()
    models.decisions[A.title] = decision("agents", agents=0.9)
    item = await in_write(conn, queue.submit, job("process"), "1")
    claim = await take(WorkGate(db), [item.kind])
    assert claim
    with working(Work(claim)):
        async with model_run(db, "job", models=models.gate(CONFIG)) as run:
            for judge in (steps.classify, steps.analyse, steps.grade):
                await conn.execute(
                    "UPDATE work_items SET active_since=now()-interval '16 minutes', "
                    "progress_at=now()-interval '16 minutes' WHERE id=%s",
                    (item.id,),
                )
                [alarm] = await in_read(conn, work_history.incidents)
                assert alarm.code == "stalled"
                await judge(db, CONFIG, run, ids=[A.id])
                assert not await in_read(conn, work_history.incidents), judge.__name__
            assert run.tally() == {"classified": 1, "analysed": 1, "graded": 1}
    history = await in_read(conn, work_history.history, item.id)
    assert history and history.recovered_at and history.progress == {}
    assert (await row(conn, "SELECT count(*) AS n FROM judged"))["n"] == 0


async def test_analysis_and_its_progress_rollback_together(conn: Session, db: DatabaseGate):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [A])
    await conn.execute(
        "ALTER TABLE work_items ADD CONSTRAINT cannot_record_analysis_progress "
        "CHECK (kind <> 'nightly:analyse' OR NOT progress ? 'analysed')"
    )
    parent = await submit_night(db)
    async with serving(WorkGate(db), nightly_workers(db, CONFIG, Scripted().gate(CONFIG))):
        await until(ended(db, parent), "the night ends after the analysis write fails")
    found = await child(conn, parent, "analyse")
    assert "cannot_record_analysis_progress" in found["error"]
    assert found["progress"] == {}
    assert (await row(conn, "SELECT count(*) AS n FROM analyses"))["n"] == 0
    assert (await row(conn, "SELECT count(*) AS n FROM judged WHERE step = 'analyse'"))["n"] == 0
    run = await in_read(conn, runs.get, found["scope"]["run_id"])
    assert run is not None and "analysed" not in run["counts"]


@pytest.mark.parametrize("same_page", [True, False], ids=["same-page", "changed-overlap"])
async def test_intake_recovers_a_page_committed_before_its_checkpoint(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch,
    same_page: bool,
):  # fmt: skip
    rewritten = canonical().model_copy(update={"title": "Completely replaced paper title"})
    added = canonical("2609.11935")
    await in_write(conn, papers.upsert, [canonical()])
    received = oai.OaiBatch([rewritten, added], datetime.now(UTC) - timedelta(minutes=1))
    cfg = CONFIG.model_copy(
        update={"intake": CONFIG.intake.model_copy(update={"categories": ("cs.CL",)})}
    )
    monkeypatch.setattr(atom, "fetch_category", unavailable)
    monkeypatch.setattr(oai, "fetch_category", lambda *args, **kwargs: received)
    monkeypatch.setattr(steps.archive_integration, "harvester", lambda _: None)
    gate = WorkGate(db)
    models = Scripted().gate(cfg)
    parent = await submit_night(db, fetch=True)
    saved = asyncio.Event()

    async def hold_checkpoint(*_args: Any) -> None:
        saved.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "advance", hold_checkpoint)
        killed(gate, patch)
        async with serving(gate, nightly_workers(db, cfg, models)):
            async with asyncio.timeout(10):
                await saved.wait()
            partial = await child(conn, parent, "intake")
            assert await row(conn, "SELECT title FROM papers WHERE id = %s", rewritten.id) == {
                "title": rewritten.title,
            }
    if not same_page:
        received = oai.OaiBatch([rewritten, canonical("2609.11936")], received.checkpoint)
    await expire(conn, partial["id"])
    async with serving(WorkGate(db), nightly_workers(db, cfg, models)):
        await until(ended(db, parent), "the night finishes its harvest after restart")

    fetched, inserted = (2, 1) if same_page else (3, 2)
    run = await in_read(conn, runs.get, partial["scope"]["run_id"])
    assert run is not None and run["error"] is None
    assert (run["fetched"], run["inserted"], run["updated"], run["counts"]["rewritten"]) == (
        fetched, inserted, 1, 1,
    )  # fmt: skip
    assert run["intake"]["status"] == "complete"
    finished = await child(conn, parent, "intake")
    assert partial["progress"] == {
        "fetched": 2, "inserted": 1, "updated": 1, "rewritten": 1,
    }  # fmt: skip
    assert finished["progress"] == {**partial["progress"], "fetched": fetched, "inserted": inserted}
    assert set(partial["harvested"] or ()) == {rewritten.id, added.id}
    assert finished["harvested"] is None
    assert finished["attempts"] == 2


async def test_a_digest_published_before_restart_is_still_counted(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch
):
    await settling.save_tree(conn, TREE)
    models = Scripted().gate(CONFIG)
    parent = await submit_night(db, digests=True)
    gate = WorkGate(db)
    saved = asyncio.Event()
    original = digests.write
    first_topic = TREE.topics[0].slug

    async def hold_after_one(db, run, tree, topic, *args, **kwargs):
        if topic.slug == first_topic:
            assert await original(db, run, tree, topic, *args, **kwargs) == DigestState.NOTHING_NEW
            saved.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(digests, "write", hold_after_one)
        killed(gate, patch)
        async with serving(gate, nightly_workers(db, CONFIG, models)):
            async with asyncio.timeout(10):
                await saved.wait()
            partial = await child(conn, parent, "digests")

    await expire(conn, partial["id"])
    async with serving(WorkGate(db), nightly_workers(db, CONFIG, models)):
        await until(ended(db, parent), "the restarted digest step finishes")
    run = await in_read(conn, runs.get, partial["scope"]["run_id"])
    counter = "digests_nothing_new"
    assert run is not None and run["error"] is None
    assert run["counts"][counter] == len(TREE.topics)
    assert partial["progress"] == {counter: 1}
    finished = await child(conn, parent, "digests")
    assert finished["progress"] == {counter: len(TREE.topics)}
    assert finished["attempts"] == 2


async def test_the_judging_progress_write_uses_primary_keys(db: DatabaseGate):
    params = {
        "item": 1, "run": 1, "step": "analyse", "paper": A.id,
        "key": "analysed", "failed": False, "topic": "", "retried": False,
    }  # fmt: skip
    async with db.write("test: plan judging progress") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        rows = await (
            await unit.execute(f"EXPLAIN {night_progress._JUDGED_PROGRESS}", params)
        ).fetchall()
    plan = "\n".join(r["QUERY PLAN"] for r in rows)
    for index in ("judged_pkey", "work_items_pkey", "runs_pkey"):
        assert index in plan, plan


@pytest.mark.parametrize("name", ["digests", "intake", "intake-catalog"])
async def test_catch_up_records_committed_progress(conn: Session, db: DatabaseGate, name: str):
    await settling.save_tree(conn, TREE)
    item = await in_write(conn, queue.submit, command(name), "catch-up")
    claim = await take(WorkGate(db), [item.kind])
    assert claim
    with working(Work(claim)):
        if name == "digests":
            async with model_run(db, "digests", models=Scripted().gate(CONFIG)) as run:
                assert (
                    await digests.write(
                        db, run, TREE, TREE.topics[0], DigestPeriod.DAY, TODAY, rules=settling.RULES
                    )
                    == DigestState.NOTHING_NEW
                )
        elif name == "intake":
            await batch.store(db, [A], source="oai", rules=settling.RULES)
        else:
            run_id = await started(conn, "intake")
            with XmlClient() as client:
                info = await catalog.run(
                    db,
                    lambda: archive(FakeArchive()),
                    [],
                    TODAY - timedelta(days=2),
                    run_id,
                    client,
                    source=Arxiv(),
                )
            assert info["complete"]
    observed = await row(conn, "SELECT progress_at FROM work_items WHERE id=%s", item.id)
    assert observed["progress_at"] is not None


async def test_catalog_recheck_of_a_split_day_preserves_an_intake_alarm(
    conn: Session,
    db: DatabaseGate,
):
    day = TODAY - timedelta(days=3)
    run_id = await started(conn, "nightly")
    item = await in_write(conn, queue.submit, step_class("intake"), "catch-up")
    claim = await take(WorkGate(db), [item.kind])
    assert claim
    await conn.execute(
        "UPDATE work_items SET consecutive_failures=3, failure_since=now() WHERE id=%s",
        (item.id,),
    )
    await in_write(conn, checkpoints.start, oai.ALL, day)
    await in_write(conn, checkpoints.advance, oai.ALL, day, run_id)
    # The first closed window replays the checkpoint, the next day is unavailable.
    source = Arxiv(budget=1, unresolved={day + timedelta(days=1)})
    with working(Work(claim)), XmlClient() as client:
        info = await catalog.run(
            db,
            lambda: archive(FakeArchive()),
            [],
            day,
            run_id,
            client,
            source=source,
        )
    assert info["windows"] == 1 and info["through"] == day.isoformat()
    current = await row(conn, "SELECT * FROM work_items WHERE id=%s", item.id)
    assert current["consecutive_failures"] == 3 and current["recovered_at"] is None
