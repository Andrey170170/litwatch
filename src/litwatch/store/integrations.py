"""The state the built-in integrations keep of their own: Zotero items, stored PDFs, deep cards
(Deep reads among them, with their figures)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from psycopg.types.json import Jsonb

from litwatch.core.deepread import Figure
from litwatch.core.privacy import deep_failure, diagnostic, fields, note_links
from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store.text import stored, stored_json

# -- zotero ----------------------------------------------------------------------------------------


async def zotero_item(unit: ReadUnit, paper_id: str) -> str | None:
    row = await (
        await unit.execute("SELECT item_key FROM zotero_items WHERE paper_id = %s", (paper_id,))
    ).fetchone()
    return row["item_key"] if row else None


async def set_zotero_item(unit: WriteUnit, paper_id: str, key: str | None) -> None:
    if key is None:
        await unit.execute("DELETE FROM zotero_items WHERE paper_id = %s", (paper_id,))
        return
    await unit.execute(
        "INSERT INTO zotero_items (paper_id, item_key) VALUES (%s, %s) ON CONFLICT (paper_id) "
        "DO UPDATE SET item_key = EXCLUDED.item_key, updated_at = now()",
        (paper_id, key),
    )


# -- webdav ----------------------------------------------------------------------------------------


async def webdav_file(unit: ReadUnit, paper_id: str) -> dict[str, Any] | None:
    """The paper's PDF attachment, the Zotero item it hangs on, and its state: `pending` until
    litwatch's upload is known to be complete, `stored` after, `owner` for one litwatch leaves
    alone."""
    return await (
        await unit.execute(
            "SELECT item_key, attachment_key, state FROM webdav_files WHERE paper_id = %s",
            (paper_id,),
        )
    ).fetchone()


async def set_webdav_file(unit: WriteUnit, paper_id: str, item: str, key: str, state: str) -> None:
    await unit.execute(
        "INSERT INTO webdav_files (paper_id, item_key, attachment_key, state) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (paper_id) DO UPDATE SET "
        "item_key = EXCLUDED.item_key, attachment_key = EXCLUDED.attachment_key, "
        "state = EXCLUDED.state, updated_at = now()",
        (paper_id, item, key, state),
    )


# -- deep cards ------------------------------------------------------------------------------------


def _diagnostics(value: Any) -> Jsonb | None:
    return Jsonb(stored_json(fields(value))) if value is not None else None


# Deep can quote a provider exception in an otherwise public process note. Retain only
# the review outcome and which draft it applies to. See migration 0065 for older reads.
_UNREVIEWED = "The read was not reviewed"
_REVISION = " It is a revision: the reviews on record are of the drafts before it."
_STOPPED = "The revision that should have followed was not made"


def _review_note(text: str) -> str:
    if text.startswith(_UNREVIEWED + ":"):
        return _UNREVIEWED + "." + (_REVISION if text.endswith(_REVISION) else "")
    if _STOPPED + ":" in text:
        return text.partition(_STOPPED + ":")[0] + _STOPPED + "."
    return text


def _trace(trace: list[Any] | None) -> list[Any] | None:
    if trace is None:
        return None
    return fields(
        [
            event | {"error": "Review failed"}
            if isinstance(event, dict) and event.get("type") == "review" and event.get("error")
            else event
            for event in trace
        ]
    )


def _notes(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A private link is optional. A redaction marker would make it an invalid URL."""
    safe = []
    for original in notes:
        note = original.copy()
        if note.get("source") == "service":
            note["note"] = diagnostic(_review_note(note["note"]))
        elif note.get("source") == "model":
            note["note"] = note_links(note["note"])
        if (url := note.get("url")) and diagnostic(url) != url:
            del note["url"]
        safe.append(note)
    return safe


def _card_content(content: dict[str, Any]) -> dict[str, Any]:
    if notes := content.get("process_notes"):
        return content | {"process_notes": _notes(notes)}
    return content


async def card(unit: ReadUnit, paper_id: str) -> dict[str, Any] | None:
    """The paper's deep card row: `card` is null while none has been written, `error` the last
    attempt's failure. A card says what it was written from: the paper revision, the arXiv
    version (null when unknown) and the text's source."""
    row = await (
        await unit.execute(
            "SELECT paper_id, card, model, stats, error, written_at, paper_revision AS revision, "
            "arxiv_version, text_source AS source FROM deep_cards WHERE paper_id = %s",
            (paper_id,),
        )
    ).fetchone()
    if row and row["card"]:
        row["card"] = _card_content(row["card"])
    return row


