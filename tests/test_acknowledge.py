"""Acknowledge on Needs you (DESIGN.md, Needs you; decision 72): the owner marks stopped steps,
full-text passes and failed digests seen, each as the page showed it, and they stop counting in
the run status. One that recovers and fails again comes back; a failed nightly run is never
acknowledged. Deep notes (decision 82) are acknowledged for the card shown, and count nowhere."""

from datetime import date, datetime, timedelta

import pytest

from litwatch.api import create_app
from litwatch.config import Config
from litwatch.core import FAILED_RUNS, Cause, Fit, Verdict
from litwatch.core.digests import DigestPeriod, DigestState
from litwatch.store import digests as digests_store
from litwatch.store import failures, verdicts
from litwatch.store import fulltext as fulltext_store
from litwatch.store import integrations as cards
from litwatch.store import papers as papers_store
from tests import settling
from tests.conftest import FAITH, TREE, AppClient, paper
from tests.sessions import Session, in_read, in_write

TOKEN = "s3cret"
P = paper("2610.00001", title="Traces that hide steps", abstract="Hidden computation in CoT.")
Q = paper("2610.00002", title="A near neighbour", abstract="Sparse features.")
R = paper("2610.00003", title="Probing a trace", abstract="Linear probes on CoT.")
DAY = date(2026, 10, 18)
STOPPED = ("awaiting_classification", "analysis_failed", "ungraded", "fulltext_failed")


@pytest.fixture
async def client(conn: Session):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [P, Q, R])
    await conn.execute(
        "INSERT INTO runs (kind, started_at, finished_at) VALUES ('nightly', now(), now())"
    )
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    app = create_app(dsn, TOKEN, Config())
    headers = {"authorization": f"Bearer {TOKEN}"}
    async with AppClient(app, base_url="http://t", headers=headers) as c:
        yield c


async def stop(conn: Session, p, step: str, topic: str = "") -> None:
    """Three unusable answers in a row: the step waits for the owner."""
    for _ in range(FAILED_RUNS):
        await in_write(conn, failures.failed, p, step, "unusable", counts=True, topic=topic)


async def fail_pass(conn: Session, pass_id: int) -> None:
    """The pass fails three runs, as the worker records them."""
    for _ in range(FAILED_RUNS):
        await conn.execute("UPDATE fulltext_passes SET state = 'ready' WHERE id = %s", (pass_id,))
        (claimed,) = await in_write(conn, fulltext_store.claim, timedelta(minutes=5))
        await in_write(conn, fulltext_store.failed, claimed, "no text to be had", counts=True)


async def stop_pass(conn: Session) -> int:
    """R central on the Focus topic gets a Brief pass, which fails three runs."""
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model) VALUES (%s, 1, 'x', 'interpretability', 'm')",
        (R.id,),
    )
    central = Verdict(
        paper_id=R.id, topic=FAITH.slug, topic_version="v", fit=Fit.CENTRAL, reason="r",
        opinions={},
    )  # fmt: skip
    await in_write(conn, verdicts.add, central)
    await settling.settle(conn, R.id, cause=Cause.VERDICT)
    (row,) = await (
        await conn.execute("SELECT id FROM fulltext_passes WHERE kind = 'brief'")
    ).fetchall()
    await fail_pass(conn, row["id"])
    return row["id"]


async def fail_digest(conn: Session, day: date = DAY) -> int:
    o = digests_store.Outcome(FAITH.slug, DigestPeriod.DAY, day, DigestState.FAILED, error="x")
    return await in_write(conn, digests_store.record, o, None)


async def everything(conn: Session) -> tuple[int, int]:
    """One item in each red group of Needs you: the pass's and the digest's ids."""
    await stop(conn, P, "classification")
    await stop(conn, Q, "analysis")
    await stop(conn, Q, "grading", FAITH.slug)
    return await stop_pass(conn), await fail_digest(conn)


LISTS = {"awaiting_classification": "classification", "analysis_failed": "analysis"}
LISTS |= {"ungraded": "grading"}
ALL = (*LISTS, "fulltext", "digests")


async def shown(client, *lists: str) -> dict:
    """What Needs you names on Acknowledge for `lists`: their rows not yet acknowledged, each
    as the page shows it."""
    night = (await client.get("/api/settings/quality")).json()["night"]
    rows = {k: [x for x in night[k] if not x["acknowledged_at"]] for k in lists}
    steps = [
        {k: x[k] for k in ("paper_id", "revision", "topic", "failed_at")} | {"step": LISTS[k]}
        for k in LISTS
        for x in rows.get(k, [])
    ]
    passes = [{"id": x["id"], "since": x["since"]} for x in rows.get("fulltext", [])]
    digests = [x["id"] for x in rows.get("digests", [])]
    return {"steps": steps, "passes": passes, "digests": digests}


