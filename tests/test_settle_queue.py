"""The settle queue (docs/plans/a3-lanes.md, "A settle queue for taxonomy edits", P4): a taxonomy
edit commits at once with its papers queued, and the `settle` item settles them in chunks, each
against the newest tree; a second edit drops nothing; a failing chunk is tried again, and shown
to the owner from its fifth failure in a row, and a failure is never left without an open item;
the CLI's import drains the queue itself."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, LiteralString

import pytest
from psycopg.types.json import Jsonb

from litwatch.core import (
    Cause,
    Depth,
    Fit,
    Reaction,
    ReactionReason,
    ReactionValue,
    Status,
    Taxonomy,
    Verdict,
)
from litwatch.core.work import SETTLE, SETTLE_KEY, WorkItem
from litwatch.feedback import resort, word
from litwatch.gates.database import DatabaseGate
from litwatch.gates.work import Done, Later, TryAgain, WorkGate
from litwatch.seeds import dump_taxonomy
from litwatch.store import papers as papers_store
from litwatch.store import settle as settle_store
from litwatch.store import verdicts
from litwatch.store import work as work_store
from tests import settling
from tests.conftest import AGENTS, FAITH, TREE, paper
from tests.sessions import Bridge, Session, in_write
from tests.settling import RULES
from tests.working import command, serving, until

PAPERS = [paper(f"2610.0000{n}") for n in range(1, 6)]
AREA = TREE.following(FAITH.model_copy(update={"depth": Depth.AREA, "rubric": None}))
PAUSED = AREA.following(  # FAITH left at Area
    AGENTS.model_copy(update={"status": Status.PAUSED})
)


@pytest.fixture
async def seeded(conn: Session) -> Session:
    """Five papers in the collection, each graded related for FAITH with a wrong-topic thumb,
    which speaks at Focus only (`thumb_speaks`): graded none while FAITH is at Focus."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, PAPERS)
    for p in PAPERS:
        await conn.execute(
            "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
            "primary_class, model) VALUES (%s, 1, 'x', 'other', 'm')",
            (p.id,),
        )
        await graded(conn, p.id, FAITH.slug)
        wrong = Reaction(
            paper_id=p.id,
            topic=FAITH.slug,
            value=ReactionValue.DOWN,
            reason=ReactionReason.WRONG_TOPIC,
        )
        await settling.react(conn, wrong)
    return conn


async def graded(conn: Session, paper_id: str, topic: str) -> None:
    given = Verdict(
        paper_id=paper_id, topic=topic, topic_version="v", fit=Fit.RELATED, reason="r", opinions={}
    )
    await in_write(conn, verdicts.add, given)
    await settling.settle(conn, paper_id, cause=Cause.VERDICT)


async def edit(conn: Session, tree: Taxonomy) -> int:
    """The owner's edit (`word.save_taxonomy`) alone, committed: how many papers it queued."""
    async with Bridge(conn).write("save taxonomy", taxonomy="exclusive") as unit:
        _, queued = await word.save_taxonomy(unit, tree)
    return queued


async def thumb_speaks(conn: Session) -> dict[str, bool]:
    """Per paper, whether it settled with FAITH at Focus, where its wrong-topic thumb speaks:
    graded none there, the verdict's relevant at Area."""
    rows = await (
        await conn.execute(
            "SELECT paper_id, grade FROM effective_grades WHERE topic = %s", (FAITH.slug,)
        )
    ).fetchall()
    return {r["paper_id"]: r["grade"] == "none" for r in rows}


async def queued(conn: Session) -> dict[str, list[str]]:
    rows = await (await conn.execute("SELECT paper_id, classes FROM settle_queue")).fetchall()
    return {r["paper_id"]: r["classes"] for r in rows}


async def settle_items(conn: Session) -> list[dict[str, Any]]:
    return await (
        await conn.execute(
            "SELECT id, state, outcome, scope FROM work_items WHERE kind = %s ORDER BY id",
            (SETTLE.kind,),
        )
    ).fetchall()


async def the_item(gate: DatabaseGate) -> WorkItem:
    """The latest `settle` item."""
    async with gate.read("test: the settle item") as unit:
        found = await work_store.find(unit, SETTLE.kind, SETTLE_KEY)
    assert found is not None
    return found


