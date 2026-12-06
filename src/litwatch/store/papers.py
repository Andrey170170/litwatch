"""The collection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, LiteralString

from psycopg.types.json import Jsonb

from litwatch.core import Paper, events, rewritten, withdrawn_at
from litwatch.core.digests import announced, first_listing
from litwatch.core.links import Identity
from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store import outbox

# What `row_to_paper` reads; the stored body of every match would be megabytes nobody looks at.
COLUMNS = """
    p.id, p.title, p.abstract, p.authors, p.categories, p.primary_category, p.published,
    p.updated, p.url, p.version, p.revision, p.version_history, p.doi, p.journal_ref, p.license,
    p.comments
"""


@dataclass
class Upserted:
    inserted: int = 0
    # Stored papers whose row changed; one that resolved to what was stored is not counted.
    updated: int = 0
    # Ids whose title or abstract was rewritten: what was said about the old text is stale.
    rewritten: list[str] = field(default_factory=list)
    # Ids withdrawn, or brought back by a later version: dropped or not from now on.
    withdrawn: list[str] = field(default_factory=list)
    # Stored ids that are another paper for release links than they were (`core.links.Identity`):
    # a new arXiv version, or, of no known version, a new update.
    versioned: list[str] = field(default_factory=list)


def row_to_paper(row: dict[str, Any]) -> Paper:
    return Paper(
        id=row["id"],
        title=row["title"],
        abstract=row["abstract"],
        authors=list(row["authors"] or []),
        categories=list(row["categories"] or []),
        primary_category=row.get("primary_category"),
        published=_iso(row.get("published")),
        updated=_iso(row.get("updated")),
        url=row.get("url"),
        version=row.get("version"),
        revision=row["revision"],
        version_history=row.get("version_history") or [],
        doi=row.get("doi"),
        journal_ref=row.get("journal_ref"),
        license=row.get("license"),
        comments=row.get("comments"),
    )


def fingerprint(table: LiteralString) -> LiteralString:
    """SQL for a fingerprint of a row's title and abstract, blind to whitespace: what an owner's
    correction is keyed on (the text arXiv sent when it was made)."""
    return f"md5(regexp_replace({table}.title || ' ' || {table}.abstract, '\\s+', ' ', 'g'))"


# The source of papers intake read from the archive (`intake.archive`), beside "oai" and "atom".
ARCHIVE = "archive"
# Sources that give dates as days: a same-day `updated` keeps the stored time, an earlier day
# is stale metadata and changes nothing.
_BY_DAY = ("oai", ARCHIVE)

# The owner's correction stands: arXiv sent the very text it fixed.
_KEPT = f"papers.corrected_from = {fingerprint('EXCLUDED')}"

# What a replacement writes, column by column: the upsert's SET, and what it compares with the
# stored row, so a record that resolves to the stored values (most of each night's three-day
# overlap) leaves the row alone: no rewrite, no `updated` count, no event.
_REPLACED: dict[LiteralString, LiteralString] = {
    # Canonical metadata (Atom never updates) dates the first listing; a feed's date stands
    # only until it does. A day read from the version history is never replaced by a guessed
    # one, and corrects any day.
    "announced": """CASE WHEN EXCLUDED.announced_known OR NOT papers.announced_known
                         THEN coalesce(EXCLUDED.announced, papers.announced)
                         ELSE papers.announced END""",
    "announced_known": "EXCLUDED.announced_known OR papers.announced_known",
    # The owner's correction stands while arXiv sends the text it fixed.
    "title": f"CASE WHEN {_KEPT} THEN papers.title ELSE EXCLUDED.title END",
    "abstract": f"CASE WHEN {_KEPT} THEN papers.abstract ELSE EXCLUDED.abstract END",
    "corrected_at": f"CASE WHEN {_KEPT} THEN papers.corrected_at END",
    "corrected_from": f"CASE WHEN {_KEPT} THEN papers.corrected_from END",
    "authors": "EXCLUDED.authors",
    "categories": "EXCLUDED.categories",
    "primary_category": "coalesce(EXCLUDED.primary_category, papers.primary_category)",
    "published": "least(papers.published, EXCLUDED.published)",
    "updated": """CASE WHEN %(by_day)s AND papers.updated::date = EXCLUDED.updated::date
                       THEN papers.updated ELSE EXCLUDED.updated END""",
    "url": "EXCLUDED.url",
    "metadata_source": "EXCLUDED.metadata_source",
    "version": """CASE WHEN EXCLUDED.version IS NOT NULL THEN EXCLUDED.version
                       WHEN EXCLUDED.updated IS NOT NULL AND (papers.updated IS NULL
                            OR EXCLUDED.updated > papers.updated) THEN NULL
                       ELSE papers.version END""",
    "version_history": """CASE
                       WHEN EXCLUDED.version_history <> '[]'::jsonb THEN EXCLUDED.version_history
                       WHEN EXCLUDED.version IS NULL AND EXCLUDED.updated IS NOT NULL
                            AND (papers.updated IS NULL OR EXCLUDED.updated > papers.updated)
                            THEN '[]'::jsonb
                       ELSE papers.version_history END""",
    "doi": "coalesce(EXCLUDED.doi, papers.doi)",
    "journal_ref": "coalesce(EXCLUDED.journal_ref, papers.journal_ref)",
    "license": "coalesce(EXCLUDED.license, papers.license)",
    "comments": "coalesce(EXCLUDED.comments, papers.comments)",
    # Withdrawn as its version history says, kept while the history is not known, as the
    # history is.
    "withdrawn_at": """CASE WHEN EXCLUDED.version_history <> '[]'::jsonb
                            THEN EXCLUDED.withdrawn_at ELSE papers.withdrawn_at END""",
}
_SET = ",\n".join(f"{column} = {value}" for column, value in _REPLACED.items())
_CHANGED = (
    f"({', '.join(f'papers.{column}' for column in _REPLACED)})"
    f" IS DISTINCT FROM ({', '.join(_REPLACED.values())})"
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


async def upsert(
    unit: WriteUnit,
    papers: list[Paper],
    *,
    source: str = "arxiv",
    listed: Mapping[str, date] | None = None,
) -> Upserted:
    """Insert new papers and refresh metadata on replacements, emitting `paper.added` and
    `paper.revised` with the `source` in their payload. A replacement that would store what
    is already stored writes nothing and is not counted as updated.

    A revision counts as rewritten only when its title or abstract changed beyond a touch-up
    (`core.rewritten`); only then is the paper judged again. Atom metadata can insert a paper
    but never replace canonical metadata. The archive's metadata is canonical (it came from
    OAI) and, like OAI's, dated by day, but it replaces stored metadata only when it is known
    to be newer: a higher version, or the same version on a later day. Whatever the source, a
    record definitely older than the stored one (by its `updated`) replaces nothing when either
    version is unknown.

    A paper's listing day (`announced`) comes from its first version's submission time
    (`core.digests.announced`) in canonical metadata; until that arrives, from `listed`, the
    day a feed announced it as new or as a new submission's cross-listing (Atom carries no
    submission time). A day read from the version history (`announced_known`) is never
    replaced by one guessed from other metadata: the version list can fail to load, leaving
    `<created>`, which can be a later version's date, and the stored history is then cleared,
    so the column keeps what it knew.

    A paper is withdrawn (`withdrawn_at`) while its newest version is a withdrawal
    (`core.withdrawn_at`); a later real version brings it back.
    """
    result = Upserted()
    before = {
        r["id"]: r
        for r in await (
            await unit.execute(
                "SELECT id, title, abstract, version, updated, withdrawn_at FROM papers "
                "WHERE id = ANY(%s)",
                ([p.id for p in papers],),
            )
        ).fetchall()
    }
    async with unit.cursor() as cur:
        for p in papers:
            await cur.execute(
                f"""
                INSERT INTO papers (id, title, abstract, authors, categories, primary_category,
                                    published, updated, url, metadata_source,
                                    version, version_history,
                                    doi, journal_ref, license, comments, announced,
                                    announced_known, withdrawn_at)
                VALUES (%(id)s, %(title)s, %(abstract)s, %(authors)s, %(categories)s,
                        %(primary_category)s, %(published)s, %(updated)s, %(url)s, %(source)s,
                        %(version)s, %(version_history)s, %(doi)s, %(journal_ref)s, %(license)s,
                        %(comments)s, %(announced)s, %(known)s, %(withdrawn_at)s)
                ON CONFLICT (id) DO UPDATE SET {_SET}
                WHERE %(source)s <> 'atom'
                  -- A record that resolves to what is stored rewrites nothing.
                  AND {_CHANGED}
                  AND (papers.version IS NULL OR EXCLUDED.version IS NULL
                       OR EXCLUDED.version >= papers.version)
                  AND (NOT %(by_day)s OR papers.updated IS NULL
                       OR EXCLUDED.updated::date >= papers.updated::date)
                  -- Without two versions to compare, a record definitely older than the
                  -- stored one changes nothing, whatever its source: from an earlier day,
                  -- or an earlier time where both carry one.
                  AND ((papers.version IS NOT NULL AND EXCLUDED.version IS NOT NULL)
                       OR papers.updated IS NULL OR EXCLUDED.updated IS NULL
                       OR NOT (EXCLUDED.updated::date < papers.updated::date
                               OR (EXCLUDED.updated < papers.updated AND NOT %(by_day)s
                                   AND papers.metadata_source <> ALL(%(by_day_sources)s))))
                  -- The archive replaces only what it is known to be newer than.
                  AND (%(source)s <> 'archive' OR EXCLUDED.version > papers.version
                       OR (papers.version IS NULL AND EXCLUDED.version IS NOT NULL)
                       OR (EXCLUDED.version = papers.version
                           AND EXCLUDED.updated::date > papers.updated::date))
                RETURNING (xmax = 0) AS inserted, version, updated, title, abstract, withdrawn_at
                """,
                {
                    **p.model_dump(),
                    "authors": Jsonb(p.authors),
                    "version_history": Jsonb(p.version_history),
                    "announced": announced(p) or (listed or {}).get(p.id),
                    "known": first_listing(p) is not None,
                    "withdrawn_at": withdrawn_at(p),
                    "source": source,
                    "by_day": source in _BY_DAY,
                    "by_day_sources": list(_BY_DAY),
                },
            )
            row = await cur.fetchone()
            if row is None:
                continue
            if row["inserted"]:
                result.inserted += 1
                await outbox.emit(
                    unit, events.PAPER_ADDED, p.id, version=row["version"], source=source
                )
                continue
            result.updated += 1
            old = before[p.id]
            # Compared with what was stored, so a kept correction is no rewrite.
            stored = p.model_copy(update={"title": row["title"], "abstract": row["abstract"]})
            changed = rewritten(old["title"], old["abstract"], stored)
            if changed:
                # A new revision: what was judged of the old text stays as its history.
                result.rewritten.append(p.id)
                await cur.execute(
                    "UPDATE papers SET revision = revision + 1 WHERE id = %s", (p.id,)
                )
            if (row["withdrawn_at"] is None) != (old["withdrawn_at"] is None):
                result.withdrawn.append(p.id)
            was = Identity.at(old["version"], old["updated"])
            if not was.covers(Identity.at(row["version"], row["updated"])):
                result.versioned.append(p.id)
            if changed or row["version"] != old["version"]:
                await outbox.emit(
                    unit,
                    events.PAPER_REVISED,
                    p.id,
                    version=row["version"],
                    previous_version=old["version"],
                    rewritten=changed,
                    source=source,
                )
    return result


async def get(unit: ReadUnit, paper_id: str) -> Paper | None:
    row = await (
        await unit.execute(f"SELECT {COLUMNS} FROM papers p WHERE p.id = %s", (paper_id,))
    ).fetchone()
    return row_to_paper(row) if row else None


async def marks(unit: ReadUnit, ids: list[str]) -> dict[str, dict[str, Any]]:
    """The papers stored of `ids`, by id: each one's title, whether it is in the collection
    (classified), and its rarity there (null outside it)."""
    rows = await (
        await unit.execute(
            "SELECT p.id, p.title, r.level AS rarity, "
            "EXISTS (SELECT 1 FROM classifications c WHERE c.paper_id = p.id) AS in_collection "
            "FROM papers p LEFT JOIN rarities r ON r.paper_id = p.id WHERE p.id = ANY(%s)",
            (ids,),
        )
    ).fetchall()
    return {r["id"]: r for r in rows}


async def get_many(unit: ReadUnit, ids: list[str]) -> list[Paper]:
    """The stored papers among `ids`, in the order given."""
    rows = await (
        await unit.execute(f"SELECT {COLUMNS} FROM papers p WHERE p.id = ANY(%s)", (ids,))
    ).fetchall()
    by_id = {r["id"]: row_to_paper(r) for r in rows}
    return [by_id[i] for i in ids if i in by_id]


async def held(unit: ReadUnit, ids: list[str]) -> set[str]:
    """Those of `ids` the database holds."""
    rows = await (await unit.execute("SELECT id FROM papers WHERE id = ANY(%s)", (ids,))).fetchall()
    return {r["id"] for r in rows}


async def cited(unit: ReadUnit, ids: list[str]) -> list[dict[str, Any]]:
    """What a citation of each stored paper among `ids` needs, in the order given: its id,
    title, authors, publication date and primary category."""
    return await (
        await unit.execute(
            "SELECT id, title, authors, published, primary_category FROM papers "
            "WHERE id = ANY(%s) ORDER BY array_position(%s, id)",
            (ids, ids),
        )
    ).fetchall()


async def count(unit: ReadUnit) -> int:
    return (await (await unit.execute("SELECT count(*) AS n FROM papers")).fetchone())["n"]


async def revision(unit: ReadUnit, paper_id: str) -> int:
    row = await (
        await unit.execute("SELECT revision FROM papers WHERE id = %s", (paper_id,))
    ).fetchone()
    return row["revision"] if row else 1


async def revisions(unit: ReadUnit, ids: list[str]) -> dict[str, int]:
    """The revision of each of the papers `ids` stored."""
    rows = await (
        await unit.execute("SELECT id, revision FROM papers WHERE id = ANY(%s)", (ids,))
    ).fetchall()
    return {r["id"]: r["revision"] for r in rows}


async def still_current(unit: WriteUnit, paper: Paper) -> bool:
    """Whether a result about `paper` may still be recorded: the stored paper has the same text
    (revision) and has not been dropped (dismissed or withdrawn). Call it inside the recording
    transaction: the share lock waits for a correction, dismissal or intake in progress, which
    update the row."""
    row = await (
        await unit.execute(
            "SELECT revision, dropped FROM papers WHERE id = %s FOR SHARE", (paper.id,)
        )
    ).fetchone()
    return row is not None and not row["dropped"] and row["revision"] == paper.revision


async def lock(unit: WriteUnit, paper_id: str) -> Paper | None:
    """The paper as stored, its row locked to the end of the transaction: intake, a correction,
    a dismissal and every step's record wait until then. Call it inside a transaction."""
    row = await (
        await unit.execute(
            f"SELECT {COLUMNS} FROM papers p WHERE p.id = %s FOR UPDATE", (paper_id,)
        )
    ).fetchone()
    return row_to_paper(row) if row else None


