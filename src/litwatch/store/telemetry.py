"""Persist evidence independently of work. A retry submits the identical flush."""

from datetime import datetime
from typing import Any
from uuid import UUID

from litwatch.core.telemetry import BUCKETS, Flush
from litwatch.gates.database import ReadUnit, WriteUnit


async def start(unit: WriteUnit, session: UUID, started: datetime) -> None:
    """Leave a durable marker before the first observation batch can be lost."""
    # D4: only one serve runs at a time. A missing final flush makes the size of a gap unknown.
    await unit.execute(
        "UPDATE telemetry_sessions SET interrupted=true, ended_at=now() "
        "WHERE ended_at IS NULL AND id<>%s",
        (session,),
    )
    await unit.execute(
        "INSERT INTO telemetry_sessions(id,started_at) VALUES (%s,%s) ON CONFLICT DO NOTHING",
        (session, started),
    )


async def flush(unit: WriteUnit, batch: Flush) -> None:
    claimed = await unit.execute(
        "INSERT INTO telemetry_flushes(id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING id",
        (batch.id,),
    )
    if not await claimed.fetchone():
        return
    if batch.dropped:
        # Count only the newly reported losses. A retried commit must not add them twice.
        await unit.execute(
            """
            INSERT INTO gate_hourly AS h
            SELECT date_trunc('hour',now(),'UTC'),'telemetry','observations','dropped',
                   -1, delta, 0,0,0,0,0,0,0,0
            FROM (SELECT %s::bigint - coalesce(
                 (SELECT dropped FROM telemetry_sessions WHERE id=%s),0) AS delta) losses
            WHERE delta>0
            ON CONFLICT(hour,gate,operation,outcome,bucket_ms) DO UPDATE SET n=h.n+excluded.n
            """,
            (batch.dropped, batch.session),
        )
    await unit.execute(
        "INSERT INTO telemetry_sessions(id,started_at,dropped,ended_at) "
        "VALUES (%s,%s,%s,CASE WHEN %s THEN now() END) "
        "ON CONFLICT(id) DO UPDATE SET dropped=excluded.dropped, ended_at=excluded.ended_at",
        (batch.session, batch.started_at, batch.dropped, batch.closing),
    )
    await summarize_work(unit)
    if not batch.observations:
        return
    await unit.execute(
        """
        WITH samples AS (
            SELECT * FROM jsonb_to_recordset(%s::jsonb) AS e(
                at timestamptz, gate text, operation text, outcome text, duration_ms float8,
                work_id bigint, attempt integer, request_id uuid, system_name text,
                detail jsonb, keep_days int)
        ), kept AS (
            INSERT INTO gate_events(at,gate,operation,outcome,duration_ms,
                work_id,attempt,request_id,system_name,detail,expires_at)
            SELECT at,gate,operation,outcome,duration_ms,work_id,attempt,request_id,
                   system_name,detail,at + keep_days * interval '24 hours'
            FROM samples WHERE keep_days>0
        )
        INSERT INTO gate_hourly AS h
        SELECT date_trunc('hour',at,'UTC'), gate, operation, outcome,
               coalesce((%s::integer[])[width_bucket(duration_ms, %s::float8[])+1],-1),
               count(*), sum(duration_ms), max(duration_ms),
               coalesce(sum((detail->>'bounded_ms')::float8),0),
               coalesce(sum((detail->>'share_ms')::float8),0),
               coalesce(sum((detail->>'checkout_ms')::float8),0),
               coalesce(sum((detail->>'lock_ms')::float8),0),0,
               coalesce(max((detail->>'depth')::int),0),0,0,count(*) FILTER (WHERE keep_days>0)
          FROM samples GROUP BY 1,2,3,4,5
        ON CONFLICT (hour,gate,operation,outcome,bucket_ms) DO UPDATE SET
            n=h.n+excluded.n, total_ms=h.total_ms+excluded.total_ms,
            max_ms=greatest(h.max_ms,excluded.max_ms),
            bounded_ms=h.bounded_ms+excluded.bounded_ms,
            share_ms=h.share_ms+excluded.share_ms,
            checkout_ms=h.checkout_ms+excluded.checkout_ms,
            lock_ms=h.lock_ms+excluded.lock_ms,
            peak_depth=greatest(h.peak_depth,excluded.peak_depth),
            details=h.details+excluded.details
        """,
        ("[" + b",".join(batch.observations).decode() + "]", list(BUCKETS), list(BUCKETS)),
    )


