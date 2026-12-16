"""The Work gate's queue (docs/plans/a2-work-gate.md): work items and the processes that serve
them (`workers`).

Submitting is a write like an event's: `submit` runs in the submitter's own unit, so the item
commits or rolls back with the data that calls for it, and its NOTIFY on `CHANNEL` is delivered
when that unit commits. Everything else here is the Work gate's own bookkeeping, in its units:
taking an item with a lease, renewing it, taking expired leases back and settling items.

A change to a running item's lease (renewing it, settling the item) first locks the item's row,
then checks the lease against the clock in a statement of its own: a statement that waited for
the lock would otherwise judge it by the time it started, and keep a lease that ran out while it
waited.

A parent item, run in turns by an Orchestrator (`jobs.orchestrator`), keeps its children's
records here too: its children (`parent_id`) and its waits on them (`work_waits`). Ending a
child and deciding its parent's wake are serialized on the parent's row: the unit that ends a
child locks it after the child's, and makes the parent due when no child of its current wait
is still open (`_fan_in`); a turn holds it for its whole unit (`lock_parent`), and releases a
wait whose children have all ended, or whose deadline has passed (`release_wait`). A release
records how things stood when it was made, which replay reads. Every path that ends an item
that may be a child goes through `_fan_in`: `end` and `done_elsewhere` (the others end only
commands and deliveries, never children).

Every item is of a declared class of work (`core.work.DECLARED`), whose lane, level, priority,
holds and needs it is written with: its holds as rows of `work_holds`, which it holds while it
runs (a parent run in turns, from its first claim to its end), and its needs by name, each a
condition `take` reads (`NEEDS`). Claims run one at a time, under the claim lock (`take`)."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, LiteralString
from uuid import UUID

from psycopg.types.json import Jsonb

from litwatch.core import work as classes
from litwatch.core.fulltext import TEXT_PRIORITY
from litwatch.core.privacy import deep_failure, diagnostic
from litwatch.core.work import (
    NIGHTLIES,
    Child,
    Declaration,
    ItemState,
    Mode,
    Outcome,
    Release,
    UndeclaredWorkError,
    Waited,
    WorkClass,
    WorkItem,
    declared,
    level_of,
    step_of,
)
from litwatch.gates.context import current_work
from litwatch.gates.database import ReadUnit, WriteUnit
from litwatch.store.text import stored

# The channel a submission, and an item's settling, notify the Work gates on; the payload is the
# item's kind.
CHANNEL = "litwatch_work"
# The channel a command's results are notified on (`put_result`), its payload the item's id:
# the command following the item listens on it, the Work gates do not.
RESULTS = "litwatch_work_results"
# The CLI's commands' kinds (`jobs.commands`), as a LIKE pattern: the only items an owner may
# follow or cancel from the CLI, and those tried once (`once`).
COMMANDS = "command:%"
CANCELLED = "cancelled by the owner"
# The kind of an integration's delivery turns, keyed by its name (`store.outbox`, which names
# it too): the one kind a process serves for some keys alone, the integrations it delivers to.
DELIVERY = classes.DELIVERY.kind
# How a delivery turn ends when no process delivers to its integration (`_retire_unserved`).
UNSERVED = "no delivery worker for this integration"
# How a command's item ends when its one attempt could not finish: `serve` stopped, or lost
# the database, while it ran. The command submits it again (`litwatch.cli`).
STOPPED = "serve stopped while it ran"


def once(kind: str) -> bool:
    """Whether items of `kind` are a CLI command's, the only items an owner follows or cancels
    from the CLI (`tried_once`)."""
    return kind.startswith("command:")


def cancellable(item: WorkItem) -> bool:
    """Whether the owner's cancel stops the running item's Worker (`gates.work`): a CLI
    command's, tried once, and a step of the CLI's nightly, whose parent's cancel asks its open
    steps to cancel too (`cancel`). A parent's turn ends the parent itself."""
    return tried_once(item) or step_of(item.kind) is not None


def tried_once(item: WorkItem) -> bool:
    """Whether the item gets one attempt: a CLI command's, but for a parent run in turns (the
    CLI's nightly), which resumes as a scheduled one does. One given back, taken back or tried
    again ends failed (`STOPPED`) instead, and its command submits a fresh one, which goes on
    from what the first committed."""
    return once(item.kind) and not item.turns


_COLUMNS = (
    "id, kind, key, state, not_before, attempts, scope, lease_token, lease_until, "
    "outcome, error, priority, result, cancel_asked, level, parent_id, turns, run_id, batch_until"
)
# An item whose key is taken: open, or lasting. As the unique index `work_items_key` says.
_TAKEN = "(lasting OR state <> 'ended')"
# When an item put back to pending is wanted again: at `at` (now when not given), or sooner if a
# resubmission asked for that.
_WANTED = (
    "CASE WHEN resubmitted AND NOT turns "
    "THEN LEAST(not_before, COALESCE(%(at)s::timestamptz, now())) "
    "ELSE COALESCE(%(at)s::timestamptz, now()) END"
)
# Whether an item keeps a resubmission's ask for a successor as it goes on: only a parent run in
# turns, whose next turn is no fresh run (`submit`). Every other item's next run is that run.
_KEPT: LiteralString = "resubmitted = turns AND resubmitted"


# The conditions an item may need before it is admitted (docs/plans/a3-lanes.md, "Declared
# work"), by the names classes declare them under (`core.work.Declaration.needs`): each a SQL
# predicate over the pending item `w` (with no parameters; it may read the CTEs of `_WITH`), read
# by `take` only for items that declare it; a name is a plain word, quoted into the query. A
# need changes without a notification of its own, so whatever makes one hold should end or
# submit an item, which notifies the Work gates (an item's end does); the fallback poll covers
# the rest.
# The started nightly `{n}` (an alias of `work_items`): a parent run in turns, claimed once and not
# ended; at most one, as each holds `nightly` from its first claim to its end. Found by the
# started parents' index (`work_items_started`).
_NIGHTLY_KINDS: LiteralString = "'nightly', 'command:nightly'"
assert sorted(NIGHTLIES) == sorted(k.strip("' ") for k in _NIGHTLY_KINDS.split(","))


def started(n: LiteralString) -> LiteralString:
    return (
        f"{n}.kind IN ({_NIGHTLY_KINDS}) AND {n}.turns AND {n}.state <> 'ended' "
        f"AND {n}.attempts > 0"
    )


NEEDS: dict[LiteralString, LiteralString] = {}


def _holds_of(item: LiteralString) -> LiteralString:
    """What the item of id `item` (an SQL expression) holds while it runs, as rows (resource,
    exclusive): its `work_holds` rows."""
    return f"SELECT h.resource, h.exclusive FROM work_holds h WHERE h.item_id = {item}"


# The holds in force, as rows `active` (id, resource, exclusive), for a query that admits (`WITH
# {_ACTIVE} ...`): those of each running item, and of each parent run in turns from its first
# claim to its end, between its turns too. The items are found by partial indexes over running
# items and started parents, their holds by item, once per query, and a candidate's holds are
# looked up in them by resource (`_admitted`): a claim costs what is held now, never the history
# of what was, nor a comparison of each pending item with each running one. `OFFSET 0` keeps the
# holds looked up item by item: flattened into a join, the planner may read every hold ever
# written instead (P26).
_ACTIVE: LiteralString = (
    "active AS MATERIALIZED (SELECT r.id, o.resource, o.exclusive FROM work_items r, "
    f"LATERAL ({_holds_of('r.id')} OFFSET 0) o "
    "WHERE r.state = 'running' OR (r.turns AND r.state <> 'ended' AND r.attempts > 0))"
)
# What a query that admits reads (`WITH {_WITH} ...`): the holds in force, and the started
# nightly while it batches the text passes (`night`, at most one: their batch deadline ahead by
# the clock, as a claim may have waited for the claim lock; fixed only when the Brief's route
# batches, `jobs.nightly`; its owner's cancel not asked),
# whose deadline a text pass's try not the owner's is sent in batches to (`_batched`).
_WITH: LiteralString = (
    f"{_ACTIVE}, night AS MATERIALIZED (SELECT (n.scope -> 'inputs' ->> 'passes_batch_until')"
    "::timestamptz AS until, (n.scope -> 'inputs' ->> 'passes_eligible')::timestamptz AS eligible "
    f"FROM work_items n WHERE {started('n')} AND n.cancel_asked IS NULL "
    "AND (n.scope -> 'inputs' ->> 'passes_batch_until')::timestamptz > clock_timestamp())"
)


# In the scope of a text pass's item whose try sent in batches would have made a normal call
# (`fulltext.worker`): its later tries take the lane's admission, their calls normal (`_batched`).
NORMAL_CALLS: LiteralString = "normal_calls"


def _batched(w: LiteralString) -> LiteralString:
    """The batch deadline item `w` runs to, or would as it is taken, or NULL (D2): one its take
    gave it (`batch_until`, kept by an item taken back once its lease lapsed); else, a text
    pass's try not the owner's while a nightly batches (`night`), that night's batch deadline,
    unless an earlier try of it would have made a normal call (`NORMAL_CALLS`)."""
    return (
        f"coalesce({w}.batch_until, CASE WHEN {w}.kind = 'fulltext' "
        f"AND {w}.priority >= {TEXT_PRIORITY} AND NOT {w}.scope ? '{NORMAL_CALLS}' "
        "THEN (SELECT until FROM night) END)"
    )


def _needs() -> LiteralString:
    """Whether the pending item `w`'s needs hold: each it declares that `NEEDS` names, and none
    it declares that `NEEDS` does not (written by another image), which holds it back."""
    known = ", ".join(f"'{name}'" for name in sorted(NEEDS))
    each = "".join(
        f" AND CASE WHEN '{name}' = ANY(w.needs) THEN ({NEEDS[name]}) ELSE true END"
        for name in sorted(NEEDS)
    )
    return f"w.needs <@ ARRAY[{known}]::text[]{each}"


