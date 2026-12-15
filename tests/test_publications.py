"""Published versions: DBLP matching, BibTeX from the record, lookup when due, the owner's
correction, and Copy BibTeX looking up only a single paper."""

import asyncio
import threading
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from litwatch.api import create_app
from litwatch.config import Config
from litwatch.core import Hand, Publication
from litwatch.core.work import PUBLICATIONS
from litwatch.core.work import command as command_class
from litwatch.jobs import publications as lookups
from litwatch.jobs import scheduler
from litwatch.publications import SourceError, dblp
from litwatch.publications.bibtex import Cited, entries
from litwatch.store import papers as papers_store
from litwatch.store import publications as store
from litwatch.store import work, work_history
from tests import settling
from tests.conftest import AppClient, gate_on, paper
from tests.scripted import CONFIG
from tests.sessions import Session, in_read, in_write
from tests.working import QUIET, ended, in_an_item, items_of, served, until

TOKEN = "s3cret"
NIPS = Publication(
    dblp_key="conf/nips/VaswaniSPUJGKP17",
    title="Attention is All you Need",
    authors=["Ashish Vaswani", "Noam Shazeer"],
    kind="inproceedings",
    venue="NIPS",
    container="Advances in Neural Information Processing Systems 30.",
    pages="5998-6008",
    year=2017,
)
P = paper("1706.03762", title="Attention Is All You Need", authors=["Ashish Vaswani"])
Q = paper("2610.00002", title="Not yet published")


def _uri(v):
    return {"type": "uri", "value": v}


def _lit(v):
    return {"type": "literal", "value": v}


