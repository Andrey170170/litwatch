"""The settle queue (docs/plans/a3-lanes.md, "A settle queue for taxonomy edits"): the papers
taxonomy edits reached and have not yet been settled again, each with the classes the edits
reached it through. An edit queues them in its unit, under the taxonomy lock taken
exclusively; the `settle` item (`feedback.resort`) takes them in chunks, in id order, in units
holding it shared and the chunk's paper locks, so an edit and a chunk never interleave."""

from __future__ import annotations

from collections.abc import Collection, Mapping

from psycopg.types.json import Jsonb

from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store.taxonomy import require_exclusive


async def queue(unit: WriteUnit, reached: Mapping[str, Collection[str]]) -> int:
    """Queue each paper of `reached` (paper id → the classes the edit reached it through), a
    paper already queued keeping its row with the classes of both. In the edit's unit, which
    holds the taxonomy lock exclusively. Returns how many papers it queued."""
    require_exclusive(unit)
    if not reached:
        return 0
    await unit.execute(
        """
        INSERT INTO settle_queue (paper_id, classes)
        SELECT r.key, ARRAY(SELECT DISTINCT c FROM jsonb_array_elements_text(r.value) c ORDER BY c)
        FROM jsonb_each(%s) r ORDER BY r.key
        ON CONFLICT (paper_id) DO UPDATE SET classes = ARRAY(
            SELECT DISTINCT c FROM unnest(settle_queue.classes || EXCLUDED.classes) c ORDER BY c)
        """,
        (Jsonb({paper: sorted(classes) for paper, classes in reached.items()}),),
    )
    return len(reached)


async def first(unit: ReadUnit, n: int) -> list[str]:
    """The first `n` queued papers, in id order (by the queue's primary key)."""
    rows = await (
        await unit.execute("SELECT paper_id FROM settle_queue ORDER BY paper_id LIMIT %s", (n,))
    ).fetchall()
    return [r["paper_id"] for r in rows]


async def queued(unit: ReadUnit, paper_id: str) -> bool:
    """Whether the paper waits in the queue (by its primary key)."""
    row = await (
        await unit.execute("SELECT 1 FROM settle_queue WHERE paper_id = %s", (paper_id,))
    ).fetchone()
    return row is not None


async def take(unit: WriteUnit, paper_ids: list[str]) -> list[str]:
    """Delete the rows of those of the papers still queued, in the unit that settles them, and
    return them in id order: settled and deleted commit together."""
    rows = await (
        await unit.execute(
            "DELETE FROM settle_queue WHERE paper_id = ANY(%s) RETURNING paper_id", (paper_ids,)
        )
    ).fetchall()
    return sorted(r["paper_id"] for r in rows)


async def resorting(unit: ReadUnit) -> dict[str, int]:
    """Each class a queued row names, with how many queued papers name it: the classes
    re-sorting."""
    rows = await (
        await unit.execute(
            "SELECT c AS slug, count(*) AS n FROM settle_queue, unnest(classes) c "
            "GROUP BY c ORDER BY c"
        )
    ).fetchall()
    return {r["slug"]: r["n"] for r in rows}