def _holds_clear() -> LiteralString:
    return (
        "NOT EXISTS "
        f"(SELECT 1 FROM ({_holds_of('w.id')}) c WHERE c.resource IN "
        "(SELECT a.resource FROM active a WHERE a.exclusive) "
        "OR c.exclusive AND c.resource IN (SELECT a.resource FROM active a))"
    )


_FREE_LANES = (
    "SELECT l.name FROM lanes l "
    "WHERE l.capacity > (SELECT count(*) FROM work_items r WHERE r.lane = l.name "
    "AND r.state = 'running' AND r.batch_until IS NULL)"
)


def _room() -> LiteralString:
    return f"({_batched('w')} IS NOT NULL OR w.lane IN ({_FREE_LANES}))"


_PASSES_ELIGIBLE = f"""
    SELECT CASE WHEN 'passes' IN ({_FREE_LANES}) THEN (
        SELECT ended_at FROM work_attempts WHERE freed_lane='passes'
        ORDER BY ended_at DESC LIMIT 1)
    ELSE %s::timestamptz END AS eligible
"""


async def passes_eligible(unit: ReadUnit, opened: datetime) -> str | None:
    """Freeze the lane's last release as batching starts. Later claims cannot block a batch."""
    row = await (await unit.execute(_PASSES_ELIGIBLE, (opened,))).fetchone()
    assert row is not None
    return row["eligible"].isoformat() if row["eligible"] is not None else None


def _admitted() -> LiteralString:
    """Whether pending item `w` may be admitted as things stand: nothing that holds what it
    holds (`active`, `_ACTIVE`) holds a resource it would in a conflicting mode, its needs hold,
    and its lane runs fewer items than its capacity; a try sent in a night's batches (`_batched`)
    waits hours on its batch, so it runs apart from that capacity and is not counted against it.
    Exact only under the claim lock (`take`). A parent between turns runs nothing, so it takes no
    room in its lane:
    its children run in theirs. A parent resumed for a turn needs room alone: it holds what it
    holds since its first claim, and a need that stopped holding since does not hold it back,
    as what waits on its holds would wait for it forever."""
    return f"(w.turns AND w.attempts > 0 OR {_holds_clear()} AND {_needs()}) AND {_room()}"


def admission() -> LiteralString:
    """Why a due item waits, using the claim's predicates in a read-only snapshot."""
    first = "NOT (w.turns AND w.attempts > 0)"
    return (
        f"CASE WHEN {first} AND NOT {_holds_clear()} THEN 'hold' "
        f"WHEN {first} AND NOT ({_needs()}) THEN 'need' WHEN NOT {_room()} THEN 'lane' END"
    )


# A hold that just ended, or the lane just acquiring a free slot, starts the
# eligibility clock then, even if the item was due hours ago. Look up the last
# matching release by index, both at admission and when explaining a queue.
RELEASED = f"""
LEFT JOIN LATERAL (
    SELECT CASE WHEN held >= room OR room IS NULL THEN 'hold' ELSE 'lane' END AS reason,
           greatest(held, room) AS at
    FROM (SELECT
        CASE WHEN w.batch_until IS NOT NULL THEN NULL
             WHEN {_batched("w")} IS NOT NULL THEN (SELECT eligible FROM night)
             ELSE (SELECT a.ended_at FROM work_attempts a WHERE a.freed_lane = w.lane
                   ORDER BY a.ended_at DESC LIMIT 1) END AS room,
        CASE WHEN NOT (w.turns AND w.attempts > 0) THEN (
            SELECT max((SELECT h.released_at FROM work_holds h
                        WHERE h.resource = wanted.resource AND h.released_at IS NOT NULL
                        AND (wanted.exclusive OR h.exclusive)
                        ORDER BY h.released_at DESC LIMIT 1))
            FROM work_holds wanted WHERE wanted.item_id = w.id) END AS held
        OFFSET 0) releases
) freed ON freed.at > greatest(w.submitted_at, w.queued_at, w.not_before)
"""


def _served(alias: LiteralString) -> LiteralString:
    """Whether item `alias` is one a process serves (`_serving`'s parameters): of its kinds,
    and of a kind it serves for some keys alone, of those keys."""
    return (
        f"{alias}.kind = ANY(%(kinds)s) AND (NOT {alias}.kind = ANY(%(limited)s) "
        f"OR ({alias}.kind, {alias}.key) IN "
        "(SELECT * FROM unnest(%(limited_kinds)s::text[], %(limited_keys)s::text[])))"
    )


def _serving(kinds: list[str], keys: Mapping[str, Collection[str]] | None) -> dict[str, Any]:
    """The parameters of `_served` for a process serving `kinds`, and of a kind in `keys` only
    those keys (an integration's deliveries, which only a process that loads it can run)."""
    limited = keys or {}
    pairs = [(kind, key) for kind in sorted(limited) for key in sorted(limited[kind])]
    return {
        "kinds": kinds,
        "limited": sorted(limited),
        "limited_kinds": [kind for kind, _ in pairs],
        "limited_keys": [key for _, key in pairs],
    }


def _item(row: dict[str, Any]) -> WorkItem:
    return WorkItem(
        id=row["id"],
        kind=row["kind"],
        key=row["key"],
        state=ItemState(row["state"]),
        not_before=row["not_before"],
        attempts=row["attempts"],
        scope=row["scope"],
        lease_token=row["lease_token"],
        lease_until=row["lease_until"],
        outcome=Outcome(row["outcome"]) if row["outcome"] else None,
        error=diagnostic(row["error"]) if row["error"] else row["error"],
        priority=row["priority"],
        result=_completion(row["result"]),
        cancel_asked=row["cancel_asked"],
        level=row["level"],
        parent=row["parent_id"],
        turns=row["turns"],
        run_id=row["run_id"],
        batch_until=row["batch_until"],
    )


async def notify(unit: WriteUnit, kind: str) -> None:
    """Wake the Work gates serving `kind` once the unit commits: what it wrote may have made a
    need of its items hold (`NEEDS`)."""
    await unit.execute("SELECT pg_notify(%s, %s)", (CHANNEL, kind))


_REMOVE_OBSOLETE_HOLDS = "DELETE FROM work_holds WHERE item_id = %s AND resource <> ALL(%s::text[])"
_SET_HOLDS = """
INSERT INTO work_holds (item_id, resource, exclusive)
SELECT %s, r, e FROM unnest(%s::text[], %s::boolean[]) AS t(r, e)
ON CONFLICT (item_id, resource) DO UPDATE SET exclusive = EXCLUDED.exclusive
WHERE work_holds.exclusive <> EXCLUDED.exclusive
"""


async def _hold(
    unit: WriteUnit, item_id: int, declaration: Declaration, key: str, *, fresh: bool = False
) -> None:
    """Replace the item's holds, retaining the last release of each continuing resource."""
    held = declaration.held(key)
    if not fresh:
        await unit.execute(_REMOVE_OBSOLETE_HOLDS, (item_id, list(held)))
    if held:
        await unit.execute(
            _SET_HOLDS,
            (item_id, list(held), [mode == Mode.EXCLUSIVE for mode in held.values()]),
        )


def _declaration(work: WorkClass) -> tuple[Declaration, dict[str, Any]]:
    """The declaration of `work`, and the columns an item of it is written with."""
    declaration = declared(work)
    if unknown := sorted(set(declaration.needs) - set(NEEDS)):
        raise UndeclaredWorkError(f"{work} needs {', '.join(unknown)}, which no condition names")
    return declaration, {
        "class": str(work),
        "lane": declaration.lane,
        "level": declaration.level,
        "priority": declaration.priority,
        "needs": list(declaration.needs),
    }


async def _declare(unit: WriteUnit, item_id: int, work: WorkClass, key: str) -> WorkItem:
    """Make the pending item of `key` one of class `work`: its lane, level, priority, needs and
    holds as `work` declares them. A resubmission that changes its class (the owner's request
    of an automatic pass): a batch deadline its earlier take gave it, kept as it was taken back
    (`batch_until`), goes, so its next take decides afresh as its class."""
    declaration, columns = _declaration(work)
    row = await (
        await unit.execute(
            "UPDATE work_items SET work_class = %(class)s, wanted_class = NULL, "
            "batch_until = NULL, lane = %(lane)s, level = %(level)s, "
            f"priority = %(priority)s, needs = %(needs)s WHERE id = %(id)s RETURNING {_COLUMNS}",
            columns | {"id": item_id},
        )
    ).fetchone()
    assert row is not None  # the caller holds it
    await _hold(unit, item_id, declaration, key)
    return _item(row)


async def _wanted(
    unit: WriteUnit, item_id: int, kind: str, key: str, wanted: str | None
) -> WorkItem | None:
    """The item, pending again (or a successor), takes the class a resubmission asked for while
    it ran, if any, and if this image declares it: the item as redeclared, else None."""
    if wanted is None:
        return None
    work = WorkClass.named(wanted)
    try:
        if work.kind != kind:
            raise UndeclaredWorkError(f"{work} is not of kind {kind}")
        return await _declare(unit, item_id, work, key)
    except UndeclaredWorkError:
        await unit.execute("UPDATE work_items SET wanted_class = NULL WHERE id = %s", (item_id,))
        return None


