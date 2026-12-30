"""Run records: one row per execution of a job, with its window, counts, cost and error."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from litwatch.core import privacy
from litwatch.core.work import Harvest
from litwatch.gates.context import current_work
from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store.failures import ACTIONABLE
from litwatch.store.text import stored, stored_json

_JSON = {"counts", "intake"}
_FIELDS = {"fetched", "inserted", "updated", "cost", "error", *_JSON}


# Whether run `r` is alive: the claim of the work item it runs in (`runs.lease_token`, the one
# it was opened under, or its job's latest chunk's) is still held, unexpired. A process that
# dies without closing its run (killed, out of memory) stops renewing the lease, so its run is
# over once that lapses: open, not alive; and the item taken again is a new claim, with a token
# of its own, which revives no run of the one before. A run a parent owns (opened in one of its
# turns, `work_id`) is alive while the parent has not ended instead, between its turns too,
# when no lease is held, and after a restart, which only delays its next turn; only the run the
# parent owns now (`run_id`), not one an earlier image's item opened before it became a parent.
ALIVE = (
    "(EXISTS (SELECT 1 FROM work_items w WHERE w.lease_token = r.lease_token "
    "AND w.state = 'running' AND w.lease_until > now()) "
    "OR EXISTS (SELECT 1 FROM work_items p WHERE p.id = r.work_id AND p.run_id = r.id "
    "AND p.turns AND p.state <> 'ended'))"
)


async def start(
    unit: WriteUnit,
    kind: str,
    window_from: datetime | None = None,
    window_to: datetime | None = None,
    job_id: int | None = None,
) -> int:
    """Open a run, alive by the claim of the work item it runs in (its `lease_token`, `ALIVE`),
    or, opened in a parent's turn, while the parent has not ended.
    It names the work item it was opened in (`work_id`, docs/specs/architecture/a2-work-gate.md,
    "Work records"), which keeps which item ran it when that item later runs another (taken
    back, it opens a run of its own); a run of kind `job` names its job too, and each chunk item
    that works it names the run and moves its claim to that chunk's (`store.jobs.link`)."""
    work = current_work()
    work_id = work.item.id if work is not None else None
    token = work.item.lease_token if work is not None else None
    row = await (
        await unit.execute(
            "INSERT INTO runs (kind, window_from, window_to, job_id, work_id, lease_token) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (kind, window_from, window_to, job_id, work_id, token),
        )
    ).fetchone()
    return row["id"]


async def latest(unit: ReadUnit, kind: str) -> dict[str, Any] | None:
    """The newest run of `kind`, with `alive`."""
    return await (
        await unit.execute(
            f"SELECT r.*, {ALIVE} AS alive FROM runs r WHERE kind = %s ORDER BY id DESC LIMIT 1",
            (kind,),
        )
    ).fetchone()


async def recent_intakes(unit: ReadUnit, since: datetime) -> list[Harvest]:
    """The last two `litwatch intake` harvests since the pause began, newest first.

    Harvests hold `nightly` exclusively, so only the newest can be running.
    Keep the preceding outcome visible until its replacement finishes.

    Catalog-only and archive reads share its run kind, even when they fail before
    recording intake details. The work item identifies the command in all those states.
    """
    rows = await (
        await unit.execute(
            f"SELECT r.id AS run_id, r.started_at, r.finished_at, {ALIVE} AS alive, r.error, "
            "r.intake->>'status' AS coverage FROM runs r JOIN work_items w ON w.id = r.work_id "
            "WHERE r.kind = 'intake' AND w.kind = 'command:intake' AND r.started_at >= %s "
            "ORDER BY r.id DESC LIMIT 2",
            (since,),
        )
    ).fetchall()
    return [Harvest(**row) for row in rows]


async def latest_finished(unit: ReadUnit, kind: str) -> dict[str, Any] | None:
    """The newest run of `kind` that finished, with an error or not. One whose process died has
    no known end, nor its counts."""
    return await (
        await unit.execute(
            "SELECT * FROM runs WHERE kind = %s AND finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (kind,),
        )
    ).fetchone()


async def last_success(unit: ReadUnit, kind: str) -> dict[str, Any] | None:
    """The newest run of `kind` that finished without an error."""
    return await (
        await unit.execute(
            "SELECT * FROM runs WHERE kind = %s AND finished_at IS NOT NULL AND error IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (kind,),
        )
    ).fetchone()


