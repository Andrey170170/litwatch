"""The tests' own sessions: a connection to the run's schema, emptied for each test (`clean`),
or to a new one (`schema`), a second one beside it, a gate whose units run on a given connection
(`Bridge`), and a store function called in a unit of its own on one (`in_read`, `in_write`).
Only tests hold a connection; the code reaches the database through the Database gate's pool
(`gates.database`)."""

from __future__ import annotations

import sys
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Concatenate
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from litwatch import store
from litwatch.gates.database import (
    Connection,
    DatabaseGate,
    ReadUnit,
    WriteUnit,
)


class SessionInStoreError(RuntimeError):
    """A store function was handed a test's session where it takes a unit."""


def _not_from_store() -> None:
    """Refuse SQL a store function runs on a test's session: it takes a unit (`in_read`,
    `in_write`), whatever name the session went by. Migrations take a connection."""
    caller = sys._getframe(2).f_globals.get("__name__", "")
    if caller.startswith("litwatch.store.") and caller != "litwatch.store.db":
        raise SessionInStoreError(f"{caller} ran SQL on a test's session; hand it a unit")


class Session(psycopg.AsyncConnection[dict[str, Any]]):
    """A test's connection. One made by `clean` or `schema` names its database and schema, for
    the gates a test opens on them. A store function handed one raises (`SessionInStoreError`).
    Typed so that ty checks what a test hands to litwatch, and not the SQL a test checks the
    database with itself, whose rows it reads as it knows them."""

    test_dsn: str
    test_schema: str

    if TYPE_CHECKING:

        async def execute(self, query: Any, params: Any = None, **kwargs: Any) -> Any: ...

    else:

        def execute(self, *args, **kwargs):
            _not_from_store()
            return super().execute(*args, **kwargs)

        def cursor(self, *args, **kwargs):
            _not_from_store()
            return super().cursor(*args, **kwargs)


async def connect(dsn: str, schema: str | None = None) -> Session:
    """An autocommit connection returning rows as dicts, on `schema` when given. One connection
    serves one coroutine at a time; concurrent work takes its own."""
    conn = await Session.connect(dsn, row_factory=dict_row, autocommit=True)
    if schema:
        await conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    return conn


@asynccontextmanager
async def schema(dsn: str) -> AsyncIterator[Session]:
    """A connection to a new, empty, migrated schema of `dsn`'s database, which is dropped at
    the end."""
    name = "test_" + uuid4().hex
    async with await connect(dsn) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            async with await connect(dsn, name) as conn:
                await store.migrate(conn)
                conn.test_dsn, conn.test_schema = dsn, name
                yield conn
        finally:
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


@dataclass(frozen=True)
class _Shared:
    dsn: str
    name: str
    seeded: tuple[str, ...]  # the tables a fresh migrate leaves rows in, kept as it left them
    print: str | None  # its catalog and seeds as migrated (`_fingerprint`); None until it is


# The run's schema from `clean`, once it made one.
_shared: _Shared | None = None

# What a test could change in the schema itself: its relations, columns, constraints, indexes,
# triggers and functions, and the rows the migrations seed. `clean` builds the schema afresh when
# it moved.
_FINGERPRINT = """
SELECT md5(string_agg(item, E'\\n' ORDER BY item)) AS print FROM (
    SELECT format('rel %s %s', relname, relkind) FROM pg_class
    WHERE relnamespace = current_schema()::regnamespace
    UNION ALL
    SELECT format('col %s.%s %s %s %s', c.relname, a.attname,
                  format_type(a.atttypid, a.atttypmod), a.attnotnull,
                  pg_get_expr(d.adbin, d.adrelid))
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE c.relnamespace = current_schema()::regnamespace AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL
    SELECT format('con %s %s %s', conrelid::regclass, conname, pg_get_constraintdef(oid))
    FROM pg_constraint WHERE connamespace = current_schema()::regnamespace
    UNION ALL
    SELECT format('idx %s', pg_get_indexdef(i.indexrelid)) FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relnamespace = current_schema()::regnamespace
    UNION ALL
    SELECT format('trg %s %s', pg_get_triggerdef(t.oid), t.tgenabled) FROM pg_trigger t
    JOIN pg_class c ON c.oid = t.tgrelid
    WHERE c.relnamespace = current_schema()::regnamespace AND NOT t.tgisinternal
    UNION ALL
    SELECT format('fn %s %s', p.oid::regprocedure, md5(p.prosrc)) FROM pg_proc p
    WHERE p.pronamespace = current_schema()::regnamespace
    {seeds}
) items(item)
"""


@asynccontextmanager
async def clean(dsn: str) -> AsyncGenerator[Session]:
    """A connection to the run's migrated schema of `dsn`'s database, every table emptied but
    those the migrations seed (`schema_migrations`, `lanes`), its identities restarted: what a new
    schema from `schema` holds, without migrating one for every test. A test that changed the
    schema itself, or a seeded row, leaves it to be built afresh, here, before the next.
    `drop_shared` drops it at the end of the run."""
    global _shared
    if _shared is not None:
        async with await connect(_shared.dsn, _shared.name) as conn:
            built = _shared.print is not None and _shared.dsn == dsn
            if built and await _fingerprint(conn, _shared.seeded) == _shared.print:
                await _empty(conn, _shared.seeded)
                conn.test_dsn, conn.test_schema = dsn, _shared.name
                yield conn
                return
        async with await connect(_shared.dsn) as admin:
            await admin.execute(_drop(_shared.name))
        _shared = None
    name = "test_" + uuid4().hex
    async with await connect(dsn) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    _shared = _Shared(dsn, name, (), None)  # a migration that fails leaves it to be dropped
    async with await connect(dsn, name) as conn:
        await store.migrate(conn)
        seeded = await _seeded(conn)
        _shared = _Shared(dsn, name, seeded, await _fingerprint(conn, seeded))
        conn.test_dsn, conn.test_schema = dsn, name
        yield conn


