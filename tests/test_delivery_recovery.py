"""Jobs evidence from integration delivery turns."""

import pytest

from litwatch import events
from litwatch.core import Event
from litwatch.gates.database import DatabaseGate
from litwatch.store import activity, outbox
from tests.conftest import settled, start
from tests.sessions import Session, in_read, in_write
from tests.test_dispatch import Recorder, SetupOnce, delivering, emit, served, turns
from tests.working import until


async def _turns(conn: Session, name: str, *states: str) -> bool:
    return [item["state"] for item in await turns(conn, name)] == list(states)


@pytest.mark.parametrize("blocker", ["setup", "event"])
async def test_delivery_records_recovery_only_on_the_resolving_turn(
    conn: Session, db: DatabaseGate, blocker: str
):
    rec = SetupOnce() if blocker == "setup" else Recorder()
    if blocker == "event":
        await start(db, rec)
        rec.fail = set(await emit(conn, events.PAPER_SAVED))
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
