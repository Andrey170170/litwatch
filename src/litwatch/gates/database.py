"""The Database gate (docs/specs/architecture/a1-database-gate.md): the connection pool, the
units every database access runs in, and every advisory lock.

    async with db.read("digest page") as unit:           # one snapshot, read-only
        rows = await (await unit.execute("SELECT ...")).fetchall()
    async with db.write("label", taxonomy="shared", papers=[paper_id]) as unit:
        await unit.execute("INSERT ...")                 # commits at exit, rolls back on error

A unit is one short transaction on one connection, and speaks the connection's language
(`execute`, `cursor`, and a cursor's `executemany` and `copy`), rows as dicts. A function that
takes `db` is a boundary and opens its own units; one that takes a unit runs inside it and never
commits. Units do not nest: opening one while another is open on the task, or calling another
gate meanwhile (`outside_unit`), raises with `LITWATCH_STRICT_GATES=1` and is logged as an error
without it. So does a unit, a session lock or a model call that knows nothing of whom it serves
(`attributed_call`: no `gates.context.attributed` around it).

A write unit names its locks when it opens and the gate takes them in one order: the taxonomy,
then papers by id, then the other locks as `REGISTRY` lists them. No lock is held across
network calls (`HELD_ACROSS_CALLS` is empty since A3 removed the run lock). `db.startup` keeps
the migration lock on a connection of its own, outside the pool, and `db.listen` the Work gate's
LISTEN.

The pool is shared out (`Shares`), so no class of unit can make another wait toward the
timeout however wide a step fans out: the Work gate's own units (its takes, lease renewals and
settlings, opened `work_gate`) keep a share of their own; the Workers' units (opened under a work
context, or `bounded`) are capped at theirs; every other unit (the API's requests, startup) has
the rest. A unit waits for a place in its share, then for its connection, the two within its
`timeout`. A unit opened `bounded` is one of a class that can come many at once (the Model
gate's call journal, one per model call): it first waits its turn among at most half the
Workers' share (at least one), so they never hold the rest of it. Waiting for its turn is load,
not a lost database: it does not count toward the unit's `timeout`.

A write unit opened under a work context (`gates.context.working`, set by the Work gate for a
work item's task) is fenced: before its locks, it takes the item's row `FOR KEY SHARE`, then
checks that the item's lease is the task's and unexpired by the clock, or fails with
`LeaseLostError`. It holds that row to its end, so no lease change, which locks the row
`FOR UPDATE` first, can happen while the unit is open: no write made under a lease commits
after a peer took the item. A plain update of the row (a submission marking the item to run
again) does not wait for it, so a submitter holding a paper lock the unit waits for cannot
deadlock with it (docs/plans/a2-work-gate.md, "The lease and fence"). Read
units are not fenced.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Hashable,
    Iterable,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from types import CodeType
from typing import Any, Literal, LiteralString, Self

import psycopg
from psycopg import sql
from psycopg.abc import Params
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from litwatch.gates.context import Attribution, Work, attributed, attribution, current_work
from litwatch.gates.pressure import DatabasePressure, Share, UnitTiming, snapshot

log = logging.getLogger(__name__)

type Connection = psycopg.AsyncConnection[dict[str, Any]]
type Cursor = psycopg.AsyncCursor[dict[str, Any]]
type Query = LiteralString | bytes | sql.SQL | sql.Composed
type TaxonomyLock = Literal["shared", "exclusive"]
# A lock other than the taxonomy's and the papers', as a write unit names it: its name, with
# what it is taken for when it has a second key (`("rerun", topic)`).
type Named = str | tuple[str, str | int]
type Observer = Callable[[str, str, float, str, dict[str, int | float | str]], None]

_TELEMETRY = Attribution.system("telemetry")
# The gates construct these labels in shared helpers from its own vocabulary.
_GATE_OPERATIONS = frozenset(
    (
        "journal: accept",
        "journal: account error",
        "journal: batch adopted",
        "journal: batch rows",
        "journal: batched",
        "journal: cached",
        "journal: lookup",
        "journal: open batches",
        "journal: record",
        "journal: retally",
        "journal: refused",
        "journal: reject",
        "journal: settle batch",
        "journal: settle batch: runs",
        "journal: start",
        "journal: unsent",
        "journal: unsent: runs",
        "work: take",
        "work: renew",
        "work: take back",
        "work: retire",
        "work: register",
        "work: beat",
        "work: cancel",
        "work: fail",
        "work: try again",
        "work: wait",
        "work: end",
        "work: give back",
    )
)


def _operation(name: str, site: CodeType) -> str:
    """Keep labels defined in code. For a dynamic name, use the calling function's identity."""
    if name in _GATE_OPERATIONS or name in site.co_consts:
        return name
    module = site.co_filename.rsplit("/", 1)[-1].removesuffix(".py")
    return f"{module}.{site.co_qualname}"


