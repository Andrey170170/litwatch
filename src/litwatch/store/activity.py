"""Jobs reads. A submission belongs to one group. A nightly may also *refer* to a pass."""

from datetime import date, datetime, tzinfo
from typing import Any, LiteralString

from litwatch.core import FAILED_RUNS
from litwatch.core.fulltext import REQUESTED
from litwatch.core.work import DECLARED, Incident
from litwatch.gates.database import ReadUnit
from litwatch.store import calls, jobs, work, work_history
from litwatch.store.fulltext import STUCK, stuck_params

# A key is a public group identity, never the Work key. Delivery targets are integration
# names. Owner cards remain actions on the pass, even before a Worker is registered.
_OWNERS = f"""
owners AS (
    SELECT source || ':' || id AS name, source, id, kind, state, at,
           state IN ('offered','stopped') AS decision
    FROM ({jobs.OWNER_ROWS}) j
    WHERE state <> 'discarded' OR EXISTS (
        SELECT FROM work_items w
        WHERE w.kind=CASE j.source WHEN 'job' THEN 'job' ELSE 'deep' END AND w.key=j.id::text)
)
"""
_MEMBERS = f"""
SELECT w.id, w.submitted_at, greatest(w.ended_at,w.progress_at,w.started_at) AS last_at,
       w.state, w.outcome, w.recovered_at, w.parent_id,
       w.kind, r.cost AS night_cost,
       -- A skip or refusal rules out spend on this claim only. Deep can lose
       -- an earlier claim's submission key on restart.
       CASE WHEN w.kind='links' AND w.cost IS NULL AND w.attempts=1 AND (
            w.error ~ '^FindError: the deep service refused the find: 4[0-9]{{2}}$'
            OR (w.outcome='done' AND NOT w.result ? 'usage'
                AND (w.result ? 'skipped' OR w.result ? 'superseded'))
       ) THEN 0 ELSE w.cost END AS cost,
       coalesce(w.service_error,r.error) AS service_error,
       -- Keep multi-result failures discoverable without changing the execution outcome.
       (w.kind IN ('nightly:digests','command:deep','command:fulltext')
           AND w.progress ? 'service_failures') AS recorded_errors,
       CASE WHEN w.kind IN ({work._NIGHTLY_KINDS}) THEN
           coalesce(r.started_at, w.started_at, w.not_before) END AS night_at,
       CASE WHEN w.kind IN ({work._NIGHTLY_KINDS}) THEN 'night:' || w.id
            WHEN w.parent_id IS NOT NULL AND starts_with(w.kind,'nightly:')
                 THEN 'night:' || w.parent_id
            WHEN o.name IS NOT NULL THEN o.name
            ELSE 'day:' || (w.submitted_at AT TIME ZONE %(zone)s)::date || ':' ||
                 CASE WHEN w.kind = ANY(%(known)s) THEN replace(w.kind,' ','-')
                      ELSE 'unknown' END ||
                 CASE WHEN w.kind='deliver' THEN ':' || coalesce(i.name, 'unknown') ELSE '' END
       END AS name,
       i.name AS integration
FROM work_items w
-- Before nightly steps, each try opened a run on the same item. Count the item
-- once, charge every run and show how the last try ended.
LEFT JOIN (
    SELECT work_id, min(started_at) AS started_at, sum(cost) AS cost,
           (array_agg(error ORDER BY id DESC))[1] AS error
    FROM runs WHERE kind='nightly' AND work_id IS NOT NULL GROUP BY work_id
) r ON w.kind IN ({work._NIGHTLY_KINDS}) AND r.work_id=w.id
LEFT JOIN owners o ON w.kind = CASE o.source WHEN 'job' THEN 'job' ELSE 'deep' END
    AND w.key=o.id::text
LEFT JOIN (SELECT name FROM integration_cursors UNION
           SELECT unnest(%(builtins)s::text[])) i ON w.kind='deliver' AND w.key=i.name
"""


