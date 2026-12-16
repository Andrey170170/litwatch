"""Jobs evidence from integration delivery turns."""

import pytest

from litwatch import events
from litwatch.core import Event
from litwatch.gates.database import DatabaseGate
from litwatch.store import activity, outbox, work_history
from tests.conftest import settled, start
from tests.sessions import Session, in_read, in_write
from tests.test_dispatch import Recorder, SetupOnce, delivering, emit, served, turns
from tests.working import until


async def _turns(conn: Session, name: str, *states: str) -> bool:
    return [item["state"] for item in await turns(conn, name)] == list(states)


@pytest.mark.parametrize(
    "blocker", ["setup", "event", "webdav", "zotero", "archive", "bad_request"]
)
async def test_delivery_records_recovery_only_on_the_resolving_turn(
    conn: Session, db: DatabaseGate, blocker: str
):
    rec = SetupOnce() if blocker == "setup" else Recorder()
    if blocker != "setup":
        import httpx

        from litwatch.archive import ArchiveClient
        from litwatch.integrations.webdav import WebDAVWriter
        from litwatch.integrations.zotero import ZoteroClient
        from tests import briefs
        from tests.fakes_http import mock

        await start(db, rec)
        rec.fail = set(await emit(conn, events.PAPER_SAVED))

        async def outage():
            if blocker in ("archive", "bad_request"):
                code = 503 if blocker == "archive" else 400
                async with mock(lambda req: httpx.Response(code)) as http:
                    await ArchiveClient("http://archive.test", "test", http=http).upsert_paper(
                        briefs.P
                    )
            if blocker == "zotero":
                async with mock(lambda req: httpx.Response(403, text="private HTTP 503")) as http:
                    await ZoteroClient("test", "test", http=http)._get("/items")
            if blocker == "webdav":
                async with mock(lambda req: httpx.Response(503)) as http:
                    writer = WebDAVWriter("https://private.example", "test", "test", http)
                    await writer.put_attachment("private", b"", b"")
            raise RuntimeError("the webhook answered HTTP 503")

        rec.before_failing = outage
        await settled(db)
    gate, workers = delivering(db, rec)
    await workers[outbox.DELIVERY].sweep()

    async with served(gate, workers):
        await until(lambda: _turns(conn, rec.name, "ended", "pending"), "the retry waits")
        _, waiting = await turns(conn, rec.name)
        warnings = await in_read(conn, activity.warnings, [rec.name])
        assert warnings[waiting["id"]].code == "blocked"

        rec.fail.clear()
        assert await in_write(conn, outbox.retry, rec.name)
        await until(lambda: _turns(conn, rec.name, "ended", "ended"), "the retry ends")
        assert await in_read(conn, activity.warnings, [rec.name]) == {}

        await emit(conn, events.PAPER_SAVED)
        await until(
            lambda: _turns(conn, rec.name, "ended", "ended", "ended"), "ordinary delivery ends"
        )

    failed, recovered, ordinary = await turns(conn, rec.name)
    assert recovered["id"] == waiting["id"]
    assert failed["service_error"]
    if blocker != "setup":
        status = {"zotero": 403, "bad_request": 400}.get(blocker, 503)
        assert failed["service_error"] == f"Event delivery failed (HTTP {status})"
    assert recovered["service_error"] is None and ordinary["service_error"] is None
    assert recovered["recovered_at"] is not None
    assert failed["recovered_at"] is None and ordinary["recovered_at"] is None


async def test_owner_skip_during_successful_retry_does_not_mark_recovery(
    conn: Session, db: DatabaseGate, monkeypatch: pytest.MonkeyPatch
):
    rec = Recorder()
    await start(db, rec)
    blocked, later = await emit(conn, events.PAPER_SAVED, events.PAPER_SAVED)
    await settled(db)
    rec.fail = {blocked}
    gate, workers = delivering(db, rec)
    await workers[outbox.DELIVERY].sweep()
    handle = rec.handle

    async def skip_during_handle(db: DatabaseGate, event: Event) -> None:
        if event.id == blocked:
            assert await in_write(conn, outbox.skip, rec.name, blocked) == blocked
        await handle(db, event)

    async with served(gate, workers):
        await until(lambda: _turns(conn, rec.name, "ended", "pending"), "the retry waits")
        rec.fail.clear()
        monkeypatch.setattr(rec, "handle", skip_during_handle)
        assert await in_write(conn, outbox.retry, rec.name)
        await until(lambda: _turns(conn, rec.name, "ended", "ended"), "the retry ends")

    cursor = (await in_read(conn, outbox.cursors, [rec.name]))[rec.name]
    assert (cursor.position.id, cursor.failing, cursor.skipped) == (later, None, 1)
    assert rec.seen == [blocked, later]
    assert all(item["recovered_at"] is None for item in await turns(conn, rec.name))


@pytest.mark.parametrize("later_fails", [False, True])
async def test_retry_after_crash_can_clear_a_delivery_failure_on_the_same_item(
    conn: Session, db, later_fails
):
    from litwatch.core.work import DELIVERY, Outcome
    from litwatch.events import dispatch
    from litwatch.gates.context import Work, working
    from litwatch.store import work
    from tests.working import take

    rec = Recorder()
    await start(db, rec)
    first, second = await emit(conn, events.PAPER_SAVED, events.PAPER_SAVED)
    await settled(db)
    rec.fail = {first}
    gate, _ = delivering(db, rec)
    turn = await in_write(conn, work.submit, DELIVERY, rec.name)
    claim = await take(gate, [outbox.DELIVERY])
    assert claim and turn.id == claim.id
    with working(Work(claim)):
        assert await dispatch.deliver(db, rec) == 0
    await conn.execute(
        "UPDATE work_items SET lease_until=now()-interval '1 minute' WHERE id=%s", (claim.id,)
    )
    await in_write(conn, work.take_back, [outbox.DELIVERY])
    assert await in_write(conn, outbox.retry, rec.name)
    rec.fail = {second} if later_fails else set()
    next_claim = await take(gate, [outbox.DELIVERY])
    assert next_claim and next_claim.id == claim.id
    with working(Work(next_claim)):
        assert await dispatch.deliver(db, rec) == (1 if later_fails else 2)
    assert await in_write(conn, work.end, next_claim, Outcome.DONE)
    original = (await turns(conn, rec.name))[0]
    assert bool(original["service_error"]) == later_fails and original["recovered_at"]
    history = await in_read(conn, work_history.history, turn.id)
    assert history and history.details[0].service_error == "Event delivery failed"
    assert bool(history.details[1].service_error) == later_fails
    assert original["progress"]["service_recoveries"] == 1
    assert rec.seen == ([first] if later_fails else [first, second])
