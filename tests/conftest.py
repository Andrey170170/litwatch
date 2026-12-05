"""Shared fixtures: a migrated database, emptied for each test, a few topics and papers, and an
arXiv that stays slow."""

import asyncio
import base64
import json
import os
import threading
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

import arxiv
import httpx
import pytest

from litwatch.core import Depth, Paper, Taxonomy, TaxonomyClass, Topic
from litwatch.events import dispatch
from litwatch.feedback import word
from litwatch.gates.context import Attribution, attributed
from litwatch.gates.database import STRICT_ENV, DatabaseGate
from litwatch.store import runs
from litwatch.store.calls import CallJournal
from tests import sessions
from tests.sessions import Session, in_write
from tests.settling import RULES


@pytest.fixture(autouse=True)
def automatic_deep(monkeypatch):
    """Every configuration settles by `RULES`: automatic Deep cards queued, as with the `deep`
    integration configured. A test of them off passes its own (`settling.OFF`); a test of how
    the configuration gives them reads `settling.configured`."""
    monkeypatch.setattr(word, "rules", lambda config: RULES)


@pytest.fixture(autouse=True)
def strict_gates(monkeypatch):
    """A unit opened inside a unit, a gate called inside one, or a gate call with no
    attribution raises (`gates.database`); a test of the lenient way, as production runs,
    removes the variable."""
    monkeypatch.setenv(STRICT_ENV, "1")


@pytest.fixture(autouse=True)
def attributed_to_the_test():
    """A test's own gate calls are the system's, `test`; what it runs through an Entry (the
    API, MCP, the CLI, `serve`) or a Work gate is attributed there. A test of a call with none
    runs it in an empty context (`contextvars.Context()`)."""
    with attributed(Attribution.system("test")):
        yield


# A small tree with one topic at each depth: Focus under its Area, a Field beside them.
FAITH = Topic(
    slug="cot-faithfulness",
    depth=Depth.FOCUS,
    monogram="CF",
    colour="#c026d3",
    subject="Whether a reasoning trace omits or contradicts a computation the model performed.",
    rubric="A method or benchmark for detecting such mismatch, meant to transfer across tasks.",
    keywords=[r"chain.of.thought", r"\bCoT\b", "faithful"],
)
INTERP = Topic(
    slug="interpretability",
    depth=Depth.AREA,
    monogram="IN",
    colour="#4f46e5",
    subject="Understanding the internal mechanisms and representations of neural networks.",
    interests="Methods that could verify what a reasoning trace claims.",
)
AGENTS = Topic(
    slug="agents",
    depth=Depth.FIELD,
    monogram="AG",
    colour="#ca8a04",
    subject="Language models acting over multiple steps with tools and memory.",
)
TOPICS = [FAITH, INTERP, AGENTS]
TREE = Taxonomy(
    classes=[
        TaxonomyClass(slug="interpretability", name="Interpretability", description=INTERP.subject),
        TaxonomyClass(
            slug="cot-faithfulness",
            name="Chain-of-thought faithfulness",
            description=FAITH.subject,
            parent="interpretability",
        ),
        TaxonomyClass(slug="agents", name="Agents and tool use", description=AGENTS.subject),
        TaxonomyClass(slug="other", name="Other", description="Papers that fit nothing above."),
    ],
    topics=TOPICS,
)


# The Deep read's fixtures, the web app's own (`deep/src/read.ts` is their schema).
READS = Path(__file__).parent.parent / "web" / "src" / "deepread" / "fixtures"
# Two WebP images, 8 by 6 pixels, of different colours.
BLUE = base64.b64decode("UklGRiIAAABXRUJQVlA4TBYAAAAvB0ABAAdQt6IUuf8BgCD8b5uI6H8I")
RUST = base64.b64decode("UklGRiIAAABXRUJQVlA4TBYAAAAvB0ABAAdQrSIXpf8BgCD8b5uI6H8I")


def fixture_read(name: str) -> dict[str, Any]:
    """One of the web app's fixture reads: `icl` or `scarce` (which carries a process note)."""
    return json.loads((READS / f"read-{name}.json").read_text())


def sent_figure(name: str, image: bytes = BLUE, mime: str = "image/webp") -> dict[str, str]:
    """A figure as the deep service sends it with a read (docs/integrations.md)."""
    return {"name": name, "mime": mime, "data": base64.b64encode(image).decode()}


def paper(id: str = "2609.11934", **fields) -> Paper:
    defaults = {
        "title": "Canonical title",
        "abstract": "Canonical abstract",
        "authors": ["Alice Smith", "Bob Jones"],
        "categories": ["cs.CL"],
        "primary_category": "cs.CL",
        "url": f"https://arxiv.org/abs/{id}",
    }
    return Paper(id=id, **{**defaults, **fields})


# The dev host's own services, which `.env.v1` exports for running litwatch: no test reaches one.
HOST_SERVICES = (
    "LITWATCH_ARCHIVE_URL",
    "LITWATCH_ARCHIVE_TOKEN",
    "LITWATCH_ARCHIVE_TOKEN_FILE",
    "LITWATCH_ZOTERO_USER_ID",
    "ZOTERO_API_KEY",
    "ZOTERO_API_KEY_FILE",
    "NOTION_TOKEN",
    "NOTION_TOKEN_FILE",
)


@pytest.fixture(autouse=True)
def no_host_services(monkeypatch):
    for name in HOST_SERVICES:
        monkeypatch.setenv(name, "")  # recorded, so the undo also removes what a test's .env sets
        monkeypatch.delenv(name)


@pytest.fixture
async def conn() -> AsyncIterator[sessions.Session]:
    """A connection to an empty, migrated schema: the run's own, emptied (`sessions.clean`).
    Skips without `TEST_DATABASE_URL`, which must name a disposable database, never a
    production one."""
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("needs a disposable TEST_DATABASE_URL")
    async with sessions.clean(dsn) as c:
        yield c