# Whether run `r` served the fires of its kind it started after: one this image ran (in a work
# item, `work_id`) once it closed without an error; one of the image before the Work gate (no
# item) by starting, as that image counted it.
_SERVES = "(r.work_id IS NULL OR (r.finished_at IS NOT NULL AND r.error IS NULL))"


async def last_served(unit: ReadUnit, kind: str) -> datetime | None:
    """When the newest run of `kind` that serves a fire started (`_SERVES`): a fire since is
    due. A run of this image still open serves none yet: its fire is submitted, and its item
    finds out under what its kind holds whether that run served it (`served`)."""
    row = await (
        await unit.execute(
            f"SELECT max(r.started_at) AS at FROM runs r WHERE r.kind = %s AND {_SERVES}",
            (kind,),
        )
    ).fetchone()
    return row["at"]


async def served(unit: ReadUnit, kind: str, fired: datetime) -> bool:
    """Whether a run of `kind` served the fire at `fired`: one started at or after it that serves
    (`_SERVES`): closed without an error (by hand, or the fire's own earlier attempt, its item's
    end lost after it), or the image before's. One cut off (the database lost, its close failed,
    its process or the service stopping) served nothing. Read where no other run of `kind` can
    be under way (under what the kind holds), so a run not closed is a dead one."""
    row = await (
        await unit.execute(
            "SELECT EXISTS (SELECT 1 FROM runs r WHERE r.kind = %s AND r.started_at >= %s "
            f"AND {_SERVES}) AS served",
            (kind, fired),
        )
    ).fetchone()
    assert row is not None  # a SELECT of a value has its row
    return row["served"]


async def last_harvest_end(unit: ReadUnit, before: int) -> datetime | None:
    """The end of the window of the newest run before run `before` that harvested arXiv in
    full: it finished without an error, fetched papers, and its intake was complete. A read
    from the archive covers new papers only, not every change, so it is no harvest."""
    row = await (
        await unit.execute(
            "SELECT window_to FROM runs WHERE id<%s AND finished_at IS NOT NULL "
            "AND window_to IS NOT NULL AND error IS NULL AND fetched>0 AND (intake IS NULL OR "
            "(intake->>'status'='complete' AND intake->>'source' IS DISTINCT FROM 'archive')) "
            "ORDER BY id DESC LIMIT 1",
            (before,),
        )
    ).fetchone()
    return row["window_to"] if row else None


async def update(unit: WriteUnit, run_id: int, **fields: Any) -> None:
    """Set any of fetched, inserted, updated, cost, error, counts, intake on a run that is
    still going."""
    await _set(unit, run_id, [], fields)


async def harvested(
    unit: WriteUnit, run_id: int, *, fetched: int, inserted: int, updated: int, intake: Any
) -> None:
    """Record a harvest on the run (the nightly's intake step): the papers it inserted and
    updated added to what an earlier try of the step recorded, which stored its papers, so a
    try again that finds them stored counts none and zeroes nothing; what it fetched, the larger
    of the tries' (each fetches the window again); its details, the latest."""
    await unit.execute(
        "UPDATE runs SET fetched = greatest(coalesce(fetched, 0), %s), "
        "inserted = coalesce(inserted, 0) + %s, updated = coalesce(updated, 0) + %s, "
        "intake = %s WHERE id = %s",
        (
            fetched,
            inserted,
            updated,
            None if intake is None else Jsonb(stored_json(privacy.fields(intake))),
            run_id,
        ),
    )


async def finish(unit: WriteUnit, run_id: int, **fields: Any) -> None:
    """Close the run, setting any of the fields `update` takes. Its end is the clock's as this
    is written, after the locks its unit waited for: a nightly's, compared with when a job was
    put on tonight's run under the same lock (`store.jobs.release`), says which went first."""
    await _set(unit, run_id, [sql.SQL("finished_at = clock_timestamp()")], fields)


