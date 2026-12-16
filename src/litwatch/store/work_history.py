"""Operational reads of the queue. No key, scope, token or raw result crosses this boundary."""

from typing import LiteralString

from litwatch.core.privacy import diagnostic
from litwatch.core.work import DECLARED, Attempt, Incident, WorkHistory, reason_code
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
    "service_recoveries",
    "service_failures",
}


def progress(counts: dict[str, object]) -> dict[str, int]:
    return {name: value for name, value in counts.items() if name in _COUNTS and type(value) is int}


def kind(kind: str) -> str:
    return kind if any(c.kind == kind for c in DECLARED) else "unknown"


def wait_reason() -> LiteralString:
    return f"""
    CASE WHEN w.state = 'pending' THEN
        CASE WHEN w.not_before > now() AND w.attempt_outcome = 'retry' THEN w.wait_reason
        WHEN w.not_before > now() AND w.turns AND EXISTS (
                  SELECT FROM work_waits x WHERE x.parent_id=w.id AND x.released IS NULL)
             THEN 'children'
        WHEN w.not_before > now() AND w.turns AND w.scope ? 'wait_began'
             AND NOT w.scope ? 'waited' THEN 'text_passes'
        WHEN w.not_before > now() THEN coalesce(w.wait_reason, 'schedule')
        WHEN NOT EXISTS (SELECT FROM workers s WHERE w.kind = ANY(s.kinds)
              AND (NOT s.keys ? w.kind OR (s.keys->w.kind) ? w.key)) THEN 'unserved'
        ELSE {work.admission()} END
    END
    """


def _incidents() -> LiteralString:
    # Only open items old enough to warn. A full night may have over a thousand
    # concurrent passes, so keep the monitor off completed items and their history.
    return f"""
    WITH {work._WITH}, candidates AS MATERIALIZED (
        SELECT w.id, w.kind, w.state, w.failure_since, w.archive_since,
               work_failure(w,now()) AS failure,
               CASE WHEN w.state = 'pending' AND {wait_reason()} IS NULL THEN
                   greatest(w.submitted_at, w.queued_at, w.not_before, freed.at) END AS eligible,
               CASE WHEN work_stalled(w, now()) THEN
                   greatest(coalesce(w.active_since, w.started_at), w.progress_at) END AS stalled
        FROM work_items w {work.RELEASED}
        WHERE (w.state = 'pending' OR w.state = 'running')
          AND (w.consecutive_failures >= 2
            OR (w.state = 'pending' AND greatest(w.submitted_at, w.queued_at, w.not_before)
                <= now() - interval '5 minutes')
            OR (w.state = 'running'
                AND greatest(coalesce(w.active_since, w.started_at), w.progress_at)
                <= now() - interval '15 minutes'))
    ), warnings AS (
        SELECT id, kind, CASE
            WHEN failure IS NOT NULL THEN failure
            WHEN eligible <= now() - interval '5 minutes' THEN 'queued'
            WHEN stalled IS NOT NULL THEN 'stalled'
        END AS code, coalesce(CASE failure WHEN 'failures' THEN failure_since
            WHEN 'archive' THEN archive_since END, eligible, stalled) AS since
        FROM candidates
    )
    SELECT id, kind, code, extract(epoch FROM now() - since)::float AS age
    FROM warnings WHERE code IS NOT NULL ORDER BY id
    """


async def incidents(unit: ReadUnit) -> list[Incident]:
    """One warning per affected open item. A declared wait cannot hide a failure streak."""
    rows = await (await unit.execute(_incidents())).fetchall()
    return [Incident(r["id"], kind(r["kind"]), r["code"], r["age"]) for r in rows]


_RETAINED = """
SELECT attempt, queued_at, due_at, eligible_at, admitted_after, started_at, batch_until,
       provider_until, ended_at, outcome, reason, next_at, service_error
FROM work_attempts WHERE work_id = %s
AND (ended_at IS NULL OR ended_at > now() - interval '30 days')
AND attempt < %s
ORDER BY attempt DESC LIMIT %s
"""


async def history(
    unit: ReadUnit, work_id: int, *, before_attempt: int | None = None, limit: int = 100
) -> WorkHistory | None:
    """Summary and unexpired attempts from one snapshot, including collection gaps."""
    row = await (
        await unit.execute(
            f"""
            WITH {work._WITH}
            SELECT w.id AS work_id, w.kind, w.parent_id, w.state, w.submitted_at,
                   coalesce(w.run_id, CASE WHEN starts_with(w.kind, 'nightly:') THEN
                       (SELECT p.run_id FROM work_items p WHERE p.id = w.parent_id) END) AS run_id,
                   w.not_before, w.started_at, w.ended_at, w.outcome, w.cost,
                   w.progress, w.progress_at, {wait_reason()} AS wait_reason,
                   work_deadline(w) AS deadline,
                   w.consecutive_failures, w.failure_since, w.recovered_at, w.attempts,
                   w.failures, w.interruptions, w.service_error,
                   w.queue_seconds + CASE WHEN w.attempts=0 THEN
                       greatest(0,extract(epoch FROM coalesce(w.ended_at,now())-w.submitted_at))
                   WHEN w.state='pending' THEN greatest(0,extract(epoch FROM now()-w.queued_at))
                       ELSE 0 END AS queue_seconds,
                   w.running_seconds + CASE WHEN w.state='running' THEN
                       greatest(0,extract(epoch FROM now()-w.started_at)) ELSE 0 END
                       AS running_seconds,
                   w.recorded_attempts,
                   ARRAY(SELECT r.id FROM runs r WHERE r.work_id=w.id
                         UNION SELECT a.run_id FROM work_attempts a
                         WHERE a.work_id=w.id AND a.run_id IS NOT NULL
                         ORDER BY 1) AS run_ids,
                   (SELECT count(*) FROM work_attempts a WHERE a.work_id=w.id
                     AND (a.ended_at IS NULL OR a.ended_at>now()-interval '30 days')) AS available
            FROM work_items w WHERE w.id = %s
            """,
            (work_id,),
        )
    ).fetchone()
    if row is None:
        return None
    before = row["attempts"] + 1 if before_attempt is None else before_attempt
    rows = await (await unit.execute(_RETAINED, (work_id, before, limit))).fetchall()
    if row["run_id"] is None and row["run_ids"]:
        row["run_id"] = row["run_ids"][-1]
    if row["run_id"] is not None and row["run_id"] not in row["run_ids"]:
        row["run_ids"].append(row["run_id"])
    row["run_ids"] = tuple(row["run_ids"])
    details = []
    for detail in reversed(rows):
        for key in ("reason", "admitted_after"):
            detail[key] = reason_code(detail[key])
        if detail["service_error"]:
            detail["service_error"] = diagnostic(detail["service_error"])
        details.append(Attempt(**detail))
    if row["service_error"]:
        row["service_error"] = diagnostic(row["service_error"])
    row["kind"] = kind(row["kind"])
    row["wait_reason"] = reason_code(row["wait_reason"])
    if row["deadline"] is not None:
        row["wait_reason"] = "provider"
    row["progress"] = progress(row["progress"])
    recorded = row.pop("recorded_attempts")
    available = row.pop("available")
    return WorkHistory(
        **row,
        details=tuple(details),
        expired=recorded - available,
        omitted=available - len(details),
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