async def ack(client, body: dict) -> dict:
    """Acknowledge `body`; the API's answer, what it marked."""
    answer = await client.post("/api/settings/acknowledge", json=body)
    assert answer.status_code == 200
    return answer.json()


NOTHING = {"steps": [], "passes": [], "digests": [], "cards": []}


async def status(client) -> dict:
    return (await client.get("/api/summary")).json()["status"]


async def test_acknowledge_per_group_then_all_clears_the_run_status(client, conn: Session):
    await everything(conn)
    before = await status(client)
    assert before["state"] == "attention"
    assert [before[k] for k in (*STOPPED, "digests_failed")] == [1, 1, 1, 1, 1]
    assert (await client.get("/api/summary")).json()["settings"]["waiting"] == 5

    # One group: only its count drops; the item stays listed, marked. The API answers with
    # what it marked, as named.
    group = await shown(client, "ungraded")
    assert len(group["steps"]) == 1
    marked = await ack(client, group)
    assert [{**x, "failed_at": None} for x in marked["steps"]] == [
        {**x, "failed_at": None} for x in group["steps"]
    ]
    assert datetime.fromisoformat(marked["steps"][0]["failed_at"]) == datetime.fromisoformat(
        group["steps"][0]["failed_at"]
    )
    after = await status(client)
    assert (after["state"], after["ungraded"], after["analysis_failed"]) == ("attention", 0, 1)
    night = (await client.get("/api/settings/quality")).json()["night"]
    (ungraded,) = night["ungraded"]
    assert ungraded["acknowledged_at"] is not None
    assert night["analysis_failed"][0]["acknowledged_at"] is None

    # Acknowledge all: the status line shows the night's papers again.
    rest = await shown(client, *ALL)
    marked = await ack(client, rest)
    assert [len(marked[k]) for k in ("steps", "passes", "digests")] == [2, 1, 1]
    # The same again (its answer lost, or from another tab) answers the same, keeping the mark.
    first = await (await conn.execute("SELECT acknowledged_at FROM digests")).fetchone()
    assert await ack(client, rest) == marked
    again = await (await conn.execute("SELECT acknowledged_at FROM digests")).fetchone()
    assert again == first
    quiet = await status(client)
    assert quiet["state"] == "quiet"
    assert [quiet[k] for k in (*STOPPED, "digests_failed")] == [0, 0, 0, 0, 0]
    assert (await client.get("/api/summary")).json()["settings"]["waiting"] == 0
    night = (await client.get("/api/settings/quality")).json()["night"]
    assert all(len(night[k]) == 1 and night[k][0]["acknowledged_at"] for k in ALL)


async def test_a_withdrawn_papers_failed_pass_leaves_needs_you(client, conn: Session):
    """arXiv has no text for a withdrawal, so a pass on its new version fails: once intake
    learns the paper is withdrawn, it is dropped, and its failure is no longer the owner's."""
    await stop_pass(conn)
    assert (await status(client))["fulltext_failed"] == 1
    await conn.execute("UPDATE papers SET withdrawn_at = now() WHERE id = %s", (R.id,))
    assert (await status(client))["fulltext_failed"] == 0
    assert (await shown(client, "fulltext"))["passes"] == []


async def test_only_what_still_waits_as_shown_is_acknowledged(client, conn: Session):
    await stop(conn, P, "analysis")
    (seen,) = (await shown(client, "analysis_failed"))["steps"]
    # Named for another revision (the text changed under the page), or a step never stopped.
    other = {**seen, "revision": 2}
    never = {**seen, "step": "classification", "paper_id": Q.id}
    assert await ack(client, {**NOTHING, "steps": [other, never]}) == NOTHING
    assert (await status(client))["analysis_failed"] == 1
    (row,) = await (await conn.execute("SELECT acknowledged_at FROM step_failures")).fetchall()
    assert row["acknowledged_at"] is None