async def events(
    unit: ReadUnit,
    *,
    gate: str | None = None,
    work_id: int | None = None,
    request_id: UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 100,
    before_id: int | None = None,
) -> list[dict[str, Any]]:
    return await (
        await unit.execute(
            """SELECT id, at, gate, operation, outcome, duration_ms, work_id, attempt, request_id,
                  system_name, detail, expires_at FROM gate_events
           WHERE expires_at>now()
             AND (%(gate)s::text IS NULL OR gate=%(gate)s)
             AND (%(work)s::bigint IS NULL OR work_id=%(work)s)
             AND (%(request)s::uuid IS NULL OR request_id=%(request)s)
             AND (%(since)s::timestamptz IS NULL OR at>=%(since)s)
             AND (%(until)s::timestamptz IS NULL OR at<%(until)s)
             AND (%(before)s::bigint IS NULL OR (at,id) < (
                    SELECT e.at,e.id FROM gate_events e
                    WHERE e.id=%(before)s AND e.work_id=%(work)s))
           ORDER BY at DESC,id DESC LIMIT %(limit)s""",
            {
                "gate": gate,
                "work": work_id,
                "request": request_id,
                "since": since,
                "until": until,
                "limit": limit,
                "before": before_id,
            },
        )
    ).fetchall()


async def stats(
    unit: ReadUnit,
    *,
    gate: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    hourly: bool = False,
) -> list[dict[str, Any]]:
    """An exact distribution of disjoint counts across fixed latency buckets."""
    return await (
        await unit.execute(
            """
        WITH totals AS (
            SELECT CASE WHEN %(hourly)s THEN hour END AS period, gate, operation, outcome,
                   bucket_ms, sum(n) AS n, sum(total_ms) AS total_ms, max(max_ms) AS max_ms,
                   sum(bounded_ms) AS bounded_ms, sum(share_ms) AS share_ms,
                   sum(checkout_ms) AS checkout_ms, sum(lock_ms) AS lock_ms,
                   sum(queue_ms) AS queue_ms, max(peak_depth) AS peak_depth,
                   sum(queued_count)::bigint AS queued_count, sum(eligible_ms) AS eligible_ms,
                   sum(details) AS details, sum(expired) AS expired
              FROM gate_hourly
             WHERE (%(gate)s::text IS NULL OR gate=%(gate)s)
               AND (%(since)s::timestamptz IS NULL OR hour>=%(since)s)
               AND (%(until)s::timestamptz IS NULL OR hour<%(until)s)
             GROUP BY 1,2,3,4,5
        )
        SELECT period,gate,operation,outcome,sum(n)::bigint AS count,
               sum(total_ms) AS total_ms, max(max_ms) AS max_ms,
               sum(bounded_ms) AS bounded_ms, sum(share_ms) AS share_ms,
               sum(checkout_ms) AS checkout_ms, sum(lock_ms) AS lock_ms,
               sum(queue_ms) AS queue_ms, max(peak_depth) AS peak_depth,
               sum(queued_count)::bigint AS queued_count, sum(eligible_ms) AS eligible_ms,
               sum(details)::bigint AS details, sum(expired)::bigint AS expired,
               jsonb_object_agg(bucket_ms,n) AS buckets_ms
          FROM totals GROUP BY 1,2,3,4 ORDER BY 1 DESC,2,3,4
        """,
            {"gate": gate, "since": since, "until": until, "hourly": hourly},
        )
    ).fetchall()


async def gaps(unit: ReadUnit, limit: int) -> list[dict[str, Any]]:
    return await (
        await unit.execute(
            """
            WITH coverage AS (
                SELECT started_at, ended_at, dropped, interrupted,
                       lag(ended_at) OVER (ORDER BY started_at) AS previous_end
                FROM telemetry_sessions
            )
            SELECT * FROM coverage
            WHERE interrupted OR dropped>0 OR previous_end < started_at
            ORDER BY started_at DESC LIMIT %s
            """,
            (limit,),
        )
    ).fetchall()