# Set to 1, a nesting violation raises; otherwise it is logged and work carries on. Read at
# each check. Tests and a development `serve` set it (docs/agents/dev-host.md).
STRICT_ENV = "LITWATCH_STRICT_GATES"
# A unit open longer than this is logged as a warning: units are short, and a long one holds
# its locks and holds back the outbox, which waits on the cluster's oldest snapshot.
SLOW_UNIT_SECONDS = 5.0


class NestingError(RuntimeError):
    """A unit was opened, or another gate called, while a unit was open on the task."""


class AttributionError(RuntimeError):
    """A gate was called with no attribution: nothing says whom the call serves."""


class LateLockError(RuntimeError):
    """A write unit was asked for a lock after it opened."""


class PoolTimeoutError(RuntimeError):
    """A unit waited its whole timeout for a connection from the pool and got none, or the pool
    opening made none in that time."""


class LeaseLostError(RuntimeError):
    """A write unit was opened for a work item whose lease the task no longer holds: it
    expired, or the item was taken back."""


# -- the lock registry -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Lock:
    """One advisory lock. Its key is `key` alone, or `key` with a second one made from what the
    lock is taken for (`arg`): a text, hashed by `hashtext`, or an integer as it is.

    `scope` says how long it is held: `unit` to the end of the write unit that named it,
    `startup` while a process starts."""

    name: str
    key: int
    scope: Literal["unit", "startup"]
    arg: Literal["text", "int"] | None = None


# Every advisory lock litwatch takes, in the order a write unit takes those it names. The keys
# are the ones the code took before the gate did, so a process from before it and one after
# still exclude each other while a deploy replaces one with the other.
REGISTRY: tuple[Lock, ...] = (
    # Held shared by a unit that locks papers and exclusively by a taxonomy edit, so a settle
    # never reads a tree an edit in flight is changing.
    Lock("taxonomy", 7213913, "unit"),
    # Settling one paper: every write that can move it holds its lock.
    Lock("paper", 7213912, "unit", "text"),
    # A paper's published record, while it is compared and stored.
    Lock("publication", 7213914, "unit", "text"),
    # Making a topic's re-runs, so two asking at once make one.
    Lock("rerun", 7213916, "unit", "text"),
    # Making replays, likewise.
    Lock("replay", 7213917, "unit"),
    # Putting jobs on tonight's run, and a nightly releasing them as it closes its run, so one
    # of the two sees the other (`store.jobs.release`).
    Lock("tonight", 7213918, "unit"),
    # One retally of a run's totals at a time, by run id.
    Lock("retally", 7213912, "unit", "int"),
    # Migrations, applied by one process at a time as it starts.
    Lock("migration", 7213910, "startup"),
)
LOCKS = {lock.name: lock for lock in REGISTRY}
_ORDER = {lock.name: position for position, lock in enumerate(REGISTRY)}

# The session locks held across network calls, against the rule that only a unit holds a lock:
# none since A3 removed the run lock, and the list only shrinks.
HELD_ACROSS_CALLS: tuple[str, ...] = ()

_ARGS: dict[str | None, LiteralString] = {None: "%s", "text": "%s, hashtext(%s)", "int": "%s, %s"}


def _statement(function: LiteralString, lock: Lock) -> sql.Composed:
    """The call of an advisory-lock function on `lock`; `_params` gives its parameters."""
    return sql.SQL("SELECT {}({}) AS ok").format(sql.SQL(function), sql.SQL(_ARGS[lock.arg]))


def _params(lock: Lock, arg: str | int | None) -> tuple[Any, ...]:
    """The lock's key, and what it is taken for, checked against the kind the lock takes."""
    kind = {"text": str, "int": int}.get(lock.arg or "")
    if kind is None:
        if arg is not None:
            raise ValueError(f"the {lock.name} lock takes no argument, given {arg!r}")
        return (lock.key,)
    if not isinstance(arg, kind) or isinstance(arg, bool):
        raise ValueError(f"the {lock.name} lock is taken for {lock.arg}, given {arg!r}")
    return (lock.key, arg)


