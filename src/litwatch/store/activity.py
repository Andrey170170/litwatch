"""Jobs reads. A submission belongs to one group. A nightly may also *refer* to a pass."""

from datetime import date, datetime, tzinfo
from typing import Any, LiteralString

from litwatch.core import FAILED_RUNS
from litwatch.core.fulltext import REQUESTED
from litwatch.core.work import DECLARED, Incident
from litwatch.gates.database import ReadUnit
from litwatch.store import calls, jobs, work, work_history
from litwatch.store.fulltext import stuck_params

# A key is a public group identity, never the Work key. Delivery targets are integration
# names. Owner cards remain actions on the pass, even before a Worker is registered.
_OWNERS = f"""
owners AS (
    SELECT source || ':' || id AS name, source, id, kind, state, at,
           state IN ('offered','stopped') OR
           (state = 'failed' AND (source = 'job' OR stuck)) AS decision
    FROM ({jobs.OWNER_ROWS}) j
)
"""
_MEMBERS = f"""
SELECT w.id, w.submitted_at, greatest(w.ended_at,w.progress_at,w.started_at) AS last_at,
       w.state, w.outcome, w.recovered_at, w.parent_id,
       w.kind, w.run_id, w.cost,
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
            return (
                _MEMBERS
                + """
                WHERE w.submitted_at >= (%(day)s::timestamp AT TIME ZONE %(zone)s)
                  AND w.submitted_at < ((%(day)s::date+1)::timestamp AT TIME ZONE %(zone)s)
                """,
                {"day": day},
            )
        return _MEMBERS + " WHERE false", {}
    if view == "jobs" or (view == "attention" and not warnings):
        return _MEMBERS + " WHERE w.kind IN ('job','deep')", {}
    if view == "nights":
        return _MEMBERS + f" WHERE w.kind IN ({work._NIGHTLY_KINDS}) OR w.parent_id IS NOT NULL", {}
    return _MEMBERS, {}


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
                   count(*) AS total, count(*) FILTER (WHERE state<>'ended') AS active,
                   count(*) FILTER (WHERE outcome='failed'
                       OR id=ANY(%(warnings)s::bigint[])) AS failed,
                   bool_or(recovered_at IS NOT NULL) AS recovered,
                   min(id) FILTER (WHERE id=ANY(%(warnings)s::bigint[])) AS warning,
                   min(id) FILTER (WHERE parent_id IS NULL) AS first_id,
                   max(run_id) FILTER (WHERE parent_id IS NULL) AS run_id,
                   CASE WHEN count(cost)=count(*) THEN sum(cost) END AS cost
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
               CASE WHEN starts_with(t.name,'night:') THEN t.run_id END AS night_run,
               t.cost
            FROM totals t FULL JOIN owners o USING(name)
        )
        SELECT f.*, r.cost AS night_cost FROM feed f LEFT JOIN runs r ON r.id=f.night_run
        WHERE (%(key)s::text IS NULL OR f.key=%(key)s)
          AND (%(view)s='all' OR f.category=%(view)s
               OR (%(view)s='attention' AND f.key IN (SELECT name FROM attention)))
          AND (%(at)s::timestamptz IS NULL OR (f.at,f.key)<(%(at)s,%(last)s))
        ORDER BY f.at DESC,f.key DESC LIMIT %(limit)s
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
            SELECT m.id,m.name FROM ({members}) m
            WHERE (%(key)s::text IS NULL OR m.name=%(key)s)
              AND (%(work_id)s::bigint IS NULL OR m.id=%(work_id)s)
              AND (NOT %(failed)s OR m.outcome='failed' OR m.id=ANY(%(warnings)s::bigint[]))
              AND (%(before)s::bigint IS NULL OR m.id<%(before)s)
            ORDER BY m.id DESC LIMIT %(limit)s
        )
        SELECT w.id AS work_id,w.kind,w.state,w.outcome,w.submitted_at,w.ended_at,
               w.progress,w.attempts,w.failures,w.recovered_at,w.cost,w.error,
               w.cancel_asked IS NOT NULL AS cancelling, s.name AS group_key,
               CASE WHEN work_deadline(w) IS NOT NULL THEN 'provider'
                    ELSE {work_history.wait_reason()} END AS wait_reason,
               f.id AS pass_id, coalesce(f.paper_id,p.id) AS paper_id,
               CASE WHEN w.kind IN ({work._NIGHTLY_KINDS}) THEN jsonb_build_object(
                    'fetch',w.scope#>'{{inputs,fetch}}','digests',w.scope#>'{{inputs,digests}}',
                    'withheld',w.scope->'withheld','unrun',w.scope->'unrun',
                    'wait_began',w.scope->'wait_began','cutoff',w.scope->'cutoff',
                    'waited',w.scope->'waited','digest_wait',w.scope->'digest_wait') END AS night
        FROM selected s JOIN work_items w ON w.id=s.id
        LEFT JOIN fulltext_passes f ON w.kind IN ('deep','fulltext') AND
             f.id=CASE WHEN w.key ~ '^[0-9]{{1,18}}$' THEN w.key::bigint END
        LEFT JOIN papers p ON w.kind='links' AND p.id=w.scope->>'paper_id'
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


async def spend(unit: ReadUnit, ids: list[int]) -> dict[int, float | None]:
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
        SELECT work_id, CASE WHEN bool_and(usage->>'cost' IS NOT NULL)
            THEN sum((usage->>'cost')::numeric)::float END AS cost
        FROM sends GROUP BY work_id""",
            {"ids": ids},
        )
    ).fetchall()
    return {r["work_id"]: r["cost"] for r in rows}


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
        SELECT n.pass_id, n.work_id, f.paper_id, n.dispatched, n.waited, n.blocked, n.drained
        FROM night_passes n LEFT JOIN fulltext_passes f ON f.id=n.pass_id
        WHERE night_id=%s AND (n.pass_id,coalesce(n.work_id,0))>(%s,%s)
        ORDER BY n.pass_id,coalesce(n.work_id,0) LIMIT %s
    """,
            (night_id, *after, limit),
        )
    ).fetchall()