async def put_card(
    unit: WriteUnit,
    paper_id: str,
    card: dict[str, Any],
    model: str,
    stats: dict[str, Any],
    *,
    revision: int,
    version: int | None,
    source: str,
    pass_id: int | None,
    figures: Sequence[Figure] = (),
) -> None:
    """Store the card, a Deep read or a Deep card, replacing any earlier one ("Write again"),
    labelled with the text it was written from, and with it the paper's `figures`, which
    replace the earlier card's: both or neither. A card written again has its process notes
    unseen: the owner's Acknowledge was for the card it replaces."""
    await unit.execute(
        """
        INSERT INTO deep_cards (paper_id, card, model, stats, written_at, paper_revision,
                                arxiv_version, text_source, pass_id)
        VALUES (%s, %s, %s, %s, now(), %s, %s, %s, %s)
        ON CONFLICT (paper_id) DO UPDATE SET
            card = EXCLUDED.card, model = EXCLUDED.model, stats = EXCLUDED.stats,
            error = NULL, written_at = now(),
            paper_revision = EXCLUDED.paper_revision, arxiv_version = EXCLUDED.arxiv_version,
            text_source = EXCLUDED.text_source, pass_id = EXCLUDED.pass_id,
            notes_acknowledged_at = NULL
        """,
        (paper_id, Jsonb(stored_json(_card_content(card))), model, _diagnostics(stats),
         revision, version, source, pass_id),
    )  # fmt: skip
    await unit.execute("DELETE FROM deep_figures WHERE paper_id = %s", (paper_id,))
    for f in figures:
        await unit.execute(
            "INSERT INTO deep_figures (paper_id, name, mime, data) VALUES (%s, %s, %s, %s)",
            (paper_id, f.name, f.mime, f.data),
        )


async def figure(
    unit: ReadUnit, paper_id: str, name: str, written: datetime | None = None
) -> Figure | None:
    """One of the figures stored with the paper's Deep read, by the name the read cites. With
    `written`, only while the read stored is the one written then: a read written again has its
    own figures, and an old one's are gone."""
    row = await (
        await unit.execute(
            """
            SELECT f.name, f.mime, f.data
            FROM deep_figures f JOIN deep_cards c USING (paper_id)
            WHERE f.paper_id = %(p)s AND f.name = %(n)s
              AND (%(w)s::timestamptz IS NULL OR c.written_at = %(w)s)
            """,
            {"p": paper_id, "n": name, "w": written},
        )
    ).fetchone()
    return Figure(row["name"], row["mime"], bytes(row["data"])) if row else None


async def card_failed(
    unit: WriteUnit,
    paper_id: str,
    error: str,
    stats: dict[str, Any] | None = None,
) -> None:
    """Record why the paper's last attempt made no card. A card written earlier stays, and so
    do the last job's stats unless new ones are given."""
    await unit.execute(
        """
        INSERT INTO deep_cards (paper_id, stats, error)
        VALUES (%(p)s, coalesce(%(stats)s::jsonb, '{}'), %(error)s)
        ON CONFLICT (paper_id) DO UPDATE SET
            stats = coalesce(%(stats)s::jsonb, deep_cards.stats),
            error = EXCLUDED.error
        """,
        {
            "p": paper_id,
            "stats": _diagnostics(stats),
            "error": stored(error),
        },
    )


async def add_attempt(unit: WriteUnit, paper_id: str, pass_id: int, automatic: bool) -> int:
    """A submission that may reach the service, recorded before it is sent."""
    row = await (
        await unit.execute(
            "INSERT INTO deep_attempts (paper_id, pass_id, automatic) VALUES (%s, %s, %s) "
            "RETURNING id",
            (paper_id, pass_id, automatic),
        )
    ).fetchone()
    return row["id"]


async def job_started(unit: WriteUnit, attempt_id: int, job_id: str) -> None:
    """The service accepted the attempt's job, or was found to have it after its answer was
    lost: it is followed until it ends, across a failed poll or a worker's death, and never
    submitted again meanwhile."""
    await unit.execute("UPDATE deep_attempts SET job_id = %s WHERE id = %s", (job_id, attempt_id))


async def open_attempt(unit: ReadUnit, pass_id: int) -> dict[str, Any] | None:
    """The pass's attempt that has not ended: its job (null when the submission's answer never
    came) and when it was submitted."""
    return await (
        await unit.execute(
            "SELECT id, job_id, at FROM deep_attempts WHERE pass_id = %s AND ended_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (pass_id,),
        )
    ).fetchone()