async def test_dblp_chooses_the_latest_record_outside_corr_and_reads_it():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = parse_qs(urlsplit(str(request.url)).query)["query"][0]
        asked.append(request.headers["user-agent"])
        if "?rec ?year" in query:
            assert "10.48550/ARXIV.1706.03762" in query and '"abs/1706.03762"' in query
            # The paper's current arXiv title is matched too, normalized.
            assert '"attentionisallyouneed"' in query
            rows = [
                {"rec": _uri(dblp.REC + "conf/uist/Poster16"), "year": _lit("2016")},
                {"rec": _uri(dblp.REC + "conf/nips/VaswaniSPUJGKP17"), "year": _lit("2017")},
            ]
        elif "hasSignature" in query:
            rows = [
                {"n": _lit("1"), "name": _lit("Ashish Vaswani")},
                {"n": _lit("2"), "name": _lit("Wei Wang 0001")},
            ]
        else:
            assert "conf/nips/VaswaniSPUJGKP17" in query
            rows = [
                {
                    "title": _lit("Attention is All you Need."),
                    "type": _uri("http://purl.org/net/nknouf/ns/bibtex#Inproceedings"),
                    "venue": _lit("NIPS"),
                    "book": _lit("Advances in Neural Information Processing Systems 30"),
                    "pages": _lit("5998-6008"),
                    "year": _lit("2017"),
                    "doi": _uri("https://doi.org/10.5555/3295222"),
                }
            ]
        return httpx.Response(200, json={"results": {"bindings": rows}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    found = await dblp.Dblp(client, pause=0).find("1706.03762", "Attention Is All You Need")
    assert found.dblp_key == "conf/nips/VaswaniSPUJGKP17" and found.kind == "inproceedings"
    assert found.title == "Attention is All you Need" and found.doi == "10.5555/3295222"
    assert found.authors == ["Ashish Vaswani", "Wei Wang"]  # without DBLP's homonym number
    assert found.container == "Advances in Neural Information Processing Systems 30"
    assert all(ua.startswith("litwatch") for ua in asked)


async def test_a_doi_the_authors_gave_arxiv_names_the_record_directly():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = parse_qs(urlsplit(str(request.url)).query)["query"][0]
        asked.append(query)
        if "LIMIT 1" in query and "dblp:doi" in query:
            rows = [{"rec": _uri(dblp.REC + "journals/jbi/Zong24")}]
        elif "hasSignature" in query:
            rows = []
        else:
            rows = [
                {"title": _lit("Advancing text mining."), "venue": _lit("J. Biomed. Informatics")}
            ]
        return httpx.Response(200, json={"results": {"bindings": rows}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    found = await dblp.Dblp(client, pause=0).find("2403.04261", None, "10.1016/j.jbi.2024.1")
    assert found.dblp_key == "journals/jbi/Zong24"
    assert not any("?rec ?year" in q for q in asked)  # no matching needed


def test_identifiers_are_checked_before_they_reach_a_query():
    with pytest.raises(ValueError):
        dblp._safe_id('1706.03762" } DROP')
    with pytest.raises(ValueError):
        dblp._safe_key("conf/nips/x> <y")
    assert dblp._safe_key("https://dblp.org/rec/conf/nips/X17.html") == "conf/nips/X17"
    assert dblp.clean_doi("https://doi.org/10.1145/3292500.3330701") == "10.1145/3292500.3330701"
    with pytest.raises(ValueError):
        dblp.clean_doi("not a doi")


def test_bibtex_cites_the_published_record_under_the_arxiv_key():
    cited = Cited(id=P.id, title=P.title, authors=P.authors, year=2017)
    arxiv = entries([cited])
    published = entries([cited], {P.id: NIPS})
    assert arxiv.split(",")[0] == "@misc{vaswani2017attention"
    assert published.split(",")[0] == "@inproceedings{vaswani2017attention"
    assert "booktitle = {Advances in Neural Information Processing Systems 30}" in published
    assert "pages = {5998--6008}" in published and "eprint = {1706.03762}" in published
    # A DOI the owner gave that DBLP does not know rides on the arXiv entry.
    doi_only = entries([cited], {P.id: Publication(doi="10.1/x")})
    assert doi_only.startswith("@misc{") and "doi = {10.1/x}" in doi_only


class Source:
    """A scripted PublicationSource."""

    def __init__(self, records=None):
        self.records = records or {}
        self.asked: list[str] = []
        self.down = False

    async def find(self, paper_id, title=None, doi=None):
        self.asked.append(paper_id)
        if self.down:
            raise SourceError("down")
        return self.records.get(paper_id)

    async def record(self, key):
        return next((r for r in self.records.values() if r.dblp_key == key), None)

    async def by_doi(self, doi):
        return None


@pytest.fixture
async def db(conn: Session):
    await in_write(conn, papers_store.upsert, [P, Q])
    for p in (P, Q):
        await settling.toggle(conn, p.id, Hand.SAVE)
    return conn


async def run(gate, source, limit: int = lookups.LIMIT) -> dict[str, int]:
    """A publications run as `litwatch publications` has `serve` run one: in a work item
    admitted as `publications`."""
    return await in_an_item(
        gate, "publications", lambda: lookups.run(gate, source, limit), holds="publications"
    )


async def events(conn: Session):
    rows = await (
        await conn.execute("SELECT paper_id FROM outbox WHERE type = 'publication.found'")
    ).fetchall()
    return [r["paper_id"] for r in rows]


async def test_saved_papers_are_looked_up_once_then_monthly_while_unpublished(db: Session, gate):
    source = Source({P.id: NIPS})
    counts = await run(gate, source)
    assert counts == {"looked_up": 2, "found": 1, "failed": 0}
    assert await events(db) == [P.id]
    # Nothing is due until a month has passed, and a found record is never looked up again.
    assert await in_read(db, store.due, 10) == []
    await db.execute("UPDATE publications SET checked_at = now() - interval '31 days'")
    assert await in_read(db, store.due, 10) == [Q.id]
    # Two years after the first look and the save, an unpublished paper is left alone.
    await db.execute("UPDATE publications SET first_checked_at = now() - interval '731 days'")
    await db.execute("UPDATE library SET saved_at = now() - interval '731 days'")
    assert await in_read(db, store.due, 10) == []
    # Saved again years later, it is looked up at once, and monthly from that save.
    await db.execute("UPDATE library SET saved_at = now() WHERE paper_id = %s", (Q.id,))
    assert await in_read(db, store.due, 10) == [Q.id]
    # The same record found again is no new event.
    await lookups.look_up(gate, source, P.id)
    assert await events(db) == [P.id]


async def test_runs_never_overlap(db: Session, gate, tmp_path, monkeypatch):
    """Each run takes its due papers once: one beside another could die unseen (monitoring).
    `litwatch publications`, through its real command, has `serve` run it under the
    `publications` hold; a fire after it started waits for it to end, then runs a lookup
    of its own, after it."""
    from tests.working import command  # noqa: PLC0415

    class Held(Source):
        """Held at its first lookup until let go: across threads, as the command runs its own
        event loop in one."""

        def __init__(self) -> None:
            super().__init__()
            self.going, self.hold = threading.Event(), threading.Event()

        async def find(self, paper_id, title=None, doi=None):
            self.going.set()
            while not self.hold.is_set():
                await asyncio.sleep(0.02)
            return await super().find(paper_id, title, doi)

    source = Held()

    async def going() -> bool:
        return source.going.is_set()

    async def ended() -> bool:
        (row,) = await items_of(db, "publications", fire.key)
        return row["state"] == "ended"

    quiet = CONFIG.model_copy(update={"schedule": QUIET})
    async with served(gate, quiet, publications=source):
        ran = asyncio.create_task(command(db, tmp_path, monkeypatch, "publications", config=None))
        try:
            await until(going, "the command's run to start")
            async with gate.write("a fire") as unit:
                fired = datetime.now(UTC)
                fire = await work.submit(
                    unit, PUBLICATIONS, scheduler.fire_key(fired), lasting=True
                )
            await asyncio.sleep(0.3)
            assert not await ended()  # it waits for the command's run
            source.hold.set()
            result = await asyncio.wait_for(ran, 20)
            await until(ended, "the fire's item to end")
        finally:  # a failure above lets the command's thread go, rather than hang
            source.hold.set()
            await asyncio.wait({ran}, timeout=20)
    assert result.exit_code == 0, result.output
    first, second = await (
        await db.execute("SELECT * FROM runs WHERE kind = 'publications' ORDER BY id")
    ).fetchall()
    assert second["started_at"] >= first["finished_at"]
    query = (
        "SELECT w.outcome, h.resource FROM work_items w JOIN work_holds h ON h.item_id = w.id "
        "WHERE w.kind = 'command:publications'"
    )
    (item,) = await (await db.execute(query)).fetchall()
    assert (item["resource"], item["outcome"]) == ("publications", "done")


async def test_a_run_stops_when_dblp_keeps_failing(db: Session, gate, monkeypatch):
    monkeypatch.setattr(lookups, "GIVE_UP_AFTER", 2)
    source = Source()
    source.down = True
    counts = await run(gate, source)
    assert counts["failed"] == 2
    rec = await (await db.execute("SELECT error FROM runs WHERE kind = 'publications'")).fetchone()
    assert "stopped after 2 failures" in rec["error"]
    assert set(await in_read(db, store.due, 10)) == {P.id, Q.id}  # still due: nothing was stored
    (item,) = await items_of(db, "test:publications", "publications")
    assert item["progress_at"] is None


async def test_an_unpublished_check_clears_a_running_publications_alarm(db: Session, gate):
    checking = asyncio.Event()
    first_answer = asyncio.Event()
    next_check = asyncio.Event()

    class Paused(Source):
        async def find(self, paper_id, title=None, doi=None):
            if self.asked:
                next_check.set()
                await asyncio.Event().wait()
            checking.set()
            await first_answer.wait()
            return await super().find(paper_id, title, doi)

    source = Paused()
    config = CONFIG.model_copy(update={"schedule": QUIET})
    klass = command_class("publications")
    async with served(gate, config, publications=source):
        item = await in_write(db, work.submit, klass, "check", scope={"limit": 2})
        async with asyncio.timeout(10):
            await checking.wait()
            await db.execute(
                "UPDATE work_items SET active_since = now() - interval '16 minutes' WHERE id = %s",
                (item.id,),
            )
            (alarm,) = await in_read(db, work_history.incidents)
            assert (alarm.work_id, alarm.code) == (item.id, "stalled")
            first_answer.set()
            await next_check.wait()
        check = await in_read(db, store.get, source.asked[0])
        (running,) = await items_of(db, klass.kind, "check")
        assert check is not None and check["record"] is None
        assert running["state"] == "running" and running["progress_at"] is not None
        assert running["progress_at"] >= check["checked_at"]
        assert await in_read(db, work_history.incidents) == []


async def test_publication_check_rolls_back_when_progress_cannot_commit(db: Session, gate):
    await db.execute(
        "ALTER TABLE work_items ADD CONSTRAINT no_publication_progress "
        "CHECK (kind <> 'command:publications' OR progress_at IS NULL)"
    )
    config = CONFIG.model_copy(update={"schedule": QUIET})
    klass = command_class("publications")
    source = Source({P.id: NIPS, Q.id: NIPS})
    async with served(gate, config, publications=source):
        item = await in_write(db, work.submit, klass, "check", scope={"limit": 1})
        await until(ended(gate, item.id), "the publications command ends")
    (failed,) = await items_of(db, klass.kind, "check")
    assert failed["outcome"] == "failed" and "no_publication_progress" in failed["error"]
    assert failed["progress_at"] is None
    assert await in_read(db, store.get, source.asked[0]) is None
    assert await events(db) == []


async def test_the_owners_choice_is_kept_and_copy_looks_up_only_one_paper(db: Session, gate):
    other = NIPS.model_copy(update={"dblp_key": "conf/iclr/Other18", "venue": "ICLR"})
    source = Source({P.id: NIPS, Q.id: other})
    dsn = f"{db.test_dsn}?options=-csearch_path%3D{db.test_schema}"
    app = create_app(dsn, TOKEN, Config(), publications=source)
    headers = {"authorization": f"Bearer {TOKEN}"}
    async with AppClient(app, base_url="http://t", headers=headers) as c:
        # An export of several papers never waits on DBLP.
        text = (await c.post("/api/bibtex", json={"ids": [P.id, Q.id]})).text
        assert source.asked == [] and text.count("@misc{") == 2
        # Copying one paper looks it up first, and the entry cites the published version.
        text = (await c.post("/api/bibtex", json={"ids": [P.id]})).text
        assert source.asked == [P.id] and text.startswith("@inproceedings{")
        page = (await c.get(f"/api/papers/{P.id}")).json()
        assert page["publication"]["venue"] == "NIPS" and not page["publication_by_owner"]

        # The owner says Q's published version is P's record; a lookup does not replace it.
        r = await c.put(f"/api/papers/{Q.id}/publication", json={"dblp_key": NIPS.dblp_key})
        assert r.status_code == 200 and r.json()["venue"] == "NIPS"
        await lookups.look_up(gate, source, Q.id)
        page = (await c.get(f"/api/papers/{Q.id}")).json()
        assert page["publication"]["venue"] == "NIPS" and page["publication_by_owner"]
        assert await in_read(db, store.due, 10) == []
        # "None" is a choice too.
        r = await c.put(f"/api/papers/{Q.id}/publication", json={"none": True})
        assert r.status_code == 200 and r.json() is None
        assert (await c.post("/api/bibtex", json={"ids": [Q.id]})).text.startswith("@misc{")
        # Exactly one of key, DOI or none; an unknown key is a 404.
        bad = await c.put(f"/api/papers/{Q.id}/publication", json={"doi": "10.1/x", "none": True})
        assert bad.status_code == 422
        missing = await c.put(f"/api/papers/{Q.id}/publication", json={"dblp_key": "conf/x/Y1"})
        assert missing.status_code == 404
    assert (await events(db)).count(Q.id) == 1


async def test_two_first_lookups_at_once_announce_the_record_once(db: Session, gate):
    async with gate_on(db) as other:  # another process's
        await asyncio.gather(
            lookups.store_record(gate, P.id, NIPS), lookups.store_record(other, P.id, NIPS)
        )
    assert await events(db) == [P.id]


async def test_copy_gives_what_is_stored_when_dblp_is_slow(db: Session, gate, monkeypatch):
    monkeypatch.setattr(lookups, "COPY_DEADLINE", 0.05)

    class Stalled(Source):
        async def find(self, paper_id, title=None, doi=None):
            await asyncio.sleep(5)

    async with asyncio.timeout(1):  # far short of the stalled lookup
        assert await lookups.for_copy(gate, Stalled(), P.id) is None  # nothing stored: arXiv
    assert await in_read(db, store.get, P.id) is None  # an unanswered lookup stores nothing