async def expire(unit: WriteUnit, limit: int = 500) -> int:
    """Delete bounded chunks. Flush identities outlive any possible retry."""
    events = await unit.execute(
        """
        WITH removed AS (
            DELETE FROM gate_events WHERE id IN (SELECT id FROM gate_events
                WHERE expires_at<=now() ORDER BY expires_at LIMIT %s)
            RETURNING at,gate,operation,outcome,duration_ms
        ), counts AS (
            SELECT date_trunc('hour',at,'UTC') AS hour,gate,operation,outcome,
                coalesce((%s::int[])[width_bucket(duration_ms, %s::float8[])+1],-1) AS bucket_ms,
                count(*) AS n
            FROM removed GROUP BY 1,2,3,4,5
        ), counted AS (
            UPDATE gate_hourly h SET expired=h.expired+c.n FROM counts c
            WHERE (h.hour,h.gate,h.operation,h.outcome,h.bucket_ms) =
                  (c.hour,c.gate,c.operation,c.outcome,c.bucket_ms)
        )
        SELECT count(*) AS n FROM removed
        """,
        (limit, list(BUCKETS), list(BUCKETS)),
    )
    row = await events.fetchone()
    assert row is not None
    flushes = await unit.execute(
        "DELETE FROM telemetry_flushes WHERE id IN (SELECT id FROM telemetry_flushes "
        "WHERE written_at<now()-interval '1 day' ORDER BY written_at LIMIT %s)",
        (limit,),
    )
    return max(row["n"], flushes.rowcount)


async def summarize_work(unit: WriteUnit, limit: int = 256) -> int:
    """Count completed attempts exactly once, including after a process loss."""
    row = await (
        await unit.execute(
            """
        WITH picked AS (
            SELECT work_id,attempt FROM work_attempts
             WHERE ended_at IS NOT NULL AND NOT summarized
             ORDER BY ended_at LIMIT %s FOR UPDATE SKIP LOCKED
        ), done AS (
            UPDATE work_attempts a SET summarized=true FROM picked p
             WHERE a.work_id=p.work_id AND a.attempt=p.attempt
            RETURNING a.work_id, a.ended_at, a.outcome, a.queued_at,
                greatest(0,extract(epoch FROM a.started_at-a.eligible_at)*1000)::float8 AS eligible,
                greatest(0,extract(epoch FROM a.ended_at-a.started_at)*1000)::float8 AS elapsed,
                greatest(0,extract(epoch FROM a.started_at-a.queued_at)*1000)::float8 AS queued
        ), totals AS (
            INSERT INTO gate_hourly AS h
            SELECT date_trunc('hour',d.ended_at,'UTC'),'work',w.kind,coalesce(d.outcome,'unknown'),
                   coalesce((%s::integer[])[width_bucket(d.elapsed, %s::float8[])+1],-1),
                   count(*),sum(d.elapsed),max(d.elapsed),0,0,0,0,sum(d.queued),0,
                   count(d.queued_at),sum(d.eligible)
              FROM done d JOIN work_items w ON w.id=d.work_id
             GROUP BY 1,2,3,4,5
            ON CONFLICT(hour,gate,operation,outcome,bucket_ms) DO UPDATE SET
                n=h.n+excluded.n, total_ms=h.total_ms+excluded.total_ms,
                max_ms=greatest(h.max_ms,excluded.max_ms), queue_ms=h.queue_ms+excluded.queue_ms,
                eligible_ms=h.eligible_ms+excluded.eligible_ms,
                queued_count=h.queued_count+excluded.queued_count
        )
        SELECT count(*) AS n FROM done
        """,
            (limit, list(BUCKETS), list(BUCKETS)),
        )
    ).fetchone()
    assert row is not None
    return row["n"]


async def queues(unit: ReadUnit) -> dict[str, int]:
    rows = await (
        await unit.execute(
            "SELECT lane,count(*) AS depth FROM work_items WHERE state='pending' "
            "AND not_before<=now() GROUP BY lane"
        )
    ).fetchall()
    return {row["lane"]: row["depth"] for row in rows}
