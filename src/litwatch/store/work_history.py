"""Operational reads of the queue. No key, scope, token, message or result crosses this boundary."""

from typing import LiteralString

from litwatch.core.work import DECLARED, Attempt, History, Incident, reason_code
from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store import work

_COUNTS = {
    "fetched",
    "inserted",
    "updated",
    "rewritten",
    "classified",
    "classification_failed",
    "analysed",
    "analysis_failed",
    "graded",
    "grading_failed",
    "fulltext_reconciled",
    "fulltext_retried",
    "digests_written",
    "digests_nothing_new",
    "digests_failed",
}


def _kind(kind: str) -> str:
    return kind if any(c.kind == kind for c in DECLARED) else "unknown"


# The worker's own declared wait. A nightly's deadline alone says nothing about
# whether the step waits for a batch. Require an open send, and allow its drain
# (llm.batches.DRAIN). A Deep pass's lease includes its configured follow window
# and margin. A find follows for FIND_WAIT. The CLI and worker share the Deep hold.
_DEADLINE = """
CASE WHEN w.state = 'running' THEN CASE
    WHEN w.batch_until IS NOT NULL THEN w.batch_until
    WHEN w.kind IN ('nightly:classify','nightly:analyse','nightly:grade','nightly:digests')
        AND EXISTS (SELECT 1 FROM inference_calls c WHERE c.work_id = w.id
            AND c.batch_id IS NOT NULL AND c.responded_at IS NULL
            AND c.output IS NULL AND c.error IS NULL)
        AND pg_input_is_valid(w.scope #>> '{night,deadline}', 'timestamptz')
        THEN (w.scope #>> '{night,deadline}')::timestamptz
    WHEN w.kind = 'links' THEN w.started_at + interval '30 minutes'
    WHEN w.kind IN ('deep','command:deep') THEN (
        SELECT max(f.lease_until) FROM fulltext_passes f
        WHERE f.kind = 'deep' AND f.state = 'running'
            AND (w.kind = 'command:deep' OR f.id::text = w.key)
            AND EXISTS (SELECT 1 FROM deep_attempts d WHERE d.pass_id = f.id
                AND d.job_id IS NOT NULL AND d.ended_at IS NULL))
END END
"""


def _wait() -> LiteralString:
    return f"""
    CASE WHEN w.state = 'pending' THEN
        CASE WHEN w.not_before > now() THEN coalesce(w.wait_reason, 'schedule')
        ELSE {work.admission()} END
    END
    """


def _incidents() -> LiteralString:
    # Only open items old enough to warn. A full night may have over a thousand
    # concurrent passes, so keep the monitor off completed items and their history.
    return f"""
    WITH {work._WITH}, candidates AS MATERIALIZED (
        SELECT w.id, w.kind, w.state, w.failure_since, w.archive_since,
               CASE WHEN w.consecutive_failures >= 3 THEN 'failures'
                    WHEN w.consecutive_failures >= 2
                        AND w.archive_since <= now() - interval '30 minutes' THEN 'archive'
               END AS failure,
               CASE WHEN w.state = 'pending' AND {_wait()} IS NULL THEN
                   greatest(w.submitted_at, w.queued_at, w.not_before, freed.at) END AS eligible,
               CASE WHEN w.state = 'running' THEN
                   greatest(least(w.active_since, w.started_at), w.progress_at,
                       (SELECT r.at FROM work_results r WHERE r.work_id = w.id
                        ORDER BY id DESC LIMIT 1)) END AS active,
               {_DEADLINE} AS deadline
        FROM work_items w {work.RELEASED}
        WHERE (w.state = 'pending' OR w.state = 'running')
          AND (w.consecutive_failures >= 2
            OR (w.state = 'pending' AND greatest(w.submitted_at, w.queued_at, w.not_before)
                <= now() - interval '5 minutes')
            OR (w.state = 'running' AND greatest(least(w.active_since, w.started_at), w.progress_at)
                <= now() - interval '15 minutes'))
    ), warnings AS (
        SELECT id, kind, CASE
            WHEN failure IS NOT NULL THEN failure
            WHEN eligible <= now() - interval '5 minutes' THEN 'queued'
            WHEN active <= now() - interval '15 minutes'
                AND (deadline IS NULL OR now() >= deadline +
                    CASE WHEN kind = 'fulltext' OR starts_with(kind, 'nightly:')
                    THEN interval '30 minutes' ELSE interval '0' END)
                THEN 'stalled'
        END AS code, coalesce(CASE failure WHEN 'failures' THEN failure_since
            WHEN 'archive' THEN archive_since END, eligible, active) AS since
        FROM candidates
    )
    SELECT id, kind, code, extract(epoch FROM now() - since)::float AS age
    FROM warnings WHERE code IS NOT NULL ORDER BY id
    """