def _params(zone: tzinfo) -> dict[str, Any]:
    return {
        "zone": str(zone),
        "builtins": ["archive", "notion", "zotero", "webdav", "deep"],
        "known": sorted({c.kind for c in DECLARED}),
        "requested": REQUESTED,
    } | stuck_params(FAILED_RUNS)


async def warnings(unit: ReadUnit, integrations: list[str]) -> dict[int, Incident]:
    """A cursor blocked by its current event also needs attention before failure three."""
    result = {w.work_id: w for w in await work_history.incidents(unit)}
    if integrations:
        rows = await (
            await unit.execute(
                """
            SELECT w.id, w.kind, extract(epoch FROM now() -
                   coalesce(c.setup_failed_at, c.failed_at, w.submitted_at))::float AS age
            FROM work_items w JOIN integration_cursors c ON c.name=w.key
            WHERE w.kind='deliver' AND w.state <> 'ended' AND c.name=ANY(%s)
              AND (c.failing IS NOT NULL OR c.setup_failures>0)
            """,
                (integrations,),
            )
        ).fetchall()
        for r in rows:
            result.setdefault(r["id"], Incident(r["id"], r["kind"], "blocked", r["age"]))
    return result


# Only the affected items and undecided jobs are needed for the badge. Compute the full
# group totals when opening the page, including members which did not raise an alarm.
_ATTENTION = f"""
attention AS (
    SELECT name FROM owners WHERE decision
    UNION SELECT name FROM ({_MEMBERS} WHERE w.id=ANY(%(warnings)s::bigint[])) warned
)
"""


async def attention(unit: ReadUnit, zone: tzinfo, warnings: dict[int, Incident]) -> int:
    row = await (
        await unit.execute(
            f"WITH {_OWNERS}, {_ATTENTION} SELECT count(*) AS n FROM attention",
            _params(zone) | {"warnings": list(warnings)},
        )
    ).fetchone()
    assert row is not None
    return row["n"]


def _day_range(column: LiteralString, day: LiteralString) -> LiteralString:
    # A local midnight can occur twice. Bound the index scan by UTC dates on either
    # side, then let the group key's exact local date decide membership.
    return f"""
        {column} >= (({day}::date-1)::timestamp AT TIME ZONE 'UTC')
        AND {column} < (({day}::date+2)::timestamp AT TIME ZONE 'UTC')
    """


def _members(
    key: str | None, view: str, warnings: dict[int, Incident]
) -> tuple[LiteralString, dict[str, Any]]:
    """Narrow scans before grouping. The full group key still decides membership."""
    if key is not None:
        prefix, _, value = key.partition(":")
        if (
            prefix == "night"
            and value.isascii()
            and value.isdecimal()
            and len(value) <= 19
            and int(value) < 2**63
        ):
            return _MEMBERS + " WHERE w.id=%(night)s OR w.parent_id=%(night)s", {
                "night": int(value)
            }
        if prefix in ("job", "card"):
            return _MEMBERS + " WHERE w.kind=%(kind)s AND w.key=%(id)s", {
                "kind": "job" if prefix == "job" else "deep",
                "id": value,
            }
        if prefix == "day":
            try:
                day = date.fromisoformat(value.split(":")[0])
            except ValueError:
                return _MEMBERS + " WHERE false", {}
            return _MEMBERS + " WHERE " + _day_range("w.submitted_at", "%(day)s"), {"day": day}
        return _MEMBERS + " WHERE false", {}
    if view == "jobs" or (view == "attention" and not warnings):
        return _MEMBERS + " WHERE w.kind IN ('job','deep')", {}
    if view == "attention":
        # Retain whole groups, including quiet siblings. Only background groups on
        # an affected local day can contribute, even for old items that are still open.
        return (
            _MEMBERS
            + f"""
            WHERE w.kind IN ('job','deep',{work._NIGHTLY_KINDS}) OR w.parent_id IS NOT NULL
               OR w.id IN (
                   SELECT hit.id FROM (
                       SELECT DISTINCT (submitted_at AT TIME ZONE %(zone)s)::date AS d
                       FROM work_items WHERE id=ANY(%(warnings)s::bigint[])
                         AND kind NOT IN ('job','deep',{work._NIGHTLY_KINDS})
                         AND NOT starts_with(kind,'nightly:')
                   ) days JOIN work_items hit ON {_day_range("hit.submitted_at", "days.d")}
               )
            """,
            {},
        )
    if view == "nights":
        return _MEMBERS + f" WHERE w.kind IN ({work._NIGHTLY_KINDS}) OR w.parent_id IS NOT NULL", {}
    return _MEMBERS, {}