async def dismiss(unit: WriteUnit, paper_id: str) -> bool:
    """Drop the paper from processing: never classified, analysed or graded again, even after a
    rewrite. It stays in the collection, and in the archive."""
    cur = await unit.execute(
        "UPDATE papers SET dismissed_at = now() WHERE id = %s AND dismissed_at IS NULL",
        (paper_id,),
    )
    return cur.rowcount == 1


async def dropped(unit: WriteUnit, paper_id: str) -> bool:
    """Whether litwatch no longer processes the paper: the owner dismissed it, or arXiv
    withdrew it (`papers.dropped`). Read with a share lock that waits for a dismissal or intake
    in progress, as `still_current`."""
    row = await (
        await unit.execute("SELECT dropped FROM papers WHERE id = %s FOR SHARE", (paper_id,))
    ).fetchone()
    return row is not None and row["dropped"]


async def withdrawal(unit: ReadUnit, paper_id: str) -> datetime | None:
    """When arXiv withdrew the paper, as stored (`withdrawn_at`): kept while metadata without
    a version history leaves `core.withdrawn_at` nothing to read. None while it is not."""
    row = await (
        await unit.execute("SELECT withdrawn_at FROM papers WHERE id = %s", (paper_id,))
    ).fetchone()
    return row["withdrawn_at"] if row else None


async def dismissed_at(unit: ReadUnit, paper_id: str) -> datetime | None:
    """When the owner dismissed the paper; None while it is not dismissed."""
    row = await (
        await unit.execute("SELECT dismissed_at FROM papers WHERE id = %s", (paper_id,))
    ).fetchone()
    return row["dismissed_at"] if row else None


async def correct(unit: WriteUnit, paper_id: str, title: str | None, abstract: str | None) -> bool:
    """The owner's fix of a title or abstract (a broken character, a garbled abstract). It
    counts as a rewrite: the revision goes up, so the paper is classified and analysed again
    with its failures forgotten, and `paper.revised` says so."""
    cur = await unit.execute(
        "UPDATE papers SET title = coalesce(%s, title), abstract = coalesce(%s, abstract), "
        "corrected_at = now(), revision = revision + 1, "
        f"corrected_from = coalesce(corrected_from, {fingerprint('papers')}) WHERE id = %s",
        (title, abstract, paper_id),
    )
    if cur.rowcount == 0:
        return False
    await outbox.emit(unit, events.PAPER_REVISED, paper_id, rewritten=True, corrected=True)
    return True
