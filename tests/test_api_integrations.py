"""The API's side of integrations: their cards under Settings, retry and skip, card requests,
the stored card on the paper page, and search providers merged into search."""

import threading
import time
from datetime import UTC, datetime

import httpx
import pytest

from litwatch import events
from litwatch.api import create_app, monitor
from litwatch.config import Config
from litwatch.core import SearchHit
from litwatch.core.privacy import WITHHELD
from litwatch.integrations.deep import Deep, DeepClient
from litwatch.integrations.webhook import Webhook
from litwatch.store import integrations as state
from litwatch.store import outbox
from litwatch.store import papers as papers_store
from tests import sessions, settling
from tests.conftest import TREE, AppClient, deliver, paper, settled, start
from tests.sessions import Bridge, Session, in_write, staged

TOKEN = "s3cret"
AUTH = {"authorization": f"Bearer {TOKEN}"}
P = paper("2610.00001", title="Hidden traces", abstract="Hidden computation in CoT.")
# What a stored card says it was written from.
LABEL = {"revision": 1, "version": 1, "source": "latex"}


class Carder:
    """Handles card requests as events, says it makes cards (as integrations did before the
    Deep worker), and fails on the events it is told to."""

    name = "carder"
    description = "Makes cards on request."
    makes_cards = True

    def __init__(self):
        self.fail: set[int] = set()

    def wants(self, event):
        return event.type == events.CARD_REQUESTED

    async def handle(self, db, event):
        if event.id in self.fail:
            raise RuntimeError("the card service is down")


class Shelf:
    """A search provider: some hits, after a delay, or an error."""

    description = "Answers searches."

    def __init__(self, name, hits=(), delay=0.0, error=None):
        self.name, self.hits, self.delay, self.error = name, list(hits), delay, error
        self.threads: list[str] = []
        self.asked: list = []  # the filters of each search

    def wants(self, event):
        return False

    async def handle(self, db, event):
        pass

    def search(self, query, filters):
        self.threads.append(threading.current_thread().name)
        self.asked.append(filters)
        time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.hits


def hit(pid: str, day: int) -> SearchHit:
    return SearchHit(
        id=pid,
        title=f"Paper {pid}",
        authors=["A. Author"],
        published=datetime(2026, 9, day, tzinfo=UTC),
    )


@pytest.fixture
async def make(conn: Session):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [P])
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    clients = []

    async def make(integrations=(), config=None, timeout=None):
        app = create_app(dsn, TOKEN, config or Config(), integrations=list(integrations))
        if timeout is not None:
            app.state.search_timeout = timeout
        c = AppClient(app, base_url="http://test", headers=AUTH)
        clients.append(c)
        return c

    yield make
    for c in clients:
        await c.aclose()


async def test_settings_show_each_integration_with_its_lag_and_what_it_is_stuck_on(
    conn: Session, db, make
):
    carder = Carder()
    config = Config(integrations={"carder": {"use": "x.y"}, "old": {"enabled": False}})
    client = await make([carder, Shelf("shelf")], config)
    await start(db, carder)
    first = await in_write(conn, outbox.emit, events.CARD_REQUESTED, P.id)
    await in_write(conn, outbox.emit, events.PAPER_SAVED, P.id)
    carder.fail = {first}
    await deliver(db, carder)

    cards = {c["name"]: c for c in (await client.get("/api/settings/integrations")).json()}
    assert list(cards) == ["carder", "shelf", "old"]
    stuck = cards["carder"]
    assert stuck["enabled"] and stuck["description"] == "Makes cards on request."
    assert stuck["lag"] == 2 and not stuck["answers_card_requests"]
    assert stuck["failing"]["event_id"] == first
    assert stuck["failing"]["type"] == "card.requested" and stuck["failing"]["failures"] == 1
    assert "the card service is down" in stuck["failing"]["error"]
    assert cards["shelf"]["search"] == {
        "queries": 0,
        "left_out": 0,
        "last_error": None,
        "last_error_at": None,
    }
    assert cards["old"]["enabled"] is False and cards["old"]["description"] is None

    # Retry: the backoff is waived. Skip: the cursor moves past it.
    assert (await client.post("/api/settings/integrations/carder/retry")).status_code == 204
    assert (await in_write(conn, outbox.cursor, "carder")).retry_at is None
    # A skip confirmed for another event skips nothing.
    stale = await client.post(
        "/api/settings/integrations/carder/skip", params={"event_id": first + 1000}
    )
    assert stale.status_code == 409 and stale.json()["detail"] == "another event is failing now"
    skipped = await client.post(
        "/api/settings/integrations/carder/skip", params={"event_id": first}
    )
    assert skipped.json()["event_id"] == first
    assert (await client.post("/api/settings/integrations/carder/skip")).status_code == 409
    assert (await client.post("/api/settings/integrations/carder/retry")).status_code == 409
    assert (await client.post("/api/settings/integrations/nobody/retry")).status_code == 404
    await deliver(db, carder)
    cards = {c["name"]: c for c in (await client.get("/api/settings/integrations")).json()}
    assert cards["carder"]["failing"] is None and cards["carder"]["skipped"] == 1