async def _conflict(unit: WriteUnit, item: int, held: Mapping[str, Mode]) -> str | None:
    """A resource the item `item` holds (`_holds_of`) in a mode that conflicts with `held`:
    exclusive on either side. None when there is none."""
    row = await (
        await unit.execute(
            f"SELECT c.resource FROM ({_holds_of('%(item)s')}) c "
            "WHERE c.resource = ANY(%(resources)s) "
            "AND (c.exclusive OR c.resource = ANY(%(only)s)) LIMIT 1",
            {
                "item": item,
                "resources": list(held),
                "only": [name for name, mode in held.items() if mode == Mode.EXCLUSIVE],
            },
        )
    ).fetchone()
    return None if row is None else row["resource"]


async def _check_parent(unit: WriteUnit, parent: int, held: Mapping[str, Mode]) -> None:
    """A child holding `held` holds nothing its parent holds in a conflicting mode: the parent
    holds it from its first claim to its end, so the child would wait for it forever
    (`ValueError`)."""
    if found := await _conflict(unit, parent, held):
        raise ValueError(f"a child of item {parent} would hold {found}, which it holds")


async def _check_children(unit: WriteUnit, parent: int, held: Mapping[str, Mode]) -> None:
    """A parent not yet started that takes a new class, holding `held`, holds nothing its open
    children hold in a conflicting mode, as `_check_parent` keeps a new child from it
    (`ValueError`)."""
    rows = await (
        await unit.execute(
            "SELECT id FROM work_items WHERE parent_id = %s AND state <> 'ended' ORDER BY id",
            (parent,),
        )
    ).fetchall()
    for r in rows:
        if found := await _conflict(unit, r["id"], held):
            raise ValueError(f"item {parent} would hold {found}, which its child {r['id']} holds")


async def submit(
    unit: WriteUnit,
    work: WorkClass,
    key: str,
    *,
    scope: dict[str, Any] | None = None,
    not_before: datetime | None = None,
    lasting: bool = False,
    parent: int | None = None,
    turns: bool = False,
    _ensure: bool = False,
) -> WorkItem:
    """Submit the work `key` of class `work`, to run no earlier than `not_before` (now when not
    given), as its class declares (`core.work.declared`; `UndeclaredWorkError` for a class with
    no declaration): in its lane, in line among the items due by its level and then its
    priority, the lowest first, admitted once nothing running holds what conflicts with its
    holds and its needs hold (`take`). Returns the item. A new item is the child of item
    `parent`, when given; with `turns`, it is a parent run in turns (`jobs.orchestrator`),
    which holds what it holds from its first take to its end, between turns too, so its
    children hold nothing it holds (`ValueError`).

    A key is the work within its kind (a pass's id, an integration's name). A submission whose
    key is still open is the same item, and its scope stays: a pending one is brought forward
    to `not_before` when that is sooner, and takes `work`'s declaration when that is more
    urgent (its level and priority), with its lane and holds (the owner's request of an
    automatic pass); a running one keeps what it holds and is marked as resubmitted, wanted
    again at `not_before` (the sooner of two such submissions) and as the more urgent class,
    so work asked for while it ran is not lost: when that run ends, a fresh item takes the key
    (`end`), or the item itself runs again (`again`, `take_back`), as that class. A parent
    started, running or between turns, is a running one, but for its `not_before`, its next
    turn's: what it asks for is a fresh item once the parent ends, which it keeps through its
    turns, so the parent holds what it held from its first claim to its end. A child's new
    class holds nothing its parent holds (`ValueError`), as a new child does. A `lasting`
    key, a scheduled occurrence's (the fire time), holds for good: once submitted, it returns
    its item, pending, running or ended, unchanged, and never runs it again.

    The open item's row is locked `FOR NO KEY UPDATE` before its state is read, so a claim or a
    settling of it in flight is waited for and the item returned is as it stands. That lock
    does not wait for a unit fenced on the item, which holds it `FOR KEY SHARE`: the item's own
    unit may submit its key, as a delivery arranging its next turn does, and a submitter holding
    a paper lock that unit waits for does not deadlock with it."""
    declaration, columns = _declaration(work)
    params = columns | {
        "kind": work.kind,
        "key": key,
        "scope": Jsonb({} if scope is None else scope),
        "at": not_before,
        "lasting": lasting,
        "parent": parent,
        "turns": turns,
    }
    # A key found free may be taken by a concurrent insert before ours, or the item found may end
    # and hand its key to a successor while we wait for its row: either way it is looked up
    # again, until a row is locked or ours is inserted. Each turn follows a commit elsewhere.
    while True:
        row = await (
            await unit.execute(
                f"SELECT {_COLUMNS}, lasting FROM work_items "
                f"WHERE kind = %(kind)s AND key = %(key)s AND {_TAKEN} FOR NO KEY UPDATE",
                params,
            )
        ).fetchone()
        if row is None:
            if parent is not None:
                await _check_parent(unit, parent, declaration.held(key))
            inserted = await (
                await unit.execute(
                    "INSERT INTO work_items (kind, key, scope, not_before, lane, "
                    "lasting, priority, level, needs, work_class, parent_id, turns) "
                    "VALUES (%(kind)s, %(key)s, %(scope)s, "
                    "COALESCE(%(at)s::timestamptz, now()), %(lane)s, "
                    "%(lasting)s, %(priority)s, %(level)s, %(needs)s, %(class)s, %(parent)s, "
                    f"%(turns)s) ON CONFLICT (kind, key) WHERE {_TAKEN} DO NOTHING "
                    f"RETURNING {_COLUMNS}",
                    params,
                )
            ).fetchone()
            if inserted is None:
                continue
            await _hold(unit, inserted["id"], declaration, key, fresh=True)
            await notify(unit, work.kind)
            return _item(inserted)
        if row["state"] == "ended" or row["lasting"]:
            return _item(row)
        urgent = declaration.order < (row["level"], row["priority"])
        started = row["turns"] and row["attempts"] > 0
        if urgent and row["parent_id"] is not None:
            await _check_parent(unit, row["parent_id"], declaration.held(key))
        if urgent and row["turns"] and not started:
            await _check_children(unit, row["id"], declaration.held(key))
        if row["state"] == "pending" and not started:
            found = _item(row)
            if urgent:
                found = await _declare(unit, row["id"], work, key)
            if not _ensure:
                sooner = await (
                    await unit.execute(
                        "UPDATE work_items SET "
                        "not_before = LEAST(not_before, COALESCE(%(at)s::timestamptz, now())) "
                        "WHERE id = %(id)s AND not_before > COALESCE(%(at)s::timestamptz, now()) "
                        f"RETURNING {_COLUMNS}",
                        {"id": row["id"], "at": not_before},
                    )
                ).fetchone()
                if sooner is not None:
                    found = _item(sooner)
            if found != _item(row):
                await notify(unit, work.kind)
            return found
        # Running, or a parent started: it keeps what it holds until it ends. A more urgent
        # class is wanted of its successor, or of an item not run in turns once it is pending
        # again (`_wanted`); its level and priority say so already, as the image before
        # declared work reads them. A parent's `not_before` stays its next turn's: when its
        # successor is wanted is kept apart (`wanted_at`, the sooner of two such submissions).
        sets: list[LiteralString] = []
        if urgent:
            sets.append("wanted_class = %(class)s, level = %(level)s, priority = %(priority)s")
        if not _ensure and started:
            sets.append(
                "wanted_at = LEAST(COALESCE(%(at)s::timestamptz, now()), "
                "CASE WHEN resubmitted THEN wanted_at END), resubmitted = true"
            )
        elif not _ensure:
            sets.append(f"not_before = {_WANTED}, resubmitted = true")
        if not sets:
            return _item(row)
        marked = await (
            await unit.execute(
                f"UPDATE work_items SET {', '.join(sets)} WHERE id = %(id)s RETURNING {_COLUMNS}",
                params | {"id": row["id"]},
            )
        ).fetchone()
        assert marked is not None  # locked above
        return _item(marked)


async def ensure(
    unit: WriteUnit,
    work: WorkClass,
    key: str,
    *,
    not_before: datetime | None = None,
) -> WorkItem:
    """Make sure the work `key` of class `work` has an open item: submit one when it has none,
    as `submit` would, and otherwise keep the open item's time, state and whether it was
    resubmitted, giving it only `work`'s declaration when that is more urgent, as a
    resubmission does (a running one, once it is pending again). What a process that starts
    serving a kind runs for the work it finds open (a pass's item,
    `store.fulltext.submit_open`): finding an item is no reason to run it sooner, nor again.

    What it reconciles after a rollback to the image before the gate and an upgrade again
    (docs/plans/a2-work-gate.md, "Rollback is a handoff of live work"): work the old image
    queued has no item, and gets one here; work it made more urgent (an automatic Deep pass the
    owner requested, whose priority the old image raised on the pass alone) has its item made
    the owner's request to match, so it does not wait behind automatic items. An item it keeps
    needs nothing more: a running one, its `serve` stopped, is taken back once its lease lapses
    (`take`); a pending one waits no longer than the claim, the retry or the pause it was set to
    wait for, then decides afresh (finding its pass done, say, if the old image worked it)."""
    return await submit(unit, work, key, not_before=not_before, _ensure=True)


async def hold(unit: WriteUnit, item_id: int) -> None:
    """Lock a row for update beside lease fences. Take a step before its parent."""
    await _hold_parent(unit, item_id)


async def merge_scope(unit: WriteUnit, item_id: int, values: dict[str, Any]) -> None:
    """Add `values` to the item's scope, holding its row: inputs a parent fixed in its first turn,
    which its later turns read back (`jobs.orchestrator.Turn.fixed`), in its turn's unit; what
    the night's passes step counted once (`store.fulltext.night_swept`)."""
    await unit.execute(
        "UPDATE work_items SET scope = scope || %s WHERE id = %s", (Jsonb(values), item_id)
    )


