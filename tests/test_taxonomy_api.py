"""The taxonomy write API (docs/plans/a3-lanes.md, P5): a class edited in place, a topic moved to
another class, and a YAML import, each saved at once under the taxonomy edit's flow, with the
papers it reaches queued to settle again and counted in its answer."""

import pytest

from litwatch.api import create_app
from litwatch.config import Config
from litwatch.core import Cause, Depth, Fit, Taxonomy, Verdict
from litwatch.feedback import word
from litwatch.seeds import dump_taxonomy
from litwatch.store import papers as papers_store
from litwatch.store import verdicts
from tests import settling
from tests.conftest import AGENTS, FAITH, TREE, AppClient, paper
from tests.sessions import Bridge, Session, in_write

TOKEN = "s3cret"
P = paper("2610.00001", title="Faithful traces", abstract="Chain-of-thought omits steps.")
Q = paper("2610.00002", title="Agents that plan", abstract="Tool use over many steps.")


@pytest.fixture
async def client(conn: Session):
    """The tree, P graded related for FAITH (so in the library) and Q for Agents."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [P, Q])
    for p, topic in ((P, FAITH.slug), (Q, AGENTS.slug)):
        given = Verdict(
            paper_id=p.id, topic=topic, topic_version="v", fit=Fit.RELATED, reason="r", opinions={}
        )
        await in_write(conn, verdicts.add, given)
        await settling.settle(conn, p.id, cause=Cause.VERDICT)
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    app = create_app(dsn, TOKEN, Config())
    async with AppClient(
        app, base_url="http://t", headers={"authorization": f"Bearer {TOKEN}"}
    ) as c:
        yield c


async def queued(conn: Session) -> dict[str, list[str]]:
    rows = await (await conn.execute("SELECT paper_id, classes FROM settle_queue")).fetchall()
    return {r["paper_id"]: r["classes"] for r in rows}


async def grades(conn: Session) -> set[tuple[str, str]]:
    rows = await (await conn.execute("SELECT paper_id, topic FROM effective_grades")).fetchall()
    return {(r["paper_id"], r["topic"]) for r in rows}


async def open_settle_items(conn: Session) -> int:
    row = await (
        await conn.execute(
            "SELECT count(*) AS n FROM work_items WHERE kind = 'settle' AND state <> 'ended'"
        )
    ).fetchone()
    return row["n"]


async def test_a_class_edit_saves_at_once_and_queues_the_papers_it_reaches(client, conn: Session):
    """A followed class's edit is a new revision of the class, its topic taking the new
    description as its subject; Save answers at once with the papers it queued, those of the
    topics at or under the class, which still stand as before until they settle. A class no
    topic is at or under reaches none."""
    url = f"/api/settings/classes/{FAITH.slug}"
    body = {
        "name": "Trace faithfulness",
        "description": "Whether a model's reasoning trace reflects the computation it performed.",
        "threshold": 0.4,
    }
    saved = await client.put(url, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json() == {
        "taxonomy_class": body | {"slug": FAITH.slug, "parent": "interpretability"},
        "resorting": 1,
    }
    tree = (await client.get("/api/settings/taxonomy")).json()
    (topic,) = [t for t in tree["topics"] if t["class"] == FAITH.slug]
    assert topic["subject"] == body["description"]
    revision = await (
        await conn.execute("SELECT revision FROM classes WHERE slug = %s", (FAITH.slug,))
    ).fetchone()
    assert revision["revision"] == 2
    assert await queued(conn) == {P.id: [FAITH.slug]}
    assert (P.id, FAITH.slug) in await grades(conn) and await open_settle_items(conn) == 1
    stats = (await client.get("/api/settings/taxonomy/stats")).json()
    assert stats["resorting"] == {FAITH.slug: 1}

    other = {"name": "Other", "description": "Papers that fit nothing above, by default."}
    assert (await client.put("/api/settings/classes/other", json=other)).json()["resorting"] == 0
    short = body | {"description": "short"}
    assert (await client.put(url, json=short)).status_code == 422
    # Long enough for a class, too short for the topic whose subject it is: refused, nothing saved.
    subject = await client.put(url, json=body | {"description": "A short subject."})
    assert subject.status_code == 422
    assert (await client.get("/api/settings/taxonomy")).status_code == 200
    assert (await client.put("/api/settings/classes/nowhere", json=body)).status_code == 404


async def test_moving_a_topic_repoints_the_following_and_settles_both_classes_papers(
    client, conn: Session
):
    """FAITH moved to `other`: the topic follows `other` in FAITH's place in the order, `other`
    takes its subject as its description, and cot-faithfulness is unfollowed with the
    description it had. The papers of both classes are queued; once they settle, FAITH's old
    grades go, as following a different class always did."""
    body = FAITH.model_dump(mode="json", exclude={"slug"}) | {"class": "other"}
    saved = await client.put(f"/api/settings/topics/{FAITH.slug}", json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["topic"]["class"] == "other" and saved.json()["resorting"] == 1
    tree = (await client.get("/api/settings/taxonomy")).json()
    assert [t["class"] for t in tree["topics"]] == ["other", "interpretability", "agents"]
    by = {c["slug"]: c for c in tree["classes"]}
    assert by["other"]["description"] == FAITH.subject
    assert by[FAITH.slug]["description"] == FAITH.subject
    assert await queued(conn) == {P.id: [FAITH.slug]}
    assert (P.id, FAITH.slug) in await grades(conn)
    await word.drain(Bridge(conn), settling.RULES)
    assert await grades(conn) == {(Q.id, AGENTS.slug)}
    saved_rows = await (await conn.execute("SELECT saved FROM library")).fetchall()
    assert [r["saved"] for r in saved_rows] == [False]

    # The same move asked for again after a lost reply finds it done.
    again = await client.put(f"/api/settings/topics/{FAITH.slug}", json=body)
    assert again.status_code == 200 and again.json()["resorting"] == 0
    # Only a followed topic moves, and only to a class no topic follows.
    to_agents = body | {"class": AGENTS.slug}
    assert (await client.put("/api/settings/topics/other", json=to_agents)).status_code == 409
    nobody = body | {"class": "interpretability"}
    unfollowed = await client.put(f"/api/settings/topics/{FAITH.slug}", json=nobody)
    assert unfollowed.status_code == 409
    nowhere = body | {"class": "nowhere"}
    assert (await client.put("/api/settings/topics/other", json=nowhere)).status_code == 404


async def test_an_api_import_commits_queues_and_answers_without_settling(client, conn: Session):
    """Import YAML commits the tree and answers with what it changed and the papers it queued,
    leaving them to the `settle` item (the CLI's import drains them itself:
    test_settle_queue's). A file that is no valid taxonomy is refused with its problem."""
    area = TREE.following(FAITH.model_copy(update={"depth": Depth.AREA, "rubric": None}))
    done = await client.post("/api/settings/taxonomy/import", json={"text": dump_taxonomy(area)})
    assert done.status_code == 200, done.text
    assert done.json() == {
        "classes": 4,
        "topics": 3,
        "revised_classes": [],
        "retired_classes": [],
        "revised_topics": [FAITH.slug],
        "unfollowed_topics": [],
        "classes_reordered": False,
        "topics_reordered": False,
        "resorting": 1,
    }
    assert await queued(conn) == {P.id: [FAITH.slug]} and await open_settle_items(conn) == 1
    saved_rows = await (await conn.execute("SELECT saved FROM library")).fetchall()
    assert [r["saved"] for r in saved_rows] == [True]  # not settled yet

    # Another order alone is said, though nothing is revised.
    first, child, agents, other = area.classes  # Agents and Other swapped, the topics reversed
    turned = Taxonomy(classes=[first, child, other, agents], topics=list(reversed(area.topics)))
    order = await client.post("/api/settings/taxonomy/import", json={"text": dump_taxonomy(turned)})
    said = order.json()
    assert (said["revised_classes"], said["revised_topics"]) == ([], [])
    assert (said["classes_reordered"], said["topics_reordered"]) == (True, True)

    bad = await client.post("/api/settings/taxonomy/import", json={"text": "classes: [1"})
    assert bad.status_code == 422
    unknown = await client.post("/api/settings/taxonomy/import", json={"text": "colours: []"})
    assert unknown.status_code == 422 and "unknown taxonomy keys" in unknown.json()["detail"]
    twice = "classes:\n" + "  - {slug: a, name: Aa, description: A class of its own.}\n" * 2
    refused = await client.post("/api/settings/taxonomy/import", json={"text": twice})
    assert refused.status_code == 422 and "appears 2 times" in refused.json()["detail"]
    # A key given twice is refused naming it, not read as the last one.
    doubled = dump_taxonomy(area) + "classes:\n  - {slug: a, name: Aa, description: A class.}\n"
    dup = await client.post("/api/settings/taxonomy/import", json={"text": doubled})
    assert dup.status_code == 422 and "the key 'classes' is given twice" in dup.json()["detail"]


MULTILINE = "Whether a model's reasoning trace\nreflects the computation it performed."


async def topic_row(conn: Session, slug: str) -> dict:
    found = await (
        await conn.execute("SELECT subject, revision FROM topics WHERE class = %s", (slug,))
    ).fetchone()
    assert found is not None
    return found


async def test_a_class_renamed_keeps_its_topic_as_it_was(client, conn: Session):
    """A followed class's description and its topic's subject are one text: a rename, or a new
    threshold, leaves the topic's subject, multiline as written, and its version as they were."""
    topic = FAITH.model_dump(mode="json", exclude={"slug"}) | {"subject": MULTILINE}
    saved = await client.put(f"/api/settings/topics/{FAITH.slug}", json=topic)
    assert saved.status_code == 200, saved.text
    before = await topic_row(conn, FAITH.slug)
    tree = (await client.get("/api/settings/taxonomy")).json()
    (cls,) = [c for c in tree["classes"] if c["slug"] == FAITH.slug]
    edit = {"name": "Trace faithfulness", "description": cls["description"], "threshold": 0.4}
    renamed = await client.put(f"/api/settings/classes/{FAITH.slug}", json=edit)
    assert renamed.status_code == 200, renamed.text
    assert await topic_row(conn, FAITH.slug) == before


async def test_a_topic_with_a_multiline_subject_moves_with_it_intact(client, conn: Session):
    """The destination class takes the subject as its description, whitespace collapsed as a
    class's is; the topic keeps its subject as written."""
    body = FAITH.model_dump(mode="json", exclude={"slug"}) | {"subject": MULTILINE}
    moved = await client.put(f"/api/settings/topics/{FAITH.slug}", json=body | {"class": "other"})
    assert moved.status_code == 200, moved.text
    assert (await topic_row(conn, "other"))["subject"] == MULTILINE
    tree = (await client.get("/api/settings/taxonomy")).json()
    (other,) = [c for c in tree["classes"] if c["slug"] == "other"]
    assert other["description"] == " ".join(MULTILINE.split())