async def test_an_integration_that_reacts_to_no_event_is_never_shown_behind(conn: Session, make):
    # A cursor deep kept from when the dispatcher ran it, with events written since.
    await in_write(conn, outbox.cursor, "deep")
    await in_write(conn, outbox.emit, events.PAPER_SAVED, P.id)
    await settled(conn)
    healthy = httpx.MockTransport(lambda r: httpx.Response(200, json={"auth": {"state": "ok"}}))
    deep = Deep(DeepClient("http://deep.test", http=httpx.AsyncClient(transport=healthy)))
    client = await make([deep])
    cards = (await client.get("/api/settings/integrations")).json()
    assert [(c["name"], c["lag"], c["failing"]) for c in cards] == [("deep", 0, None)]
    found = await monitor.facts(Bridge(conn), Config(), [deep], None)
    assert "deep" not in found.cursors
    await deep.aclose()


async def test_a_card_request_needs_an_integration_that_answers_it(conn: Session, make):
    # Webhooks pass card requests on, even one filtered to them; neither makes a card.
    bare = await make(
        [Webhook("http://hook.test"), Webhook("http://h.test", name="cards", patterns=("card.*",))]
    )
    assert (await bare.post(f"/api/papers/{P.id}/card")).status_code == 409
    paper_page = (await bare.get(f"/api/papers/{P.id}")).json()
    assert paper_page["card"] is None and paper_page["card_requestable"] is False

    # Nor does an integration that only says it makes cards: the Deep worker takes the built-in
    # `deep` integration alone (test_deep.py follows a request through it).
    marked = await make([Carder()])
    assert (await marked.post(f"/api/papers/{P.id}/card")).status_code == 409
    assert (await marked.get(f"/api/papers/{P.id}")).json()["card_requestable"] is False

    # A stored card shows, integration or not.
    await in_write(
        conn, state.put_card, P.id, {"key_claim": "K."}, "deep-model", {}, **LABEL, pass_id=None
    )
    shown = (await bare.get(f"/api/papers/{P.id}")).json()
    assert shown["card"]["card"] == {"key_claim": "K."} and shown["card"]["model"] == "deep-model"
    assert shown["card_requestable"] is False


async def test_search_adds_what_providers_find_outside_the_collection(conn: Session, make):
    archive = Shelf("archive", [hit("2609.00002", 2), hit(P.id, 3), hit("2609.00003", 9)])
    slow = Shelf("slow", [hit("2609.00004", 4)], delay=0.5)
    broken = Shelf("broken", error=RuntimeError("index is rebuilding"))
    client = await make([archive, slow, broken], timeout=0.1)

    found = (await client.get("/api/papers", params={"q": "hidden"})).json()
    assert [r["id"] for r in found["rows"]] == [P.id]
    # The collection's paper is not repeated; the archive's order; each says who found it.
    assert [(r["id"], r["source"]) for r in found["outside"]] == [
        ("2609.00002", "archive"),
        ("2609.00003", "archive"),
    ]
    assert found["left_out"] == ["slow", "broken"]
    # On search's own pool: a provider stuck in its thread holds none of the default pool's.
    assert archive.threads and all(t.startswith("search") for t in archive.threads)
    cards = {c["name"]: c for c in (await client.get("/api/settings/integrations")).json()}
    assert cards["slow"]["search"]["left_out"] == 1
    assert "no answer within" in cards["slow"]["search"]["last_error"]
    assert "index is rebuilding" in cards["broken"]["search"]["last_error"]

    # A failure can repeat a secret before its label, even beyond the display limit.
    detail = '{"message":"search-canary' + "x" * 300 + '","user_id":"search-canary"}'
    # The window goes to the providers as it is.
    window = {"q": "hidden", "since": "2025-03-01", "until": "2026-02-28"}
    for suffix in (detail, "(api_key: search-canary)"):
        broken.error = RuntimeError("Service rejected search-canary " + suffix)
        await client.get("/api/papers", params=window)
        cards = {c["name"]: c for c in (await client.get("/api/settings/integrations")).json()}
        assert cards["broken"]["search"]["last_error"] == WITHHELD
    asked = archive.asked[-1]
    assert (str(asked.since), str(asked.until)) == ("2025-03-01", "2026-02-28")
    # Topic, saved and code are the collection's: no outside band with them, even code=false;
    # `source` picks a band.
    collection = ({"topic": "cot-faithfulness"}, {"saved": "true"}, {"code": "false"})
    for params in (*collection, {"source": "collection"}):
        got = (await client.get("/api/papers", params={"q": "hidden", **params})).json()
        assert got["outside"] == [] and got["left_out"] == []
    only = (await client.get("/api/papers", params={"q": "hidden", "source": "outside"})).json()
    assert only["rows"] == [] and len(only["outside"]) == 2