async def retire_steps(unit: WriteUnit, parent_id: int) -> int:
    """In the turn of a parent whose owner asked to cancel it: its own steps (children keyed by
    it, `jobs.orchestrator.Turn.submit`) still pending end failed (`CANCELLED`), never to start;
    returns how many of them still run, asked to cancel with it (`cancel`) and stopping, whose
    ends wake it (`_fan_in`)."""
    await unit.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'failed', error = %s, ended_at = now(), "
        "resubmitted = false WHERE parent_id = %s AND state = 'pending' AND key LIKE %s",
        (CANCELLED, parent_id, f"{parent_id}:%"),
    )
    row = await (
        await unit.execute(
            "SELECT count(*) AS running FROM work_items WHERE parent_id = %s "
            "AND state = 'running' AND key LIKE %s",
            (parent_id, f"{parent_id}:%"),
        )
    ).fetchone()
    assert row is not None  # a count has its row
    return row["running"]


async def end_unstarted(unit: WriteUnit, kind: str, result: Any) -> int:
    """End done, with `result`, the items of `kind` pending that were never taken: scheduled
    fires whose schedule is off now, which run nothing. One the image before had taken
    (`EARLIER_ATTEMPT`) was started, and goes on. Each frees its lasting key (renamed by its
    id), so the schedule turned on again before that fire's time submits it afresh rather than
    find it ended. Returns how many."""
    found = await unit.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done', result = %s, ended_at = now(), "
        "resubmitted = false, key = key || ' (not run ' || id || ')' "
        "WHERE kind = %s AND state = 'pending' AND attempts = 0 AND NOT scope ? %s",
        (Jsonb(result), kind, EARLIER_ATTEMPT),
    )
    if found.rowcount:
        await notify(unit, kind)
    return found.rowcount


# In the scope of a nightly the image before A3's P3 had taken, made a parent (`earlier_nightlies`).
EARLIER_ATTEMPT = "earlier_attempt"


async def earlier_nightlies(unit: WriteUnit) -> int:
    """Make the open nightly items an image before A3's P3 submitted (`turns` false: a fire, the
    CLI's) parents run in turns, of the class this image declares for them (its lane, level,
    and holds), before any is served: on upgrade, and after a rollback and an upgrade again.
    Each starts afresh, pending with no turn run, no claim and no run of its own, due now if a
    stop left it running: it holds what it holds from its first claim, so two the image before
    left claimed under holds of their own (a fire's `nightly`, a CLI nightly's own) never hold
    `nightly` at once. One the image before had taken keeps that in its scope
    (`EARLIER_ATTEMPT`), so a fire it started is not dropped as too late for its catch-up, nor
    for the schedule turned off since (`jobs.scheduler.unserved`, `end_unstarted`). Returns how
    many it changed."""
    rows = await (
        await unit.execute(
            "UPDATE work_items SET turns = true, state = 'pending', attempts = 0, "
            "lease_token = NULL, lease_until = NULL, run_id = NULL, resubmitted = false, "
            "not_before = CASE WHEN state = 'running' THEN LEAST(not_before, now()) "
            "ELSE not_before END, scope = CASE WHEN attempts > 0 "
            "THEN scope || jsonb_build_object(%s::text, true) ELSE scope END "
            "WHERE kind = ANY(%s) AND state <> 'ended' AND NOT turns RETURNING id, kind, key",
            (EARLIER_ATTEMPT, list(NIGHTLIES)),
        )
    ).fetchall()
    parents = {w.kind: w for w in classes.NIGHTLY_PARENTS}
    for r in rows:
        await _declare(unit, r["id"], parents[r["kind"]], r["key"])
    return len(rows)


async def night_grading(unit: ReadUnit) -> bool:
    """Whether a nightly has started and not yet ended its grade step: what it is still due to
    grade, it grades (`jobs.steps.grade`, which leaves those papers alone in a re-run). Read by
    the started parents' index (`work_items_started`)."""
    row = await (
        await unit.execute(
            "SELECT EXISTS (SELECT 1 FROM work_items n WHERE n.kind = ANY(%(nightlies)s) "
            "AND n.turns AND n.state <> 'ended' AND n.attempts > 0 AND n.cancel_asked IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM work_items g WHERE g.parent_id = n.id "
            "AND g.kind = %(grade)s AND g.state = 'ended')) AS grading",
            {"nightlies": list(NIGHTLIES), "grade": classes.step("grade").kind},
        )
    ).fetchone()
    assert row is not None  # a SELECT of a value has its row
    return row["grading"]


async def forget_resubmission(unit: WriteUnit, item: WorkItem) -> None:
    """Forget the submissions of the running item's key made while it ran, its row locked to
    the end of the unit, which is the item's own (fenced on it): a Worker that reads what
    stands after this, and submits its key in the same unit if it wants another run, alone
    decides when that run is (a delivery arranging its next turn). A submission that commits
    after this unit is kept."""
    await unit.execute(
        "UPDATE work_items SET resubmitted = false, wanted_class = NULL "
        "WHERE id = %s AND state = 'running'",
        (item.id,),
    )


async def done_elsewhere(
    unit: WriteUnit, kind: str, key: str, *, besides: int | None = None, error: str | None = None
) -> None:
    """The work `key` of `kind` was done elsewhere (a pass worked inline, by a re-run or
    `litwatch fulltext`), or is no longer wanted (a pass withdrawn, `store.fulltext.withdraw`):
    its pending item ends done, with nothing left to do, its parent's wait released if that
    makes it over (`_fan_in`). Keep the executing item and pass failure on the retired item.
    A running one other than `besides` (the caller's own item)
    is wanted again at once, so a Worker that is about to have it wait looks again first, and
    finds the work done. In the unit that did the work.

    Its row is locked as `submit` locks it, and its state read after, in a statement of its
    own: a take or a settling in flight is waited for. One found ended meanwhile may have handed
    its key to a successor, which is looked up again."""
    while True:
        found = await (
            await unit.execute(
                f"SELECT id FROM work_items WHERE kind = %s AND key = %s AND {_TAKEN} "
                "AND NOT lasting",
                (kind, key),
            )
        ).fetchone()
        if found is None or found["id"] == besides:
            return
        await unit.execute(
            "SELECT 1 FROM work_items WHERE id = %s FOR NO KEY UPDATE", (found["id"],)
        )
        row = await (
            await unit.execute(
                "SELECT state, parent_id FROM work_items WHERE id = %s", (found["id"],)
            )
        ).fetchone()
        assert row is not None  # items are never deleted
        evidence = (Jsonb({"executed_by": besides} if besides else {}), _stored(error), found["id"])
        if row["state"] == "pending":
            await unit.execute(
                "UPDATE work_items SET state = 'ended', outcome = 'done', ended_at = now(), "
                "progress = progress || %s, service_error = coalesce(%s, service_error) "
                "WHERE id = %s",
                evidence,
            )
            if row["parent_id"] is not None:
                await _hold_parent(unit, row["parent_id"])
                await _fan_in(unit, row["parent_id"])
            return
        if row["state"] == "running":
            await unit.execute(
                "UPDATE work_items SET resubmitted = true, not_before = now(), "
                "progress = progress || %s, service_error = coalesce(%s, service_error) "
                "WHERE id = %s",
                evidence,
            )
            return


async def take_back(
    unit: WriteUnit, kinds: list[str], keys: Mapping[str, Collection[str]] | None = None
) -> list[WorkItem]:
    """Put the running items of `kinds` (and of a kind in `keys`, only those keys) whose lease
    expired back to pending, to be taken again at once in the place in line they had (a
    resubmission's later wish included, and its class, but a parent's, which keeps both for
    its successor): their worker died or lost the database. One whose row a unit holds (one
    fenced on it, or a settling) is left for a later call. Returns those taken back, as they
    stand.

    A command's item whose lease expired ends failed instead, whatever it holds
    (`_retire_commands`): it is not tried again, but for a parent (`tried_once`). So does a
    delivery turn, pending or with its lease expired, for an integration none of the delivery
    `keys` names (`_retire_unserved`)."""
    params = _serving(kinds, keys)
    await _retire_commands(unit)
    await _retire_unserved(unit, keys or {})
    rows = await (
        await unit.execute(
            "UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL, "
            "attempt_outcome = 'interrupted', wait_reason = 'lease_expired', "
            f"not_before = LEAST(not_before, now()), {_KEPT} "
            f"WHERE id IN (SELECT id FROM work_items w WHERE {_served('w')} "
            "AND (w.kind NOT LIKE %(commands)s OR w.turns) "
            "AND state = 'running' AND lease_until < now() FOR UPDATE SKIP LOCKED) "
            f"RETURNING {_COLUMNS}, wanted_class",
            params | {"commands": COMMANDS},
        )
    ).fetchall()
    taken = []
    for r in rows:
        wanted = None if r["turns"] else r["wanted_class"]
        taken.append(await _wanted(unit, r["id"], r["kind"], r["key"], wanted) or _item(r))
    return taken


async def _retire_unserved(unit: WriteUnit, keys: Mapping[str, Collection[str]]) -> None:
    """End failed (`UNSERVED`) the delivery turns, when `keys` names the integrations delivered
    to, of every other integration: pending, or running with its lease expired. Under D4 this
    process is the one `serve`, so no one would take them: a turn for an integration it does
    not deliver to (no longer configured, or reacting to no event), left by an earlier image
    or configuration. One running under a live lease is left until it lapses; one a unit
    holds, for a later call."""
    if DELIVERY not in keys:
        return
    await unit.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'failed', ended_at = now(), "
        "attempt_outcome = 'interrupted', wait_reason = 'unserved', "
        "error = %(error)s, lease_token = NULL, lease_until = NULL, resubmitted = false "
        "WHERE id IN (SELECT id FROM work_items WHERE kind = %(kind)s "
        "AND key <> ALL(%(keys)s) AND (state = 'pending' "
        "OR (state = 'running' AND lease_until < now())) FOR UPDATE SKIP LOCKED)",
        {"kind": DELIVERY, "keys": sorted(keys[DELIVERY]), "error": UNSERVED},
    )