# Unknown charges never hide other sends with a known price.
_CHARGES = """
    sum((usage->>'cost')::numeric)::float AS known,
    count(*) FILTER (WHERE usage->>'cost' IS NULL) AS unknown_charges
"""


async def groups(
    unit: ReadUnit,
    zone: tzinfo,
    warnings: dict[int, Incident],
    *,
    view: str = "all",
    key: str | None = None,
    before: tuple[datetime, str] | None = None,
    limit: int = 1,
) -> list[dict[str, Any]]:
    """Group first, then page by most recent activity with the identity as a tie breaker."""
    members, bounds = _members(key, view, warnings)
    return await (
        await unit.execute(
            f"""
        WITH {_OWNERS}, {_ATTENTION}, members AS (
            {members}
        ), totals AS (
            SELECT name, max(kind) FILTER (WHERE parent_id IS NULL) AS kind,
                   max(integration) AS integration, max(greatest(submitted_at,last_at)) AS at,
                   max(night_at) AS night_at, array_agg(id) AS ids,
                   count(*) AS total, count(*) FILTER (WHERE state<>'ended') AS active,
                   count(*) FILTER (WHERE outcome='failed' OR service_error IS NOT NULL
                      OR recorded_errors OR id=ANY(%(warnings)s::bigint[])) AS failed,
                   bool_or(recovered_at IS NOT NULL) AS recovered,
                   min(id) FILTER (WHERE id=ANY(%(warnings)s::bigint[])) AS warning,
                   min(id) FILTER (WHERE parent_id IS NULL) AS first_id,
                   max(night_cost) AS night_cost,
                   CASE WHEN bool_and(kind='links') OR count(cost)=count(*)
                        THEN sum(cost) END AS cost,
                   count(*) FILTER (WHERE kind='links' AND state='ended'
                                    AND cost IS NULL) AS unpriced_finds
            FROM members
            WHERE %(key)s::text IS NULL OR name=%(key)s
            GROUP BY name
        ), feed AS (
            SELECT coalesce(t.name,o.name) AS key, greatest(t.at,o.at) AS at,
               CASE WHEN o.name IS NOT NULL THEN 'jobs'
                    WHEN starts_with(t.name,'night:') THEN 'nights'
                    ELSE 'background' END AS category,
               coalesce(o.kind,t.kind) AS kind, t.integration, t.warning,
               coalesce(t.total,0) AS total, coalesce(t.active,0) AS active,
               coalesce(t.failed,0) AS failed, coalesce(t.recovered,false) AS recovered,
               CASE WHEN t.total=1 OR starts_with(t.name,'night:') THEN t.first_id END AS work_id,
               CASE WHEN o.source='job' THEN o.id END AS job_id,
               t.night_cost, t.cost, t.night_at, t.ids, t.unpriced_finds
            FROM totals t FULL JOIN owners o USING(name)
        ), page AS MATERIALIZED (
        SELECT f.* FROM feed f
        WHERE (%(key)s::text IS NULL OR f.key=%(key)s)
          AND (%(view)s='all' OR f.category=%(view)s
               OR (%(view)s='attention' AND f.key IN (SELECT name FROM attention)))
          AND (%(at)s::timestamptz IS NULL OR (f.at,f.key)<(%(at)s,%(last)s))
        ORDER BY f.at DESC,f.key DESC LIMIT %(limit)s
        )
        SELECT p.key,p.at,p.category,p.kind,p.integration,p.warning,p.total,p.active,p.failed,
               p.recovered,p.work_id,p.cost,p.night_at,p.night_cost,
               CASE WHEN p.kind='links' THEN p.cost ELSE spent.known END AS known,
               spent.unknown_charges + coalesce(p.unpriced_finds,0) AS unknown_charges
        FROM page p
        LEFT JOIN LATERAL (
            SELECT {_CHARGES} FROM (
                SELECT usage FROM inference_calls
                WHERE p.category='nights' AND run_id IN (
                    SELECT id FROM runs WHERE work_id=p.work_id AND kind='nightly'
                ) AND {calls._SENT}
                UNION ALL
                SELECT usage FROM inference_calls
                WHERE p.job_id IS NOT NULL AND usage->>'cost' IS NULL AND {calls._SENT}
                  AND run_id IN (SELECT id FROM runs WHERE job_id=p.job_id)
                UNION ALL
                SELECT usage FROM inference_calls
                WHERE p.category='background' AND work_id=ANY(p.ids) AND {calls._SENT}
                UNION ALL
                SELECT c.usage FROM runs legacy JOIN (
                    SELECT run_id,usage FROM inference_calls WHERE work_id IS NULL AND {calls._SENT}
                ) c ON c.run_id=legacy.id
                WHERE p.category='background' AND legacy.work_id=ANY(p.ids)
            ) sends
        ) spent ON true
        ORDER BY p.at DESC,p.key DESC
        """,
            _params(zone)
            | bounds
            | {
                "key": key,
                "view": view,
                "warnings": list(warnings),
                "at": before[0] if before else None,
                "last": before[1] if before else None,
                "limit": limit,
            },
        )
    ).fetchall()