async def test_a_page_older_than_the_failure_acknowledges_nothing(client, conn: Session):
    """The page showed a failure; meanwhile it was tried again and failed again. Acknowledge
    from that page names the earlier failure, and marks nothing: the owner has not seen this
    one. Nor is a failed digest of a topic no longer active marked."""
    pass_id, _ = await everything(conn)
    stale = await shown(client, *ALL)
    retried = await client.post(f"/api/settings/analysis/{Q.id}/retry", json={"revision": 1})
    assert retried.status_code == 204
    await stop(conn, Q, "analysis")
    assert (await client.post(f"/api/settings/fulltext/{pass_id}/now")).status_code == 204
    await fail_pass(conn, pass_id)
    await conn.execute("UPDATE topics SET status = 'paused' WHERE class = %s", (FAITH.slug,))

    marked = await ack(client, stale)
    # The classification still waits as shown; the analysis and the pass failed again since,
    # and the paused topic's digest and grading no longer wait.
    assert [x["step"] for x in marked["steps"]] == ["classification"]
    assert (marked["passes"], marked["digests"]) == ([], [])
    back = await status(client)
    assert (back["analysis_failed"], back["fulltext_failed"]) == (1, 1)


async def test_an_item_that_recovers_and_fails_again_comes_back(client, conn: Session):
    pass_id, digest_id = await everything(conn)
    await ack(client, await shown(client, *ALL))
    assert (await status(client))["state"] == "quiet"

    # Try again on the analysis: it recovers, then fails three more runs.
    retried = await client.post(f"/api/settings/analysis/{Q.id}/retry", json={"revision": 1})
    assert retried.status_code == 204
    await stop(conn, Q, "analysis")
    # Grade it now forgets the count (`failures.reset`); the grading fails three more runs.
    await in_write(conn, failures.reset, Q.id, "grading", FAITH.slug)
    await stop(conn, Q, "grading", FAITH.slug)
    # Run it now on the pass, which fails three more runs.
    assert (await client.post(f"/api/settings/fulltext/{pass_id}/now")).status_code == 204
    await fail_pass(conn, pass_id)
    back = await status(client)
    assert back["state"] == "attention"
    assert (back["analysis_failed"], back["ungraded"], back["fulltext_failed"]) == (1, 1, 1)
    # The classification was never retried: it stays acknowledged.
    assert back["awaiting_classification"] == 0

    # A digest that fails again without being written stays acknowledged; once written, a
    # later day's failure is a new item.
    assert await fail_digest(conn) == digest_id
    assert (await status(client))["digests_failed"] == 0
    written = digests_store.Outcome(FAITH.slug, DigestPeriod.DAY, DAY, DigestState.NOTHING_NEW)
    await in_write(conn, digests_store.record, written, None)
    row = await in_read(conn, digests_store.get, digest_id)
    assert (row["state"], row["acknowledged_at"]) == ("nothing_new", None)
    await fail_digest(conn, DAY + timedelta(days=1))
    assert (await status(client))["digests_failed"] == 1


async def test_a_failed_nightly_run_is_not_acknowledged(client, conn: Session):
    await stop(conn, P, "analysis")
    await conn.execute(
        "INSERT INTO runs (kind, started_at, finished_at, error) "
        "VALUES ('nightly', now(), now(), 'archive down')"
    )
    await ack(client, await shown(client, "analysis_failed"))
    failed = await status(client)
    assert (failed["state"], failed["error"], failed["analysis_failed"]) == (
        "failed",
        "archive down",
        0,
    )


async def test_a_new_text_or_a_text_that_arrives_brings_a_failure_back(client, conn: Session):
    """No owner's retry in between: a rewrite fails classification afresh, and a pass that
    waited for its text over a week gets it and then fails three runs."""
    await stop(conn, P, "classification")
    pass_id = await stop_pass(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'awaiting_text', failed_runs = 0, "
        "queued_at = now() - interval '8 days' WHERE id = %s",
        (pass_id,),
    )
    await ack(client, await shown(client, "awaiting_classification", "fulltext"))
    assert (await status(client))["state"] == "quiet"

    rewritten = paper(P.id, title=P.title, abstract="A wholly new abstract.", version=2)
    await in_write(conn, papers_store.upsert, [rewritten])
    await stop(conn, rewritten.model_copy(update={"revision": 2}), "classification")
    await fail_pass(conn, pass_id)
    back = await status(client)
    assert (back["awaiting_classification"], back["fulltext_failed"]) == (1, 1)


NOTE = {"kind": "access", "source": "service", "note": "A fetch was refused: not public."}
CARD = {"key_claim": "Probes find hidden steps.", "limitations": ["Two models only, both small."]}


async def write_card(conn: Session, p, notes: list | None = None) -> None:
    """Deep writes `p`'s card, again if it had one, with process notes when given."""
    card = CARD | ({"process_notes": notes} if notes is not None else {})
    await in_write(
        conn,
        cards.put_card,
        p.id,
        card,
        "m",
        {},
        revision=1,
        version=1,
        source="latex",
        pass_id=None,
    )