async def test_the_outside_band_keeps_the_providers_order_and_asks_for_their_newest(make):
    # archive.md, Search: the archive ranks, and litwatch keeps its order; date orders stay.
    first = Shelf("archive", [hit("2609.00002", 2), hit("2609.00003", 9)])
    second = Shelf("other", [hit("2609.00004", 5), hit("2609.00002", 2)])
    client = await make([first, second])
    for sort in (None, "best", "rarest", "title"):
        params = {"q": "x"} | ({"sort": sort} if sort else {})
        found = (await client.get("/api/papers", params=params)).json()
        assert [r["id"] for r in found["outside"]] == ["2609.00002", "2609.00003", "2609.00004"]
        assert first.asked[-1].sort == "relevance"
    found = (await client.get("/api/papers", params={"q": "x", "sort": "newest"})).json()
    assert [r["id"] for r in found["outside"]] == ["2609.00003", "2609.00004", "2609.00002"]
    assert (first.asked[-1].sort, second.asked[-1].sort) == ("newest", "newest")


async def test_the_search_box_names_the_archives_size(make):
    from litwatch.archive import ArchiveClient
    from litwatch.integrations.archive import Archive
    from tests.fakes_http import mock

    counts = iter([{"indexed_papers": 3_100_000}, {"indexed_papers": 0}])
    status = mock(lambda req: httpx.Response(200, json=next(counts)))
    archive = Archive(ArchiveClient("http://archive.test", "archive-token", http=status))
    down = Archive(
        ArchiveClient("http://archive.test", "t", http=mock(lambda _: httpx.Response(503)))
    )
    client = await make([archive])
    assert (await client.get("/api/search/scope")).json() == {"archive_papers": 3_100_000}
    assert (await client.get("/api/search/scope")).json() == {"archive_papers": None}  # building
    for providers in ([], [Shelf("other")], [down]):
        client = await make(providers)
        assert (await client.get("/api/search/scope")).json() == {"archive_papers": None}


async def test_the_changes_feed_reads_on_from_a_position_and_misses_no_late_commit(
    conn: Session, make
):
    client = await make()
    await settled(conn)
    first = (await client.get("/api/events")).json()
    assert [e["type"] for e in first["events"]][:1] == ["paper.added"]  # the fixture's paper
    other = await sessions.sibling(conn)
    try:
        async with other.transaction():
            early = await outbox.emit(staged(other), events.PAPER_SAVED, P.id)  # not yet committed
            late = await in_write(conn, outbox.emit, events.PAPER_UNSAVED, P.id)
            held = (await client.get("/api/events", params={"after": first["next"]})).json()
            assert held == {"events": [], "next": first["next"]}
    finally:
        await other.close()
    await settled(conn)
    newer = (await client.get("/api/events", params={"after": first["next"]})).json()
    assert [e["id"] for e in newer["events"]] == [early, late]
    assert newer["next"] != first["next"]
    assert (await client.get("/api/events", params={"after": "12"})).status_code == 422
    assert (await client.get("/api/events", params={"limit": 0})).status_code == 422