async def items(
    unit: ReadUnit,
    zone: tzinfo,
    warnings: dict[int, Incident],
    *,
    key: str | None = None,
    work_id: int | None = None,
    failed: bool = False,
    before: int | None = None,
    limit: int = 1,
) -> list[dict[str, Any]]:
    """Read the page and its context, including clocks only needed by the open items."""
    members, bounds = _members(key, "all", warnings)
    return await (
        await unit.execute(
            f"""
        WITH {work._WITH}, {_OWNERS}, selected AS MATERIALIZED (
            SELECT m.id,m.name,m.service_error,m.cost FROM ({members}) m
            WHERE (%(key)s::text IS NULL OR m.name=%(key)s)
              AND (%(work_id)s::bigint IS NULL OR m.id=%(work_id)s)
              AND (NOT %(failed)s OR m.outcome='failed' OR m.service_error IS NOT NULL
                   OR m.recorded_errors OR m.id=ANY(%(warnings)s::bigint[]))
              AND (%(before)s::bigint IS NULL OR m.id<%(before)s)
            ORDER BY m.id DESC LIMIT %(limit)s
        )
        SELECT w.id AS work_id,w.kind,w.state,w.outcome,w.submitted_at,w.ended_at,
               w.progress,w.attempts,w.failures,w.recovered_at,s.cost,
               coalesce(w.error,s.service_error) AS error,
               s.service_error IS NOT NULL AS service_failed,
               EXISTS (SELECT FROM telemetry_sessions t WHERE
                      (t.interrupted OR t.dropped>0) AND t.started_at<=coalesce(w.ended_at,now())
                      AND coalesce(t.ended_at,now())>=w.submitted_at) AS possible_gap,
               w.cancel_asked IS NOT NULL AS cancelling, s.name AS group_key,
               CASE WHEN work_deadline(w) IS NOT NULL THEN 'provider'
                    ELSE {work_history.wait_reason()} END AS wait_reason,
               f.id AS pass_id, p.id AS paper_id, coalesce(({STUCK}),false) AS needs_you,
               (w.progress->>'executed_by')::bigint AS executed_by,
               CASE WHEN n.id IS NOT NULL THEN jsonb_build_object(
                    'fetch',n.scope#>'{{inputs,fetch}}','digests',n.scope#>'{{inputs,digests}}',
                    'withheld',n.scope->'withheld','unrun',n.scope->'unrun',
                    'retired', n.kind='nightly' AND n.state='ended' AND n.outcome='done'
                               AND n.attempts=0 AND n.run_id IS NULL,
                    'wait_began',n.scope->'wait_began','cutoff',n.scope->'cutoff',
                    'waited',n.scope->'waited','digest_wait',n.scope->'digest_wait',
                    'scheduled_check',CASE WHEN n.state='pending' AND n.attempt_outcome='turn'
                        AND n.not_before>now() THEN n.not_before END,
                    'ended',n.state='ended','id',n.id) END AS night
        FROM selected s JOIN work_items w ON w.id=s.id
        LEFT JOIN work_items n ON n.id=CASE WHEN w.kind IN ({work._NIGHTLY_KINDS}) THEN w.id
               WHEN w.kind IN ('nightly:digests','nightly:passes') THEN w.parent_id END
        LEFT JOIN fulltext_passes f ON w.kind IN ('deep','fulltext') AND
             f.id=CASE WHEN w.key ~ '^[0-9]{{1,18}}$' THEN w.key::bigint END
        LEFT JOIN papers p ON p.id=CASE WHEN w.kind='links' THEN w.scope->>'paper_id'
                                        ELSE f.paper_id END
        ORDER BY w.id DESC
        """,
            _params(zone)
            | bounds
            | {
                "key": key,
                "work_id": work_id,
                "failed": failed,
                "warnings": list(warnings),
                "before": before,
                "limit": limit,
            },
        )
    ).fetchall()