async def _retire_commands(unit: WriteUnit) -> None:
    """End failed the CLI commands' items (`tried_once`) whose lease expired, which no process
    runs again: their `serve` is gone (`STOPPED`, or `CANCELLED` when the owner's cancel was
    asked first). Each holds what it holds (`deep`, `publications`) until then."""
    retired = await (
        await unit.execute(
            "UPDATE work_items SET state = 'ended', outcome = 'failed', ended_at = now(), "
            "attempt_outcome = 'interrupted', wait_reason = 'lease_expired', "
            "error = CASE WHEN cancel_asked IS NOT NULL THEN %(cancelled)s ELSE %(stopped)s END, "
            "lease_token = NULL, lease_until = NULL, resubmitted = false "
            "WHERE id IN (SELECT id FROM work_items c WHERE c.kind LIKE %(commands)s "
            "AND NOT c.turns AND c.state = 'running' AND c.lease_until < now() "
            "FOR UPDATE SKIP LOCKED) "
            "RETURNING kind",
            {"commands": COMMANDS, "stopped": STOPPED, "cancelled": CANCELLED},
        )
    ).fetchall()
    for kind in sorted({r["kind"] for r in retired}):
        await notify(unit, kind)  # their holds are free, their commands are told


async def take(
    unit: WriteUnit,
    kinds: list[str],
    lease: timedelta,
    keys: Mapping[str, Collection[str]] | None = None,
) -> WorkItem | None:
    """Claim the pending item of `kinds` (and of a kind in `keys`, only those keys) that is due
    (`_due`) and may be admitted (`_admitted`: no conflicting hold, room in its lane, its needs
    holding), of the lowest level, then priority, then the one that has waited longest past its
    `not_before`. None when there is none. Once claimed it holds all it holds.

    Claims run one at a time: each first takes the claim lock (`work_claims`' one row, to this
    unit's commit), then decides in a statement of its own, walking the line of pending items in
    order (`work_items_line`) up to the first it may admit, which sees every claim committed
    while it waited for the lock: nothing claims between that decision and the commit, so a
    lane is never overfilled and a hold never won twice. The decision reads its candidate's
    row, and what it holds, as they stood when it began; a resubmission that committed before
    the row was locked may have redeclared it since, so once locked it is decided again, in a
    statement of its own, and passed over when it may no longer be admitted. The lease it is
    given is stamped by `stamp`, in the same unit: this claim may have waited for the lock.

    The decision made again also says whether the item runs to a night's batch deadline
    (`_batched`, D2), which its lease carries (`batch_until`): decided once, as it is admitted, and
    read by its Worker; an item taken back once its lease lapsed keeps it."""
    params = {**_serving(kinds, keys), "lease": lease}
    await unit.lock_row("SELECT 1 FROM work_claims FOR UPDATE")
    passed: list[int] = []
    while True:
        found = await (
            await unit.execute(
                f"WITH {_WITH} SELECT id FROM work_items w WHERE {_served('w')} "
                "AND state = 'pending' AND not_before <= now() AND id <> ALL(%(passed)s) "
                f"AND {_admitted()} "
                "ORDER BY level, priority, not_before, id LIMIT 1 FOR UPDATE SKIP LOCKED",
                params | {"passed": passed},
            )
        ).fetchone()
        if found is None:
            return None
        still = await (
            await unit.execute(
                f"WITH {_WITH} SELECT {_batched('w')} AS batch_until, freed.reason, "
                "greatest(w.submitted_at, w.queued_at, w.not_before, freed.at) AS eligible "
                f"FROM work_items w {RELEASED} "
                f"WHERE w.id = %(id)s AND w.state = 'pending' AND {_admitted()}",
                {"id": found["id"]},
            )
        ).fetchone()
        if still is not None:
            break
        passed.append(found["id"])
    row = await (
        await unit.execute(
            "UPDATE work_items SET state = 'running', lease_token = gen_random_uuid(), "
            "started_at = clock_timestamp(), recorded_attempts = recorded_attempts + 1, "
            "wait_reason = coalesce(%(reason)s, wait_reason, "
            "CASE WHEN attempts = 0 AND not_before > submitted_at THEN 'schedule' END), "
            "eligible_at = %(eligible)s, "
            f"lease_until = now() + %(lease)s, attempts = attempts + 1, {_KEPT}, "
            f"batch_until = %(batch_until)s WHERE id = %(id)s RETURNING {_COLUMNS}",
            params | {"id": found["id"], **still},
        )
    ).fetchone()
    assert row is not None  # locked above
    return _item(row)


async def stamp(unit: WriteUnit, item: WorkItem, lease: timedelta) -> WorkItem:
    """Start the lease now, after `take` recorded admission and the attempt in this unit."""
    row = await (
        await unit.execute(
            f"UPDATE work_items SET lease_until = c.at + %s "
            f"FROM (SELECT clock_timestamp() AS at) c WHERE id = %s RETURNING {_COLUMNS}",
            (lease, item.id),
        )
    ).fetchone()
    assert row is not None  # claimed in this unit
    return _item(row)


async def _held(
    unit: WriteUnit, item_id: int, token: UUID, *, live: bool, lock: LiteralString = "FOR UPDATE"
) -> dict[str, Any] | None:
    """Lock the item's row (`lock`) and say whether `token` holds it, its lease unexpired with
    `live`: when it does, the clock's reading (`at`), whether the item was resubmitted and as
    which class (`wanted_class`), its parent and whether it runs in turns; None when it does
    not."""
    await unit.lock_row(f"SELECT 1 FROM work_items WHERE id = %s {lock}", (item_id,))
    row = await (
        await unit.execute(
            "SELECT c.at, w.resubmitted, w.wanted_class, w.cancel_asked, w.parent_id, w.turns, "
            "COALESCE(w.lease_token = %s AND (NOT %s OR w.lease_until > c.at), false) AS held "
            "FROM work_items w, (SELECT clock_timestamp() AS at) c WHERE w.id = %s",
            (token, live, item_id),
        )
    ).fetchone()
    return row if row and row["held"] else None


def _settling(in_turn: bool) -> LiteralString:
    """The lock that settles an item: `FOR UPDATE`, which waits for a unit fenced on it (`FOR
    KEY SHARE`, its Worker's) to end. A parent settled in its own turn takes `FOR NO KEY UPDATE`,
    as the turn holds it already (`lock_parent`): upgrading would wait on the key share a unit
    adopting or submitting one of its children takes, while that unit, ending another child,
    waits for the parent's row (`_hold_parent`), a deadlock. Nothing else is fenced on a parent:
    its Worker's only units are its turns, each settling it itself."""
    return "FOR NO KEY UPDATE" if in_turn else "FOR UPDATE"


async def renew(
    unit: WriteUnit,
    item_id: int,
    token: UUID,
    lease: timedelta,
    *,
    provider_until: datetime | None = None,
) -> bool:
    """Renew the lease `token` on the item for `lease` from now. False when it is no longer
    held: it expired or was taken back. Its lock, `FOR NO KEY UPDATE`, goes beside a unit fenced
    on the item (`FOR KEY SHARE`: its Worker's, which may wait on a lock of its own); a unit
    holding the row for a change raises `LockNotAvailable` at once instead of being waited for,
    so a renewal never holds one of the Work gate's few connections while it waits."""
    held = await _held(unit, item_id, token, live=True, lock="FOR NO KEY UPDATE NOWAIT")
    if held is None:
        return False
    await unit.execute(
        """
        UPDATE work_items SET lease_until = %(now)s::timestamptz + %(lease)s,
            active_since = CASE WHEN %(until)s::timestamptz IS NULL
                AND provider_until + CASE WHEN kind='links' THEN interval '0'
                    ELSE interval '30 minutes' END > %(now)s
                THEN %(now)s ELSE active_since END,
            provider_until = %(until)s
        WHERE id = %(item)s
        """,
        {"now": held["at"], "lease": lease, "until": provider_until, "item": item_id},
    )
    return True


async def end(
    unit: WriteUnit,
    item: WorkItem,
    outcome: Outcome,
    *,
    error: str | None = None,
    reason: str | None = None,
    cost: Decimal | None = None,
    result: Any = None,
    live: bool = True,
    in_turn: bool = False,
) -> bool:
    """End the item held under its lease, with `outcome` (and `result`, a command's outcome,
    which its command shows). The lease must be unexpired but without `live`, which is for an
    item whose Worker has stopped (a command's, which the gate ends rather than give back as it
    stops). An item ended as stopped (`STOPPED`) whose owner's cancel was asked first ends
    `CANCELLED`, so its command does not submit it again. One resubmitted while it ran ends as
    itself, its record kept, and a fresh pending item takes its key, with its scope and its
    declaration (the class the resubmission asked for, when it asked for one), wanted when the
    resubmission asked; a child's successor is its parent's child, in its place in the parent's
    current wait (`_follow`). A child's end releases its parent's wait
    when it is over (`_fan_in`). `in_turn` is for a parent its own turn settles (`_settling`).
    False when the lease is no longer held: the item is not this worker's to settle."""
    assert item.lease_token is not None  # a taken item has its lease
    held = await _held(unit, item.id, item.lease_token, live=live, lock=_settling(in_turn))
    if held is None:
        return False
    if held["cancel_asked"] is not None and (error or "").startswith(STOPPED):
        error = CANCELLED  # the owner's cancel, committed first, is what ended it
    attempt = outcome.value
    if error == CANCELLED:
        attempt, reason = "cancelled", "cancelled"
    elif error == STOPPED:
        attempt, reason = "interrupted", "stopped"
    elif outcome == Outcome.FAILED and reason is None:
        reason = "worker"
    kept = None if result is None else Jsonb(_completion(result))
    await unit.execute(
        "UPDATE work_items SET state = 'ended', outcome = %s, error = %s, cost = %s, "
        "result = %s, ended_at = %s, lease_token = NULL, lease_until = NULL, "
        "attempt_outcome = %s, wait_reason = %s, resubmitted = false WHERE id = %s",
        (
            outcome,
            _stored(error),
            cost,
            kept,
            held["at"],
            attempt,
            classes.reason_code(reason),
            item.id,
        ),
    )
    parent = held["parent_id"]
    if parent is not None:
        await _hold_parent(unit, parent)  # before the successor's insert takes its key share
    if held["resubmitted"]:
        successor = await (
            await unit.execute(
                "INSERT INTO work_items (kind, key, scope, lane, not_before, priority, "
                "level, needs, work_class, parent_id, turns) SELECT kind, key, scope, "
                "lane, CASE WHEN turns THEN COALESCE(wanted_at, now()) ELSE not_before END, "
                "priority, level, needs, work_class, parent_id, turns "
                "FROM work_items WHERE id = %s RETURNING id",
                (item.id,),
            )
        ).fetchone()
        assert successor is not None  # the insert returns it
        await unit.execute(
            "INSERT INTO work_holds (item_id, resource, exclusive) "
            "SELECT %s, resource, exclusive FROM work_holds WHERE item_id = %s",
            (successor["id"], item.id),
        )
        await _wanted(unit, successor["id"], item.kind, item.key, held["wanted_class"])
        if parent is not None:
            await _follow(unit, parent, item.id, successor["id"])
    if parent is not None:
        await _fan_in(unit, parent)
    await notify(unit, item.kind)
    return True