async def judged(
    unit: WriteUnit,
    run_id: int,
    step: str,
    paper_id: str,
    *,
    failed: bool,
    topic: str = "",
    retried: bool = False,
) -> None:
    """Record that the run's judging `step` took on the paper (for grading, on `topic`), and
    whether it `failed` there, in the unit that records its result (D8): a try again of the step
    replaces it, so each paper counts once, as its latest try ended; `retried` when an earlier
    night's failure stood as the night took it on (`store.failures.before_run`), kept across
    the night's tries."""
    await unit.execute(
        "INSERT INTO judged (run_id, step, paper_id, topic, failed, retried) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (run_id, step, paper_id, topic) "
        "DO UPDATE SET failed = EXCLUDED.failed, retried = judged.retried OR EXCLUDED.retried",
        (run_id, step, paper_id, topic, failed, retried),
    )


async def judged_shares(unit: ReadUnit, run_id: int) -> dict[str, tuple[int, int]]:
    """For each judging step of the run, the papers it first took on that night and those it
    failed on, each once: a paper graded on several topics failed when any of its gradings did;
    one an earlier night's failure stood on (`retried`, a stuck paper tried again) counts
    neither way (`judged`)."""
    rows = await (
        await unit.execute(
            "SELECT step, count(*) AS taken, count(*) FILTER (WHERE failed) AS failed FROM ("
            "SELECT step, paper_id, bool_or(failed) AS failed FROM judged WHERE run_id = %s "
            "GROUP BY step, paper_id HAVING NOT bool_or(retried)) papers GROUP BY step",
            (run_id,),
        )
    ).fetchall()
    return {r["step"]: (r["taken"], r["failed"]) for r in rows}


async def judging_failed(unit: ReadUnit, run_id: int, stopped_after: int) -> int:
    """The papers the run's judging failed on (`judged`), each once, while one of those
    failures still stands to be tried again: on the paper's current text, short of
    `stopped_after` runs, and actionable (`store.failures.ACTIONABLE`). One stopped since is the
    owner's on Needs you, acknowledged or not, and one graded since (Grade it now) is gone."""
    row = await (
        await unit.execute(
            "SELECT count(DISTINCT j.paper_id) AS n FROM judged j WHERE j.run_id = %s "
            "AND j.failed AND EXISTS (SELECT 1 FROM step_failures f "
            "JOIN papers p ON p.id = f.paper_id WHERE f.paper_id = j.paper_id "
            "AND f.step = CASE j.step WHEN 'classify' THEN 'classification' "
            "WHEN 'analyse' THEN 'analysis' ELSE 'grading' END AND f.topic = j.topic "
            f"AND f.failed_runs < %s AND {ACTIONABLE})",
            (run_id, stopped_after),
        )
    ).fetchone()
    assert row is not None  # an aggregate has its row
    return row["n"]


async def add_counts(unit: WriteUnit, run_id: int, counts: dict[str, int]) -> None:
    """Add `counts` to the run's, key by key: a nightly's, by what its steps and its parent's
    turns counted (`jobs.nightly`, `store.fulltext.night_swept`)."""
    await unit.execute(
        "UPDATE runs r SET counts = coalesce(r.counts, '{}') || coalesce((SELECT "
        "jsonb_object_agg(a.key, coalesce((r.counts ->> a.key)::bigint, 0) + a.value::bigint) "
        "FROM jsonb_each_text(%s) a), '{}') WHERE r.id = %s",
        (Jsonb(counts), run_id),
    )


async def _set(
    unit: WriteUnit, run_id: int, sets: list[sql.Composable], fields: dict[str, Any]
) -> None:
    if unknown := set(fields) - _FIELDS:
        raise ValueError(f"unknown run fields: {sorted(unknown)}")
    if not sets and not fields:
        return
    values = []
    for name, value in fields.items():
        sets.append(sql.SQL("{} = %s").format(sql.Identifier(name)))
        if name == "error" and value is not None:  # text from outside: an exception's message
            value = stored(value)
        elif name == "intake":
            value = privacy.fields(value)
        values.append(Jsonb(stored_json(value)) if name in _JSON and value is not None else value)
    await unit.execute(
        sql.SQL("UPDATE runs SET {} WHERE id = %s").format(sql.SQL(", ").join(sets)),
        (*values, run_id),
    )


async def get(unit: ReadUnit, run_id: int) -> dict[str, Any] | None:
    return await (await unit.execute("SELECT * FROM runs WHERE id = %s", (run_id,))).fetchone()


async def recent(unit: ReadUnit, limit: int = 20) -> list[dict[str, Any]]:
    return await (
        await unit.execute("SELECT * FROM runs ORDER BY id DESC LIMIT %s", (limit,))
    ).fetchall()