def settled(conn: Session) -> Callable[[], Awaitable[bool]]:
    """Whether the queue is empty and no `settle` item is open."""

    async def check() -> bool:
        items = await settle_items(conn)
        return not await queued(conn) and all(i["state"] == "ended" for i in items)

    return check


async def test_an_edit_commits_with_its_papers_queued_and_the_item_settles_them(
    seeded: Session, gate: DatabaseGate, monkeypatch
):
    """Save commits at once: its papers keep their standing, queued under the class the edit
    reached them through, with one `settle` item open. The item then settles them, a chunk per
    try, and ends."""
    monkeypatch.setattr(word, "CHUNK", 2)  # five papers: three chunks
    assert await edit(seeded, AREA) == 5
    assert await thumb_speaks(seeded) == dict.fromkeys((p.id for p in PAPERS), True)
    assert await queued(seeded) == {p.id: [FAITH.slug] for p in PAPERS}
    assert [i["state"] for i in await settle_items(seeded)] == ["pending"]

    async with serving(WorkGate(gate), {SETTLE.kind: resort.SettleWorker(gate, RULES)}):
        await until(settled(seeded), "the queue settled")
    assert await thumb_speaks(seeded) == dict.fromkeys((p.id for p in PAPERS), False)
    assert [i["outcome"] for i in await settle_items(seeded)] == ["done"]


async def test_a_paper_queued_by_two_edits_keeps_the_classes_of_both(
    seeded: Session, gate: DatabaseGate
):
    first = PAPERS[0].id
    await graded(seeded, first, AGENTS.slug)
    assert await edit(seeded, AREA) == 5
    assert await edit(seeded, PAUSED) == 1
    assert (await queued(seeded))[first] == [AGENTS.slug, FAITH.slug]
    async with Bridge(seeded).read("test") as unit:
        assert await settle_store.resorting(unit) == {AGENTS.slug: 1, FAITH.slug: 5}
    assert len(await settle_items(seeded)) == 1  # one item for both edits
    assert await word.drain(gate, RULES) == 5
    async with Bridge(seeded).read("test") as unit:
        assert await settle_store.resorting(unit) == {}


def pausing(
    gate: DatabaseGate, when: Callable[[Done | Later], bool]
) -> tuple[Callable[[WorkItem], Awaitable[Done | Later]], asyncio.Event, asyncio.Event]:
    """The settle Worker, holding its first try whose outcome `when` picks until `go` is set,
    `paused` set meanwhile: its chunk committed, its item not yet ended or given back."""
    worker, paused, go = resort.SettleWorker(gate, RULES), asyncio.Event(), asyncio.Event()

    async def run(item: WorkItem) -> Done | Later:
        result = await worker(item)
        if when(result) and not paused.is_set():
            paused.set()
            await go.wait()
        return result

    return run, paused, go


@pytest.mark.parametrize("at", ["between chunks", "as the item ends"])
async def test_an_edit_while_the_item_runs_drops_nothing_and_settles_against_the_newest_tree(
    seeded: Session, gate: DatabaseGate, monkeypatch, at: str
):
    """The first edit moves FAITH to Area, the second back to Focus,
    committed while the item runs: after a chunk, or once the last chunk found the queue empty
    but before the item ends. Every paper is queued again or still, and settles against the
    second tree, back at Focus, with no queued paper left without an open item."""
    monkeypatch.setattr(word, "CHUNK", 2)
    last = at == "as the item ends"
    worker, paused, go = pausing(gate, lambda r: isinstance(r, Done) if last else True)
    await edit(seeded, AREA)
    async with serving(WorkGate(gate), {SETTLE.kind: worker}):
        async with asyncio.timeout(10):
            await paused.wait()
        out = {p for p, focus in (await thumb_speaks(seeded)).items() if not focus}
        assert len(out) == (5 if last else 2)  # settled under the first tree so far
        assert await edit(seeded, TREE) == 5
        assert set(await queued(seeded)) == {p.id for p in PAPERS}
        go.set()
        await until(settled(seeded), "the queue settled")
    assert await thumb_speaks(seeded) == dict.fromkeys((p.id for p in PAPERS), True)
    items = await settle_items(seeded)
    assert [i["outcome"] for i in items] == (["done", "done"] if last else ["done"])