_SERVICE_FAILURE = """
WITH failed AS (
    UPDATE work_items w SET
        service_error = CASE WHEN %(attempt_only)s THEN w.service_error ELSE %(error)s END,
        progress = CASE WHEN EXISTS (
            SELECT FROM work_attempts a WHERE a.work_id=w.id AND a.attempt=w.attempts
                AND a.service_error IS NOT NULL
        ) THEN progress ELSE progress || jsonb_build_object('service_failures',
            coalesce((progress->>'service_failures')::int, 0) + 1) END
    WHERE id = %(id)s AND lease_token = %(lease)s
    RETURNING id, attempts
)
UPDATE work_attempts a SET service_error = %(error)s FROM failed f
WHERE a.work_id = f.id AND a.attempt = f.attempts
"""

_SERVICE_RECOVERY = """
UPDATE work_items SET recovered_at = now(), service_error = NULL,
    progress = CASE WHEN service_error IS NULL THEN progress ELSE
        progress || jsonb_build_object('service_recoveries',
            coalesce((progress->>'service_recoveries')::int, 0) + 1) END
WHERE id = %(id)s AND lease_token = %(lease)s
  AND (service_error IS NOT NULL OR %(resolved)s)
"""


async def service_result(
    unit: WriteUnit,
    kind: str,
    key: str,
    error: str | None,
    *,
    resolved: bool = False,
    attempt_only: bool = False,
) -> None:
    """Commit a service result with its own claim, separately from lease settlement.

    A retry can reuse the interrupted item. Only a real result clears its earlier failure.
    A delivery can also resolve a cursor blocked by a different item (`resolved`).
    A retryable outage or one failure among many results belongs to the attempt alone.
    The gate owns the retry streak.
    """
    active = current_work()
    if active is None or active.item.kind != kind or active.item.key != key:
        return
    item = active.item
    params = {"id": item.id, "lease": item.lease_token}
    if error is not None:
        await unit.execute(
            _SERVICE_FAILURE, params | {"error": stored(error), "attempt_only": attempt_only}
        )
    elif resolved or item.attempts > 1:
        await unit.execute(_SERVICE_RECOVERY, params | {"resolved": resolved})


def _stored(error: str | None) -> str | None:
    """An error as stored: at most 2000 characters, without NULs, which text columns refuse."""
    return None if error is None else stored(error)


async def again(
    unit: WriteUnit,
    item: WorkItem,
    not_before: datetime | None = None,
    *,
    after: timedelta | None = None,
    reason: str | None = None,
    failed: bool = False,
    live: bool = True,
    in_turn: bool = False,
) -> bool:
    """Put the item, held under its lease, back to pending, to run again no earlier than
    `not_before`, or `after` this unit found it held, by the database's clock (sooner if it
    was resubmitted meanwhile, and as the class it asked for, but for a parent run in turns,
    which keeps both for its successor); when neither is given, at once, in the place in line
    it had (its `not_before`, as `take_back` keeps it); its next take decides afresh whether it
    runs to a night's batch deadline (`batch_until`), but for one given back as its Worker
    stopped, which keeps it as `take_back` does, its calls maybe still in that batch. The lease
    must be unexpired but without `live`, which is for an item whose Worker has stopped (the gate
    giving it back as it stops). A command's item whose owner asked to cancel it ends
    `CANCELLED` instead, as it would have at its next claim (`tried_once`); a parent's never
    does, as only its own turn closes what it opened with its end: it is wanted at once, so its
    next turn ends it (`jobs.orchestrator`), unless the turn saw the cancel (`item.cancel_asked`,
    as the turn read it under its lock), which then waits for its steps to stop
    (`retire_steps`) or, given back (a retryable failure, `serve` stopping), as asked. `in_turn`
    is for a parent its own turn settles (`_settling`). False when the lease is no longer
    held. The attempt's `reason` and `failed` flag describe this transition only and never
    change the retry time."""
    assert item.lease_token is not None  # a taken item has its lease
    held = await _held(unit, item.id, item.lease_token, live=live, lock=_settling(in_turn))
    if held is None:
        return False
    if held["cancel_asked"] is not None and held["turns"] and item.cancel_asked is None:
        not_before, after = held["at"], None
    elif held["cancel_asked"] is not None and tried_once(item):
        await unit.execute(
            "UPDATE work_items SET state = 'ended', outcome = 'failed', error = %s, "
            "attempt_outcome = 'cancelled', wait_reason = 'cancelled', "
            "ended_at = %s, lease_token = NULL, lease_until = NULL, resubmitted = false "
            "WHERE id = %s",
            (CANCELLED, held["at"], item.id),
        )
        await notify(unit, item.kind)
        return True
    if after is not None:
        not_before = held["at"] + after
    if not live:
        attempt, reason = "interrupted", "stopped"
    elif failed or after is not None:
        attempt, reason = "retry", classes.reason_code(reason) or "retry"
    elif in_turn:
        attempt, reason = "turn", "turn"
    else:
        attempt, reason = "wait", classes.reason_code(reason) or "wait"
    wanted = "LEAST(not_before, now())" if not_before is None else _WANTED
    await unit.execute(
        f"UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL, "
        "batch_until = CASE WHEN %(live)s THEN NULL ELSE batch_until END, "
        "attempt_outcome = %(attempt)s, wait_reason = CASE WHEN %(attempt)s = 'turn' "
        "AND EXISTS (SELECT 1 FROM work_waits WHERE parent_id = %(id)s AND released IS NULL) "
        "THEN 'children' ELSE %(reason)s END, "
        f"not_before = {wanted}, {_KEPT} WHERE id = %(id)s",
        {"at": not_before, "id": item.id, "live": live, "attempt": attempt, "reason": reason},
    )
    if not held["turns"]:
        await _wanted(unit, item.id, item.kind, item.key, held["wanted_class"])
    await notify(unit, item.kind)
    return True


async def wait_seconds(
    unit: ReadUnit, kinds: list[str], keys: Mapping[str, Collection[str]] | None = None
) -> float | None:
    """Seconds until something of `kinds` (and of a kind in `keys`, only those keys) changes
    without a notification: a pending item that could be admitted as things stand (`_admitted`)
    comes to its `not_before`, or a running one's lease expires. None when nothing waits; 0 or
    less when it is due already."""
    row = await (
        await unit.execute(
            f"WITH {_WITH} SELECT EXTRACT(EPOCH FROM LEAST("
            "(SELECT w.not_before FROM work_items w "
            f"WHERE {_served('w')} AND w.state = 'pending' AND {_admitted()} "
            "ORDER BY w.not_before LIMIT 1), "
            "(SELECT min(l.lease_until) FROM work_items l "
            f"WHERE {_served('l')} AND l.state = 'running')) - now())::float AS seconds",
            _serving(kinds, keys),
        )
    ).fetchone()
    assert row is not None  # an aggregate has its row
    return row["seconds"]


async def relevel(unit: WriteUnit) -> None:
    """Give every open item the level it stands at (`core.work.level_of`: from its kind and its
    priority as they are now), as `serve` starts, before it submits or takes anything: the
    image before declared work, run after a rollback, writes items with no class or level (0)
    and raises a pass's priority (an automatic Deep pass it makes the owner's) without its class
    or level, so its rows would stand out of order."""
    rows = await (
        await unit.execute(
            "SELECT DISTINCT kind, priority, work_class FROM work_items WHERE state <> 'ended'"
        )
    ).fetchall()
    for r in rows:
        await unit.execute(
            "UPDATE work_items SET level = %s WHERE state <> 'ended' AND kind = %s "
            "AND priority = %s AND work_class IS NOT DISTINCT FROM %s AND level <> %s",
            (
                level := level_of(r["kind"], r["priority"], r["work_class"]),
                r["kind"],
                r["priority"],
                r["work_class"],
                level,
            ),
        )