async def attempt_ended(
    unit: WriteUnit,
    attempt_id: int,
    usage: dict[str, Any] | None,
    error: str | None,
    failure: Literal["paper", "service"] | None = None,
    trace: list[Any] | None = None,
    reviews: list[Any] | None = None,
) -> None:
    """The attempt's job ended, with a card or failed, and whose `failure` it was: its usage,
    or None when it is unknown (never zero for that), its trace, kept for good, or None when
    there is none (its job never ran, was lost or never ended), and its review rounds as the
    service returned them, or None when no review ran. What the service returned is stored as
    JSONB takes it (`stored_json`), so the failure it reports is recorded whatever it holds."""
    await unit.execute(
        "UPDATE deep_attempts SET ended_at = now(), usage = %(usage)s, error = %(error)s, "
        "failure = %(failure)s, trace = %(trace)s, reviews = %(reviews)s, "
        "service_failed_at = CASE "
        "WHEN %(failure)s = 'service' THEN now() ELSE service_failed_at END "
        "WHERE id = %(id)s AND ended_at IS NULL",
        {
            "usage": _diagnostics(usage),
            "error": error and stored(error),
            "failure": failure,
            "trace": Jsonb(stored_json(_trace(trace))) if trace is not None else None,
            "reviews": _diagnostics(reviews),
            "id": attempt_id,
        },
    )


async def service_failed(unit: WriteUnit, attempt_id: int, error: str) -> None:
    """The service failed the attempt, which goes on: its submission's answer never came, or
    following its job failed."""
    await unit.execute(
        "UPDATE deep_attempts SET error = %s, service_failed_at = now() "
        "WHERE id = %s AND ended_at IS NULL",
        (stored(error), attempt_id),
    )


async def paused_until(unit: ReadUnit, pause: timedelta) -> datetime | None:
    """When the Deep queue's pause ends: `pause` after the latest service failure, if that is
    still to come."""
    row = await (
        await unit.execute(
            "SELECT until FROM (SELECT max(service_failed_at) + %s AS until FROM deep_attempts) x "
            "WHERE until > now()",
            (pause,),
        )
    ).fetchone()
    return row["until"] if row else None


async def service_failure(unit: ReadUnit) -> dict[str, Any] | None:
    """The latest service failure of a Deep attempt, when no card was made after it: when, and
    its error while the attempt's error is the service's (null once the job it followed ended
    as the paper's failure)."""
    return await (
        await unit.execute(
            "SELECT service_failed_at AS at, "
            "CASE WHEN failure IS DISTINCT FROM 'paper' THEN error END AS error "
            "FROM deep_attempts "
            "WHERE service_failed_at > (SELECT coalesce(max(written_at), '-infinity') "
            "FROM deep_cards) ORDER BY service_failed_at DESC LIMIT 1"
        )
    ).fetchone()


async def usage_since(unit: ReadUnit, since: datetime) -> dict[str, Any]:
    """The ended attempts since then, their list cost where known, and how many have their
    usage unknown: the subscription estimate, a lower bound while any is unknown."""
    return await (
        await unit.execute(
            "SELECT count(*) AS attempts, "
            "coalesce(sum((usage->>'list_cost')::numeric), 0)::float AS list_cost, "
            "count(*) FILTER (WHERE usage IS NULL) AS unknown "
            "FROM deep_attempts WHERE ended_at IS NOT NULL AND at >= %s",
            (since,),
        )
    ).fetchone()


async def attempts(unit: ReadUnit, paper_id: str) -> list[dict[str, Any]]:
    """The paper's Deep attempts, oldest first, without their traces: when each was submitted
    and ended, its job, error, whose failure it was and usage, whether it kept a trace
    (`traced`), and whether it wrote the paper's card (`wrote_card`)."""
    attempts = await (
        await unit.execute(
            """
            SELECT a.id, a.at, a.ended_at, a.job_id, a.error, a.failure, a.usage, a.automatic,
                   a.trace IS NOT NULL AS traced,
                   coalesce(a.ended_at IS NOT NULL AND a.error IS NULL
                            AND a.pass_id = c.pass_id, false) AS wrote_card
            FROM deep_attempts a
            LEFT JOIN deep_cards c ON c.paper_id = a.paper_id AND c.card IS NOT NULL
            WHERE a.paper_id = %s ORDER BY a.id
            """,
            (paper_id,),
        )
    ).fetchall()
    # The CLI also reads pre-migration attempts. A finished job supplied its own error,
    # except when Litwatch rejected the returned document locally.
    for attempt in attempts:
        if (
            attempt["job_id"]
            and attempt["failure"]
            and attempt["usage"] is not None
            and (error := attempt["error"])
            and not error.startswith("the deep service returned a job litwatch cannot store:")
        ):
            attempt["error"] = deep_failure(error)
    return fields(attempts)