async def test_a_failing_chunk_is_tried_again_and_shown_to_the_owner_from_its_fifth_failure(
    seeded: Session, gate: DatabaseGate, monkeypatch
):
    """Whatever the error, the item is tried again, its papers still queued; four failures in a
    row show nothing, the fifth is shown (`resort.failing`); a chunk that then settles ends the
    item and clears them."""
    broken = True
    settle_many = word.settle_many

    async def failing_settle(*args, **kwargs):
        if broken:
            raise ValueError("a settle that fails")
        return await settle_many(*args, **kwargs)

    # Tried again at once up to the fourth failure, then an hour later, so the test can look.
    monkeypatch.setattr(word, "settle_many", failing_settle)
    monkeypatch.setattr(
        resort, "backoff", lambda n: timedelta(hours=1) if n in (4, 5) else timedelta(0)
    )
    await edit(seeded, AREA)

    def failed(n: int) -> Callable[[], Awaitable[bool]]:
        async def check() -> bool:
            found = await the_item(gate)
            return found.state == "pending" and found.scope.get("failures") == n

        return check

    async def due_now() -> None:
        await seeded.execute("UPDATE work_items SET not_before = now() WHERE kind = 'settle'")
        await seeded.execute("NOTIFY litwatch_work, 'settle'")

    async with serving(WorkGate(gate), {SETTLE.kind: resort.SettleWorker(gate, RULES)}):
        await until(failed(4), "four failures in a row")
        assert resort.failing(await the_item(gate)) is None
        await due_now()
        await until(failed(5), "a fifth")
        shown = resort.failing(await the_item(gate))
        assert shown is not None
        assert (shown["failures"], shown["error"]) == (5, "ValueError: a settle that fails")
        assert len(await queued(seeded)) == 5  # still re-sorting
        broken = False
        await due_now()
        await until(settled(seeded), "the queue settled")
    (ended,) = await settle_items(seeded)
    assert ended["outcome"] == "done" and ended["scope"]["failures"] == 0
    assert resort.failing(await the_item(gate)) is None


async def test_any_error_is_recorded_and_a_failure_not_recorded_is_tried_again(
    seeded: Session, gate: DatabaseGate, monkeypatch
):
    """The error is kept as a column takes it (`store.text.stored`), a NUL included; a failure
    whose record cannot be written asks the gate to try the item again (`TryAgain`), rather
    than end it with its papers still queued."""

    async def failing_settle(*args, **kwargs):
        raise ValueError("a\x00b")

    monkeypatch.setattr(word, "settle_many", failing_settle)
    await edit(seeded, AREA)
    worker = resort.SettleWorker(gate, RULES)
    assert isinstance(await worker(await the_item(gate)), Later)
    assert (await the_item(gate)).scope["error"] == "ValueError: a\ufffdb"

    async def unwritable(*args, **kwargs):
        raise RuntimeError("the record lost")

    monkeypatch.setattr(work_store, "merge_scope", unwritable)
    with pytest.raises(TryAgain):
        await worker(await the_item(gate))


async def test_a_chunk_commits_its_papers_and_the_cleared_failures_together(
    seeded: Session, gate: DatabaseGate, monkeypatch
):
    """A chunk after failures clears them in the unit that settles it: one whose clearing
    fails leaves its papers queued with the failures kept, never the papers settled with the
    failures still on the item."""
    await edit(seeded, AREA)
    scope = {"failures": 5, "error": "ValueError: no", "failed_at": "2026-12-07T10:00:00+00:00"}
    await seeded.execute(
        "UPDATE work_items SET scope = scope || %s WHERE kind = 'settle'", (Jsonb(scope),)
    )

    async def unwritable(*args, **kwargs):
        raise RuntimeError("no write")

    monkeypatch.setattr(work_store, "merge_scope", unwritable)
    with pytest.raises(TryAgain):
        await resort.SettleWorker(gate, RULES)(await the_item(gate))
    assert len(await queued(seeded)) == 5
    assert (await the_item(gate)).scope["failures"] == 5


