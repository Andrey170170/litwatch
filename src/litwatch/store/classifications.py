"""What classification recorded: one row per classification, and the direct memberships."""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from litwatch.core import Paper
from litwatch.core.classification import Membership, Source
from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store.papers import COLUMNS, row_to_paper

# The sources a classification writes, and replaces on the next one; the others are the owner's.
MACHINE = [Source.CLASSIFIER.value, Source.UNCERTAIN.value, Source.KEYWORD.value]


async def due(
    unit: ReadUnit,
    runs: int,
    limit: int | None = None,
    ids: list[str] | None = None,
) -> list[tuple[Paper, int]]:
    """Papers with no classification of their current text, oldest first, among `ids` when
    given, each with its failed runs in a row, which its failure is recorded against
    (`classification.record`). One that failed is tried again after the new ones, so it never
    takes a new paper's place under `limit`, and after `runs` failed runs it is not tried at
    all: it waits for the owner. A dismissed paper is never classified."""
    rows = await (
        await unit.execute(
            f"""
            SELECT {COLUMNS}, coalesce(f.failed_runs, 0) AS failed_runs FROM papers p
            LEFT JOIN step_failures f ON f.paper_id = p.id AND f.step = 'classification'
                 AND f.paper_revision = p.revision
            WHERE NOT p.dropped AND coalesce(f.failed_runs, 0) < %s
              AND (%s::text[] IS NULL OR p.id = ANY(%s))
              AND NOT EXISTS (SELECT 1 FROM classifications c
                              WHERE c.paper_id = p.id AND c.paper_revision = p.revision)
            ORDER BY f.paper_id IS NOT NULL, coalesce(f.failed_runs, 0), p.fetched_at, p.id
            LIMIT %s
            """,
            (runs, ids, ids, limit),
        )
    ).fetchall()
    return [(row_to_paper(r), r["failed_runs"]) for r in rows]


async def add(
    unit: WriteUnit,
    paper: Paper,
    taxonomy_revision: str,
    primary: str,
    response: dict[str, Any] | None,
    model: str,
    rules: str | None = None,
) -> int:
    """Record a classification; `rules`, those its memberships are derived under
    (`core.classification.rules_version`), none for one by hand."""
    row = await (
        await unit.execute(
            "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
            "primary_class, response, model, rules) VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "RETURNING id",
            (
                paper.id,
                paper.revision,
                taxonomy_revision,
                primary,
                Jsonb(response) if response is not None else None,
                model,
                rules,
            ),
        )
    ).fetchone()
    return row["id"]


async def derived(unit: WriteUnit, classification_id: int, rules: str) -> None:
    """The classification's memberships derived again under `rules`, no new call."""
    await unit.execute(
        "UPDATE classifications SET rules = %s WHERE id = %s", (rules, classification_id)
    )


async def _put(unit: WriteUnit, paper: Paper, m: Membership, class_version: str) -> None:
    await unit.execute(
        """
        INSERT INTO memberships (paper_id, class, source, member, probability, class_version,
                                 paper_revision)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (paper_id, class, source) DO UPDATE SET
            member = EXCLUDED.member, probability = EXCLUDED.probability,
            class_version = EXCLUDED.class_version, paper_revision = EXCLUDED.paper_revision,
            recorded_at = now()
        """,
        (paper.id, m.slug, m.source.value, m.member, m.probability, class_version, paper.revision),
    )


async def replace(
    unit: WriteUnit,
    paper: Paper,
    found: list[Membership],
    versions: dict[str, str],
    sources: list[str] = MACHINE,
) -> None:
    """Make `found` the paper's classifier, uncertain and keyword memberships, or those of
    `sources` alone. The owner's rows stay. `versions` maps each class to the version the
    memberships were made under."""
    await unit.execute(
        "DELETE FROM memberships WHERE paper_id = %s AND source = ANY(%s)", (paper.id, sources)
    )
    for m in found:
        await _put(unit, paper, m, versions[m.slug])


