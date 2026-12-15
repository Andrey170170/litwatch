"""The Text passes step and the digest wait keep the queue identities they saw."""

from datetime import UTC, datetime, timedelta

import pytest

from litwatch.core.work import NIGHTLY, Outcome, WorkItem, step
from litwatch.feedback import word
from litwatch.gates.context import Work, working
from litwatch.gates.database import DatabaseGate
from litwatch.gates.work import WorkGate
from litwatch.jobs import nightly
from litwatch.store import fulltext, work
from tests import briefs, settling
from tests.conftest import TREE, gate_on
from tests.scripted import CONFIG, Scripted
from tests.sessions import Session, in_write
from tests.test_nightly_steps import (
    ALONE,
    OLDER,
    central,
    due_tonight,
    open_night,
    pass_id,
    rows,
    submit,
)
from tests.working import take


async def links(conn: Session, night_id: int):
    return {
        (r["pass_id"], r["work_id"]): (r["dispatched"], r["waited"], r["blocked"], r["drained"])
        for r in await rows(conn, "SELECT * FROM night_passes WHERE night_id = %s", night_id)
    }


async def pass_item(db: DatabaseGate, pass_id: int) -> WorkItem:
    async with db.read("test: the pass's latest item") as unit:
        item = await work.find(unit, fulltext.TEXT_WORK, str(pass_id))
    assert item is not None
    return item


async def retire(db: DatabaseGate, pass_id: int) -> None:
    async with db.write("test: end the pass's item") as unit:
        await work.done_elsewhere(unit, fulltext.TEXT_WORK, str(pass_id))


async def test_dispatch_links_survive_step_restart_and_pass_deletion(
    conn: Session, db, monkeypatch
):
    await settling.save_tree(conn, TREE)
    existing = await central(conn, briefs.P)
    failed = await central(conn, OLDER)
    old_item = await pass_item(db, existing)
    failed_item = await pass_item(db, failed)
    await conn.execute(
        "UPDATE work_items SET submitted_at = now() - interval '2 days', "
        "not_before = now() + interval '1 hour' WHERE id = %s",
        (old_item.id,),
    )
    due = (await pass_item(db, existing)).not_before
    await retire(db, failed)
    await conn.execute("UPDATE fulltext_passes SET state = 'failed' WHERE id = %s", (failed,))

    parent, run_id = await open_night(conn, db)
    kind = step("passes")
    child = await submit(db, kind, f"{parent.id}:passes", parent=parent.id, scope={
        "run_id": run_id, "night": {"limit": None, "deadline": None},
    })  # fmt: skip
    models = Scripted().gate(CONFIG)

    async def dispatch(passes_db: DatabaseGate) -> WorkItem:
        item = await take(WorkGate(passes_db), [kind.kind])
        assert item is not None and item.id == child.id
        with working(Work(item)):
            await nightly.StepWorker(passes_db, CONFIG, models, "passes", archived=True)(item)
        return item

    taken = await dispatch(db)
    retried = await pass_item(db, failed)
    assert retried.id != failed_item.id
    assert (await pass_item(db, existing)).not_before == due
    dispatched = (True, False, False, False)
    assert await links(conn, parent.id) == {
        (existing, old_item.id): dispatched,
        (failed, retried.id): dispatched,
    }

    # The step's writes committed before its claim was settled. Restart and let it go again
    # after a pass disappears and the still-open pass gets a different queue item.
    await in_write(conn, fulltext.drop, existing)
    assert await rows(conn, "SELECT id FROM fulltext_passes WHERE id = %s", existing) == []
    await retire(db, failed)
    async with db.write("test: the stopped step's claim") as unit:
        assert await work.again(unit, taken, live=False)

    settle = word.settle_all
    created_link = None

    async def settle_then_drop(*args, **kwargs):
        nonlocal created_link
        await settle(*args, **kwargs)
        created = await pass_id(conn)
        assert created != existing
        created_link = (created, (await pass_item(db, created)).id)
        # The scan cannot see a pass dropped after reconciliation committed its submission.
        await in_write(conn, fulltext.drop, created)

    monkeypatch.setattr(word, "settle_all", settle_then_drop)
    async with gate_on(conn) as restarted:
        await dispatch(restarted)
    replacement = await pass_item(db, failed)
    assert replacement.id != retried.id
    assert created_link is not None
    assert await links(conn, parent.id) == {
        (existing, old_item.id): dispatched,
        (failed, retried.id): dispatched,
        (failed, replacement.id): dispatched,
        created_link: dispatched,
    }