async def test_the_sweep_opens_an_item_for_a_queue_left_without_one_and_keeps_an_open_ones_time(
    seeded: Session, gate: DatabaseGate
):
    """As `serve` starts: nothing queued, no item; papers queued with none open (a crash, a
    rollback), one; one open, kept as it is, its backoff included."""
    worker = resort.SettleWorker(gate, RULES)
    await worker.sweep()
    assert await settle_items(seeded) == []
    await edit(seeded, AREA)
    await seeded.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'failed', ended_at = now() "
        "WHERE kind = 'settle'"
    )
    await worker.sweep()
    assert [i["state"] for i in await settle_items(seeded)] == ["ended", "pending"]
    await seeded.execute(
        "UPDATE work_items SET not_before = now() + interval '1 hour' "
        "WHERE kind = 'settle' AND state <> 'ended'"
    )
    waiting = (await the_item(gate)).not_before
    await worker.sweep()
    assert [i["state"] for i in await settle_items(seeded)] == ["ended", "pending"]
    assert (await the_item(gate)).not_before == waiting


async def test_the_cli_import_settles_what_it_queued_itself(seeded: Session, tmp_path, monkeypatch):
    """With no `serve`, the import commits the tree, then drains the queue in chunks."""
    path = tmp_path / "taxonomy.yaml"
    path.write_text(dump_taxonomy(AREA))
    ran = await command(seeded, tmp_path, monkeypatch, "taxonomy", "import", str(path))
    assert ran.exit_code == 0, ran.output
    assert "re-sorted 5 papers" in ran.output
    assert await thumb_speaks(seeded) == dict.fromkeys((p.id for p in PAPERS), False)
    assert await queued(seeded) == {}


async def test_the_cli_import_refuses_a_key_given_twice_naming_it(
    seeded: Session, tmp_path, monkeypatch
):
    """A second `topics` would replace the first, unfollowing its topics: refused, nothing saved."""
    path = tmp_path / "taxonomy.yaml"
    path.write_text(dump_taxonomy(AREA) + "topics: []\n")
    ran = await command(seeded, tmp_path, monkeypatch, "taxonomy", "import", str(path))
    assert ran.exit_code == 1
    assert "the key 'topics' is given twice" in ran.output
    assert await queued(seeded) == {}


class _Recorded:
    """A unit that records the statements run in it, answering each with no rows."""

    def __init__(self) -> None:
        self.asked: list[tuple[LiteralString, Any]] = []

    async def execute(self, query: LiteralString, params: Any = None) -> "_Recorded":
        self.asked.append((query, params))
        return self

    async def fetchall(self) -> list[Any]:
        return []

    async def fetchone(self) -> None:
        return None


async def _plan(gate: DatabaseGate, query: LiteralString, params: Any) -> str:
    """The statement's plan with sequential scans off: the index its predicates allow."""
    async with gate.read("test: plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        rows = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
    return "\n".join(r["QUERY PLAN"] for r in rows)


async def test_the_settle_queries_read_by_their_indexes(seeded: Session, gate: DatabaseGate):
    """Each chunk reads its papers and deletes their rows through the queue's primary key, and
    the Taxonomy's stats find the open `settle` item through the key's index: neither walks
    its table."""
    await edit(seeded, AREA)
    await seeded.execute("ANALYZE settle_queue")
    chunk, stats = _Recorded(), _Recorded()
    await settle_store.first(chunk, 500)  # ty: ignore[invalid-argument-type]
    await settle_store.take(chunk, [PAPERS[0].id])  # ty: ignore[invalid-argument-type]
    for query, params in chunk.asked:
        plan = await _plan(gate, query, params)
        assert "settle_queue_pkey" in plan and "Seq Scan" not in plan, plan
    await work_store.open_item(stats, SETTLE.kind, SETTLE_KEY)  # ty: ignore[invalid-argument-type]
    ((query, params),) = stats.asked
    plan = await _plan(gate, query, params)
    assert "work_items_key" in plan and "Seq Scan" not in plan, plan