def pytest_sessionfinish(session: pytest.Session) -> None:
    sessions.drop_shared()


@pytest.fixture
async def db(conn: Session):
    """The Database gate on `conn`'s schema, with a pool of its own."""
    async with gate_on(conn) as gate:
        yield gate


@pytest.fixture
async def gate(conn: Session):
    """The Database gate on `conn`'s schema, as `db`, for the modules whose own `db` fixture is
    a seeded connection."""
    async with gate_on(conn) as g:
        yield g


def gate_on(conn: Session) -> DatabaseGate:
    """A Database gate of its own on `conn`'s schema, with a pool of its own: as another
    process's. Opened and closed with `async with`."""
    return DatabaseGate(conn.test_dsn, conn.test_schema)


async def started(conn: Session, kind: str, *args: Any, alive: bool = False, **kwargs: Any) -> int:
    """`store.runs.start`: an open run, which no work item runs, so not alive; with `alive`,
    one a work item of its own runs under an hour's lease (`lease_lapses` ends it)."""
    run_id = await in_write(conn, runs.start, kind, *args, **kwargs)
    if alive:
        await conn.execute(
            "WITH i AS (INSERT INTO work_items (kind, key, admission, state, lease_token, "
            "lease_until) VALUES ('test', %(key)s, %(key)s, 'running', gen_random_uuid(), "
            "now() + interval '1 hour') RETURNING id, lease_token) "
            "UPDATE runs SET (work_id, lease_token) = (SELECT id, lease_token FROM i) "
            "WHERE id = %(run)s",
            {"key": f"run {run_id}", "run": run_id},
        )
    return run_id


async def lease_lapses(conn: Session, run_id: int) -> None:
    """The lease of the work item that runs the run lapses, as when its process dies."""
    await conn.execute(
        "UPDATE work_items SET lease_until = now() - interval '1 second' "
        "WHERE id = (SELECT work_id FROM runs WHERE id = %s)",
        (run_id,),
    )


class AppClient(httpx.AsyncClient):
    """An HTTP client on an app from `create_app`, which holds the app's Database gate open
    while the client is open, as the app's lifespan does, without the loops the lifespan
    starts: from entering it, or its first request, to leaving it or `aclose`. For the app's
    monitor, `app` is the monitor and `of` the app it reads."""

    def __init__(self, app: Any, *, of: Any = None, **kwargs: Any) -> None:
        super().__init__(transport=httpx.ASGITransport(app=app), **kwargs)
        self.gate, self._opened = (of or app).state.db, False

    async def _open(self) -> None:
        if not self._opened:
            await self.gate.open()
            self._opened = True

    async def __aenter__(self) -> Self:
        await self._open()
        return await super().__aenter__()

    async def send(self, *args: Any, **kwargs: Any) -> httpx.Response:
        await self._open()
        return await super().send(*args, **kwargs)

    async def __aexit__(self, *exc: Any) -> None:
        try:
            await super().__aexit__(*exc)
        finally:
            await self.gate.close()

    async def aclose(self) -> None:
        try:
            await super().aclose()
        finally:
            await self.gate.close()


async def settled(on, timeout: float = 20.0) -> None:
    """Wait until every event in the outbox is settled, read on a connection or a gate. The test
    cluster is shared: another session's open transaction holds back delivery of every event
    written after it began."""
    query = (
        "SELECT NOT EXISTS (SELECT 1 FROM outbox "
        "WHERE xid >= pg_snapshot_xmin(pg_current_snapshot())) AS ok"
    )

    async def ok() -> bool:
        if isinstance(on, DatabaseGate):
            async with on.read("settled") as unit:  # a fresh snapshot each time
                return (await (await unit.execute(query)).fetchone())["ok"]
        return (await (await on.execute(query)).fetchone())["ok"]

    for _ in range(int(timeout / 0.05)):
        if await ok():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("events stayed unsettled: a transaction on the cluster is held open")


async def start(db: DatabaseGate, integration) -> None:
    """`dispatch.start`, once what came before is settled, so it is all behind the cursor."""
    await settled(db)
    await dispatch.start(db, integration)


async def deliver(db: DatabaseGate, integration, now=None) -> int:
    """`dispatch.deliver`, once the events written so far are settled."""
    await settled(db)
    return await dispatch.deliver(db, integration, now)


def answering(answer):
    """A fake arXiv lookup (`search.fetch_by_ids`) that answers `answer(ids)` at once."""

    async def fetch_by_ids(ids):
        return answer(ids)

    return fetch_by_ids


@pytest.fixture
def slow_arxiv(monkeypatch):
    """arXiv's API on a local socket that never finishes answering: it trickles a byte every
    50 ms, so no socket read ever times out. With `trickle = "body"` (the default) it sends its
    status and headers, then the body; with `"headers"`, the headers themselves."""
    stop = threading.Event()

    class Trickle(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                if server.trickle == "headers":
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    while not stop.wait(0.05):
                        self.wfile.write(b"X")
                        self.wfile.flush()
                self.send_response(200)
                self.send_header("Content-Type", "application/atom+xml")
                self.send_header("Content-Length", "1000000")
                self.end_headers()
                while not stop.wait(0.05):
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except OSError:
                pass  # the client hung up

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    server.trickle = "body"
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/api/query?{{}}"
    monkeypatch.setattr(arxiv.Client, "query_url_format", url)
    yield server
    stop.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
async def journal(conn: Session, db):
    return CallJournal(db, await started(conn, "test"))


async def calls(conn: Session):
    return await (await conn.execute("SELECT * FROM inference_calls ORDER BY id")).fetchall()