async def incidents(unit: ReadUnit) -> list[Incident]:
    """One warning per affected open item. A declared wait cannot hide a failure streak."""
    rows = await (await unit.execute(_incidents())).fetchall()
    return [Incident(r["id"], _kind(r["kind"]), r["code"], r["age"]) for r in rows]


_RETAINED = """
SELECT attempt, queued_at, due_at, eligible_at, admitted_after, started_at, batch_until,
       ended_at, outcome, reason, next_at
FROM work_attempts WHERE work_id = %s
AND (ended_at IS NULL OR ended_at > now() - interval '30 days')
ORDER BY attempt
"""


async def history(unit: ReadUnit, work_id: int) -> History | None:
    """Summary and unexpired attempts from one snapshot, including collection gaps."""
    row = await (
        await unit.execute(
            f"""
            WITH {work._WITH}
            SELECT w.id AS work_id, w.kind, w.parent_id, w.state, w.submitted_at,
                   coalesce(w.run_id, CASE WHEN starts_with(w.kind, 'nightly:') THEN
                       (SELECT p.run_id FROM work_items p WHERE p.id = w.parent_id) END) AS run_id,
                   w.not_before, w.started_at, w.ended_at, w.outcome, w.cost,
                   w.progress, w.progress_at, {_wait()} AS wait_reason, {_DEADLINE} AS deadline,
                   w.consecutive_failures, w.failure_since, w.recovered_at, w.attempts,
                   w.failures, w.interruptions, w.queue_seconds, w.running_seconds,
                   w.recorded_attempts
            FROM work_items w WHERE w.id = %s
            """,
            (work_id,),
        )
    ).fetchone()
    if row is None:
        return None
    rows = await (await unit.execute(_RETAINED, (work_id,))).fetchall()
    details = []
    for detail in rows:
        for key in ("reason", "admitted_after"):
            detail[key] = reason_code(detail[key])
        details.append(Attempt(**detail))
    row["kind"] = _kind(row["kind"])
    row["wait_reason"] = reason_code(row["wait_reason"])
    if row["deadline"] is not None:
        row["wait_reason"] = "provider"
    row["progress"] = {
        name: value
        for name, value in row["progress"].items()
        if name in _COUNTS and type(value) is int
    }
    recorded = row.pop("recorded_attempts")
    return History(
        **row,
        details=tuple(details),
        expired=recorded - len(details),
        missing=row["attempts"] - recorded,
    )


_EXPIRE = """
DELETE FROM work_attempts WHERE (work_id, attempt) IN (
    SELECT work_id, attempt FROM work_attempts
    WHERE summarized AND ended_at <= now() - interval '30 days'
    ORDER BY ended_at LIMIT %s FOR UPDATE SKIP LOCKED
)
"""


async def expire(unit: WriteUnit, limit: int = 500) -> int:
    """Remove at most one chunk. Summaries never depend on the rows removed."""
    return (await unit.execute(_EXPIRE, (limit,))).rowcount