async def link_run(unit: WriteUnit, item: WorkItem, run_id: int) -> None:
    """Record that the running item works the run `run_id` (a job's chunk, on the job's run, or
    a parent's turn, on the run it owns across its turns): the run is alive by this claim of
    the item, while its lease is (`store.runs.ALIVE`), and no longer by an earlier chunk's; a
    parent's run, while the parent has not ended. In the item's own unit."""
    await unit.execute("UPDATE work_items SET run_id = %s WHERE id = %s", (run_id, item.id))
    await unit.execute("UPDATE runs SET lease_token = %s WHERE id = %s", (item.lease_token, run_id))


async def get(unit: ReadUnit, item_id: int) -> WorkItem | None:
    row = await (
        await unit.execute(f"SELECT {_COLUMNS} FROM work_items WHERE id = %s", (item_id,))
    ).fetchone()
    return _item(row) if row else None


async def find(unit: ReadUnit, kind: str, key: str) -> WorkItem | None:
    """The latest item of `kind` and `key`, if any: a command's, found by the key it chose
    before it knew whether its submission committed."""
    row = await (
        await unit.execute(
            f"SELECT {_COLUMNS} FROM work_items WHERE kind = %s AND key = %s "
            "ORDER BY id DESC LIMIT 1",
            (kind, key),
        )
    ).fetchone()
    return _item(row) if row else None


async def open_item(unit: ReadUnit, kind: str, key: str) -> WorkItem | None:
    """The open item of `kind` and `key`, if any, found by the key's index (`work_items_key`)."""
    row = await (
        await unit.execute(
            f"SELECT {_COLUMNS} FROM work_items WHERE kind = %s AND key = %s AND state <> 'ended'",
            (kind, key),
        )
    ).fetchone()
    return _item(row) if row else None


async def cancel(unit: WriteUnit, item_id: int) -> WorkItem | None:
    """The owner cancels the CLI command's item `item_id` (at Ctrl-C), or None when it is no
    command's. One pending ends failed at once (`CANCELLED`); one running keeps its lease and
    has the cancel asked (`cancel_asked`), notified: the supervisor owning it stops its Worker,
    lets its cleanup finish under its claim, and only then ends it (`gates.work`). A parent
    (the CLI's nightly) has the cancel asked either way, and a pending one is wanted at once:
    its next turn closes what it opened and ends it (`jobs.orchestrator`); its steps still open
    have it asked too, so a running one stops and a pending one ends as it is taken
    (`gates.work`); its tries taken from then are normal calls (`_batched`). Returns the item as
    it stands after.

    Rows are taken in the order every other unit takes them: a parent's open steps first, in id
    order (`FOR NO KEY UPDATE`, beside their Workers' fences), as a step's end locks its own row
    and then the parent's for fan-in (`end`); then the parent's. A parent's cancel asked
    already is not asked again: it takes no lock, as the cancelled parent's turn, holding its
    row, may be retiring its steps (`retire_steps`)."""
    asked = await (
        await unit.execute(
            f"SELECT {_COLUMNS} FROM work_items WHERE id = %s AND kind LIKE %s",
            (item_id, COMMANDS),
        )
    ).fetchone()
    if asked is None or (asked["turns"] and asked["cancel_asked"] is not None):
        return _item(asked) if asked else None
    await unit.execute(
        "SELECT 1 FROM work_items WHERE parent_id = %s AND kind LIKE 'nightly:%%' "
        "AND state <> 'ended' ORDER BY id FOR NO KEY UPDATE",
        (item_id,),
    )
    row = await (
        await unit.execute(
            f"SELECT {_COLUMNS} FROM work_items WHERE id = %s AND kind LIKE %s FOR UPDATE",
            (item_id, COMMANDS),
        )
    ).fetchone()
    if row is None or row["state"] == ItemState.ENDED:
        return _item(row) if row else None
    if row["state"] == ItemState.PENDING and row["turns"]:
        query = (
            "UPDATE work_items SET cancel_asked = coalesce(cancel_asked, now()), "
            f"not_before = now() WHERE id = %s AND kind LIKE %s RETURNING {_COLUMNS}"
        )
        params: tuple[Any, ...] = (item_id, COMMANDS)
    elif row["state"] == ItemState.PENDING:
        query = (
            "UPDATE work_items SET state = 'ended', outcome = 'failed', error = %s, "
            "ended_at = now(), resubmitted = false, cancel_asked = now() "
            f"WHERE id = %s AND kind LIKE %s RETURNING {_COLUMNS}"
        )
        params = (CANCELLED, item_id, COMMANDS)
    else:
        query = (
            "UPDATE work_items SET cancel_asked = coalesce(cancel_asked, now()) "
            f"WHERE id = %s AND kind LIKE %s RETURNING {_COLUMNS}"
        )
        params = (item_id, COMMANDS)
    found = await (await unit.execute(query, params)).fetchone()
    assert found is not None  # the row locked above
    if found["turns"]:
        await unit.execute(
            "UPDATE work_items SET cancel_asked = coalesce(cancel_asked, now()) "
            "WHERE parent_id = %s AND kind LIKE 'nightly:%%' AND state <> 'ended'",
            (item_id,),
        )
    await notify(unit, found["kind"])
    return _item(found)


async def asked_to_cancel(unit: ReadUnit, item_ids: Collection[int]) -> list[int]:
    """Which of the running items `item_ids` their owner asked to cancel."""
    rows = await (
        await unit.execute(
            "SELECT id FROM work_items WHERE id = ANY(%s) AND cancel_asked IS NOT NULL",
            (list(item_ids),),
        )
    ).fetchall()
    return [r["id"] for r in rows]


def _completion(result: Any) -> Any:
    """Only command output and nightly summaries carry messages. Steps keep their state."""
    if isinstance(result, list):
        return [_result(entry) if isinstance(entry, dict) else entry for entry in result]
    return result


def _result(body: dict[str, Any]) -> dict[str, Any]:
    """Redact command messages and the link finder's failure on write and on replay."""
    if isinstance(message := body.get("failed"), str):
        return body | {"failed": deep_failure(message)}
    if isinstance(message := body.get("say"), str):
        return body | {"say": diagnostic(message)}
    if "to" not in body:
        return body
    # Only the error (classifier or Brief) and detail (ladder) are diagnostics.
    # Keep the research output, destination and resume keys intact.
    record = json.loads(body["line"])
    changed = False
    for key in ("error", "detail"):
        if isinstance(value := record.get(key), str) and (safe := diagnostic(value)) != value:
            record[key] = safe
            changed = True
    return body | {"line": json.dumps(record, ensure_ascii=False)} if changed else body


async def put_result(unit: WriteUnit, item: WorkItem, body: dict[str, Any]) -> None:
    """Add `body` to the item's results, in the item's own unit (fenced on its lease, so a
    result of a lost lease never commits), notifying its follower on `RESULTS`."""
    await unit.execute(
        """
        WITH written AS (
            INSERT INTO work_results (work_id, body) VALUES (%s, %s) RETURNING work_id
        )
        UPDATE work_items SET progress_at = clock_timestamp() FROM written
         WHERE id = written.work_id AND %s
        """,
        (item.id, Jsonb(_result(body)), "failed" not in body),
    )
    await unit.execute("SELECT pg_notify(%s, %s)", (RESULTS, str(item.id)))


async def results(unit: ReadUnit, item_id: int, after: int = 0) -> list[tuple[int, dict[str, Any]]]:
    """The item's results after the one of id `after`, in order, with their ids."""
    rows = await (
        await unit.execute(
            "SELECT id, body FROM work_results WHERE work_id = %s AND id > %s ORDER BY id",
            (item_id, after),
        )
    ).fetchall()
    return [(r["id"], _result(r["body"])) for r in rows]


# -- the processes that serve work items -----------------------------------------------------------


async def register(
    unit: WriteUnit,
    name: str,
    kinds: list[str],
    keys: Mapping[str, Collection[str]] | None = None,
    *,
    supersede: bool = False,
) -> int:
    """Record a process serving `kinds` as `name`, and of a kind in `keys` only those keys
    (which an event's wake reads, `store.outbox.wake_all`); returns its row's id. With `supersede`
    (`serve`'s), every earlier row goes in the same unit: under D4 one `serve` serves, and one
    killed leaves its row, which would advertise what it served until its heartbeat aged a
    lease, whatever host name its replacement runs under."""
    if supersede:
        await unit.execute("DELETE FROM workers")
    row = await (
        await unit.execute(
            "INSERT INTO workers (name, kinds, keys) VALUES (%s, %s, %s) RETURNING id",
            (name, kinds, Jsonb({kind: sorted(each) for kind, each in (keys or {}).items()})),
        )
    ).fetchone()
    assert row is not None  # the insert returns it
    return row["id"]


async def beat(unit: WriteUnit, worker_id: int) -> None:
    await unit.execute("UPDATE workers SET heartbeat_at = now() WHERE id = %s", (worker_id,))


async def retire(unit: WriteUnit, worker_id: int, wait: timedelta) -> None:
    """Delete this process's `workers` row, waiting at most `wait` for a submission holding it
    (`served_here`): past that the row's lock is not had (`LockNotAvailable`), and it stays
    until its heartbeat is a lease old."""
    await unit.execute(
        "SELECT set_config('lock_timeout', %s, true)", (f"{wait.total_seconds() * 1000:.0f}ms",)
    )
    await unit.execute("DELETE FROM workers WHERE id = %s", (worker_id,))


async def serving(unit: ReadUnit, kind: str, within: timedelta) -> bool:
    """Whether a process serves `kind`: its `workers` row lists it and beat within `within`
    (a lease: a row older than that is a process that died without retiring it)."""
    row = await (
        await unit.execute(
            "SELECT EXISTS (SELECT 1 FROM workers WHERE %s = ANY(kinds) "
            "AND heartbeat_at > now() - %s) AS serving",
            (kind, within),
        )
    ).fetchone()
    assert row is not None  # a SELECT of a value has its row
    return row["serving"]