def _named(locks: Iterable[Named]) -> list[tuple[Lock, str | int | None]]:
    """A write unit's other locks, each once, in the registry's order and then by argument."""
    found: set[tuple[str, str | int | None]] = set()
    for named in locks:
        name, arg = (named, None) if isinstance(named, str) else named
        lock = LOCKS.get(name)
        if lock is None or lock.scope != "unit":
            raise ValueError(f"{name!r} is not a lock a unit takes")
        if name in ("taxonomy", "paper"):
            raise ValueError(f"the {name} lock is named by `taxonomy` and `papers`")
        _params(lock, arg)
        found.add((name, arg))
    # Each is there once, and one lock's arguments are of one type, so they compare.
    ordered = sorted(found, key=lambda item: (_ORDER[item[0]], item[1]))
    return [(LOCKS[name], arg) for name, arg in ordered]


# -- the nesting check -----------------------------------------------------------------------------

# The unit the task last opened. A task started inside a unit inherits it, and is inside that
# unit while it stays open: its units and model calls run under the parent's locks.
_unit: ContextVar[ReadUnit | None] = ContextVar("litwatch_unit", default=None)


def outside_unit(where: str) -> None:
    """Check that no unit is open on this task. Every gate calls it before its work, naming
    what it is about to do (`where`): slow work happens outside units. A violation raises
    `NestingError` with `LITWATCH_STRICT_GATES=1`, and is logged as an error without it."""
    unit = _unit.get()
    if unit is None or not unit.open:
        return
    message = f"{where} while unit {unit.name!r} is open"
    if os.environ.get(STRICT_ENV) == "1":
        raise NestingError(message)
    log.error("gate nesting: %s", message)


def attributed_call(where: str) -> None:
    """Check that the task says whom its gate calls serve (`gates.context.attributed`): a work
    item, a request or the system. Every gate calls it before its work, naming what it is about
    to do (`where`). A call with none raises `AttributionError` with `LITWATCH_STRICT_GATES=1`,
    and is logged as an error without it."""
    if attribution() is not None:
        return
    message = f"{where} with no attribution"
    if os.environ.get(STRICT_ENV) == "1":
        raise AttributionError(message)
    log.error("gate attribution: %s", message)


@asynccontextmanager
async def _entered(unit: ReadUnit, timing: UnitTiming, site: CodeType) -> AsyncIterator[None]:
    """`unit` is the task's open unit for the block. It is closed at the end, and a slow one
    logged."""
    outer = _unit.get()
    _unit.set(unit)
    started = monotonic()
    try:
        yield
    finally:
        unit._conn = None
        _unit.set(outer)
        lasted = monotonic() - started
        timing.open_ms = lasted * 1000
        timing.slow = lasted > SLOW_UNIT_SECONDS
        if timing.slow:
            log.warning("slow unit: %r was open for %.1fs", _operation(unit.name, site), lasted)


# -- units -----------------------------------------------------------------------------------------


class ReadUnit:
    """One read-only transaction on one snapshot. It holds no advisory lock. Used after it
    closed, it raises: its connection is someone else's by then."""

    def __init__(self, name: str, conn: Connection) -> None:
        self.name = name
        self._conn: Connection | None = conn

    @property
    def open(self) -> bool:
        return self._conn is not None

    def _connection(self) -> Connection:
        if self._conn is None:
            raise RuntimeError(f"unit {self.name!r} is closed")
        return self._conn

    async def execute(
        self,
        query: Query,
        params: Params | None = None,
        *,
        prepare: bool | None = None,
        binary: bool = False,
    ) -> Cursor:
        """As a connection's `execute`: a new cursor with the statement run on it."""
        return await self._connection().execute(query, params, prepare=prepare, binary=binary)

    def cursor(self, *, binary: bool = False) -> Cursor:
        """As a connection's `cursor`."""
        return self._connection().cursor(binary=binary)

    async def executemany(
        self, query: Query, params_seq: Iterable[Params], *, returning: bool = False
    ) -> Cursor:
        """A cursor's `executemany` on a new cursor, which is returned."""
        cur = self.cursor()
        await cur.executemany(query, params_seq, returning=returning)
        return cur

    @asynccontextmanager
    async def copy(
        self, statement: Query, params: Params | None = None
    ) -> AsyncIterator[psycopg.AsyncCopy]:
        """A cursor's `copy` on a cursor of its own: the COPY to read from or write to."""
        async with self.cursor() as cur, cur.copy(statement, params) as copy:
            yield copy