async def put_owner(
    unit: WriteUnit,
    paper: Paper,
    slug: str,
    member: bool,
    class_version: str,
    *,
    source: Source = Source.OWNER,
) -> None:
    """The owner's class label: in the class or out of it, whatever the other sources say; or,
    with source `miss`, the class of a topic the owner reported the paper missed for."""
    m = Membership(slug=slug, source=source, member=member)
    await _put(unit, paper, m, class_version)


async def memberships(unit: ReadUnit, paper_id: str) -> list[Membership]:
    """Every direct membership row of the paper, whatever its source; `core.classification.
    standing` says which stand."""
    rows = await (
        await unit.execute(
            "SELECT class, source, member, probability FROM memberships WHERE paper_id = %s "
            "ORDER BY class, source",
            (paper_id,),
        )
    ).fetchall()
    return [
        Membership(
            slug=r["class"], source=r["source"], member=r["member"], probability=r["probability"]
        )
        for r in rows
    ]


async def current(unit: ReadUnit, paper_id: str) -> dict[str, Any] | None:
    """The newest classification of the paper's current text, or None."""
    return await (
        await unit.execute(
            "SELECT c.* FROM classifications c JOIN papers p ON p.id = c.paper_id "
            "AND p.revision = c.paper_revision WHERE c.paper_id = %s ORDER BY c.id DESC LIMIT 1",
            (paper_id,),
        )
    ).fetchone()


async def recorded(
    unit: ReadUnit, paper_id: str, revision: int, taxonomy_revision: str | None = None
) -> bool:
    """Whether the paper's text at `revision` has a classification; with `taxonomy_revision` (a
    class re-run's), whether its newest is under that tree: one under it before and another
    since (A, then B, then A again) is classified again. A step's write that finds one, under
    the paper's lock, records nothing (another job's step recorded first)."""
    row = await (
        await unit.execute(
            "SELECT taxonomy_revision FROM classifications WHERE paper_id = %s "
            "AND paper_revision = %s ORDER BY id DESC LIMIT 1",
            (paper_id, revision),
        )
    ).fetchone()
    if row is None:
        return False
    return taxonomy_revision is None or row["taxonomy_revision"] == taxonomy_revision


async def newest(unit: ReadUnit, paper_ids: list[str]) -> dict[str, dict[str, Any] | None]:
    """The newest classification of each paper's current text (its `id`, `taxonomy_revision`,
    `rules`, `primary_class`, `response` and `model`), or None, for those of `paper_ids` not
    dropped, in id order: what a class re-run reads of what it still owes
    (`jobs.steps.owed`)."""
    rows = await (
        await unit.execute(
            "SELECT p.id AS paper_id, c.id, c.taxonomy_revision, c.rules, c.primary_class, "
            "c.response, c.model FROM papers p LEFT JOIN LATERAL (SELECT * FROM classifications c "
            "WHERE c.paper_id = p.id AND c.paper_revision = p.revision ORDER BY c.id DESC LIMIT 1) "
            "c ON true WHERE p.id = ANY(%s) AND NOT p.dropped ORDER BY p.id",
            (paper_ids,),
        )
    ).fetchall()
    return {r["paper_id"]: (None if r["id"] is None else r) for r in rows}


async def unclassified(unit: ReadUnit, paper_ids: list[str]) -> list[str]:
    """The papers of `paper_ids`, not dropped, whose current text has no classification yet:
    while a nightly is under way, its classify step is still to place them (`jobs.steps.grade`,
    which a re-run's grading of them waits on)."""
    rows = await (
        await unit.execute(
            "SELECT p.id FROM papers p WHERE p.id = ANY(%s) AND NOT p.dropped AND NOT EXISTS "
            "(SELECT 1 FROM classifications c WHERE c.paper_id = p.id "
            "AND c.paper_revision = p.revision) ORDER BY p.id",
            (paper_ids,),
        )
    ).fetchall()
    return [r["id"] for r in rows]