async def spend(unit: ReadUnit, ids: list[int]) -> dict[int, dict[str, Any]]:
    """Count only the send's own work. An old call with no item belongs to its run's opener."""
    rows = await (
        await unit.execute(
            f"""
        WITH sends AS (
            SELECT work_id, usage FROM inference_calls WHERE work_id=ANY(%(ids)s) AND {calls._SENT}
            UNION ALL
            SELECT r.work_id, c.usage FROM (SELECT run_id,usage FROM inference_calls
                WHERE work_id IS NULL AND {calls._SENT}) c
            JOIN runs r ON r.id=c.run_id WHERE r.work_id=ANY(%(ids)s)
        )
        SELECT work_id, {_CHARGES}
        FROM sends GROUP BY work_id""",
            {"ids": ids},
        )
    ).fetchall()
    return {r["work_id"]: r for r in rows}


async def pass_count(unit: ReadUnit, night_id: int) -> int:
    row = await (
        await unit.execute(
            "SELECT count(DISTINCT pass_id) AS n FROM night_passes WHERE night_id=%s", (night_id,)
        )
    ).fetchone()
    assert row is not None
    return row["n"]


async def passes(
    unit: ReadUnit, night_id: int, after: tuple[int, int], limit: int
) -> list[dict[str, Any]]:
    return await (
        await unit.execute(
            """
        SELECT n.pass_id, n.work_id, f.paper_id, n.dispatched, n.waited, n.blocked, n.drained,
               f.state AS pass_state,
               CASE WHEN w.state<>'ended' THEN w.state
                    WHEN w.service_error IS NOT NULL THEN 'failed' ELSE w.outcome END AS work_status
        FROM night_passes n LEFT JOIN fulltext_passes f ON f.id=n.pass_id
        LEFT JOIN work_items w ON w.id=n.work_id
        WHERE night_id=%s AND (n.pass_id,coalesce(n.work_id,0))>(%s,%s)
        ORDER BY n.pass_id,coalesce(n.work_id,0) LIMIT %s
    """,
            (night_id, *after, limit),
        )
    ).fetchall()