async def served_here(unit: WriteUnit, kind: str, within: timedelta) -> bool:
    """`serving`, in the unit that submits a command's item, the rows found locked to its end:
    a `serve` retiring its row (`retire`) waits for the submission, which its gate then leaves
    pending for the next `serve`, or the submission sees the row gone and is refused. A blank
    database, never migrated, has no `serve` either."""
    if not await migrated(unit):
        return False
    rows = await (
        await unit.execute(
            "SELECT id FROM workers WHERE %s = ANY(kinds) AND heartbeat_at > now() - %s FOR SHARE",
            (kind, within),
        )
    ).fetchall()
    return bool(rows)


async def migrated(unit: ReadUnit) -> bool:
    """Whether the database has the work queue at all: a blank one, never migrated (no `serve`
    has started on it), has none."""
    row = await (
        await unit.execute("SELECT to_regclass('workers') IS NOT NULL AS found")
    ).fetchone()
    assert row is not None  # a SELECT of a value has its row
    return row["found"]


# -- a parent's children and waits (`jobs.orchestrator`) -------------------------------------------


def _waited(row: dict[str, Any]) -> Waited:
    return Waited(
        name=row["name"],
        children=tuple(row["children"]),
        deadline=row["deadline"],
        released=None if row["released"] is None else Release(row["released"]),
        left_open=frozenset(row["left_open"]),
        in_flight=frozenset(row["in_flight"]),
    )


async def _hold_parent(unit: WriteUnit, parent_id: int) -> None:
    """Lock the parent's row as a child's end does: beside its turns' fenced units, but after
    a turn holding it (`lock_parent`), and one child's end after another's."""
    await unit.execute("SELECT 1 FROM work_items WHERE id = %s FOR NO KEY UPDATE", (parent_id,))


async def _fan_in(unit: WriteUnit, parent_id: int) -> None:
    """In the unit that ends a child of `parent_id`, after the child's row and then the
    parent's (`_hold_parent`): release the parent's current wait by its children if every one
    of them has ended (`release_wait`), making the parent due at once, notified. A deadline is
    never released here: the parent's own turn, due at it, does. The release is decided in a
    statement of its own, which sees every end committed while the lock was waited for: two
    children ending at once take turns on the parent's row, the earlier sees the later still
    open, the later sees the earlier's end and releases the wait. A child a released wait left
    open is in no current wait, and holds up none."""
    if await release_wait(unit, parent_id, by_deadline=False) is None:
        return
    woken = await (
        await unit.execute(
            "UPDATE work_items SET not_before = now() WHERE id = %s AND state = 'pending' "
            "RETURNING kind",
            (parent_id,),
        )
    ).fetchone()
    if woken is not None:
        await notify(unit, woken["kind"])


async def _follow(unit: WriteUnit, parent_id: int, ended: int, successor: int) -> None:
    """The successor of the parent's child `ended` takes its place in the parent's current
    wait, when `ended` is one of its children, so the wait follows the work, not its item. A
    released wait's record stays as it is. Under the parent's row lock."""
    await unit.execute(
        "UPDATE work_waits SET children = array_replace(children, %(ended)s, %(successor)s) "
        "WHERE parent_id = %(parent)s AND released IS NULL AND %(ended)s = ANY(children)",
        {"ended": ended, "successor": successor, "parent": parent_id},
    )


async def lock_parent(unit: WriteUnit, item: WorkItem) -> tuple[int | None, datetime | None]:
    """Lock the row of the parent whose turn this unit runs, to the unit's end, so no child of
    it ends meanwhile (`_fan_in` waits). `FOR NO KEY UPDATE`, not `FOR UPDATE`: a write to a
    child's row checks its `parent_id` with `FOR KEY SHARE` on the parent (a child taken),
    which need not wait for the turn. Returns the run the parent owns, if it
    opened one (`link_run`), and its owner's cancel as the row stands now (`cancel`), which may
    have committed since the claim read it."""
    await unit.execute("SELECT 1 FROM work_items WHERE id = %s FOR NO KEY UPDATE", (item.id,))
    row = await (
        await unit.execute("SELECT run_id, cancel_asked FROM work_items WHERE id = %s", (item.id,))
    ).fetchone()
    assert row is not None  # items are never deleted
    return row["run_id"], row["cancel_asked"]


async def ended_at(unit: ReadUnit, item_id: int) -> datetime | None:
    """When the item ended, None while it is open: a nightly's grade step's end, which its
    digests' cutoff is measured from (`jobs.nightly`)."""
    row = await (
        await unit.execute("SELECT ended_at FROM work_items WHERE id = %s", (item_id,))
    ).fetchone()
    return None if row is None else row["ended_at"]


async def children(
    unit: ReadUnit, parent_id: int, *, ids: Collection[int] | None = None
) -> list[Child]:
    """The parent's children, as they stand: those of `ids` alone when given, read by them."""
    if ids is None:
        query: LiteralString = (
            "SELECT id, kind, key, outcome, result, error FROM work_items "
            "WHERE parent_id = %s ORDER BY id"
        )
        params: tuple[Any, ...] = (parent_id,)
    else:
        query = (
            "SELECT id, kind, key, outcome, result, error FROM work_items "
            "WHERE id = ANY(%s) AND parent_id = %s ORDER BY id"
        )
        params = (list(ids), parent_id)
    rows = await (await unit.execute(query, params)).fetchall()
    return [
        Child(
            id=r["id"],
            kind=r["kind"],
            key=r["key"],
            outcome=None if r["outcome"] is None else Outcome(r["outcome"]),
            result=r["result"],
            error=r["error"],
        )
        for r in rows
    ]


async def waits(unit: ReadUnit, parent_id: int) -> list[Waited]:
    """The parent's waits, released or not."""
    rows = await (
        await unit.execute(
            "SELECT name, children, deadline, released, left_open, in_flight FROM work_waits "
            "WHERE parent_id = %s ORDER BY waited_at, name",
            (parent_id,),
        )
    ).fetchall()
    return [_waited(r) for r in rows]


async def read_wait(unit: ReadUnit, parent_id: int, name: str) -> Waited | None:
    """The parent's wait `name` as it stands, None if it was never reached."""
    row = await (
        await unit.execute(
            "SELECT name, children, deadline, released, left_open, in_flight FROM work_waits "
            "WHERE parent_id = %s AND name = %s",
            (parent_id, name),
        )
    ).fetchone()
    return None if row is None else _waited(row)


async def record_wait(
    unit: WriteUnit,
    parent_id: int,
    name: str,
    children: Collection[int],
    *,
    deadline: datetime | None = None,
) -> None:
    """Record the parent's wait `name` on `children`, until `deadline`, as its current wait,
    unless it is recorded already: the record stands as first written (but for a successor
    taking a child's place, `_follow`). In the turn's unit, which holds the parent's row
    (`lock_parent`); `release_wait` then says whether it is over already."""
    await unit.execute(
        "INSERT INTO work_waits (parent_id, name, children, deadline) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (parent_id, name) DO NOTHING",
        (parent_id, name, list(children), deadline),
    )


async def release_wait(unit: WriteUnit, parent_id: int, *, by_deadline: bool) -> Waited | None:
    """Release the parent's current wait if it is over, as things stand when this decides it,
    under the parent's row lock, which the caller holds, so no child of it ends meanwhile: by
    `children` when every one of them has ended, whether or not its deadline has passed; else,
    with `by_deadline` (the parent's own turn), by `deadline` once that has passed, recording
    the children not ended then (`left_open`) and those of them running then (`in_flight`).
    The wait as released, or None while it holds. Replay reads its answer from this record
    alone.

    One statement decides, and its instant is its own start (`statement_timestamp()`, also
    the release's `released_at`), taken at or just before its snapshot: a child that started
    running by the deadline is in the snapshot whenever the deadline has passed at that
    instant, so it is never missed from `in_flight`. The clock read later in the statement
    (`clock_timestamp()`) could pass the deadline after the snapshot, missing a child that
    started in between. Without `by_deadline` (a child's end) it asks only whether a child is
    still open."""
    if by_deadline:
        row = await (
            await unit.execute(
                "SELECT w.name, statement_timestamp() AS at, "
                "COALESCE(w.deadline <= statement_timestamp(), false) AS passed, "
                "ARRAY(SELECT x.id FROM work_items x WHERE x.id = ANY(w.children) "
                "AND x.state <> 'ended' ORDER BY x.id) AS open, "
                "ARRAY(SELECT x.id FROM work_items x WHERE x.id = ANY(w.children) "
                "AND x.state = 'running' ORDER BY x.id) AS running "
                "FROM work_waits w WHERE w.parent_id = %s AND w.released IS NULL",
                (parent_id,),
            )
        ).fetchone()
    else:
        row = await (
            await unit.execute(
                "SELECT w.name, statement_timestamp() AS at, false AS passed, "
                "'{}'::bigint[] AS open, '{}'::bigint[] AS running "
                "FROM work_waits w WHERE w.parent_id = %s AND w.released IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM work_items x WHERE x.id = ANY(w.children) "
                "AND x.state <> 'ended')",
                (parent_id,),
            )
        ).fetchone()
    if row is None:
        return None
    if not row["open"]:
        released, left_open, in_flight = Release.CHILDREN, [], []
    elif row["passed"]:
        released, left_open, in_flight = Release.DEADLINE, row["open"], row["running"]
    else:
        return None
    done = await (
        await unit.execute(
            "UPDATE work_waits SET released = %s, released_at = %s, left_open = %s, "
            "in_flight = %s WHERE parent_id = %s AND name = %s "
            "RETURNING name, children, deadline, released, left_open, in_flight",
            (released, row["at"], left_open, in_flight, parent_id, row["name"]),
        )
    ).fetchone()
    assert done is not None  # the row read under the parent's lock
    return _waited(done)
