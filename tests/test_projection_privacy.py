"""A4 V2. Simulate an older writer after migration, bypassing today's store safeguards."""

import httpx
import pytest
from psycopg.types.json import Jsonb

from litwatch import store
from litwatch.core import FAILED_RUNS
from litwatch.core.links import Identity
from litwatch.core.privacy import WITHHELD
from litwatch.integrations.deep import Deep, DeepClient
from litwatch.publications import SourceError
from litwatch.store import integrations, links, papers
from tests import settling
from tests.conftest import FAITH, TREE, paper
from tests.fakes_http import FakeArchive, mock
from tests.mcp_client import READ_TOKEN, TOKEN, call, mcp_app, ok, serving
from tests.sessions import Session, in_write
from tests.test_mcp import READ

SECRET = "projection-canary"
PREFIX = "writer refused 403 "
ERROR = PREFIX + '{"metadata": {"user_id": "' + SECRET + '"}}'
PROSE = "We use token=0 as the padding token."
P = paper("2610.00234", version=1, abstract=PROSE)
AUTH = {"authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def failed_digest(conn: Session):
    await settling.save_tree(conn, TREE)
    row = await (
        await conn.execute(
            "INSERT INTO digests(topic, period, day, state, error) "
            "VALUES (%s, 'day', '2026-10-14', 'failed', %s) RETURNING id",
            (FAITH.slug, ERROR),
        )
    ).fetchone()
    return row["id"]


async def test_owner_sees_sanitized_digest_and_run_failures(conn: Session, failed_digest):
    await conn.execute(
        "INSERT INTO runs(kind, finished_at, error) VALUES ('nightly', now(), %s)", (ERROR,)
    )
    async with serving(mcp_app(conn)) as http:
        summary = await http.get("/api/summary", headers=AUTH)
        runs = await http.get("/api/settings/runs", headers=AUTH)
        response = await http.get(f"/api/digests/{failed_digest}", headers=AUTH)
        quality = await http.get("/api/settings/quality", headers=AUTH)
    assert response.json()["state"] == "failed"
    assert response.json()["error"] == PREFIX + WITHHELD
    assert quality.json()["night"]["digests"][0]["error"] == PREFIX + WITHHELD
    assert quality.json()["night"]["error"] == PREFIX + WITHHELD
    assert summary.json()["status"]["error"] == PREFIX + WITHHELD
    assert runs.json()[0]["error"] == PREFIX + WITHHELD


async def test_mcp_gives_the_failed_state_without_any_diagnostic(conn: Session, failed_digest):
    async with serving(mcp_app(conn)) as http:
        answer = await ok(http, "read_digest", digest_id=failed_digest)
    assert "failed" in answer
    assert PREFIX not in answer and SECRET not in answer and WITHHELD not in answer


@pytest.fixture
async def failed_paper(conn: Session):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [P])
    await conn.execute(
        "INSERT INTO step_failures(paper_id, step, topic, paper_revision, failed_runs, last_error) "
        "VALUES (%s, 'analysis', '', 1, %s, %s), (%s, 'grading', %s, 1, %s, %s)",
        (P.id, FAILED_RUNS, ERROR, P.id, FAITH.slug, FAILED_RUNS, ERROR),
    )
    await conn.execute(
        "INSERT INTO fulltext_passes(paper_id, paper_revision, kind, reason, state, "
        "priority, tried_at, failed_runs, last_error) "
        "VALUES (%s, 1, 'deep', 'request', 'failed', 1, now(), %s, %s)",
        (P.id, FAILED_RUNS, ERROR),
    )
    await conn.execute(
        "INSERT INTO jobs(kind, scope, state, papers, error) "
        "VALUES ('process', jsonb_build_object('papers', jsonb_build_array(%s::text)), "
        "'failed', 1, %s)",
        (P.id, ERROR),
    )
    find = await in_write(conn, links.submit_find, P.id, Identity(1, None), by="owner")
    await conn.execute(
        "UPDATE work_items SET state='ended', outcome='failed', ended_at=now(), error=%s "
        "WHERE id=%s",
        (ERROR, find.id),
    )
    app = mcp_app(conn)
    app.state.integrations.append(
        Deep(DeepClient("http://deep.test", http=mock(lambda _: httpx.Response(200))))
    )
    return app