async def attempt_trace(unit: ReadUnit, attempt_id: int) -> list[Any] | None:
    """The attempt's trace; None when it kept none."""
    row = await (
        await unit.execute("SELECT trace FROM deep_attempts WHERE id = %s", (attempt_id,))
    ).fetchone()
    return _trace(row["trace"]) if row else None


async def attempt_reviews(unit: ReadUnit, attempt_id: int) -> list[Any] | None:
    """The attempt's review rounds, with private fields removed. None when no review ran."""
    row = await (
        await unit.execute("SELECT reviews FROM deep_attempts WHERE id = %s", (attempt_id,))
    ).fetchone()
    return fields(row["reviews"]) if row else None


async def process_notes(unit: ReadUnit, since: datetime | None = None) -> list[dict[str, Any]]:
    """The cards with process notes, newest first, written since `since` if given: the paper,
    its title, when the card was written and its notes."""
    rows = await (
        await unit.execute(
            """
            SELECT c.paper_id, p.title, c.written_at, c.card->'process_notes' AS notes
            FROM deep_cards c JOIN papers p ON p.id = c.paper_id
            WHERE jsonb_typeof(c.card->'process_notes') = 'array'
              AND jsonb_array_length(c.card->'process_notes') > 0
              AND (%(since)s::timestamptz IS NULL OR c.written_at >= %(since)s)
            ORDER BY c.written_at DESC, c.paper_id
            """,
            {"since": since},
        )
    ).fetchall()
    return [row | {"notes": _notes(row["notes"])} for row in rows]


# A card with process notes, as Needs you's Deep notes list it: of `deep_cards c`, its paper (`p`)
# not dropped.
_NOTED = (
    "jsonb_typeof(c.card->'process_notes') = 'array' "
    "AND jsonb_array_length(c.card->'process_notes') > 0 AND NOT p.dropped"
)


# How long acknowledged Deep notes stay in Needs you's Acknowledged section: a note never
# recovers as a failure does, so without a limit the section would only grow.
NOTES_KEPT_DAYS = 14


async def deep_notes(unit: ReadUnit) -> list[dict[str, Any]]:
    """Needs you's Deep notes: each card with process notes, oldest first, with its paper's
    title, when it was written, which names the card, and when the owner acknowledged its
    notes; acknowledged ones only for `NOTES_KEPT_DAYS` after. They wait on nothing, and count
    in no run status."""
    rows = await (
        await unit.execute(
            "SELECT c.paper_id, p.title, c.written_at, c.card->'process_notes' AS notes, "
            "c.notes_acknowledged_at AS acknowledged_at "
            f"FROM deep_cards c JOIN papers p ON p.id = c.paper_id WHERE {_NOTED} "
            "AND (c.notes_acknowledged_at IS NULL "
            "OR c.notes_acknowledged_at > now() - make_interval(days => %s)) "
            "ORDER BY c.written_at, c.paper_id",
            (NOTES_KEPT_DAYS,),
        )
    ).fetchall()
    return [row | {"notes": _notes(row["notes"])} for row in rows]


async def acknowledge_notes(
    unit: WriteUnit, items: list[tuple[str, datetime]]
) -> list[dict[str, Any]]:
    """The owner's Acknowledge on the named cards' process notes, each by its paper and when the
    card was written: a card written again since is not the one the owner saw, and stays unseen.
    One marked already keeps its time. Returns those marked."""
    if not items:
        return []
    ids, written = map(list, zip(*items, strict=True))
    return await (
        await unit.execute(
            "UPDATE deep_cards c "
            "SET notes_acknowledged_at = coalesce(c.notes_acknowledged_at, now()) "
            "FROM papers p, unnest(%(ids)s::text[], %(written)s::timestamptz[]) AS x (id, at) "
            f"WHERE c.paper_id = x.id AND c.written_at = x.at AND p.id = c.paper_id AND {_NOTED} "
            "RETURNING c.paper_id, c.written_at",
            {"ids": ids, "written": written},
        )
    ).fetchall()
