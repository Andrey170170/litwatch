"""The run's shared schema (`sessions.clean`): every test finds it as a fresh migrate leaves it."""

import os

import pytest

from litwatch import store
from litwatch.store import papers, runs
from tests import sessions
from tests.conftest import paper
from tests.sessions import in_write


@pytest.fixture
def dsn() -> str:
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("needs a disposable TEST_DATABASE_URL")
    return dsn


async def rows_left(conn: sessions.Session) -> dict[str, int]:
    tables = await (
        await conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
    ).fetchall()
    counts = {}
    for t in tables:
        row = await (await conn.execute(f'SELECT count(*) AS n FROM "{t["tablename"]}"')).fetchone()
        counts[t["tablename"]] = row["n"]
    return {name: n for name, n in counts.items() if n}


async def test_the_next_test_finds_the_rows_a_fresh_migrate_leaves_and_its_ids_restarted(dsn):
    async with sessions.schema(dsn) as fresh:
        migrated = await rows_left(fresh)
    assert "lanes" in migrated
    async with sessions.clean(dsn) as conn:
        first = await in_write(conn, runs.start, "test")
        await in_write(conn, runs.start, "test")
        await in_write(conn, papers.upsert, [paper()])
        assert set(await rows_left(conn)) >= {"runs", "papers"}
    async with sessions.clean(dsn) as conn:
        assert await rows_left(conn) == migrated
        assert await in_write(conn, runs.start, "test") == first


@pytest.mark.parametrize(
    "change",
    [
        "CREATE TABLE probe (id int PRIMARY KEY)",
        "ALTER TABLE papers ADD CONSTRAINT reject_paper CHECK (id <> 'x')",
        "ALTER TABLE papers ALTER COLUMN title DROP NOT NULL",
        "DELETE FROM schema_migrations WHERE version = 1",
        "UPDATE lanes SET capacity = 99 WHERE name = 'owner'",
    ],
)
async def test_a_schema_a_test_changed_is_built_afresh_for_the_next(dsn, change):
    async with sessions.clean(dsn) as conn:
        changed = conn.test_schema
        await conn.execute(change)
    async with sessions.clean(dsn) as conn:
        rebuilt = conn.test_schema
    async with sessions.clean(dsn) as conn:
        kept = conn.test_schema
    assert rebuilt != changed
    assert kept == rebuilt


async def test_a_schema_whose_migration_failed_is_dropped_when_the_next_is_built(dsn, monkeypatch):
    async def schemas(conn: sessions.Session) -> int:
        found = "SELECT count(*) AS n FROM pg_namespace WHERE nspname LIKE 'test\\_%'"
        return (await (await conn.execute(found)).fetchone())["n"]

    async with sessions.clean(dsn) as conn:
        before = await schemas(conn)
        await conn.execute("CREATE TABLE probe (id int PRIMARY KEY)")  # the next is built afresh

    async def broken(conn: sessions.Session) -> None:
        raise RuntimeError("a migration that fails")

    with monkeypatch.context() as patch:
        patch.setattr(store, "migrate", broken)
        with pytest.raises(RuntimeError, match="a migration that fails"):
            async with sessions.clean(dsn):
                pass
    async with sessions.clean(dsn) as conn:
        assert await schemas(conn) == before
