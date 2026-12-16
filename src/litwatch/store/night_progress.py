"""Work progress and nightly counters committed with the results they describe."""

from typing import LiteralString

from litwatch.gates.context import current_work
from litwatch.gates.database import WriteUnit
from litwatch.store import runs, work

_JUDGMENT = """
INSERT INTO judged (run_id, step, paper_id, topic, failed, retried)
VALUES (%(run)s, %(step)s, %(paper)s, %(topic)s, %(failed)s, %(retried)s)
ON CONFLICT (run_id, step, paper_id, topic)
DO UPDATE SET failed = EXCLUDED.failed, retried = judged.retried OR EXCLUDED.retried
"""

_INCREMENT = """
UPDATE work_items
SET progress = progress || jsonb_build_object(
        %(key)s::text, coalesce((progress ->> %(key)s)::bigint, 0) + 1),
    progress_at = clock_timestamp()
WHERE id = %(item)s
RETURNING id
"""

_RUN_INCREMENT = """
UPDATE runs
SET counts = counts || jsonb_build_object(
        %(key)s::text, coalesce((counts ->> %(key)s)::bigint, 0) + 1)
WHERE id = %(run)s AND EXISTS (SELECT 1 FROM progressed)
"""

_JUDGED_PROGRESS = f"WITH judgment AS ({_JUDGMENT}), progressed AS ({_INCREMENT}) {_RUN_INCREMENT}"
_PROGRESS = f"WITH progressed AS ({_INCREMENT}) {_RUN_INCREMENT}"


async def progress(unit: WriteUnit) -> None:
    """Advance the current item's progress under its lease fence."""
    if work := current_work():
        await unit.execute(
            "UPDATE work_items SET progress_at = clock_timestamp() WHERE id = %s", (work.item.id,)
        )


def record_progress(unit: WriteUnit) -> None:
    """Coalesce several independent results in the same write unit."""
    if work := current_work():
        unit.at_commit(("work progress", work.item.id), lambda: progress(unit))


def _increment(
    unit: WriteUnit,
    item_id: int,
    run_id: int,
    counter: str,
    query: LiteralString,
    **facts: str | bool,
) -> None:
    async def write() -> None:
        await unit.execute(query, {"item": item_id, "run": run_id, "key": counter, **facts})

    unit.at_commit(("night progress", item_id), write)


def digest(unit: WriteUnit, item_id: int, run_id: int, state: str, error: str | None) -> None:
    """Count a recorded digest outcome with its publication or failure."""
    _increment(unit, item_id, run_id, f"digests_{state}", _PROGRESS)
    if state == "failed" and (active := current_work()) and active.item.id == item_id:
        # A step can publish several digests. The count describes attempts, not open failures.
        unit.at_commit(
            ("digest failure", item_id),
            lambda: work.service_result(
                unit,
                "nightly:digests",
                active.item.key,
                error or "Digest publication failed",
                attempt_only=True,
            ),
        )


async def judged(
    unit: WriteUnit,
    item_id: int,
    run_id: int,
    step: str,
    paper_id: str,
    counter: str | None,
    *,
    failed: bool,
    topic: str = "",
    retried: bool = False,
) -> None:
    """Record judging evidence and count a newly stored result (`counter`).

    The judgment keeps the latest outcome per paper/topic for the withholding decision.
    Progress counts writes, including a real failure followed by a success on a retry.
    The SQL replaces the judgment roundtrip and runs after paper settling, so the two shared
    rows stay locked only for the commit. The run already has the count if an older image
    takes over and closes it.
    """
    if counter is None:
        await runs.judged(unit, run_id, step, paper_id, failed=failed, topic=topic, retried=retried)
        return

    _increment(
        unit, item_id, run_id, counter, _JUDGED_PROGRESS,
        step=step, paper=paper_id, failed=failed, topic=topic, retried=retried,
    )  # fmt: skip


def harvested_page(
    unit: WriteUnit,
    item_id: int,
    run_id: int,
    *,
    paper_ids: list[str],
    inserted: int,
    updated: int,
    rewritten: int,
) -> None:
    """Count a page of nightly intake in the transaction that stores it.

    Keep the distinct fetched IDs across attempts until the step ends, and add the inserts,
    updates and rewrites as they commit. A prior writer may have raised the run's fetched
    count without recording IDs, so keep that count as a floor.
    """

    async def write() -> None:
        await unit.execute(
            """
            WITH progressed AS (
                UPDATE work_items w
                SET (harvested, progress) = (
                        SELECT ids, w.progress || jsonb_build_object(
                            'fetched', cardinality(ids),
                            'inserted', coalesce((w.progress->>'inserted')::bigint, 0)
                                + %(inserted)s,
                            'updated', coalesce((w.progress->>'updated')::bigint, 0)
                                + %(updated)s,
                            'rewritten', coalesce((w.progress->>'rewritten')::bigint, 0)
                                + %(rewritten)s)
                        FROM (SELECT ARRAY(
                            SELECT unnest(w.harvested) UNION SELECT unnest(%(ids)s::text[])
                        ) AS ids) AS tally
                    ),
                    progress_at = clock_timestamp()
                WHERE w.id = %(item)s AND (
                    NOT coalesce(w.harvested @> %(ids)s::text[], false)
                    OR %(inserted)s > 0 OR %(updated)s > 0
                )
                RETURNING cardinality(harvested) AS fetched
            )
            UPDATE runs r
            SET fetched = greatest(r.fetched, progressed.fetched),
                inserted = coalesce(inserted, 0) + %(inserted)s,
                updated = coalesce(updated, 0) + %(updated)s,
                counts = counts || jsonb_build_object(
                    'rewritten', coalesce((counts->>'rewritten')::bigint, 0) + %(rewritten)s)
            FROM progressed
            WHERE r.id = %(run)s
            """,
            {
                "item": item_id,
                "run": run_id,
                "ids": paper_ids,
                "inserted": inserted,
                "updated": updated,
                "rewritten": rewritten,
            },  # fmt: skip
        )

    unit.at_commit(("night intake", item_id), write)


async def reconcile_legacy(unit: WriteUnit, parent_id: int, run_id: int) -> None:
    """Recover the minimum successes that judgments prove for steps written by P1.

    P1 may already have counted some of those results on a normal completion or a clean
    interruption. Raise the total to the proven minimum after folding in child results.
    A failure judgment can have been recorded by another job and can replace an earlier
    judgment, so it cannot recover a count of the step's older failure writes.
    """
    await unit.execute(
        """
        WITH legacy AS (
            SELECT DISTINCT s.step, s.counter
            FROM work_items w
            JOIN (VALUES ('classify', 'classified'), ('analyse', 'analysed'), ('grade', 'graded'))
                AS s(step, counter) ON w.kind = 'nightly:' || s.step
            WHERE w.parent_id = %(parent)s AND w.attempts > w.recorded_attempts
        ), proven AS (
            SELECT l.counter, count(*) AS n
            FROM legacy l JOIN judged j ON j.run_id = %(run)s AND j.step = l.step
            WHERE NOT j.failed
            GROUP BY l.counter
        )
        UPDATE runs r
        SET counts = r.counts || (
            SELECT jsonb_object_agg(p.counter, greatest(p.n, (r.counts ->> p.counter)::bigint))
            FROM proven p
        )
        WHERE r.id = %(run)s AND EXISTS (SELECT 1 FROM proven)
        """,
        {"parent": parent_id, "run": run_id},
    )