class WriteUnit(ReadUnit):
    """One read-write transaction, holding the locks it named when it opened: `taxonomy` (how
    it holds the taxonomy lock, if at all), `papers` (the ids whose locks it holds) and `locks`
    (the others)."""

    def __init__(self, name: str, conn: Connection, taxonomy: TaxonomyLock | None) -> None:
        super().__init__(name, conn)
        self.taxonomy = taxonomy
        self.locks: tuple[Named, ...] = ()
        self._papers: set[str] = set()
        self._at_commit: dict[Hashable, Callable[[], Awaitable[None]]] = {}
        self._timing: UnitTiming | None = None

    async def _locking[T](self, acquire: Awaitable[T]) -> T:
        timing = self._timing
        if timing is None:
            return await acquire
        started = monotonic()
        try:
            return await acquire
        finally:
            timing.lock_ms += (monotonic() - started) * 1000

    async def lock_row(self, query: Query, params: Params | None = None) -> None:
        """Time a statement whose only purpose is to acquire a row lock."""
        await self._locking(self.execute(query, params))

    def at_commit(self, key: Hashable, write: Callable[[], Awaitable[None]]) -> None:
        """Make `write` the unit's last, run as the block ends without error, just before the
        commit: once for `key`, however often it is asked for. For a write to a row many units
        share (the Work gate's item an event wakes), whose lock is then held for the commit
        alone, and taken after every other, so it never closes a cycle of waits."""
        self._at_commit.setdefault(key, write)

    async def _committing(self) -> None:
        for write in self._at_commit.values():
            await write()

    @property
    def papers(self) -> frozenset[str]:
        return frozenset(self._papers)

    async def lock_papers(self, paper_ids: Iterable[str]) -> None:
        """Lock more papers, found after the unit opened. Only a unit holding the taxonomy lock
        exclusively may: every other unit that locks papers takes the taxonomy lock first, so
        none holds a paper this one could wait on. Any other unit raises `LateLockError`."""
        if self.taxonomy != "exclusive":
            raise LateLockError(
                f"unit {self.name!r} asked for paper locks after it opened; "
                "a unit names its papers when it opens, unless it holds the taxonomy exclusively"
            )
        await self._lock_papers(paper_ids)

    async def _lock_papers(self, paper_ids: Iterable[str]) -> None:
        new = sorted(set(paper_ids) - self._papers)
        if new:
            lock = LOCKS["paper"]
            statement = _statement("pg_advisory_xact_lock", lock)
            await self._locking(
                self.executemany(statement, [_params(lock, paper_id) for paper_id in new])
            )
            self._papers.update(new)

    async def _take(
        self, papers: Iterable[str], locks: Sequence[tuple[Lock, str | int | None]]
    ) -> None:
        """Take the unit's locks, in the gate's order."""
        if self.taxonomy is not None:
            shared = self.taxonomy == "shared"
            function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
            lock = LOCKS["taxonomy"]
            await self._locking(self.execute(_statement(function, lock), _params(lock, None)))
        await self._lock_papers(papers)
        for lock, arg in locks:
            await self._locking(
                self.execute(_statement("pg_advisory_xact_lock", lock), _params(lock, arg))
            )
        self.locks = tuple(lock.name if arg is None else (lock.name, arg) for lock, arg in locks)


async def _fence(unit: WriteUnit, work: Work) -> None:
    """Hold the work item's row for the unit, if the task's lease on it is the current one and
    has not expired; otherwise `LeaseLostError`. The row comes first, before any lock the unit
    takes, as on every path that touches an item's row and a pass's.

    The row is locked first and the lease checked after, in a statement of its own against the
    clock: a locking statement that waited judges by the time it started, so a lease that
    lapsed while it waited would pass."""
    item = work.item
    await unit._locking(
        unit.execute("SELECT 1 FROM work_items WHERE id = %s FOR KEY SHARE", (item.id,))
    )
    held = await (
        await unit.execute(
            "SELECT 1 FROM work_items WHERE id = %s AND lease_token = %s "
            "AND lease_until > clock_timestamp()",
            (item.id, item.lease_token),
        )
    ).fetchone()
    if held is None:
        raise LeaseLostError(f"unit {unit.name!r}: the lease on work item {item.id} is lost")