def drop_shared() -> None:
    """Drop the run's schema from `clean`, if it made one."""
    global _shared
    if _shared is not None:
        with psycopg.connect(_shared.dsn, autocommit=True) as admin:
            admin.execute(_drop(_shared.name))
        _shared = None


async def _tables(conn: Session, kept: tuple[str, ...] = ()) -> list[str]:
    rows = await (
        await conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() "
            "AND tablename <> ALL(%s) ORDER BY tablename",
            [list(kept)],
        )
    ).fetchall()
    return [r["tablename"] for r in rows]


async def _seeded(conn: Session) -> tuple[str, ...]:
    """The tables a fresh migrate left rows in."""
    seeded = []
    for table in await _tables(conn):
        has = sql.SQL("SELECT EXISTS (SELECT FROM {}) AS has").format(sql.Identifier(table))
        if (await (await conn.execute(has)).fetchone())["has"]:
            seeded.append(table)
    return tuple(seeded)


async def _fingerprint(conn: Session, seeded: tuple[str, ...]) -> str:
    """`_FINGERPRINT` with the rows of the `seeded` tables, or nothing where a test dropped one."""
    seeds = sql.SQL(" ").join(
        sql.SQL("UNION ALL SELECT format('row %s %s', {}, t::text) FROM {} t").format(
            sql.Literal(table), sql.Identifier(table)
        )
        for table in seeded
    )
    query = sql.SQL(_FINGERPRINT).format(seeds=seeds)
    try:
        return (await (await conn.execute(query)).fetchone())["print"]
    except psycopg.errors.UndefinedTable:
        return ""


async def _empty(conn: Session, kept: tuple[str, ...]) -> None:
    tables = sql.SQL(", ").join(sql.Identifier(t) for t in await _tables(conn, kept))
    await conn.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(tables))


def _drop(name: str) -> sql.Composed:
    return sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name))


def _dsn(conn: Connection) -> str:
    return make_conninfo(conn.info.dsn, password=conn.info.password)


async def sibling(conn: Connection) -> Session:
    """A second session on `conn`'s database and schema, as another process's: for work that
    runs alongside, or a lock held elsewhere."""
    other = await connect(_dsn(conn))
    path = (await (await conn.execute("SHOW search_path")).fetchone())["search_path"]
    await other.execute(sql.SQL("SET search_path TO {}").format(sql.SQL(path)))
    return other


def staged(conn: Connection, name: str = "staged") -> WriteUnit:
    """`conn` as a write unit, for a store function called on a session a test stages as
    another process's (`sibling`): the test holds that session's transaction itself
    (`conn.transaction()`), or none, each statement then its own. It takes no lock, and the
    nesting check does not see it, so the test can go on while that transaction is open."""
    return WriteUnit(name, conn, None)


class BridgeError(RuntimeError):
    """A bridged connection was already inside a transaction."""


def _idle(conn: Connection) -> None:
    """Refuse a connection inside a transaction: a unit on it would be a savepoint of that
    transaction, and its commit no commit."""
    status = conn.info.transaction_status
    if status != TransactionStatus.IDLE:
        raise BridgeError(
            f"the bridged connection is not idle ({status.name}); a unit is its own transaction"
        )


class Bridge(DatabaseGate):
    """A Database gate whose units all run on one given connection, with no pool: a Service
    under test then works on the test's own session. One unit at a time, as the connection
    serves one coroutine at a time. The session locks (`held`) take connections of their own,
    as on any gate. It refuses a connection inside a transaction, here and whenever a unit
    opens, so nesting stays strict. Nothing to open or close: the connection is the test's."""

    def __init__(self, conn: Connection) -> None:
        _idle(conn)
        super().__init__(_dsn(conn))
        self._conn = conn

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        pass

    @asynccontextmanager
    async def _connection(self, name: str, share: str) -> AsyncIterator[Connection]:
        del name, share  # every unit's connection is the one given
        _idle(self._conn)
        yield self._conn


# A test's seeds and checks through `store`: one store function, called in a unit of its own on
# the test's connection, committed before the next statement. A seed of several calls that
# must stand or fall together opens `Bridge(conn).write(...)` itself.


async def in_read[**P, T](
    conn: Connection,
    read: Callable[Concatenate[ReadUnit, P], Awaitable[T]],
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """`read(unit, *args, **kwargs)` in a read unit on `conn`."""
    async with Bridge(conn).read(_name(read)) as unit:
        return await read(unit, *args, **kwargs)


async def in_write[**P, T](
    conn: Connection,
    write: Callable[Concatenate[WriteUnit, P], Awaitable[T]],
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """`write(unit, *args, **kwargs)` in a write unit on `conn`, which takes no lock."""
    async with Bridge(conn).write(_name(write)) as unit:
        return await write(unit, *args, **kwargs)


def _name(function: object) -> str:
    return getattr(function, "__qualname__", "test")