@pytest.mark.parametrize("drain", [False, True])
async def test_digest_turns_link_their_actual_selection_across_restart(
    conn: Session, db, drain: bool
):
    await settling.save_tree(conn, TREE)
    # A due pass and its work item predate the night. Another due pass has no open item.
    older = await central(conn, OLDER)
    active = await pass_item(db, older)
    await conn.execute(
        "UPDATE work_items SET submitted_at = now() - interval '8 days' WHERE id = %s",
        (active.id,),
    )
    await conn.execute(
        "UPDATE fulltext_passes SET queued_at = now() - interval '8 days', state = 'ready' "
        "WHERE id = %s",
        (older,),
    )
    await due_tonight(conn, OLDER.id)
    orphan = await central(conn, briefs.P)
    await retire(db, orphan)
    await due_tonight(conn)
    await central(conn, ALONE)  # open, but outside the digests' due set

    parent, run_id = await open_night(conn, db)
    now = datetime.now(UTC)
    cutoff = now + timedelta(minutes=-1 if drain else 30)
    if drain:
        await conn.execute(
            "UPDATE fulltext_passes SET state = 'running', tried_at = %s, "
            "lease_until = now() + interval '30 minutes' WHERE id = %s",
            (cutoff - timedelta(minutes=1), older),
        )
    # Start at the digest wait, as after a restart at the end of the passes step.
    async with db.write("test: resume after the passes step") as unit:
        item = await work.get(unit, parent.id)
        assert item is not None
        inputs = item.scope["inputs"] | {
            "since": (now - timedelta(days=1)).isoformat(),
            "until": now.isoformat(),
            "fetch": False,
        }
        await work.merge_scope(unit, parent.id, {"inputs": inputs, "cutoff": cutoff.isoformat()})
    for name in ("classify", "analyse", "grade", "passes"):
        kind = step(name)
        await submit(db, kind, f"{parent.id}:{name}", parent=parent.id, lasting=True)
        child = await take(WorkGate(db), [kind.kind])
        assert child is not None
        async with db.write("test: the earlier step completed") as unit:
            assert await work.end(unit, child, Outcome.DONE)

    models = Scripted().gate(CONFIG)

    async def turn(night_db: DatabaseGate):
        await conn.execute("UPDATE work_items SET not_before = now() WHERE id = %s", (parent.id,))
        item = await take(WorkGate(night_db), [NIGHTLY.kind])
        assert item is not None and item.id == parent.id
        with working(Work(item)):
            await nightly.worker(night_db, CONFIG, models)(item)
        (saved,) = await rows(
            conn, "SELECT scope, not_before FROM work_items WHERE id = %s", item.id
        )
        return saved

    first = await turn(db)
    wanted = {
        (older, active.id): (False, True, True, drain),
        (orphan, None): (False, True, not drain, False),
    }
    assert await links(conn, parent.id) == wanted
    recorded = first["scope"]["digest_wait"]
    assert datetime.fromisoformat(recorded["next_check"]) == first["not_before"]
    assert datetime.fromisoformat(recorded["drain_until"]) == cutoff + nightly.DRAIN
    assert recorded["left"] == 2

    # The queue changes while the parent is away. A new work item can be observed for a pass
    # whose first look found none. The other pass no longer appears in the live selection.
    await conn.execute("UPDATE fulltext_passes SET state = 'done' WHERE id = %s", (older,))
    await in_write(conn, fulltext.submit, orphan)
    next_item = await pass_item(db, orphan)
    async with gate_on(conn) as restarted:
        resumed = await turn(restarted)
        wanted[orphan, next_item.id] = (False, True, not drain, False)
        assert await links(conn, parent.id) == wanted
        if not drain:
            await in_write(conn, fulltext.drop, orphan)
            resumed = await turn(restarted)
    assert await links(conn, parent.id) == wanted
    scope = resumed["scope"]
    assert scope["cutoff"] == cutoff.isoformat()
    assert scope["wait_began"] == first["scope"]["wait_began"]
    assert scope["waited"]["left"] == int(drain)
    assert scope["digest_wait"]["next_check"] is None
    assert scope["digest_wait"]["left"] == int(drain)
    (child,) = await rows(
        conn, "SELECT scope FROM work_items WHERE key = %s", f"{parent.id}:digests"
    )
    assert child["scope"]["run_id"] == run_id
    assert child["scope"]["waited"] == scope["waited"]
