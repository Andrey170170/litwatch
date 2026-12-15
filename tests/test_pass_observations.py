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
@pytest.mark.parametrize("failed", [False, True], ids=["pending", "outage"])
async def test_pass_observes_archive_result_without_rereading_it(
    conn: Session, db: DatabaseGate, monkeypatch, kind, failed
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
        return httpx.Response(503) if failed else fake.handle(req)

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
    assert (waited.reason, waited.failed) == ("archive" if failed else "poll", failed)
    assert before + TEXT_WAIT <= waited.at <= datetime.now(UTC) + TEXT_WAIT
    assert writer.asked == deep.requests == []