# -- the gate --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Shares:
    """How many of the pool's connections each class of unit may hold at once (the module's
    docstring); the pool is their sum. With Postgres's default `max_connections` of 100, a
    `serve` (its pool, its listener, a session lock) and a few CLI commands fit well within."""

    work_gate: int = 2  # the Work gate's own units
    workers: int = 8  # work items' units, the bounded ones among them
    rest: int = 4  # every other unit: requests, startup

    @property
    def size(self) -> int:
        return self.work_gate + self.workers + self.rest


# `serve`'s pool, and every process's: 14 connections (docs/plans/a3-lanes.md).
POOL = Shares()


class DatabaseGate:
    """One pool of connections to one database, and the units and locks on it. One per process;
    open it before use and close it at the end (`async with DatabaseGate(dsn) as db`).

    `schema` puts every connection's search path on that schema (tests' throwaway ones). The
    pool holds `shares.size` connections, shared out by `shares`. A unit waits `timeout`
    seconds for a place in its share and a connection, then fails with `PoolTimeoutError`.
    Units opened `bounded` are open at most half the Workers' share at once, at least one. The
    pool's connections and the session locks' run with JIT off (`_configure`); the listener only
    listens.
    """

    def __init__(
        self,
        dsn: str,
        schema: str | None = None,
        *,
        min_size: int = 1,
        shares: Shares = POOL,
        timeout: float = 30.0,
    ) -> None:
        self._dsn, self._schema, self.timeout = dsn, schema, timeout
        self.observe: Observer | None = None
        self._waiting: dict[asyncio.Task[Any] | None, UnitTiming] = {}
        self._turns = asyncio.Semaphore(max(1, shares.workers // 2))
        self._shares: dict[Share, tuple[asyncio.Semaphore, int]] = {
            "work_gate": (asyncio.Semaphore(shares.work_gate), shares.work_gate),
            "workers": (asyncio.Semaphore(shares.workers), shares.workers),
            "rest": (asyncio.Semaphore(shares.rest), shares.rest),
        }
        self._pool = AsyncConnectionPool[Connection](
            dsn,
            connection_class=psycopg.AsyncConnection[dict[str, Any]],
            kwargs={"row_factory": dict_row, "autocommit": True},
            min_size=min_size,
            max_size=shares.size,
            open=False,
            configure=self._configure,
            # A connection the server dropped (a restart) is replaced when it is asked for.
            check=AsyncConnectionPool[Connection].check_connection,
            name="litwatch",
        )

    async def _configure(self, conn: Connection) -> None:
        """A new connection's settings. JIT off: litwatch's queries are short, and a query whose
        cost the planner overestimates (a subquery per row) would otherwise spend far longer
        compiling than running, on every call (2026-11-30: ~500 ms of a 570 ms lookup)."""
        await conn.execute("SET jit = off")
        if self._schema:
            await conn.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(self._schema))
            )

    async def open(self) -> None:
        """Open the pool, waiting until its first connections are made; `PoolTimeoutError` when
        the pool makes none within the timeout (the database down or unreachable)."""
        try:
            await self._pool.open(wait=True, timeout=self.timeout)
        except PoolTimeout as exc:
            raise PoolTimeoutError(
                f"the pool made no connection to the database in {self.timeout:g}s"
            ) from exc

    async def close(self) -> None:
        """Close the pool."""
        await self._pool.close()

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def pressure(self) -> DatabasePressure:
        """Connection waiters on this gate's event loop, including before pool checkout."""
        return snapshot(self._waiting.values(), self._shares)

    def _turn(self, bounded: bool) -> AbstractAsyncContextManager[Any]:
        """A bounded unit's turn among the others, held until its connection is back; waited
        for untimed. Nothing for an unbounded one."""
        return self._turns if bounded else nullcontext()

    @staticmethod
    def _share(*, work_gate: bool, bounded: bool) -> Share:
        """The share a unit opened now takes its connection from (the module's docstring)."""
        if work_gate:
            return "work_gate"
        return "workers" if bounded or current_work() is not None else "rest"

    @asynccontextmanager
    async def _connection(self, name: str, share: Share) -> AsyncIterator[Connection]:
        """A connection from the pool for the unit `name`, once its `share` has room: the two
        waited for within the gate's `timeout`."""
        places, of = self._shares[share]
        clock = asyncio.get_running_loop().time
        deadline = clock() + self.timeout
        # Why is not known here: the share in use, or no connection to be had from the server.
        starved = (
            f"unit {name!r} waited {self.timeout:g}s for a connection from the pool of "
            f"{self._pool.max_size} ({share}: {of}) and got none"
        )
        try:
            async with asyncio.timeout_at(deadline):
                await places.acquire()
        except TimeoutError as exc:
            raise PoolTimeoutError(starved) from exc
        try:
            if (timing := self._waiting.get(asyncio.current_task())) is not None:
                timing.advance("checkout")
            try:
                conn = await self._pool.getconn(max(deadline - clock(), 0.0))
            except PoolTimeout as exc:
                raise PoolTimeoutError(starved) from exc
            try:
                yield conn
            finally:
                await self._pool.putconn(conn)
        finally:
            places.release()

    @asynccontextmanager
    async def _admitted(
        self, name: str, site: CodeType, *, kind: str, bounded: bool, share: Share
    ) -> AsyncGenerator[tuple[Connection, UnitTiming]]:
        """Track the three admission stages and observe the unit after releasing its places."""
        observe, who = self.observe, attribution()
        task = asyncio.current_task()
        started = monotonic()
        timing = UnitTiming(share, started, "bounded" if bounded else "share", started)
        self._waiting[task] = timing
        outcome = "ok"
        try:
            async with self._turn(bounded):
                if bounded:
                    timing.advance("share")
                async with self._connection(name, share) as conn:
                    timing.advance(None)
                    del self._waiting[task]
                    yield conn, timing
        except (PoolTimeoutError, TimeoutError):
            outcome = "timeout"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "error"
            raise
        finally:
            if timing.stage is not None:
                timing.advance(None)
                del self._waiting[task]
            if observe is not None and who is not None and who != _TELEMETRY:
                duration_ms = (monotonic() - started) * 1000
                detail = {
                    "kind": kind,
                    "share": share,
                    "bounded": int(bounded),
                    "bounded_ms": timing.bounded_ms,
                    "share_ms": timing.share_ms,
                    "checkout_ms": timing.checkout_ms,
                    "lock_ms": timing.lock_ms,
                    "open_ms": timing.open_ms,
                    "slow": int(timing.slow),
                }
                try:
                    with attributed(who):
                        observe("database", _operation(name, site), duration_ms, outcome, detail)
                except (Exception, asyncio.CancelledError):
                    log.error("database observer failed")

    def read(
        self, name: str, *, bounded: bool = False, work_gate: bool = False
    ) -> AbstractAsyncContextManager[ReadUnit]:
        """A read unit: a repeatable-read, read-only transaction, so every read in it sees one
        snapshot and Postgres refuses a write. It takes no advisory lock. `bounded`: it waits
        its turn among the bounded units first; `work_gate`: it is the Work gate's own (the
        module's docstring)."""
        return self._read(name, bounded, work_gate, sys._getframe(1).f_code)

    @asynccontextmanager
    async def _read(
        self, name: str, bounded: bool, work_gate: bool, site: CodeType
    ) -> AsyncIterator[ReadUnit]:
        outside_unit(f"opening unit {name!r}")
        attributed_call(f"unit {name!r}")
        share = self._share(work_gate=work_gate, bounded=bounded)
        async with self._admitted(name, site, kind="read", bounded=bounded, share=share) as (
            conn,
            timing,
        ):
            unit = ReadUnit(name, conn)
            async with _entered(unit, timing, site), conn.transaction():
                await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                yield unit

    def write(
        self,
        name: str,
        *,
        taxonomy: TaxonomyLock | None = None,
        papers: Iterable[str] = (),
        locks: Iterable[Named] = (),
        bounded: bool = False,
        work_gate: bool = False,
    ) -> AbstractAsyncContextManager[WriteUnit]:
        """A write unit: a transaction that takes the locks named here as it opens, in the
        gate's order whatever order they are named in, commits at the end of the block and
        rolls back if the block raises.

        `papers` are locked under the taxonomy lock, so naming any needs `taxonomy` too:
        `"shared"` for a write that settles them, `"exclusive"` for a taxonomy edit, which may
        lock more as it finds them (`WriteUnit.lock_papers`). `locks` are the others, by name,
        or name and argument (`("rerun", topic)`). `bounded`: it waits its turn among the bounded
        units first; `work_gate`: it is the Work gate's own (the module's docstring)."""
        return self._write(
            name, taxonomy, papers, locks, bounded, work_gate, sys._getframe(1).f_code
        )

    @asynccontextmanager
    async def _write(
        self,
        name: str,
        taxonomy: TaxonomyLock | None,
        papers: Iterable[str],
        locks: Iterable[Named],
        bounded: bool,
        work_gate: bool,
        site: CodeType,
    ) -> AsyncIterator[WriteUnit]:
        if taxonomy not in (None, "shared", "exclusive"):
            raise ValueError(f"the taxonomy lock is shared or exclusive, not {taxonomy!r}")
        if isinstance(papers, str):
            raise TypeError(f"papers is a collection of ids, not the id {papers!r}")
        paper_ids = set(papers)
        if paper_ids and taxonomy is None:
            raise ValueError(f"unit {name!r} names papers without the taxonomy lock")
        others = _named(locks)
        outside_unit(f"opening unit {name!r}")
        attributed_call(f"unit {name!r}")
        work = current_work()
        share = self._share(work_gate=work_gate, bounded=bounded)
        async with self._admitted(name, site, kind="write", bounded=bounded, share=share) as (
            conn,
            timing,
        ):
            unit = WriteUnit(name, conn, taxonomy)
            unit._timing = timing
            async with _entered(unit, timing, site), conn.transaction():
                if work is not None:
                    await _fence(unit, work)
                await unit._take(paper_ids, others)
                yield unit
                await unit._committing()

    @asynccontextmanager
    async def startup(self, name: str) -> AsyncIterator[Connection]:
        """Hold the startup lock `name` (the migration lock) for the block, on a connection of
        its own outside the pool, waiting while another process holds it. Yields that
        connection, autocommit with dict rows on the gate's schema, for the work the lock
        guards (`store.migrate`): on the lock's own session, that work cannot outlive the lock
        when the session drops."""
        lock = LOCKS.get(name)
        if lock is None or lock.scope != "startup":
            raise ValueError(f"{name!r} is not a startup lock")
        attributed_call(f"the {name} startup lock")
        async with self._session_lock(lock) as conn:
            yield conn

    @asynccontextmanager
    async def listen(self, channel: str, *more: str) -> AsyncGenerator[AsyncIterator[str]]:
        """LISTEN on `channel` (and `more`) for the block, on a connection of its own outside
        the pool. Yields the payloads of its notifications as they arrive: a notification is
        sent when the transaction that sent it commits, never when it rolls back. When the
        connection drops, iterating raises `psycopg.OperationalError`."""
        outside_unit(f"listening on {channel!r}")
        attributed_call(f"listening on {channel!r}")
        conn = await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)
        try:
            for each in (channel, *more):
                await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(each)))
            yield (note.payload async for note in conn.notifies())
        finally:
            await conn.close()

    @asynccontextmanager
    async def _session_lock(self, lock: Lock) -> AsyncIterator[Connection]:
        """A session lock on a connection of its own, autocommit with dict rows on the gate's
        schema, waited for. Yields its connection. Its loss with its connection is logged.
        Refused while a unit is open on the task, as opening a unit is."""
        params, label = _params(lock, None), lock.name
        outside_unit(f"taking the {label} lock")
        conn = await psycopg.AsyncConnection[dict[str, Any]].connect(
            self._dsn, row_factory=dict_row, autocommit=True
        )
        try:
            await self._configure(conn)
            await conn.execute(_statement("pg_advisory_lock", lock), params)
            try:
                yield conn
            finally:
                # A connection that ended let the lock go while the block still ran under it.
                try:
                    freed = await conn.execute(_statement("pg_advisory_unlock", lock), params)
                    lost = not (await freed.fetchone())["ok"]
                except psycopg.Error:
                    lost = True
                if lost:
                    log.error("the %s lock was lost while held: its connection ended", label)
        finally:
            await conn.close()