async def test_deep_notes_count_nowhere_and_are_acknowledged_for_the_card_shown(
    client, conn: Session
):
    before = await status(client)
    await write_card(conn, P, [NOTE, NOTE | {"kind": "budget", "note": "The budget ran out."}])
    await write_card(conn, Q)  # no notes
    await write_card(conn, R, [])  # an empty list is no notes
    # Nothing waits: the run status and the summary's count are as they were.
    assert await status(client) == before
    assert before["state"] == "quiet"
    assert (await client.get("/api/summary")).json()["settings"]["waiting"] == 0
    (shown_,) = (await client.get("/api/settings/quality")).json()["night"]["deep_notes"]
    assert (shown_["paper_id"], shown_["title"], shown_["acknowledged_at"]) == (P.id, P.title, None)
    assert [n["kind"] for n in shown_["notes"]] == ["access", "budget"]
    seen = {"paper_id": P.id, "written_at": shown_["written_at"]}

    # The card is written again under the page: its Acknowledge names the card it showed, and
    # the newer card's notes stay unseen.
    await write_card(conn, P, [NOTE])
    assert await ack(client, NOTHING | {"cards": [seen]}) == NOTHING
    (row,) = (await client.get("/api/settings/quality")).json()["night"]["deep_notes"]
    assert row["acknowledged_at"] is None

    # Acknowledged as shown: marked, and the answer names it; again, the first mark stays.
    seen = {"paper_id": P.id, "written_at": row["written_at"]}
    marked = await ack(client, NOTHING | {"cards": [seen]})
    assert [x["paper_id"] for x in marked["cards"]] == [P.id]
    assert datetime.fromisoformat(marked["cards"][0]["written_at"]) == datetime.fromisoformat(
        row["written_at"]
    )
    (row,) = (await client.get("/api/settings/quality")).json()["night"]["deep_notes"]
    first = row["acknowledged_at"]
    assert first is not None
    assert await ack(client, NOTHING | {"cards": [seen]}) == marked
    (row,) = (await client.get("/api/settings/quality")).json()["night"]["deep_notes"]
    assert row["acknowledged_at"] == first
    assert await status(client) == before

    # Acknowledged notes stay on Needs you for 14 days, then leave it.
    async def listed(days_ago: int) -> int:
        await conn.execute(
            "UPDATE deep_cards SET notes_acknowledged_at = now() - make_interval(days => %s) "
            "WHERE paper_id = %s",
            (days_ago, P.id),
        )
        return len((await client.get("/api/settings/quality")).json()["night"]["deep_notes"])

    assert (await listed(13), await listed(15)) == (1, 0)
    await conn.execute(
        "UPDATE deep_cards SET notes_acknowledged_at = %s WHERE paper_id = %s", (first, P.id)
    )

    # A card that fails to be written again keeps its notes and their mark; a remade one clears it.
    await in_write(conn, cards.card_failed, P.id, "the model stopped without submitting")
    (row,) = (await client.get("/api/settings/quality")).json()["night"]["deep_notes"]
    assert row["acknowledged_at"] == first
    await write_card(conn, P, [NOTE])
    (row,) = (await client.get("/api/settings/quality")).json()["night"]["deep_notes"]
    assert row["acknowledged_at"] is None

    # A dismissed paper's notes are not listed, nor acknowledged.
    await conn.execute("UPDATE papers SET dismissed_at = now() WHERE id = %s", (P.id,))
    assert (await client.get("/api/settings/quality")).json()["night"]["deep_notes"] == []
    seen = {"paper_id": P.id, "written_at": row["written_at"]}
    assert await ack(client, NOTHING | {"cards": [seen]}) == NOTHING


async def test_jobs_links_to_paper_failures_without_counting_them(client, conn: Session):
    from litwatch.store import jobs

    await stop(conn, P, "classification")
    await in_write(conn, jobs.create, "process", {"papers": [P.id]}, 1, "failed")
    await conn.execute(
        "INSERT INTO fulltext_passes (paper_id,paper_revision,kind,reason,priority,state,"
        "queued_at,tried_at) VALUES (%s,1,'deep','request',0,'awaiting_text',"
        "now()-interval '8 days',now())",
        (Q.id,),
    )

    async def check(waiting: int):
        assert (await client.get("/api/summary")).json()["settings"]["waiting"] == waiting
        assert (await client.get("/api/activity/attention")).json() == 0
        assert not (await client.get("/api/activity?view=attention")).json()["groups"]
        groups = (await client.get("/api/activity?view=jobs")).json()["groups"]
        assert {g["kind"] for g in groups if g["needs_you"]} == {"process", "deep"}
        assert all(g["job"]["state"] == "failed" for g in groups)

    await check(2)
    await ack(client, await shown(client, "awaiting_classification", "fulltext"))
    await check(0)