@pytest.mark.parametrize("token", [TOKEN, READ_TOKEN])
async def test_only_the_owner_gets_paper_diagnostics(failed_paper, token):
    async with serving(failed_paper) as http:
        response = await http.get(
            f"/api/papers/{P.id}", headers={"authorization": f"Bearer {token}"}
        )
    page = response.json()
    assert page["abstract"] == PROSE
    assert {s["kind"] for s in page["states"]} == {"analysis_stopped", "ungraded", "card_failed"}
    jobs = [page["process"], page["card_pass"], page["owner_find"]]
    assert all(j["state"] == "failed" for j in jobs)
    expected = PREFIX + WITHHELD if token == TOKEN else None
    assert {s["error"] for s in [*page["states"], *jobs]} == {expected}
    assert SECRET not in response.text


async def test_other_owner_views_of_the_same_failures(failed_paper):
    async with serving(failed_paper) as http:
        jobs = (await http.get("/api/jobs", headers=AUTH)).json()["failed"]
        night = (await http.get("/api/settings/quality", headers=AUTH)).json()["night"]
        text = await ok(http, "get_paper", paper_id=P.id)
    assert {j["kind"] for j in jobs} == {"process", "deep"}
    assert {j["error"] for j in jobs} == {PREFIX + WITHHELD}
    for group in ("analysis_failed", "ungraded", "fulltext"):
        assert night[group][0]["last_error"] == PREFIX + WITHHELD
    assert PROSE in text and PREFIX not in text and SECRET not in text


async def test_mcp_does_not_quote_archive_job_errors(conn: Session):
    class Failed(FakeArchive):
        def handle(self, req: httpx.Request) -> httpx.Response:
            if req.url.path == "/v1/jobs":
                return httpx.Response(202, json={"id": 1, "status": "failed", "error": ERROR})
            return super().handle(req)

    await in_write(conn, papers.upsert, [P])
    async with serving(mcp_app(conn, Failed())) as http:
        text = await ok(http, "read_paper", paper_id=P.id)
        pdf = await ok(http, "view_pdf_page", paper_id=P.id, page=1)
    for answer in (text, pdf):
        assert "cannot get" in answer
        assert PREFIX not in answer and SECRET not in answer


async def test_publication_lookup_does_not_quote_a_signed_url(conn: Session):
    class BrokenSource:
        async def record(self, key):
            raise SourceError("DBLP failed https://example.org/?X-Amz-Signature=" + SECRET)

    await in_write(conn, papers.upsert, [P])
    app = mcp_app(conn)
    app.state.publications = BrokenSource()
    async with serving(app) as http:
        response = await http.put(
            f"/api/papers/{P.id}/publication", headers=AUTH, json={"dblp_key": "conf/test"}
        )
    assert response.status_code == 502
    assert response.json()["detail"].startswith("DBLP failed")
    assert SECRET not in response.text


async def test_mcp_does_not_return_unexpected_exception_text(conn: Session):
    class Broken(FakeArchive):
        def handle(self, req: httpx.Request) -> httpx.Response:
            raise RuntimeError(ERROR)

    async with serving(mcp_app(conn, Broken())) as http:
        answer, error = await call(http, "get_paper", paper_id=P.id)
    assert error and PREFIX not in answer and SECRET not in answer


async def test_deep_review_exception_is_not_a_research_note(conn: Session):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers.upsert, [P])
    why = "account " + SECRET + " exceeded limit"
    unreviewed = f"The read was not reviewed: the review could not run ({why})."
    revision = " It is a revision: the reviews on record are of the drafts before it."
    failed = "The read did not pass its review: scores below 4: clarity 3."
    skipped = f"The revision that should have followed was not made: {why}."
    notes = [
        {"source": "service", "kind": "tool", "note": unreviewed + revision},
        {"source": "service", "kind": "review", "note": failed + " " + skipped},
    ]
    read = READ | {"process_notes": notes}
    await in_write(
        conn,
        integrations.put_card,
        P.id,
        read,
        "deep",
        {},
        revision=1,
        version=1,
        source="latex",
        pass_id=None,
    )

    async def stored_card():
        return (await (await conn.execute("SELECT card FROM deep_cards")).fetchone())["card"]

    written = await stored_card()
    await conn.execute("UPDATE deep_cards SET card=%s", (Jsonb(read),))
    async with serving(mcp_app(conn)) as http:
        answer = await ok(http, "get_paper", paper_id=P.id)
        page = await http.get(
            f"/api/papers/{P.id}", headers={"authorization": f"Bearer {READ_TOKEN}"}
        )
    assert page.status_code == 200
    for body in (page.text, answer):
        assert "not reviewed" in body and "drafts before it" in body and "clarity 3" in body
        assert SECRET not in body
    await conn.execute("DELETE FROM schema_migrations WHERE version=65")
    await store.migrate(conn)
    assert written == await stored_card()
    assert SECRET not in str(written) and written["sections"] == READ["sections"]
