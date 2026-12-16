"""Observations returned by pass workers after a real archive check."""

from datetime import UTC, datetime

import httpx
import pytest

from litwatch.archive import ArchiveClient
from litwatch.core.fulltext import TEXT_WAIT
from litwatch.fulltext.worker import DeepPassWorker, TextPassWorker
from litwatch.gates.context import Work, working
from litwatch.gates.database import DatabaseGate
from litwatch.gates.work import Later, WorkGate
from litwatch.store import papers
from tests import briefs, seed, settling
from tests.conftest import INTERP, TREE
from tests.deep_service import DONE, make
from tests.fakes_http import FakeArchive, FakeDeep, mock
from tests.sessions import Session, in_write
from tests.working import take


@pytest.mark.parametrize("kind", ["fulltext", "deep"])
@pytest.mark.parametrize("response", ["pending", "outage", "retrying"])
async def test_pass_observes_archive_result_without_rereading_it(
    conn: Session, db: DatabaseGate, monkeypatch, kind, response
):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [briefs.P])
    await seed.classify(conn, briefs.P, INTERP.slug)
    await briefs.graded(conn, "central")
    item = await take(WorkGate(db), [kind])
    assert item is not None

    fake = FakeArchive(status="pending")
    checked = False

    def handle(req: httpx.Request) -> httpx.Response:
        nonlocal checked
        checked = True
        if response == "retrying" and req.url.path == "/v1/jobs":
            return httpx.Response(202, json={"status": "pending", "error": "rate limited"})
        return httpx.Response(503) if response == "outage" else fake.handle(req)

    read = db.read

    def read_before_check(*args, **kwargs):
        assert not checked, "a database read after the archive check can upset the retry"
        return read(*args, **kwargs)

    monkeypatch.setattr(db, "read", read_before_check)
    archive = ArchiveClient("http://archive.test", "archive-token", http=mock(handle))
    writer, deep = briefs.Writer(), FakeDeep(DONE)
    worker = (
        TextPassWorker(db, briefs.CONFIG, archive, writer.gate(briefs.CONFIG))
        if kind == "fulltext"
        else DeepPassWorker(db, briefs.CONFIG, archive, make(deep))
    )
    before = datetime.now(UTC)
    with working(Work(item)):
        waited = await worker(item)
    assert checked
    assert isinstance(waited, Later)
    failed = response != "pending"
    assert (waited.reason, waited.failed) == ("archive" if failed else "poll", failed)
    assert before + TEXT_WAIT <= waited.at <= datetime.now(UTC) + TEXT_WAIT
    assert writer.asked == deep.requests == []
    from litwatch.store import work_history
    from tests.sessions import in_read

    history = await in_read(conn, work_history.history, item.id)
    assert history and history.service_error is None
    assert bool(history.details[0].service_error) == failed
    assert "rate limited" not in str(history.details)


@pytest.mark.parametrize("paper_failure", [False, True])
async def test_healthy_long_deep_wait_is_not_a_recovery(
    conn: Session, db: DatabaseGate, monkeypatch, paper_failure
):
    from litwatch.core.work import Outcome
    from litwatch.store import work, work_history
    from tests.sessions import in_read

    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [briefs.P])
    await seed.classify(conn, briefs.P, INTERP.slug)
    await briefs.graded(conn, "central")
    item = await take(WorkGate(db), ["deep"])
    assert item is not None
    fake = FakeArchive()
    fake.texts[briefs.P.id] = (briefs.P.version, "Full text.")
    archive = ArchiveClient("http://archive.test", "archive-token", http=mock(fake.handle))
    outcome = (
        {"error": "no valid card", "failure": "paper", "stats": DONE["stats"], "trace": []}
        if paper_failure
        else DONE
    )
    deep = make(FakeDeep(outcome))
    follow = deep.client.follow

    async def long_wait(*args, **kwargs):
        await conn.execute(
            "UPDATE work_items SET started_at=now()-interval '20 minutes', "
            "active_since=now()-interval '20 minutes' WHERE id=%s",
            (item.id,),
        )
        assert not await in_read(conn, work_history.incidents)
        return await follow(*args, **kwargs)

    monkeypatch.setattr(deep.client, "follow", long_wait)
    with working(Work(item)):
        assert await DeepPassWorker(db, briefs.CONFIG, archive, deep)(item) is None
    assert await in_write(conn, work.end, item, Outcome.DONE)
    history = await in_read(conn, work_history.history, item.id)
    assert history and history.recovered_at is None and history.running_seconds >= 1200


@pytest.mark.parametrize("failure", ["submit", "archive", "poll"])
async def test_inline_deep_keeps_the_outage_on_the_executing_command(
    conn: Session, db: DatabaseGate, failure
):
    from litwatch.core import work
    from litwatch.fulltext import deep
    from litwatch.store import work as queue
    from litwatch.store import work_history
    from tests.sessions import in_read

    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [briefs.P])
    await seed.classify(conn, briefs.P, INTERP.slug)
    await briefs.graded(conn, "central")
    fake = FakeArchive(status="pending" if failure == "poll" else "complete")
    fake.texts[briefs.P.id] = (briefs.P.version, "Full text.")
    provider = FakeDeep(DONE)
    provider.fail_submits = 1
    archive = briefs.archive(fake)
    if failure == "archive":
        archive = ArchiveClient(
            "http://archive.test", "token", http=mock(lambda _: httpx.Response(503))
        )
    cmd = await in_write(conn, queue.submit, work.command("deep"), "inline")
    claim = await take(WorkGate(db), [cmd.kind])
    assert claim
    with working(Work(claim)):
        counts = await deep.work(db, archive, make(provider), rules=settling.RULES)
    assert counts["card_service_failed" if failure == "submit" else "awaiting_text"] == 1
    assert await in_write(conn, queue.end, claim, work.Outcome.DONE)
    history = await in_read(conn, work_history.history, cmd.id)
    assert history and history.service_error is None
    assert history.progress.get("service_failures", 0) == int(failure != "poll")
    error = history.details[0].service_error
    if failure == "poll":
        assert error is None
    else:
        assert error and error.startswith(
            "Archive check" if failure == "archive" else "Deep submission"
        )
