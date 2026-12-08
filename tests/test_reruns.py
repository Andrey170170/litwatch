"""Topic re-runs (docs/plans/jobs.md, P2): a re-run grades its scope for its topic again under
the topic's current version, each verdict settling its paper, and leaves every other paper
alone (V5); it never spends past its ceiling, sends no call that does not fit, stops as
`stopped` saying where, and Run now continues it (V4); it works the text passes its verdicts
queued under the same ceiling, never in the full-text worker, and it leaves alone the papers a
started nightly is still due to grade (A3's P3); the offer counts and estimates each scope.
Models are scripted, with known costs."""

import asyncio
import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from litwatch import classification, digests, fulltext
from litwatch.api import app as app_module
from litwatch.api import create_app
from litwatch.api import jobs as jobs_api
from litwatch.archive import ArchiveClient
from litwatch.config import Models, RoleConfig, Schedule
from litwatch.core import (
    Cause,
    Depth,
    Fit,
    Label,
    LabelOrigin,
    LabelValue,
    Status,
    Taxonomy,
    Verdict,
)
from litwatch.core.classification import memberships, rules_version
from litwatch.core.digests import DigestPeriod
from litwatch.core.fulltext import BACKGROUND_PRIORITY, TEXT_REQUEST_PRIORITY
from litwatch.feedback import word
from litwatch.gates.database import LeaseLostError
from litwatch.jobs import reruns, steps, worker
from litwatch.llm import CallError, ProviderError, Request, Usage, prices
from litwatch.llm import ceiling as ceilings
from litwatch.llm.context import spending
from litwatch.llm.decisions import Decision
from litwatch.llm.openai import OpenAIProvider
from litwatch.llm.openrouter import OpenRouterProvider
from litwatch.store import calls as calls_store
from litwatch.store import classifications as classifications_store
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import runs
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import verdicts as verdicts_store
from tests import settling
from tests.briefs import BODY, analysed
from tests.conftest import AGENTS, FAITH, INTERP, TREE, AppClient, paper, started
from tests.fakes import SdkClient, door, openai_response, openrouter_completion
from tests.fakes_http import FakeArchive, mock
from tests.priced import CONFIG, COST, Priced, charged
from tests.scripted import LISTS, NAMES, ROLES, decision, refusal
from tests.sessions import Bridge, Session, in_read, in_write
from tests.working import (
    QUIET,
    chunks,
    items_of,
    job_of,
    served,
    step,
    until,
    work_out,
)

TOKEN = "s3cret"

A = paper("2610.00001", title="Probes for hidden steps", abstract="Linear probes on activations.")
B = paper("2610.00002", title="Is the chain of thought faithful?", abstract="We test traces.")
C = paper("2610.00003", title="Agents that plan", abstract="Tool use over many steps.")


@pytest.fixture
async def models(conn: Session, monkeypatch):
    """The taxonomy, three papers, prices for the test models on Anthropic, and history that
    bounds those on OpenRouter."""
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [A, B, C])
    for model in ("test-judge", "test-field", "test-brief", "test-analyse"):
        monkeypatch.setitem(prices.ANTHROPIC, model, (1.0, 2.0, 0.1))
    for model in ("test/check", "test/area-check"):
        await charged(conn, model, cost=0.0003, tokens_in=1000, tokens_out=1000)
    return Priced()


async def rerun(
    conn: Session,
    topic: str,
    ids: list[str],
    ceiling: float,
    state: str = "queued",
    version: str | None = None,
) -> int:
    scope = {"topic": topic, "revision": 1, "scopes": ["members"], "papers": ids}
    if version is not None:  # the version it was made under, as the editor's offer records
        scope["version"] = version
    return await in_write(conn, jobs_store.create, "rerun", scope, len(ids), state, ceiling=ceiling)


def archive(fake: FakeArchive) -> ArchiveClient:
    return ArchiveClient("http://archive.test", "archive-token", http=mock(fake.handle))


def with_text(*papers) -> FakeArchive:
    fake = FakeArchive()
    for p in papers:
        fake.texts[p.id] = (p.version, BODY)
    return fake


async def rows(conn: Session, query: str, *params) -> list[dict]:
    return await (await conn.execute(query, params)).fetchall()


async def job_calls(conn: Session, job_id: int) -> list[dict]:
    return await rows(
        conn,
        "SELECT c.* FROM inference_calls c JOIN runs r ON r.id = c.run_id WHERE r.job_id = %s "
        "ORDER BY c.id",
        job_id,
    )


async def graded_before(conn: Session, p, topic: str, version: str, fit: str = "related") -> None:
    """A verdict recorded under an earlier version of the topic, settled."""
    v = Verdict(
        paper_id=p.id, topic=topic, topic_version=version, fit=Fit(fit), reason="r", opinions={}
    )
    await in_write(conn, verdicts_store.add, v)
    await settling.settle(conn, p.id, cause=Cause.VERDICT)


async def edited(conn: Session, topic, **change) -> str:
    """Save the topic edited; its new version."""
    tree = await in_read(conn, taxonomy_store.load)
    changed = tree.topic(topic.slug).model_copy(update=change)
    await settling.save_taxonomy(conn, tree.following(changed))
    return changed.version


def most(request: Request) -> float:
    """The most a `test-field` call can cost, as the gateway reserves it."""
    tokens_in = ceilings.input_tokens(request)
    bound = ceilings.anthropic_bound(ROLES["field_grade"], tokens_in)
    return ceilings.Ceiling.most(bound, tokens_in, 16000)


# -- V5: the scope's papers, under the new version, each settled ----------------------------------


async def test_a_rerun_grades_its_scope_under_the_topics_new_version_and_no_other_paper(
    conn: Session, db, models
):
    """A and B carry current verdicts under the old version, which `grading.due` would leave
    alone: the re-run of A alone grades A again under the new one, settles it, and touches
    neither B nor C."""
    old = FAITH.version
    for p in (A, B):
        await graded_before(conn, p, FAITH.slug, old)
    new = await edited(conn, FAITH, rubric="Central: probes that read hidden steps.")
    assert new != old
    models.scripted.fits[("judge", A.title)] = {"reason": "On the subject.", "fit": "central"}
    models.scripted.fits[("check", A.title)] = {"reason": "On the subject.", "fit": "central"}
    job = await rerun(conn, FAITH.slug, [A.id], ceiling=1.0)

    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))

    found = await rows(conn, "SELECT paper_id, topic_version, fit FROM verdicts ORDER BY id")
    assert [(r["paper_id"], r["topic_version"]) for r in found] == [
        (A.id, old),
        (B.id, old),
        (A.id, new),
    ]
    assert found[-1]["fit"] == "central"
    # Settled: A's effective Fit follows its new verdict, with its event; B's is as it was.
    changed = await rows(
        conn, "SELECT paper_id, payload FROM outbox WHERE type = 'grade.changed' ORDER BY id"
    )
    assert changed[-1]["paper_id"] == A.id and changed[-1]["payload"]["fit_after"] == "central"
    assert {(r["paper_id"], r["payload"]["fit_after"]) for r in changed} == {
        (A.id, "related"),
        (B.id, "related"),
        (A.id, "central"),
    }
    assert set(models.sent("judge")) == {A.title} and set(models.sent("check")) == {A.title}
    done = await in_read(conn, jobs_store.get, job)
    assert (done["state"], done["done"], done["counts"]["graded"]) == ("done", 1, 1)


async def classified(conn: Session, p, area: str) -> None:
    """The paper classified at its revision, a member of `area`."""
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model) VALUES (%s, 1, 'x', %s, 'm')",
        (p.id, area),
    )
    await conn.execute(
        "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
        "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
        (p.id, area),
    )


async def night_started(conn: Session) -> None:
    await conn.execute(  # a fire started, between its turns
        "INSERT INTO work_items (kind, key, admission, lane, turns, attempts, not_before) "
        "VALUES ('nightly', 'a fire', 'nightly', 'nightly', true, 1, now() + interval '1 hour')"
    )


async def night_ended(conn: Session) -> None:
    """The started nightly's grade step and the nightly itself ended."""
    await conn.execute(
        "INSERT INTO work_items (kind, key, admission, lane, parent_id, state, outcome) "
        "SELECT 'nightly:grade', id || ':grade', 'nightly:grade', 'nightly', id, 'ended', 'done' "
        "FROM work_items WHERE kind = 'nightly'"
    )
    await conn.execute(
        "UPDATE work_items SET state = 'ended', outcome = 'done', ended_at = now() "
        "WHERE kind = 'nightly'"
    )
    await conn.execute("UPDATE jobs SET wake_at = now()")
    await conn.execute("UPDATE work_items SET not_before = now() WHERE kind = 'job'")


@pytest.mark.parametrize("the_night", ["graded it", "left it ungraded", "left it to fail"])
async def test_a_rerun_leaves_alone_the_papers_a_started_night_is_still_due_to_grade(
    conn: Session, db, models, the_night
):
    """A, classified under Agents and never graded, is due to the night's grade step: while a
    nightly has started and not ended, a re-run of Agents over A and B (classified elsewhere)
    grades B alone and keeps A for after the night, neither graded nor failed, its grading and
    its passes the night's; the re-run waits, not done. Once the night has ended, it looks at A
    again: the night graded it under the topic's version, and nothing is left to do; or the
    night left it without one (its grading failed, even for good), and the re-run grades it,
    or, its own grading failing, fails for Try again (A3's P3; review round 1 of P3e, item 9)."""
    await classified(conn, A, AGENTS.slug)
    await classified(conn, B, "interpretability")
    await night_started(conn)
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    assert models.sent("field_grade") == [B.title]
    waiting = await job_of(conn, job)
    assert (waiting["state"], waiting["deferred"]) == ("running", [A.id])
    assert waiting["counts"].get("grading_failed", 0) == 0
    if the_night == "graded it":
        await graded_before(conn, A, AGENTS.slug, AGENTS.version)
    if the_night == "left it to fail":
        models.scripted.fits[("field_grade", A.title)] = {"fit": "nowhere"}
    await night_ended(conn)
    await work_out(w)
    done = await job_of(conn, job)
    assert done["deferred"] == []
    if the_night == "graded it":
        assert models.sent("field_grade") == [B.title]
        assert (done["state"], done["counts"]["graded"]) == ("done", 2)
        return
    assert models.sent("field_grade") == [B.title, A.title]
    if the_night == "left it ungraded":
        assert (done["state"], done["counts"]["graded"]) == ("done", 2)
    else:
        assert (done["state"], done["error"]) == ("failed", "grading failed on 1")


async def test_a_rerun_beside_a_night_past_its_grade_step_grades_at_once(conn: Session, db, models):
    """A, graded under Agents' old version, was announced last week: the night's weekly could
    list it. A nightly past its grade step leaves a re-run of Agents' new version alone, which
    grades A at once; the night's digests may take its newer verdict (owner decision 1 of P3e's
    review round 2: background work never delays nor interrupts the nightly)."""
    await classified(conn, A, AGENTS.slug)
    await graded_before(conn, A, AGENTS.slug, AGENTS.version)
    assert await edited(conn, AGENTS, keywords=["tool use"]) != AGENTS.version
    today = datetime.now(CONFIG.schedule.zone).date()
    await conn.execute("UPDATE papers SET announced = %s", (today - timedelta(days=8),))
    await night_started(conn)
    await conn.execute(  # past its grade step
        "INSERT INTO work_items (kind, key, admission, lane, parent_id, state, outcome) "
        "SELECT 'nightly:grade', id || ':grade', 'nightly:grade', 'nightly', id, 'ended', 'done' "
        "FROM work_items WHERE kind = 'nightly'"
    )
    job = await rerun(conn, AGENTS.slug, [A.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("field_grade") == [A.title]
    done = await job_of(conn, job)
    assert (done["state"], done["deferred"]) == ("done", [])


async def test_a_paper_the_night_has_yet_to_classify_waits_in_the_reruns_scope(
    conn: Session, db, models
):
    """C has no classification while a nightly is under way: a re-run of Agents over it
    neither grades it nor counts it, and keeps it for after the night's grade step. The night's
    classification places C outside Agents, and the re-run still owes it a verdict: once the
    night's grade step has ended, it grades it (review round 1, items 7 and 8)."""
    await night_started(conn)
    job = await rerun(conn, AGENTS.slug, [C.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    waiting = await job_of(conn, job)
    assert models.sent("field_grade") == [] and waiting["state"] == "running"
    assert (waiting["deferred"], waiting["counts"].get("grading_failed", 0)) == ([C.id], 0)
    await classified(conn, C, "interpretability")
    await night_ended(conn)
    await work_out(w)
    assert models.sent("field_grade") == [C.title]
    assert (await job_of(conn, job))["state"] == "done"


async def test_a_chunk_fails_its_own_paper_and_keeps_only_the_one_left_to_the_night(
    conn: Session, db, models
):
    """One chunk over A, classified elsewhere, whose grading fails, and C, which the night
    under way has yet to classify: A fails for Try again and C alone is kept for after the
    night's grade step; then the re-run grades C and never asks about A again (review round 2
    of P3e, item 9)."""
    await classified(conn, A, "interpretability")
    await night_started(conn)
    models.scripted.fits[("field_grade", A.title)] = {"fit": "nowhere"}
    job = await rerun(conn, AGENTS.slug, [A.id, C.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    tried = models.sent("field_grade")
    assert A.title in tried and C.title not in tried
    waiting = await job_of(conn, job)
    assert (waiting["state"], waiting["deferred"]) == ("running", [C.id])
    assert waiting["counts"]["grading_failed"] == 1
    await classified(conn, C, "interpretability")
    await night_ended(conn)
    await work_out(w)
    assert models.sent("field_grade") == [*tried, C.title]
    done = await job_of(conn, job)
    assert (done["state"], done["error"]) == ("failed", "grading failed on 1")


async def test_a_topic_edited_while_a_paper_waits_for_the_night_fails_the_rerun(
    conn: Session, db, models
):
    """C waits in the re-run's scope for the night's classification, B graded beside it; the
    topic is edited meanwhile. Once the night's grade step has ended, C would be graded under
    another version than B, so the job fails and says why (review round 2 of P3e, item 2)."""
    await classified(conn, B, "interpretability")
    await night_started(conn)
    scope = {
        "topic": AGENTS.slug, "revision": 1, "scopes": ["members"], "papers": [B.id, C.id],
        "version": AGENTS.version,
    }  # fmt: skip
    job = await in_write(conn, jobs_store.create, "rerun", scope, 2, "queued", ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    assert (await job_of(conn, job))["deferred"] == [C.id]
    await edited(conn, AGENTS, keywords=["tool use"])
    await classified(conn, C, "interpretability")
    await night_ended(conn)
    await work_out(w)
    failed = await job_of(conn, job)
    assert (failed["state"], failed["error"]) == (
        "failed",
        "the topic was edited since; re-run it from there",
    )
    assert models.sent("field_grade") == [B.title]


async def test_try_again_after_an_edit_undone_grades_the_scope_from_its_start_once(
    conn: Session, db, models
):
    """The re-run above failed as its topic was edited while C waited for the night; the edit
    is undone and the owner tries it again. The job starts over from the start of its scope,
    its list of papers left to the night cleared with its cursor, so each paper is asked once
    a try: C's grading failing once fails that try on C alone, and the next Try again grades it
    and ends done, every paper with its verdict (PR #210, round 2 after bot round 1, item 5)."""
    await classified(conn, B, "interpretability")
    await night_started(conn)
    scope = {
        "topic": AGENTS.slug, "revision": 1, "scopes": ["members"], "papers": [B.id, C.id],
        "version": AGENTS.version,
    }  # fmt: skip
    job = await in_write(conn, jobs_store.create, "rerun", scope, 2, "queued", ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    await edited(conn, AGENTS, keywords=["tool use"])
    await classified(conn, C, "interpretability")
    await night_ended(conn)
    await work_out(w)
    assert (await job_of(conn, job))["state"] == "failed"
    assert await edited(conn, AGENTS, keywords=AGENTS.keywords) == AGENTS.version

    async def graded() -> list[str]:
        found = await rows(
            conn,
            "SELECT paper_id FROM verdicts WHERE topic = %s AND topic_version = %s "
            "ORDER BY paper_id",
            AGENTS.slug,
            AGENTS.version,
        )
        return [r["paper_id"] for r in found]

    tried = await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    assert tried is not None and (tried["done"], tried["deferred"]) == (0, [])
    models.scripted.fits[("field_grade", C.title)] = {"fit": "nowhere"}
    await step(w)  # its first chunk, C's grading failing
    del models.scripted.fits[("field_grade", C.title)]
    await work_out(w)
    failed = await job_of(conn, job)
    assert (failed["state"], failed["error"]) == ("failed", "grading failed on 1")
    assert failed["counts"]["graded"] == 1 and await graded() == [B.id]
    await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    await work_out(w)
    done = await job_of(conn, job)
    assert (done["state"], done["error"], done["counts"]["graded"]) == ("done", None, 2)
    assert done["counts"].get("grading_failed", 0) == 0 and await graded() == [B.id, C.id]


def rollback_of_deferred() -> str:
    """The plan's rollback statement for the papers a re-run left to a night (`Rolling back
    from P3`), as written there."""
    plan = Path(__file__).parents[1] / "docs" / "plans" / "a3-lanes.md"
    found = re.search(r"^UPDATE jobs SET done = 0, .*?;$", plan.read_text(), re.M | re.S)
    assert found is not None
    return found[0]


async def test_the_rollback_rewinds_a_reruns_cursor_to_the_start_of_its_scope(
    conn: Session, db, models
):
    """A re-run over B and A failed B and left A to a started night. Rolled back to the image
    before P3, whose re-run reads no `deferred`, its cursor goes back to the start of its scope
    and its failures and list are cleared: its base path grades both and ends done, no failure
    left (review round 2 of P3e, item 1; round 3, item 8)."""
    await classified(conn, A, AGENTS.slug)
    await classified(conn, B, "interpretability")
    await night_started(conn)
    models.scripted.fits[("field_grade", B.title)] = {"fit": "nowhere"}
    job = await rerun(conn, AGENTS.slug, [B.id, A.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    left = await job_of(conn, job)
    assert (left["deferred"], left["counts"]["grading_failed"]) == ([A.id], 1)
    await night_ended(conn)
    await conn.execute(rollback_of_deferred())  # the rollback, as the plan runs it
    rewound = await job_of(conn, job)
    assert (rewound["done"], rewound["deferred"]) == (0, [])
    assert "grading_failed" not in rewound["counts"]
    del models.scripted.fits[("field_grade", B.title)]
    await work_out(w)
    done = await job_of(conn, job)
    assert (done["state"], done["error"], done["counts"]["graded"]) == ("done", None, 2)
    assert done["counts"].get("grading_failed", 0) == 0


def meanwhile(monkeypatch, action) -> None:
    """`action` runs as each grading comes back, before it is recorded."""
    from litwatch import grading  # noqa: PLC0415

    real = grading.grade

    @asynccontextmanager
    async def graded(*args, **kwargs):
        async with real(*args, **kwargs) as found:

            async def each():
                async for g in found:
                    await action()
                    yield g

            yield each()

    monkeypatch.setattr(grading, "grade", graded)


async def test_a_paper_the_night_takes_on_as_the_rerun_grades_it_is_left_to_the_night(
    conn: Session, db, models, monkeypatch
):
    """A nightly starts and classifies A under Agents while the re-run's grading of A is out:
    under A's lock the re-run finds A the night's to grade and records nothing, A kept for
    after the night, so its first verdict and its passes are the night's (review round 1,
    item 7; of P3e, item 8)."""
    once = iter([True])

    async def night_takes_it_on() -> None:
        if next(once, False):
            await night_started(conn)
            await classified(conn, A, AGENTS.slug)

    meanwhile(monkeypatch, night_takes_it_on)
    job = await rerun(conn, AGENTS.slug, [A.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("field_grade") == [A.title]
    assert await rows(conn, "SELECT 1 FROM verdicts") == []
    kept = await job_of(conn, job)
    assert (kept["state"], kept["deferred"]) == ("running", [A.id])
    assert kept["counts"].get("grading_failed", 0) == 0


@pytest.mark.parametrize("then", ["left edited", "edited back"])
async def test_a_reruns_grading_back_after_its_topic_was_edited_is_dropped_as_stale(
    conn: Session, db, models, monkeypatch, then
):
    """The owner edits Agents while the re-run's grading of A is out: under the taxonomy's lock
    the re-run finds the topic's live version moved on and records nothing, A counted stale,
    not failed, so a Process grading under the new version is never replaced by this one
    (review round 1, item 9). A stays outstanding: the job, made under the version before,
    fails as edited since; with the topic edited back to that version, its next chunk grades A
    again (PR #210, the review after bot round 1, item 3)."""
    edits: list[str] = []

    async def edit() -> None:
        if not edits:  # the first grading back only
            edits.append(await edited(conn, AGENTS, depth=Depth.AREA))

    meanwhile(monkeypatch, edit)
    job = await rerun(conn, AGENTS.slug, [A.id], ceiling=1.0, version=AGENTS.version)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await step(w)
    if then == "edited back":
        assert await edited(conn, AGENTS, depth=AGENTS.depth) == AGENTS.version
    await work_out(w)
    done = await job_of(conn, job)
    assert (done["counts"]["stale"], done["counts"].get("grading_failed", 0)) == (1, 0)
    if then == "left edited":
        assert (done["state"], done["error"]) == (
            "failed",
            "the topic was edited since; re-run it from there",
        )
        assert models.sent("field_grade") == [A.title]
        assert await rows(conn, "SELECT 1 FROM verdicts") == []
        return
    assert (done["state"], done["counts"]["graded"], done["deferred"]) == ("done", 1, [])
    (verdict,) = await rows(conn, "SELECT topic_version FROM verdicts")
    assert verdict["topic_version"] == AGENTS.version


async def test_a_reruns_gradings_read_their_topic_by_its_key(
    conn: Session, db, models, monkeypatch
):
    """Each grading a re-run records reads its topic's row by its key, as it checks the topic's
    version and that it is active, not every topic: the list is read only as the taxonomy
    loads (PR #210, the review after bot round 1, item 5)."""
    calls: Counter[str] = Counter()
    real_topics, real_load = taxonomy_store.topics, taxonomy_store.load

    async def topics(unit, status=None):
        calls["topics"] += 1
        return await real_topics(unit, status)

    async def load(unit):
        calls["load"] += 1
        return await real_load(unit)

    monkeypatch.setattr(taxonomy_store, "topics", topics)
    monkeypatch.setattr(taxonomy_store, "load", load)
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert (await job_of(conn, job))["counts"]["graded"] == 2
    assert calls["topics"] == calls["load"] > 0


async def test_a_paper_dismissed_before_its_rerun_is_not_counted_as_graded(
    conn: Session, db, models
):
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await conn.execute("UPDATE papers SET dismissed_at = now() WHERE id = %s", (B.id,))
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    done = await in_read(conn, jobs_store.get, job)
    assert (done["state"], done["counts"]["graded"]) == ("done", 1)


async def test_a_paper_graded_under_the_current_version_is_not_graded_again(
    conn: Session, db, models
):
    """Taken back, or continued, a re-run grades only what has no verdict under the version."""
    await graded_before(conn, A, AGENTS.slug, AGENTS.version)
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("field_grade") == [B.title]
    assert (await in_read(conn, jobs_store.get, job))["state"] == "done"


async def test_a_topic_edited_back_grades_again_what_the_version_between_decided(
    conn: Session, models
):
    """Under v1 then v2, A's verdict is v2's: a re-run after the edit back to v1 has A to do."""
    await graded_before(conn, A, AGENTS.slug, "v1", fit="central")
    await graded_before(conn, A, AGENTS.slug, "v2", fit="none")
    assert await in_read(conn, verdicts_store.ungraded_under, AGENTS.slug, "v1", [A.id]) == [A.id]
    assert await in_read(conn, verdicts_store.ungraded_under, AGENTS.slug, "v2", [A.id]) == []


async def test_the_members_scope_is_the_topics_page_graded_papers_included(conn: Session, models):
    """B has no membership but a grade for the topic (a keyword hit): its page shows it."""
    await conn.execute(
        "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
        "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
        (A.id, AGENTS.slug),
    )
    await graded_before(conn, B, AGENTS.slug, AGENTS.version)
    assert await in_read(conn, jobs_store.members, [AGENTS.slug]) == [A.id, B.id]


async def test_a_rerun_is_adopted_only_for_the_version_it_grades_under(conn: Session, db, models):
    """Two versions read as the same revision (an edit between the reads): not the same re-run."""
    scope = {"topic": AGENTS.slug, "revision": 5, "version": "a", "scopes": ["members"]}
    async with db.write("re-run", locks=[("rerun", AGENTS.slug)]) as unit:
        assert await jobs_store.open_rerun(unit, scope) is None
        await jobs_store.create(
            unit, "rerun", scope | {"papers": [A.id]}, 1, "offered", ceiling=1.0
        )
    async with db.write("re-run", locks=[("rerun", AGENTS.slug)]) as unit:
        assert await jobs_store.open_rerun(unit, scope | {"version": "b"}) is None
        assert (await jobs_store.open_rerun(unit, scope))["state"] == "offered"


async def test_a_rerun_whose_topic_was_paused_fails_and_says_why(conn: Session, db, models):
    job = await rerun(conn, AGENTS.slug, [A.id], ceiling=1.0)
    await edited(conn, AGENTS, status=Status.PAUSED)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    stopped = await in_read(conn, jobs_store.get, job)
    assert stopped["state"] == "failed" and "no longer followed and active" in stopped["error"]
    assert models.sent("field_grade") == []


async def test_a_grading_that_fails_fails_the_rerun_and_try_again_does_what_is_left(
    conn: Session, db, models
):
    models.scripted.fits[("field_grade", B.title)] = {"fit": "nowhere"}
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    failed = await in_read(conn, jobs_store.get, job)
    assert (failed["state"], failed["error"]) == ("failed", "grading failed on 1")
    # Recorded on the job, not as the paper's failure: no nightly takes it up.
    assert await rows(conn, "SELECT * FROM step_failures") == []

    del models.scripted.fits[("field_grade", B.title)]
    await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    done = await in_read(conn, jobs_store.get, job)
    # Both count as graded, A by the first try: the count is of the verdicts themselves.
    assert (done["state"], done["counts"]["graded"]) == ("done", 2)
    assert models.sent("field_grade").count(A.title) == 1  # graded once, not again


async def test_try_again_starts_a_grading_one_model_further_down_after_an_unusable_answer(
    conn: Session, db, models, monkeypatch
):
    """D4 in a re-run: an unusable answer from the first model moves the next try down the
    role's list, as a nightly's failed runs would."""
    listed = CONFIG.model_copy(
        update={"models": CONFIG.models.model_copy(update={"field_grade": LISTS["field_grade"]})}
    )
    for m in LISTS["field_grade"].models:
        monkeypatch.setitem(prices.ANTHROPIC, m.model, (1.0, 2.0, 0.1))
    first, second = (m.model for m in LISTS["field_grade"].models[:2])
    models.scripted.said[(first, B.title)] = {"fit": "nowhere"}  # unusable
    job = await rerun(conn, AGENTS.slug, [B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, listed, models.gate(listed)))
    assert (await in_read(conn, jobs_store.get, job))["state"] == "failed"
    await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    await work_out(worker.JobWorker(db, listed, models.gate(listed)))
    assert (await in_read(conn, jobs_store.get, job))["state"] == "done"
    assert [m for m, t in models.scripted.models_asked if t == B.title] == [first, second]


async def test_new_text_starts_a_reruns_grading_at_the_top_of_its_list(
    conn: Session, db, models, monkeypatch
):
    listed = CONFIG.model_copy(
        update={"models": CONFIG.models.model_copy(update={"field_grade": LISTS["field_grade"]})}
    )
    for m in LISTS["field_grade"].models:
        monkeypatch.setitem(prices.ANTHROPIC, m.model, (1.0, 2.0, 0.1))
    first = LISTS["field_grade"].models[0].model
    models.scripted.said[(first, B.title)] = {"fit": "nowhere"}  # unusable on this text
    job = await rerun(conn, AGENTS.slug, [B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, listed, models.gate(listed)))
    await conn.execute("UPDATE papers SET revision = revision + 1 WHERE id = %s", (B.id,))
    del models.scripted.said[(first, B.title)]
    await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    await work_out(worker.JobWorker(db, listed, models.gate(listed)))
    assert (await in_read(conn, jobs_store.get, job))["state"] == "done"
    assert [m for m, t in models.scripted.models_asked if t == B.title] == [first, first]


async def test_try_again_after_both_focus_sides_refused_asks_both_again(conn: Session, db, models):
    for role in ("judge", "check"):
        models.scripted.said[(ROLES[role].model, A.title)] = refusal(ROLES[role].model)
    job = await rerun(conn, FAITH.slug, [A.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert (await in_read(conn, jobs_store.get, job))["error"] == "grading failed on 1"
    await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    again = await in_read(conn, jobs_store.get, job)
    assert (again["state"], again["error"]) == ("failed", "grading failed on 1")


async def test_a_grading_its_papers_text_change_left_unrecorded_fails_the_rerun(
    conn: Session, db, models, monkeypatch
):
    """B's text changed while it was graded: its verdict is not recorded, so the job does not
    end done without it; Try again grades B's current text."""
    current = papers_store.still_current

    async def changed(conn_, p):
        return p.id != B.id and await current(conn_, p)

    monkeypatch.setattr(papers_store, "still_current", changed)
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    failed = await in_read(conn, jobs_store.get, job)
    assert (failed["state"], failed["error"]) == ("failed", "grading failed on 1")

    monkeypatch.setattr(papers_store, "still_current", current)
    await in_write(conn, jobs_store.move, job, ("failed",), "queued")
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert (await in_read(conn, jobs_store.get, job))["state"] == "done"
    assert (
        await in_read(conn, verdicts_store.ungraded_under, AGENTS.slug, AGENTS.version, [B.id])
        == []
    )


async def test_a_topic_edited_before_its_rerun_has_graded_all_fails_it(
    conn: Session, db, models, monkeypatch
):
    """One paper a chunk; the topic is edited after A: B would be graded under another version
    than A, so the job fails and says why. Its editor offers the new version's re-run."""
    monkeypatch.setattr(worker, "CHUNK", 1)
    async with api(conn) as http:
        body = {"topic": AGENTS.slug, "scopes": ["members"], "ceiling": 1.0, "run": True}
        for p in (A, B):
            await conn.execute(
                "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
                "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
                (p.id, AGENTS.slug),
            )
        assert (await http.post("/api/jobs/reruns", json=body)).status_code == 201
    (job,) = await rows(conn, "SELECT id FROM jobs")
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    assert await step(w)
    await edited(conn, AGENTS, depth=Depth.AREA)
    await work_out(w)
    failed = await in_read(conn, jobs_store.get, job["id"])
    assert (failed["state"], failed["error"]) == (
        "failed",
        "the topic was edited since; re-run it from there",
    )
    assert models.sent("field_grade") == [A.title] and models.sent("judge") == []


# -- V4: the ceiling -----------------------------------------------------------------------------


async def test_the_ceiling_is_never_passed_and_a_call_that_does_not_fit_is_not_sent(
    conn: Session, db, models
):
    """Each call may cost at most `most` and costs `COST`: under `most + 1.5 * COST`, two calls
    fit (the second once the first has settled), the third does not, with nothing in flight to
    free room. The job stops, says where, and Run now continues it under a new ceiling."""
    from litwatch import grading  # noqa: PLC0415

    name = TREE.get(AGENTS.slug).name
    worst = max(most(grading.request(p, AGENTS, name)) for p in (A, B, C))
    limit = worst + 1.5 * COST
    job = await rerun(conn, AGENTS.slug, [A.id, B.id, C.id], ceiling=limit)

    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))

    stopped = await in_read(conn, jobs_store.get, job)
    assert stopped["state"] == "stopped"
    assert stopped["error"] == "stopped at the ceiling after 2 of 3"
    assert len(models.sent("field_grade")) == 2  # the third was never sent
    calls = await job_calls(conn, job)
    spent = sum(c["usage"]["cost"] or 0 for c in calls)
    assert spent == pytest.approx(2 * COST) and spent <= limit
    assert [c["error"] for c in calls if c["error"]] == []  # the third had no send to journal
    assert await in_read(conn, jobs_store.spent, job) == pytest.approx(2 * COST)

    async with api(conn) as http:
        # Not above what it spent: refused, and it stays where it is.
        low = await http.post(f"/api/jobs/{job}/run", json={"ceiling": 0.01})
        assert low.status_code == 409 and "above what it spent" in low.json()["detail"]
        assert (await http.post(f"/api/jobs/{job}/run", json={"ceiling": 1.0})).status_code == 200
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    done = await in_read(conn, jobs_store.get, job)
    assert (done["state"], done["error"], float(done["ceiling"])) == ("done", None, 1.0)
    assert sorted(models.sent("field_grade")) == sorted([A.title, B.title, C.title])
    assert await in_read(conn, jobs_store.spent, job) == pytest.approx(3 * COST)


async def test_an_unknown_charge_counts_at_its_reservation_across_the_jobs_runs(
    conn: Session, db, models
):
    """V4: a send whose reply was lost (a 5xx) may have been billed, so it keeps its
    reservation, in its run and on its row; the job's next run, on another process, starts from
    what the job spent with it counted, and the call that no longer fits is not sent."""
    from litwatch import grading  # noqa: PLC0415

    hold = most(grading.request(A, AGENTS, TREE.get(AGENTS.slug).name))
    lost = ProviderError("InternalServerError", transient=True, unanswered=True)
    models.scripted.said[(ROLES["field_grade"].model, A.title)] = lost
    job = await rerun(conn, AGENTS.slug, [A.id], ceiling=1.5 * hold)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    # The retry did not fit beside the kept reservation; the job's spend counts it.
    assert (await job_of(conn, job))["state"] == "stopped"
    assert len(models.sent("field_grade")) == 1
    assert await in_read(conn, jobs_store.spent, job) == pytest.approx(hold)

    del models.scripted.said[(ROLES["field_grade"].model, A.title)]  # it would answer now
    async with api(conn) as http:  # room for one call, were the unknown charge not counted
        again = await http.post(f"/api/jobs/{job}/run", json={"ceiling": 1.75 * hold})
        assert again.status_code == 200
    assert (await job_of(conn, job))["state"] == "queued"
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert (await job_of(conn, job))["state"] == "stopped"
    assert len(await rows(conn, "SELECT 1 FROM runs WHERE job_id = %s", job)) == 2  # ran again
    assert len(models.sent("field_grade")) == 1  # not sent: a quarter of a call's room left


async def test_a_call_waits_for_room_and_the_ceiling_counts_retries():
    """Reservations against one ceiling, as concurrent calls make them: a call that does not fit
    waits while another is in flight, and fits once its charge is known; with none in flight it
    stops everything after it. An unknown charge keeps its reservation."""
    import asyncio  # noqa: PLC0415

    c = ceilings.Ceiling(1.0, {})
    await c.reserve(0.6)
    waiting = asyncio.create_task(c.reserve(0.6))
    await asyncio.sleep(0)
    assert not waiting.done()
    await c.settle(0.6, 0.1)  # charged far less than reserved: room for the next
    await waiting
    assert c.left == pytest.approx(0.3)
    await c.settle(0.6, None)  # a timeout: it may have been billed in full
    assert (c.spent, c.left) == (pytest.approx(0.7), pytest.approx(0.3))
    with pytest.raises(ceilings.CeilingReachedError):
        await c.reserve(0.4)
    with pytest.raises(ceilings.CeilingReachedError):  # stopped: nothing more is sent
        await c.reserve(0.01)


async def test_an_openrouter_call_under_a_ceiling_carries_its_max_price_and_a_cap():
    sdk = SdkClient(openrouter_completion(text=json.dumps({"reason": "r", "fit": "related"})))
    role = RoleConfig(provider="openrouter", model="meta/muse")
    gateway = door(Models(check=role), {"openrouter": OpenRouterProvider(client=sdk)})
    bound = ceilings.Bound(1e-7, 2e-7, 16000, {"prompt": 0.1, "completion": 0.2})
    ceiling = ceilings.Ceiling(1.0, {"openrouter:meta/muse": bound})
    from litwatch.grading import Output  # noqa: PLC0415

    with spending(ceiling=ceiling):
        await gateway.ask("check", Request(system="s", user="u", output=Output))
    (sent,) = sdk.sent
    assert sent["extra_body"]["provider"]["max_price"] == {"prompt": 0.1, "completion": 0.2}
    assert sent["max_completion_tokens"] == 16000  # the role sets no cap: the bound's
    assert ceiling.spent == pytest.approx(0.0021)  # the reply's charge

    # A route with no bound is not sent under a ceiling.
    with spending(ceiling=ceilings.Ceiling(1.0, {})), pytest.raises(CallError) as refused:
        await gateway.ask("check", Request(system="s", user="v", output=Output))
    assert refused.value.kind == "unpriced" and len(sdk.sent) == 1


async def test_an_openai_call_under_a_ceiling_reserves_its_listed_bound_and_is_capped():
    from litwatch.grading import Output  # noqa: PLC0415

    sdk = SdkClient(openai_response(json.dumps({"reason": "r", "fit": "related"})))
    role = RoleConfig(provider="openai", model="gpt-6.2-sol")
    gateway = door(Models(writer=role), {"openai": OpenAIProvider(client=sdk)})
    ceiling = ceilings.Ceiling(1.0, {})  # no charged history needed: its prices are listed
    request = Request(system="s", user="u", output=Output)
    tokens_in = ceilings.input_tokens(request)
    # Every input token at the cache-write price ($2.50), the cap's output at $10.
    bound = ceilings.listed_bound(role, tokens_in)
    assert bound == ceilings.Bound(2.5e-6, 1e-5, 16000)
    dated = role.model_copy(update={"model": "gpt-6.2-sol-2026-11-01"})
    assert ceilings.listed_bound(dated, tokens_in) == bound  # a snapshot, priced as its alias
    with spending(ceiling=ceiling):
        answer = await gateway.ask("writer", request)
    (sent,) = sdk.sent
    assert sent["max_output_tokens"] == 16000  # the role sets no cap: the bound's
    assert ceiling.spent == pytest.approx(answer.usage.cost)
    unlisted = RoleConfig(provider="openai", model="gpt-next")
    assert ceilings.listed_bound(unlisted, tokens_in) is None  # not sent under a ceiling


async def test_a_charge_an_error_reports_counts_against_the_ceiling():
    """OpenRouter can bill a completion with no choices: its charge counts, and the retry is
    reserved from what is left after it."""
    empty = openrouter_completion(text="{}", cost=0.25)
    empty.choices = []
    sdk = SdkClient(
        empty, openrouter_completion(text=json.dumps({"reason": "r", "fit": "related"}))
    )
    role = RoleConfig(provider="openrouter", model="meta/muse")
    gateway = door(
        Models(check=role), {"openrouter": OpenRouterProvider(client=sdk)}, retry_delays=(0.0,)
    )
    bound = ceilings.Bound(1e-7, 2e-7, 16000, {"prompt": 0.1, "completion": 0.2})
    ceiling = ceilings.Ceiling(1.0, {"openrouter:meta/muse": bound})
    from litwatch.grading import Output  # noqa: PLC0415

    with spending(ceiling=ceiling):
        await gateway.ask("check", Request(system="s", user="u", output=Output))
    assert len(sdk.sent) == 2
    assert ceiling.spent == pytest.approx(0.25 + 0.0021)


async def test_an_openrouter_route_is_bound_by_what_its_calls_were_charged(conn: Session):
    """Per serving provider, a call's charge over its tokens bounds each price, and the tightest
    holds; across providers, the highest. P charges $0.2/M in and $0.1/M out, Q $0.5/M and
    $0.05/M: the bound is Q's input and P's output, above each. A call with cached input is
    left out of the input price, which caching discounted. A Decisions route is held to its
    input."""
    await charged(conn, "m/x", cost=0.0003, tokens_in=1000, tokens_out=1000, by="P")
    await charged(conn, "m/x", cost=0.00022, tokens_in=100, tokens_out=2000, by="P")
    await charged(conn, "m/x", cost=0.0000718, tokens_in=1000, tokens_out=500, cached=900, by="P")
    await charged(conn, "m/x", cost=0.00055, tokens_in=1000, tokens_out=1000, by="Q")
    await charged(conn, "m/x", cost=0.00025, tokens_in=100, tokens_out=4000, by="Q")
    chat = await in_read(conn, reruns.bound, RoleConfig(provider="openrouter", model="m/x"))
    assert chat.max_price == pytest.approx({"prompt": 0.55, "completion": 0.11})
    assert (chat.input, chat.output) == (pytest.approx(0.55e-6), pytest.approx(0.11e-6))
    assert chat.max_output == 16000
    decide = RoleConfig(provider="openrouter", model="m/x", decisions=True)
    found = await in_read(conn, reruns.bound, decide)
    assert found.max_price == pytest.approx({"prompt": 0.55, "completion": 0})
    assert found.output == 0
    assert (
        await in_read(conn, reruns.bound, RoleConfig(provider="openrouter", model="m/none")) is None
    )


async def test_a_routes_bound_leaves_out_evaluation_calls_and_reads_the_runs_once(conn: Session):
    """An evaluation run's calls say nothing of the price. The statement reads the evaluation
    runs once (an InitPlan), not once per call: over a model's every call the planner guesses
    one call and walked `runs` for each (~2 s for `classify`'s 39k calls on production's data,
    A3 P5's V6)."""
    await charged(conn, "m/x", cost=0.0004, tokens_in=1000, tokens_out=1000, by="P")
    found = await conn.execute(
        "INSERT INTO runs (kind, started_at) VALUES ('eval', now()) RETURNING id"
    )
    (row,) = await found.fetchall()
    usage: dict[str, object] = {"model": "m/x", "via": "openrouter", "prompt_tokens": 1000}
    usage |= {"completion_tokens": 1000, "cost": 0.009, "provider": "P"}
    await conn.execute(
        "INSERT INTO inference_calls (run_id, operation, usage) VALUES (%s, 'check', %s)",
        (row["id"], json.dumps(usage)),
    )
    chat = await in_read(conn, reruns.bound, RoleConfig(provider="openrouter", model="m/x"))
    assert chat is not None
    assert chat.max_price == pytest.approx({"prompt": 0.4, "completion": 0.4})  # not 9

    class Recorded:
        asked: list = []

        async def execute(self, query, params=None):
            self.asked.append((query, params))
            return self

        async def fetchone(self):
            return {"p_in": None, "p_out": None}

    await calls_store.charged_prices(Recorded(), "openrouter", "m/x")  # ty: ignore[invalid-argument-type]
    ((query, params),) = Recorded.asked
    plan = "\n".join(
        r["QUERY PLAN"] for r in await (await conn.execute(f"EXPLAIN {query}", params)).fetchall()
    )
    assert "InitPlan" in plan and "Anti Join" not in plan, plan


# -- V4b: its passes, in the job, under the ceiling, never while a nightly waits -----------------


async def focus_rerun(conn: Session, models, ceiling: float) -> int:
    """A re-run of the Focus topic over A, which grades it central: its Brief pass and its Deep
    card follow."""
    for role in ("judge", "check"):
        models.scripted.fits[(role, A.title)] = {"reason": "On the subject.", "fit": "central"}
    return await rerun(conn, FAITH.slug, [A.id], ceiling=ceiling)


async def text_pass(conn: Session) -> dict:
    (found,) = await rows(conn, "SELECT * FROM fulltext_passes WHERE kind <> 'deep'")
    return found


async def test_a_reruns_text_pass_runs_in_the_job_under_its_ceiling_and_nowhere_else(
    conn: Session, db, models
):
    """A's abstract Weight is incremental, so central makes it relevant: no Deep card until its
    Brief finds it a landmark, and that settle is the job's too."""
    await analysed(conn, "incremental", A.id)
    job = await focus_rerun(conn, models, ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(with_text(A)))
    assert await step(w)  # the grading
    queued = await text_pass(conn)
    assert (queued["job_id"], queued["priority"]) == (job, BACKGROUND_PRIORITY)
    assert (await in_read(conn, jobs_store.get, job))["state"] == "running"
    assert await rows(conn, "SELECT * FROM fulltext_passes WHERE kind = 'deep'") == []

    # The full-text worker, and a nightly's, leave it to the job.
    assert await fulltext.work(db, CONFIG, archive(with_text(A)), models=models.gate(CONFIG)) == {}
    assert (await text_pass(conn))["state"] == "awaiting_text"

    await work_out(w)
    assert (await text_pass(conn))["state"] == "done"
    done = await in_read(conn, jobs_store.get, job)
    assert (done["state"], done["counts"]["briefs_written"]) == ("done", 1)
    (ran,) = await rows(conn, "SELECT counts FROM runs WHERE job_id = %s", job)
    assert ran["counts"]["briefs_written"] == 1  # counted once on its run too
    roles = [c["operation"] for c in await job_calls(conn, job)]
    assert sorted(roles) == ["brief", "check", "judge"]  # all on the job's run, its ceiling's
    (deep,) = await rows(conn, "SELECT * FROM fulltext_passes WHERE kind = 'deep'")
    assert (deep["job_id"], deep["priority"]) == (None, BACKGROUND_PRIORITY)


async def test_a_reruns_brief_committed_before_its_progress_was_lost_is_counted_on_the_job(
    conn: Session, db, models, monkeypatch
):
    """The database goes away as the chunk that wrote A's Brief records its progress: the gate
    tries it again, which finds the pass done and writes none, yet the job counts the Brief."""
    import psycopg  # noqa: PLC0415

    await analysed(conn, "incremental", A.id)
    job = await focus_rerun(conn, models, ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(with_text(A)))
    assert await step(w)  # the grading
    real, lost = jobs_store.progress, []

    async def drops(unit, job_id, done, counts, *args, **kwargs):
        if counts.get("briefs_written") and not lost:
            lost.append(True)
            raise psycopg.OperationalError("the server closed the connection unexpectedly")
        return await real(unit, job_id, done, counts, *args, **kwargs)

    monkeypatch.setattr(jobs_store, "progress", drops)
    await work_out(w)
    assert lost and (await text_pass(conn))["state"] == "done"
    done = await job_of(conn, job)
    assert (done["state"], done["counts"].get("briefs_written")) == ("done", 1)


async def test_a_text_pass_that_does_not_fit_stops_the_rerun_and_waits_for_run_now(
    conn: Session, db, models
):
    """Two grading calls fit; the Brief's reservation does not: the pass goes back unworked and
    stays the job's, which stops saying what is left."""
    from litwatch import grading  # noqa: PLC0415

    request = grading.request(A, FAITH, TREE.get(FAITH.slug).name)
    tokens_in = ceilings.input_tokens(request)
    judge = ceilings.Ceiling.most(
        ceilings.anthropic_bound(ROLES["judge"], tokens_in), tokens_in, 16000
    )
    # The judge and the check ($0.01) are sent concurrently, in either order: with the check
    # first, `judge + 0.01 - 0.01` can round below the judge's reservation, hence the margin.
    job = await focus_rerun(conn, models, ceiling=judge + 0.01 + 1e-6)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(with_text(A)))
    await work_out(w)
    stopped = await in_read(conn, jobs_store.get, job)
    assert stopped["state"] == "stopped"
    assert stopped["error"] == "stopped at the ceiling with 1 full-text passes left"
    pass_ = await text_pass(conn)
    assert (pass_["state"], pass_["job_id"], pass_["failed_runs"]) == ("ready", job, 0)
    assert models.sent("judge") == [A.title]

    await in_write(conn, jobs_store.move, job, jobs_store.NOT_RUN, "queued", 1.0)
    await work_out(w)
    assert (await in_read(conn, jobs_store.get, job))["state"] == "done"
    assert (await text_pass(conn))["state"] == "done"


async def test_the_owners_run_it_now_takes_a_stopped_reruns_pass_to_the_regular_queue(
    conn: Session, db, models
):
    job = await focus_rerun(conn, models, ceiling=1.0)
    assert await step(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))  # no archive
    await in_write(conn, jobs_store.finish, job, "stopped", "stopped at the ceiling")
    pass_ = await text_pass(conn)
    await conn.execute(
        "UPDATE fulltext_passes SET state = 'failed', failed_runs = 3 WHERE id = %s", (pass_["id"],)
    )
    assert await in_write(conn, fulltext_store.run_now, pass_["id"], 3)
    assert (await text_pass(conn))["job_id"] is None
    assert await fulltext.work(db, CONFIG, archive(with_text(A)), models=models.gate(CONFIG)) == {
        "briefs_written": 1
    }


async def test_a_pass_the_rerun_queues_for_a_paper_being_processed_is_the_owners(
    conn: Session, db, models
):
    """A's Process job is under way (on tonight's run): the Brief its re-run grading queues goes
    as the owner's requests do, in the regular queue, which works it even once the re-run
    stopped."""
    async with Bridge(conn).write("with tonight's run", locks=["tonight"]) as unit:
        await jobs_store.create(unit, "process", {"papers": [A.id]}, 1, "tonight")
    job = await focus_rerun(conn, models, ceiling=1.0)
    assert await step(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))  # the grading
    await in_write(conn, jobs_store.finish, job, "stopped", "stopped at the ceiling")
    queued = await text_pass(conn)
    assert (queued["job_id"], queued["priority"]) == (None, TEXT_REQUEST_PRIORITY)
    assert await fulltext.work(db, CONFIG, archive(with_text(A)), models=models.gate(CONFIG)) == {
        "briefs_written": 1
    }


async def test_a_nightly_digest_does_not_wait_for_a_reruns_passes(conn: Session, db, models):
    from litwatch.store import digests  # noqa: PLC0415

    await focus_rerun(conn, models, ceiling=1.0)
    assert await step(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert (await text_pass(conn))["reason"] == "focus"
    assert await in_read(conn, digests.waiting_passes, [A.id]) == 0


async def test_a_rerun_with_no_archive_stops_keeping_its_passes_and_a_discarded_one_lets_go(
    conn: Session, db, models
):
    job = await focus_rerun(conn, models, ceiling=1.0)
    await work_out(
        worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    )  # no archive: nothing reads text
    stopped = await in_read(conn, jobs_store.get, job)
    assert (stopped["state"], stopped["error"]) == (
        "stopped",
        "stopped with 1 full-text passes left: no archive",
    )
    assert (await text_pass(conn))["job_id"] == job
    async with api(conn) as http:
        assert (await http.post(f"/api/jobs/{job}/discard")).status_code == 200
    assert (await text_pass(conn))["job_id"] is None


async def test_a_rerun_taken_back_before_its_owner_ends_it_keeps_its_passes(
    conn: Session, db, models, monkeypatch
):
    """The stale owner's end leaves alone a re-run another process took back meanwhile (its
    unit is fenced on its item's lease), and its passes with it: let go, the ordinary queue
    would work them outside its ceiling."""
    job = await focus_rerun(conn, models, ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    assert await step(w)  # graded: its passes queued, the job's
    assert (await text_pass(conn))["job_id"] == job

    async def taken_back(*args, **kwargs) -> reruns.Chunk:
        # Its lease lapsed and another process took its item: the lease is no longer this one's.
        await conn.execute(
            "UPDATE work_items SET lease_token = gen_random_uuid() "
            "WHERE kind = 'job' AND state = 'running'"
        )
        return reruns.Chunk("done")

    monkeypatch.setattr(reruns, "work", taken_back)
    (ended,) = await chunks(w, limit=1)
    assert isinstance(ended, LeaseLostError)
    assert (await in_read(conn, jobs_store.get, job))["state"] == "running"
    assert (await text_pass(conn))["job_id"] == job


async def test_serve_runs_a_rerun_as_a_worker(conn: Session, db, models):
    """Through `serve`'s own lifespan: the sweep finds the re-run's chunk, the gate runs it,
    and with no archive to read text from, it stops keeping its pass."""
    job = await focus_rerun(conn, models, ceiling=1.0)

    async def stopped() -> bool:
        return (await job_of(conn, job))["state"] == "stopped"

    async with served(
        db,
        CONFIG.model_copy(update={"schedule": QUIET}),
        models=models.gate(CONFIG.model_copy(update={"schedule": QUIET})),
    ):
        await until(stopped, "the re-run to stop")
    assert (await text_pass(conn))["job_id"] == job


async def test_a_worker_holding_its_most_runs_open_starts_only_process_jobs(
    conn: Session, db, models, monkeypatch
):
    """A re-run whose passes await their text keeps its run, and that run's connection, open;
    past `OPEN_MOST` such runs no other re-run starts, but a Process job does."""
    monkeypatch.setattr(worker, "OPEN_MOST", 1)
    first = await focus_rerun(conn, models, ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(FakeArchive()))
    assert await step(w)  # the grading
    assert first in w.open
    await conn.execute(
        "UPDATE jobs SET wake_at = now() + interval '1 hour' WHERE id = %s", (first,)
    )
    await conn.execute(  # its chunk's item too, so the next step takes the second's
        "UPDATE work_items SET not_before = now() + interval '1 hour' "
        "WHERE kind = %s AND key = %s AND state = 'pending'",
        (jobs_store.WORK, str(first)),
    )
    second = await rerun(conn, AGENTS.slug, [C.id], ceiling=1.0)
    assert not await step(w)
    assert (await in_read(conn, jobs_store.get, second))["state"] == "queued"
    (deferred,) = await items_of(conn, jobs_store.WORK, str(second))
    assert deferred["attempts"] == 1 and deferred["state"] == "pending"  # tried, and put off
    assert deferred["not_before"] > datetime.now(UTC)
    process = await in_write(conn, jobs_store.create, "process", {"papers": [B.id]}, 1, "queued")
    assert await step(w)
    assert (await job_of(conn, process))["state"] == "done"


async def test_a_run_being_opened_for_a_job_is_not_closed_as_one_it_moved_on_from(
    conn: Session, db, models, monkeypatch
):
    """A chunk of another admission looks for the runs this process keeps for jobs that moved
    on (`_evict`) while a re-run's chunk opens its run, before the job names it: that run is
    not taken for a stale one, and stays open for the job when its chunk ends."""
    job = await focus_rerun(conn, models, ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(FakeArchive()))
    linking, linked = asyncio.Event(), asyncio.Event()
    link = jobs_store.link

    async def held(*args, **kwargs):
        linking.set()
        await linked.wait()
        return await link(*args, **kwargs)

    monkeypatch.setattr(jobs_store, "link", held)
    chunk = asyncio.create_task(step(w))
    await asyncio.wait_for(linking.wait(), 10)
    await w._evict()  # another admission's chunk, meanwhile
    linked.set()
    assert await chunk  # the grading
    assert job in w.open
    run = await in_read(conn, runs.get, w.open[job].run.run_id)
    assert run is not None and run["finished_at"] is None


async def test_a_run_whose_job_has_a_chunk_running_here_is_never_evicted(
    conn: Session, db, models, monkeypatch
):
    """A re-run's chunk is grading on the run this process keeps for its job, and the job reads
    as moved on meanwhile (another process's chunk claimed it, say): a chunk of another kind
    looking for stale runs (`_evict`) leaves that run open, as the running chunk still records
    on it ([job-run-evict])."""
    job = await focus_rerun(conn, models, ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(FakeArchive()))
    grading, graded = asyncio.Event(), asyncio.Event()
    grade = steps.grade

    async def held(*args, **kwargs):
        grading.set()
        await graded.wait()
        return await grade(*args, **kwargs)

    monkeypatch.setattr(steps, "grade", held)
    chunk = asyncio.create_task(step(w))
    await asyncio.wait_for(grading.wait(), 10)
    run_id = w.open[job].run.run_id
    await conn.execute("UPDATE jobs SET run_id = NULL WHERE id = %s", (job,))  # moved on
    await w._evict()  # another kind's chunk, meanwhile
    assert job in w.open
    run = await in_read(conn, runs.get, run_id)
    assert run is not None and run["finished_at"] is None
    await conn.execute("UPDATE jobs SET run_id = %s WHERE id = %s", (run_id, job))
    graded.set()
    assert await chunk


# -- the offer -----------------------------------------------------------------------------------


@asynccontextmanager
async def api(conn: Session, config=CONFIG):
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    app = create_app(dsn, TOKEN, config)
    headers = {"authorization": f"Bearer {TOKEN}"}
    async with AppClient(app, base_url="http://t", headers=headers) as c:
        yield c


async def test_the_offer_counts_and_estimates_each_scope_and_starts_or_keeps_a_rerun(
    conn: Session, models
):
    """Labelled or missed, members, keyword matches over 90 days, a date range; the chosen ones
    together count a paper once. Without calls to estimate by, no estimate, and it says so."""
    from datetime import timedelta  # noqa: PLC0415

    now = datetime.now(UTC)
    for p, days in ((A, 1), (B, 10), (C, 200)):
        await in_write(
            conn,
            papers_store.upsert,
            [p.model_copy(update={"published": (now - timedelta(days)).isoformat()})],
        )
    label = Label(
        paper_id=C.id, topic=AGENTS.slug, value=LabelValue.RELATED, origin=LabelOrigin.READER
    )
    await settling.label(conn, label)
    for p in (A, C):
        await conn.execute(
            "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
            "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
            (p.id, AGENTS.slug),
        )
    await edited(conn, AGENTS, keywords=["tool use", "probes"])
    query = {"topic": AGENTS.slug, "scopes": ["labels", "members"]}
    since = (now - timedelta(days=12)).date().isoformat()
    async with api(conn) as http:
        offer = (await http.get("/api/jobs/reruns/offer", params=query)).json()
        dated = query | {"scopes": [*query["scopes"], "range"], "since": since}
        dated |= {"until": now.date().isoformat()}
        offer_dated = (await http.get("/api/jobs/reruns/offer", params=dated)).json()

        rows_ = {r["scope"]: r["papers"] for r in offer["rows"]}
        assert rows_ == {"labels": 1, "members": 2, "keywords": 1, "range": 0}
        assert offer["papers"] == 2  # C is labelled and a member: once
        assert offer["estimate"] is None and offer["missing"] == ["field_grade"]
        assert offer["ceiling"] == 5.0 and offer["unpriced"] == []
        assert offer_dated["papers"] == 3  # A and B in the range, C labelled

        # Not now: kept under Not run; Run: queued.
        body = {"topic": AGENTS.slug, "scopes": ["members"], "ceiling": 2.5, "run": False}
        kept = (await http.post("/api/jobs/reruns", json=body)).json()
        (row,) = kept["not_run"]
        assert (row["kind"], row["state"], row["papers"], row["ceiling"]) == (
            "rerun",
            "offered",
            2,
            2.5,
        )
        assert row["topic"]["slug"] == AGENTS.slug and row["scopes"] == ["members"]
        # Not now again: the same one, after a lost reply; under another ceiling, refused.
        assert (await http.post("/api/jobs/reruns", json=body)).json()["not_run"] == [row]
        refused = await http.post("/api/jobs/reruns", json=body | {"ceiling": 1.0})
        assert refused.status_code == 409
        assert (
            refused.json()["detail"]
            == "the same re-run is under Not run already, its ceiling $2.50"
        )
        started = (await http.post("/api/jobs/reruns", json=body | {"run": True})).json()
        # The same re-run asked again (a lost reply): the one kept is put in the queue, once.
        assert started["not_run"] == [] and [r["state"] for r in started["running"]] == ["queued"]
        again = (await http.post("/api/jobs/reruns", json=body | {"run": True})).json()
        assert [r["key"] for r in again["running"]] == [r["key"] for r in started["running"]]
        rounded = body | {"run": True, "ceiling": 2.5000000000000004}  # kept as 2.5
        assert (await http.post("/api/jobs/reruns", json=rounded)).status_code == 201
        # Under way, it is adopted only as asked: not under another ceiling, nor kept not run.
        for other in (body | {"run": True, "ceiling": 1.0}, body):
            refused = await http.post("/api/jobs/reruns", json=other)
            assert refused.status_code == 409
            assert (
                refused.json()["detail"] == "the same re-run is queued already, its ceiling $2.50"
            )
        wider = body | {"scopes": ["labels", "members"], "run": True}
        assert len((await http.post("/api/jobs/reruns", json=wider)).json()["running"]) == 2
        turned = wider | {"scopes": ["members", "labels"]}  # the same scopes, in another order
        assert len((await http.post("/api/jobs/reruns", json=turned)).json()["running"]) == 2
        # The same re-run, stopped at its ceiling: Run goes on with it under the new ceiling,
        # which must be above what it spent.
        stopped_id = int(again["running"][0]["key"].split(":")[-1])
        await conn.execute("UPDATE jobs SET state = 'stopped' WHERE id = %s", (stopped_id,))
        await charged(conn, "x/y", cost=0.4, tokens_in=10, tokens_out=10, job=stopped_id)
        low = await http.post("/api/jobs/reruns", json=body | {"run": True, "ceiling": 0.3})
        assert low.status_code == 409 and "above what it spent" in low.json()["detail"]
        on = (await http.post("/api/jobs/reruns", json=body | {"run": True, "ceiling": 3.0})).json()
        (resumed,) = [r for r in on["running"] if r["key"] == f"job:{stopped_id}"]
        assert (resumed["state"], resumed["ceiling"]) == ("queued", 3.0)
        # A ceiling must be a finite amount; a date range needs both days, in order, and in range.
        endless = body | {"ceiling": float("inf")}
        assert (await http.post("/api/jobs/reruns", content=json.dumps(endless))).status_code == 422
        for days in ({}, {"since": "2026-10-20", "until": "2026-10-01"}, {"until": "9999-12-31"}):
            ranged = query | {"scopes": ["range"], "since": "2026-10-01"} | days
            assert (await http.get("/api/jobs/reruns/offer", params=ranged)).status_code == 422
        empty = body | {"scopes": ["range"], "since": "2000-01-01", "until": "2000-01-02"}
        assert (await http.post("/api/jobs/reruns", json=empty)).status_code == 409
        kept = (await http.post("/api/jobs/reruns", json=body | {"scopes": ["labels"]})).json()
    (later,) = kept["not_run"]
    async with api(conn, CONFIG.model_copy(update={"schedule": Schedule()})) as http:
        off = await http.post("/api/jobs/reruns", json=body | {"run": True})
        assert off.status_code == 409 and "schedule is off" in off.json()["detail"]
        # Nor does Run now on Jobs start one the schedule off would never run.
        job_id = later["key"].split(":")[-1]
        off = await http.post(f"/api/jobs/{job_id}/run", json={"ceiling": 1.0})
        assert off.status_code == 409 and "schedule is off" in off.json()["detail"]


async def test_the_offer_estimates_from_the_roles_calls_and_names_unpriced_models(
    conn: Session, models
):
    run_id = await started(conn, "fulltext", None, None)
    usage = Usage(model="test-field", via="anthropic", cost=0.002)
    await conn.execute(
        "INSERT INTO inference_calls (run_id, operation, usage) VALUES (%s, 'field_grade', %s)",
        (run_id, usage.model_dump_json()),
    )
    await in_write(conn, papers_store.upsert, [])
    for p in (A, B):
        await conn.execute(
            "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
            "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
            (p.id, AGENTS.slug),
        )
    del prices.ANTHROPIC["test-brief"]
    async with api(conn) as http:
        params = {"topic": AGENTS.slug, "scopes": ["members"]}
        offer = (await http.get("/api/jobs/reruns/offer", params=params)).json()
    assert offer["estimate"] == pytest.approx(0.004) and offer["missing"] == []
    assert offer["unpriced"] == ["brief: test-brief"]


async def test_neither_the_offer_nor_a_rerun_reads_papers_still_re_sorting(conn: Session, models):
    """While papers of the topic's subtree wait in the settle queue after an edit, the offer
    says so, and Run and Not now are refused (409): their scopes would read the papers' old
    standing. A paper queued under another topic holds nothing back; once settled, both go on."""
    await conn.execute(
        "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
        "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
        (A.id, AGENTS.slug),
    )

    async def queue(paper_id: str, topic: str) -> None:
        async with Bridge(conn).write("test: an edit", taxonomy="exclusive") as unit:
            await word.queue(unit, {paper_id: [topic]})

    params = {"topic": AGENTS.slug, "scopes": ["members"]}
    body = {"topic": AGENTS.slug, "scopes": ["members"], "ceiling": 2.5, "run": False}
    async with api(conn) as http:

        async def resorting() -> bool:
            return (await http.get("/api/jobs/reruns/offer", params=params)).json()["resorting"]

        await queue(C.id, FAITH.slug)
        assert not await resorting()
        await queue(A.id, AGENTS.slug)
        assert await resorting()
        refused = await http.post("/api/jobs/reruns", json=body)
        assert refused.status_code == 409 and refused.json()["detail"] == jobs_api.RESORTING
        await word.drain(Bridge(conn), settling.RULES)
        assert not await resorting()
        assert (await http.post("/api/jobs/reruns", json=body)).status_code == 201


async def test_a_rerun_whose_papers_were_all_graded_counts_them_graded(conn: Session, db, models):
    """Every paper of the scope already has a verdict under the topic's version: the re-run
    grades nothing and is done, the job's counts saying all were graded and none failed, as
    before its chunks ran on the grade step's Service; its run counts only what it did."""
    for p in (A, B):
        await graded_before(conn, p, AGENTS.slug, AGENTS.version)
    job = await rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    done = await in_read(conn, jobs_store.get, job)
    assert done is not None and models.sent("judge") == []
    assert (done["state"], done["counts"]) == ("done", {"graded": 2, "grading_failed": 0})
    (run,) = await rows(conn, "SELECT counts FROM runs WHERE job_id = %s", job)
    assert {k: v for k, v in run["counts"].items() if k != "calls"} == {"grading_failed": 0}


async def test_a_reruns_text_passes_go_through_the_text_pass_steps_service(
    conn: Session, db, models, monkeypatch
):
    """D3: a re-run's chunk works its text passes through the same text-pass step Service as
    the nightly, on its own scope (its job) and run, under its ceiling (review round 2, finding
    13)."""
    await analysed(conn, "incremental", A.id)
    job = await focus_rerun(conn, models, ceiling=1.0)
    service, scopes = steps.text_passes, []

    async def watched(*args, **kwargs):
        scopes.append((kwargs.get("job"), kwargs.get("night"), args[2].gateway.ceiling))
        return await service(*args, **kwargs)

    monkeypatch.setattr(steps, "text_passes", watched)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(with_text(A))))
    assert (await text_pass(conn))["state"] == "done"
    assert scopes and all(j == job and n is None and c is not None for j, n, c in scopes)


async def test_a_reruns_coverage_check_and_cursor_are_under_its_chunks_paper_locks(
    conn: Session, db, models, monkeypatch
):
    """The re-run's chunk reads what it left ungraded and moves its cursor in one write unit
    under the chunk's papers' locks, so a revision intake commits meanwhile is seen or settles
    after (review round 1 of the cap, item 9)."""
    await analysed(conn, "incremental", A.id)
    await focus_rerun(conn, models, ceiling=1.0)
    ungraded, held = verdicts_store.ungraded_under, []

    async def under_locks(unit, *args, **kwargs):
        found = (
            "SELECT count(*) AS n FROM pg_locks "
            "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
        if unit.name.startswith("re-run"):  # the chunk's check, not the grade step's own
            held.append((await (await unit.execute(found)).fetchone())["n"])
        return await ungraded(unit, *args, **kwargs)

    monkeypatch.setattr(verdicts_store, "ungraded_under", under_locks)
    assert await step(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert held and all(n > 0 for n in held)


# -- class re-runs (docs/plans/a3-lanes.md, P5) ---------------------------------------------------


async def live_tree(conn: Session) -> Taxonomy:
    tree = await in_read(conn, taxonomy_store.load)
    assert tree is not None
    return tree


def pinned(tree: Taxonomy) -> steps.Pin:
    """What a class re-run made under the tree judges under, the configuration's thresholds."""
    return steps.Pin.made(tree, CONFIG.classification.thresholds)


async def class_rerun(
    conn: Session, slug: str, ids: list[str], ceiling: float, state: str = "queued"
) -> int:
    """A class re-run of `slug` over `ids`, made under the tree as it is now."""
    tree = await live_tree(conn)
    pin = pinned(tree)
    scope = {
        "class": slug,
        "revision": 1,
        "taxonomy": pin.taxonomy,
        "rules": pin.rules,
        "pin": pin.fingerprint,
        "topics": [t.slug for t in tree.under(slug)],
        "scopes": ["members"],
        "papers": ids,
    }
    return await in_write(conn, jobs_store.create, "rerun", scope, len(ids), state, ceiling=ceiling)


async def classify_priced(conn: Session, cost: float = 0.0001) -> None:
    """A billed classification in the journal: `test/decider`'s price bound and mean cost."""
    run_id = await started(conn, "fulltext", None, None)
    usage = {
        "model": "test/decider",
        "via": "openrouter",
        "prompt_tokens": 1000,
        "completion_tokens": 1000,
        "cost": cost,
        "provider": "X",
    }
    await conn.execute(
        "INSERT INTO inference_calls (run_id, operation, usage) VALUES (%s, 'classify', %s)",
        (run_id, json.dumps(usage)),
    )


async def class_edited(conn: Session, slug: str, description: str) -> None:
    """Save the class with a new description, as its editor does."""
    tree = await live_tree(conn)
    edited = tree.get(slug).model_copy(update={"description": description})
    await settling.save_taxonomy(conn, tree.editing(edited))


async def classified_under(
    conn: Session, p, version: str, member: str | None = None, rules: str | None = None
) -> None:
    """The paper classified at its revision under the tree's `version`, a member of `member`,
    its memberships derived under `rules` (none: recorded before rules were)."""
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model, rules) VALUES (%s, 1, %s, %s, 'm', %s)",
        (p.id, version, member or "other", rules),
    )
    if member is not None:
        await conn.execute(
            "INSERT INTO memberships (paper_id, class, source, probability, class_version, "
            "paper_revision) VALUES (%s, %s, 'classifier', 0.9, 'v', 1)",
            (p.id, member),
        )


async def answered(conn: Session, p, primary: str, **probabilities: float) -> None:
    """The paper classified under the tree as it is now, the classifier's answer stored and its
    memberships derived from it under the rules now."""
    tree = await live_tree(conn)
    thresholds = CONFIG.classification.thresholds
    response = {
        "probabilities": dict.fromkeys(NAMES, 0.0) | probabilities,
        "choices": {"primary_class": {"option": NAMES[primary], "probability": 0.9}},
    }
    decided = classification.classified(tree, Decision.model_validate(response))
    found = memberships(tree, decided, p.title, p.abstract, thresholds)
    rules = rules_version(tree.topics, thresholds)

    async def record(unit):
        await classifications_store.add(
            unit, p, tree.classes_version, primary, response, "m", rules
        )
        await classifications_store.replace(
            unit, p, found, {c.slug: c.version for c in tree.classes}
        )

    await in_write(conn, record)


async def test_a_class_rerun_classifies_its_scope_again_then_grades_what_it_reaches(
    conn: Session, db, models
):
    """After Agents' class was edited, its description Agents' subject, a class re-run over A,
    B and C: A, classified under the tree before in Other and never graded, is classified
    again against the whole tree, now in Agents, and graded for Agents, which it newly reaches;
    C, a member of Agents with a verdict under Agents' version before the edit, is classified
    again and graded again under the topic as it is; B, classified under the tree and the
    rules as they are now, is left as it is. Every call is on the job's run."""
    await classify_priced(conn)
    await classified(conn, A, "other")
    await classified(conn, C, AGENTS.slug)
    await graded_before(conn, C, AGENTS.slug, AGENTS.version)
    await class_edited(conn, AGENTS.slug, "Language models that act over many steps with tools.")
    tree = await live_tree(conn)
    await classified_under(conn, B, tree.classes_version, rules=pinned(tree).rules)
    models.scripted.decisions[A.title] = decision(AGENTS.slug, agents=0.9)
    models.scripted.decisions[C.title] = decision(AGENTS.slug, agents=0.9)
    job = await class_rerun(conn, AGENTS.slug, [A.id, B.id, C.id], ceiling=1.0)

    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))

    assert sorted(models.sent("classify")) == sorted([A.title, C.title])
    assert sorted(models.sent("field_grade")) == sorted([A.title, C.title])
    found = await rows(
        conn,
        "SELECT paper_id FROM classifications WHERE taxonomy_revision = %s ORDER BY paper_id",
        tree.classes_version,
    )
    assert [r["paper_id"] for r in found] == [A.id, B.id, C.id]
    members = await rows(conn, "SELECT class FROM memberships WHERE paper_id = %s AND member", A.id)
    assert [r["class"] for r in members] == [AGENTS.slug]
    revised = tree.topic(AGENTS.slug)
    assert revised is not None and revised.version != AGENTS.version
    verdicts = await rows(
        conn, "SELECT paper_id FROM verdicts WHERE topic = %s AND topic_version = %s",
        AGENTS.slug, revised.version,
    )  # fmt: skip
    assert sorted(r["paper_id"] for r in verdicts) == [A.id, C.id]
    calls = await job_calls(conn, job)
    assert sorted(c["operation"] for c in calls) == [
        "classify", "classify", "field_grade", "field_grade"
    ]  # fmt: skip
    done = await job_of(conn, job)
    assert (done["state"], done["error"], done["counts"]["graded"]) == ("done", None, 3)


async def test_a_class_rerun_is_bound_by_one_ceiling_over_its_classification_and_grading(
    conn: Session, db, models
):
    """A ceiling too low for even a classification sends no call: the class re-run stops at it,
    saying where, and waits for Run now. Classification and grading reserve against the job's
    one ceiling, as the topic re-run's grading and passes do."""
    await classify_priced(conn)
    await classified(conn, A, "other")
    await class_edited(conn, AGENTS.slug, "Language models that act over many steps with tools.")
    job = await class_rerun(conn, AGENTS.slug, [A.id], ceiling=0.000001)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("classify") == [] and models.sent("field_grade") == []
    stopped = await job_of(conn, job)
    assert (stopped["state"], stopped["error"]) == (
        "stopped",
        "stopped at the ceiling after 0 of 1",
    )


async def test_a_class_rerun_fails_its_classifications_for_try_again_and_on_a_tree_edit(
    conn: Session, db, models
):
    """A classification that fails is the job's: nothing is recorded on the paper, and the job
    fails saying so, for Try again. A tree edited before the re-run is done fails it: its
    classifications would be under two trees."""
    await classify_priced(conn)
    await classified(conn, A, "other")
    models.scripted.decisions[A.title] = {"not": "a decision"}
    job = await class_rerun(conn, AGENTS.slug, [A.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    await work_out(w)
    failed = await job_of(conn, job)
    assert (failed["state"], failed["error"]) == ("failed", "classification failed on 1")
    assert await rows(conn, "SELECT 1 FROM step_failures WHERE paper_id = %s", A.id) == []

    later = await class_rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await class_edited(conn, "other", "Papers that fit none of the classes above.")
    await work_out(w)
    gone = await job_of(conn, later)
    assert (gone["state"], gone["error"]) == (
        "failed",
        "the taxonomy was edited since; re-run it from there",
    )


async def test_a_class_rerun_classifies_again_a_paper_whose_newest_classification_is_elsewhere(
    conn: Session, db, models
):
    """A, classified under the tree as it is now, then under another (A, then B), and the tree
    back as it was: its newest classification is not under the job's tree, so the class re-run
    classifies it again. B, dismissed after the re-run was made, costs no call."""
    await classify_priced(conn)
    tree = await live_tree(conn)
    await classified_under(conn, A, tree.classes_version)
    await classified_under(conn, A, "another tree", AGENTS.slug)
    await classified(conn, B, "other")
    models.scripted.decisions[A.title] = decision(AGENTS.slug, agents=0.9)
    job = await class_rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    await conn.execute("UPDATE papers SET dismissed_at = now() WHERE id = %s", (B.id,))
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("classify") == [A.title]
    newest = await in_read(conn, classifications_store.current, A.id)
    assert newest is not None and newest["taxonomy_revision"] == tree.classes_version
    assert (await job_of(conn, job))["state"] == "done"


async def test_what_a_class_rerun_owes_reads_each_papers_newest_classification_by_its_index(
    conn: Session, db, models
):
    """`classifications.newest`, which every chunk of a class re-run reads (`steps.owed`), finds
    each paper's classifications of its current text through `classifications_paper`, never
    by walking the table (docs/agents/verification.md, hot paths). A collection's worth of
    classified papers makes the statistics a collection's, where walking the primary key
    backward to each paper's newest would read most of the table."""
    await classified_under(conn, A, "a tree")
    await classified(conn, B, "other")
    # 2000 papers like C, each classified once.
    many = [C.model_copy(update={"id": f"{C.id}.{i}", "title": f"C {i}"}) for i in range(2000)]
    await in_write(conn, papers_store.upsert, many)
    await conn.execute(
        "INSERT INTO classifications (paper_id, paper_revision, taxonomy_revision, "
        "primary_class, model) SELECT id, 1, 'a tree', 'other', 'm' FROM papers "
        "WHERE id LIKE %s",
        (f"{C.id}.%",),
    )
    await conn.execute("ANALYZE papers")
    await conn.execute("ANALYZE classifications")

    class Recorded:
        asked: list = []

        async def execute(self, query, params=None):
            self.asked.append((query, params))
            return self

        async def fetchall(self):
            return []

    await classifications_store.newest(Recorded(), [A.id, B.id])  # ty: ignore[invalid-argument-type]
    ((query, params),) = Recorded.asked
    async with db.read("test: plan") as unit:
        await unit.execute("SET LOCAL enable_seqscan = off")
        rows = await (await unit.execute(f"EXPLAIN {query}", params)).fetchall()
    plan = "\n".join(r["QUERY PLAN"] for r in rows)
    assert "classifications_paper" in plan and "Seq Scan on classifications" not in plan, plan


@pytest.mark.parametrize("edit", ["interests", "activated"])
async def test_a_class_rerun_ends_stale_when_a_topic_it_grades_for_changes_between_chunks(
    conn: Session, db, models, monkeypatch, edit
):
    """A class re-run of Agents over A and C, a chunk each: after A's chunk, Agents' interests
    are edited, or the paused Focus topic made active. Its gradings would be under two topic
    snapshots, so it ends stale, as a tree edit does, before C is judged."""
    monkeypatch.setattr(worker, "CHUNK", 1)
    await classify_priced(conn)
    await edited(conn, FAITH, status=Status.PAUSED)
    for p in (A, C):
        await classified(conn, p, "other")
        models.scripted.decisions[p.title] = decision(AGENTS.slug, agents=0.9)
    job = await class_rerun(conn, AGENTS.slug, [A.id, C.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    assert await step(w)
    assert models.sent("field_grade") == [A.title]
    if edit == "interests":
        await edited(conn, AGENTS, interests="Planning over long horizons.")
    else:
        await edited(conn, FAITH, status=Status.ACTIVE)
    await work_out(w)
    ended = await job_of(conn, job)
    assert (ended["state"], ended["error"]) == ("failed", reruns.STALE)
    assert models.sent("classify") == [A.title] and models.sent("field_grade") == [A.title]
    found = await rows(
        conn, "SELECT DISTINCT topic_version FROM verdicts WHERE topic = %s", "agents"
    )
    assert len(found) == 1


async def test_a_class_rerun_leaves_alone_the_papers_a_started_night_is_due_to_grade(
    conn: Session, db, models
):
    """A, a member of Agents never graded, is due to the started night's grade step: the class
    re-run leaves it alone, neither classified nor graded, and keeps it for after the night."""
    await classify_priced(conn)
    await classified(conn, A, AGENTS.slug)
    await classified(conn, C, "other")
    await night_started(conn)
    job = await class_rerun(conn, AGENTS.slug, [A.id, C.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("classify") == [C.title]
    waiting = await job_of(conn, job)
    assert (waiting["state"], waiting["deferred"]) == ("running", [A.id])


async def test_a_class_described_anew_then_its_members_offer_grades_its_topic_again(
    conn: Session, db, models
):
    """C, a member of Agents, graded for Agents: Agents' class described anew, which revises
    Agents' subject, then its Members offer run. C is classified again and graded for Agents
    again, under the topic's new version; the job is done only then."""
    await classify_priced(conn)
    await answered(conn, C, AGENTS.slug, agents=0.9)
    await graded_before(conn, C, AGENTS.slug, AGENTS.version)
    await class_edited(conn, AGENTS.slug, "Language models that act over many steps with tools.")
    models.scripted.decisions[C.title] = decision(AGENTS.slug, agents=0.9)
    body = {"class": AGENTS.slug, "scopes": ["members"], "ceiling": 1.0, "run": True}
    async with api(conn) as http:
        (row,) = (await http.post("/api/jobs/reruns", json=body)).json()["running"]
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("classify") == [C.title] and models.sent("field_grade") == [C.title]
    revised = (await live_tree(conn)).topic(AGENTS.slug)
    assert revised is not None
    found = await rows(
        conn, "SELECT 1 FROM verdicts WHERE paper_id = %s AND topic_version = %s",
        C.id, revised.version,
    )  # fmt: skip
    assert len(found) == 1
    done = await job_of(conn, row["id"])
    assert (done["state"], done["counts"]["graded"]) == ("done", 1)


async def test_a_keyword_added_then_a_keywords_class_rerun_grades_the_topic_it_now_reaches(
    conn: Session, db, models
):
    """A, classified under the tree as it is, in Other, its answer stored: a keyword matching it
    added to Faithfulness, then a class re-run of Faithfulness's class over its keyword matches.
    A's memberships are derived again from its answer under the new keywords, no call, and it
    is graded for Faithfulness, which its keyword now reaches."""
    now = datetime.now(UTC)
    await in_write(conn, papers_store.upsert, [A.model_copy(update={"published": now.isoformat()})])
    await classify_priced(conn)
    await answered(conn, A, "other", other=0.9)
    await edited(conn, FAITH, keywords=[*FAITH.keywords, "probes"])
    body = {"class": FAITH.slug, "scopes": ["keywords"], "ceiling": 1.0, "run": True}
    async with api(conn) as http:
        (row,) = (await http.post("/api/jobs/reruns", json=body)).json()["running"]
    assert row["papers"] == 1
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("classify") == []
    keyword = await rows(
        conn, "SELECT 1 FROM memberships WHERE paper_id = %s AND class = %s AND source = 'keyword'",
        A.id, FAITH.slug,
    )  # fmt: skip
    assert keyword
    graded = await rows(conn, "SELECT topic FROM verdicts WHERE paper_id = %s", A.id)
    assert FAITH.slug in {r["topic"] for r in graded}
    assert (await job_of(conn, row["id"]))["counts"]["graded"] == 1  # its passes then wait


async def test_a_paused_topic_made_draft_between_chunks_ends_the_class_rerun_stale(
    conn: Session, db, models, monkeypatch
):
    """A class re-run of Interpretability over A and C, a chunk each, both classified into
    Faithfulness's class, Faithfulness paused: after A's chunk, an import makes Faithfulness a
    draft. No active topic changed, yet a topic's status did: the job ends stale before C is
    judged."""
    monkeypatch.setattr(worker, "CHUNK", 1)
    await classify_priced(conn)
    await edited(conn, FAITH, status=Status.PAUSED)
    for p in (A, C):
        await classified(conn, p, "other")
        models.scripted.decisions[p.title] = decision(FAITH.slug, **{FAITH.slug: 0.9})
    job = await class_rerun(conn, INTERP.slug, [A.id, C.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG))
    assert await step(w)
    await edited(conn, FAITH, status=Status.DRAFT)
    await work_out(w)
    ended = await job_of(conn, job)
    assert (ended["state"], ended["error"]) == ("failed", reruns.STALE)
    assert models.sent("classify") == [A.title]


async def test_a_class_rerun_grades_again_a_topic_outside_its_class_whose_verdict_is_outdated(
    conn: Session, db, models
):
    """C, classified under the tree and the rules as they are, a member of Agents and of
    Interpretability, graded for Agents under its version and for Interpretability under an
    earlier one: a class re-run of Agents grades it for Interpretability, outside its class,
    and not for Agents. Every topic a paper reaches is graded under the topic as it is."""
    await classify_priced(conn)
    await answered(conn, C, AGENTS.slug, agents=0.9, interpretability=0.9)
    await graded_before(conn, C, AGENTS.slug, AGENTS.version)
    await graded_before(conn, C, INTERP.slug, "an earlier version")
    job = await class_rerun(conn, AGENTS.slug, [C.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("classify") == [] and models.sent("field_grade") == []
    assert models.sent("judge") == [C.title]
    newest = await rows(
        conn, "SELECT topic_version FROM verdicts WHERE paper_id = %s AND topic = %s "
        "ORDER BY id DESC LIMIT 1", C.id, INTERP.slug,
    )  # fmt: skip
    assert newest[0]["topic_version"] == INTERP.version
    done = await job_of(conn, job)
    assert (done["state"], done["counts"]["graded"]) == ("done", 1)


async def test_a_class_rerun_chunk_tried_again_after_its_progress_was_lost_writes_nothing_twice(
    conn: Session, db, models, monkeypatch
):
    """The database goes away as a class re-run's chunk records its progress, after it derived
    A's memberships again (a keyword added to Faithfulness), classified C again and graded
    them: the chunk is tried again, owes them nothing, and writes nothing twice: one
    classification of C, one announcement each, one verdict per topic."""
    import psycopg  # noqa: PLC0415

    await classify_priced(conn)
    await answered(conn, A, "other", other=0.9)
    await classified(conn, C, "other")
    await edited(conn, FAITH, keywords=[*FAITH.keywords, "probes"])
    models.scripted.decisions[C.title] = decision(AGENTS.slug, agents=0.9)
    job = await class_rerun(conn, FAITH.slug, [A.id, C.id], ceiling=1.0)
    real, lost = jobs_store.progress, []

    async def drops(unit, job_id, done, counts, *args, **kwargs):
        if not lost:
            lost.append(True)
            raise psycopg.OperationalError("the server closed the connection unexpectedly")
        return await real(unit, job_id, done, counts, *args, **kwargs)

    monkeypatch.setattr(jobs_store, "progress", drops)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert lost and models.sent("classify") == [C.title]
    tree = await live_tree(conn)
    classified_c = await rows(
        conn, "SELECT 1 FROM classifications WHERE paper_id = %s AND taxonomy_revision = %s",
        C.id, tree.classes_version,
    )  # fmt: skip
    assert len(classified_c) == 1
    announced = await rows(
        conn, "SELECT paper_id, count(*) AS n FROM outbox WHERE type = 'paper.classified' "
        "GROUP BY paper_id ORDER BY paper_id",
    )  # fmt: skip
    assert [(r["paper_id"], r["n"]) for r in announced] == [(A.id, 1), (C.id, 1)]
    twice = await rows(
        conn, "SELECT paper_id, topic FROM verdicts GROUP BY paper_id, topic HAVING count(*) > 1"
    )
    assert twice == []
    graded = await rows(conn, "SELECT DISTINCT paper_id FROM verdicts ORDER BY paper_id")
    assert [r["paper_id"] for r in graded] == [A.id, C.id]
    assert (await job_of(conn, job))["counts"]["graded"] == 2  # its passes then wait


async def test_a_class_rerun_judged_before_its_class_is_retired_finishes_its_passes(
    conn: Session, db, models
):
    """A class re-run of Agents over A, classified into Faithfulness, grades it central there,
    and the Brief it queues is the job's. Agents' class is retired once the judging is done:
    the job is not failed; it works its Brief under its ceiling and ends done, the pass its
    own."""
    await classify_priced(conn)
    await analysed(conn, "incremental", A.id)
    await answered(conn, A, FAITH.slug, **{FAITH.slug: 0.9})
    for role in ("judge", "check"):
        models.scripted.fits[(role, A.title)] = {"reason": "On the subject.", "fit": "central"}
    job = await class_rerun(conn, AGENTS.slug, [A.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(with_text(A)))
    assert await step(w)  # the judging
    assert (await text_pass(conn))["job_id"] == job
    tree = await live_tree(conn)
    retired = Taxonomy(
        classes=[c for c in tree.classes if c.slug != AGENTS.slug],
        topics=[t for t in tree.topics if t.slug != AGENTS.slug],
    )
    await settling.save_taxonomy(conn, retired)
    await work_out(w)
    done = await job_of(conn, job)
    assert (done["state"], done["error"], done["counts"]["briefs_written"]) == ("done", None, 1)
    brief = await text_pass(conn)
    assert (brief["state"], brief["job_id"]) == ("done", job)


async def test_a_class_rerun_whose_kept_paper_the_night_judged_finishes_its_passes_retired(
    conn: Session, db, models
):
    """A class re-run of Agents over A and B grades A, whose Brief it queues; B, kept for after
    the night (`deferred`), has been judged by the night since, as the re-run would. Agents'
    class is retired: nothing is left to judge, so the job is not failed; it works A's Brief
    under its ceiling and ends done, the pass its own."""
    await classify_priced(conn)
    await analysed(conn, "incremental", A.id)
    await answered(conn, A, FAITH.slug, **{FAITH.slug: 0.9})
    for role in ("judge", "check"):
        models.scripted.fits[(role, A.title)] = {"reason": "On the subject.", "fit": "central"}
    # B, classified and graded by the night as the re-run would.
    await answered(conn, B, FAITH.slug, **{FAITH.slug: 0.9})
    v = Verdict(
        paper_id=B.id, topic=FAITH.slug, topic_version=FAITH.version, paper_revision=1,
        fit=Fit("none"), reason="r", opinions={},
    )  # fmt: skip
    await in_write(conn, verdicts_store.add, v)
    job = await class_rerun(conn, AGENTS.slug, [A.id, B.id], ceiling=1.0)
    w = worker.JobWorker(db, CONFIG, models.gate(CONFIG), archive=archive(with_text(A)))
    assert await step(w)  # the judging
    assert (await text_pass(conn))["job_id"] == job
    # B kept for after the night (`deferred`), as if the night had held it then.
    await conn.execute("UPDATE jobs SET deferred = %s WHERE id = %s", (json.dumps([B.id]), job))
    tree = await live_tree(conn)
    retired = Taxonomy(
        classes=[c for c in tree.classes if c.slug != AGENTS.slug],
        topics=[t for t in tree.topics if t.slug != AGENTS.slug],
    )
    await settling.save_taxonomy(conn, retired)
    await work_out(w)
    done = await job_of(conn, job)
    assert (done["state"], done["error"], done["counts"]["briefs_written"]) == ("done", None, 1)
    brief = await text_pass(conn)
    assert (brief["state"], brief["job_id"]) == ("done", job)


async def test_a_class_rerun_takes_a_topic_held_from_earlier_text_only_until_it_is_graded(
    conn: Session, db, models
):
    """C's second text, in Agents only, was graded by the night for Agents and, held from its
    first text's related, for Faithfulness (none). Faithfulness' rubric is edited: a class re-run
    of Agents grades nothing, as the nightly would not, for the held topic has a verdict on the
    current text and C's memberships do not reach it."""
    await classify_priced(conn)
    await conn.execute("UPDATE papers SET revision = 2 WHERE id = %s", (C.id,))
    second = C.model_copy(update={"revision": 2})
    await answered(conn, second, AGENTS.slug, agents=0.9)
    for topic, version, revision, fit in (
        (FAITH.slug, FAITH.version, 1, "related"),
        (FAITH.slug, FAITH.version, 2, "none"),
        (AGENTS.slug, AGENTS.version, 2, "related"),
    ):
        v = Verdict(
            paper_id=C.id, topic=topic, topic_version=version, paper_revision=revision,
            fit=Fit(fit), reason="r", opinions={},
        )  # fmt: skip
        await in_write(conn, verdicts_store.add, v)
    await edited(conn, FAITH, rubric="A method or benchmark for detecting such mismatch at scale.")
    job = await class_rerun(conn, AGENTS.slug, [C.id], ceiling=1.0)
    await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
    assert models.sent("judge") == [] and models.sent("check") == []
    assert models.sent("field_grade") == []
    done = await job_of(conn, job)
    assert (done["state"], done["counts"]["graded"]) == ("done", 1)


async def test_try_again_on_a_stale_class_rerun_is_a_fresh_offer_and_a_retired_class_says_so(
    conn: Session, db, models
):
    """A class re-run of Agents over its members and a date range fails stale, the taxonomy
    edited before it ran: its row's Try again is the offer afresh (`offer`), with its scopes and
    dates, and Try again as a move is refused, as it would fail at once. One failed under the
    taxonomy as it is keeps Try again. Once their class is gone, the rows say so and offer
    nothing."""
    await classified(conn, C, AGENTS.slug)
    body = {
        "class": AGENTS.slug, "scopes": ["members", "range"], "since": "2026-11-01",
        "until": "2026-11-30", "ceiling": 1.0, "run": True,
    }  # fmt: skip
    async with api(conn) as http:
        (row,) = (await http.post("/api/jobs/reruns", json=body)).json()["running"]
        await class_edited(conn, "other", "Papers that fit none of the classes above.")
        await work_out(worker.JobWorker(db, CONFIG, models.gate(CONFIG)))
        current = await class_rerun(conn, AGENTS.slug, [C.id], ceiling=1.0, state="failed")
        failed = {r["id"]: r for r in (await http.get("/api/jobs")).json()["failed"]}
        stale = failed[row["id"]]
        assert (stale["error"], stale["actions"]) == (reruns.STALE, ["offer"])
        assert (stale["scopes"], stale["since"], stale["until"]) == (
            ["members", "range"], "2026-11-01", "2026-11-30"
        )  # fmt: skip
        assert failed[current]["actions"] == ["again"]
        refused = await http.post(f"/api/jobs/{row['id']}/again")
        assert (refused.status_code, refused.json()["detail"]) == (409, reruns.STALE)

        tree = await live_tree(conn)
        without = Taxonomy(
            classes=[c for c in tree.classes if c.slug != AGENTS.slug],
            topics=[t for t in tree.topics if t.slug != AGENTS.slug],
        )
        await settling.save_taxonomy(conn, without)
        failed = {r["id"]: r for r in (await http.get("/api/jobs")).json()["failed"]}
        assert [(failed[j]["error"], failed[j]["actions"]) for j in (row["id"], current)] == [
            (reruns.RETIRED, []),
            (reruns.RETIRED, []),
        ]


async def test_the_class_offer_selects_its_scopes_and_waits_while_its_class_resorts(
    conn: Session, models
):
    """A class's offer: labelled or missed for a topic at or under the class, the class's
    members (its subtree's), the keywords of the topic following it (none for a class no topic
    follows), a date range; estimated by classification. Run makes a class re-run of the tree
    as it is; while papers of the class's subtree re-sort, the offer says so and Run is refused
    (409)."""
    now = datetime.now(UTC)
    await in_write(conn, papers_store.upsert, [B.model_copy(update={"published": now.isoformat()})])
    await classify_priced(conn, cost=0.002)
    label = Label(
        paper_id=C.id, topic=FAITH.slug, value=LabelValue.RELATED, origin=LabelOrigin.READER
    )
    await settling.label(conn, label)
    await classified(conn, A, FAITH.slug)
    params = {"class": "interpretability", "scopes": ["labels", "members", "keywords"]}
    async with api(conn) as http:
        offer = (await http.get("/api/jobs/reruns/offer", params=params)).json()
        assert offer["of"] == "class" and offer["topic"]["slug"] == "interpretability"
        assert {r["scope"]: r["papers"] for r in offer["rows"]} == {
            "labels": 1,  # C, labelled for FAITH under it
            "members": 2,  # A, in FAITH's class under it, and C, graded by its label
            "keywords": 0,  # Interpretability's topic has no keywords
            "range": 0,
        }
        assert offer["papers"] == 2 and offer["estimate"] == pytest.approx(0.004)
        faith = {"class": FAITH.slug, "scopes": ["keywords"]}
        keyed = (await http.get("/api/jobs/reruns/offer", params=faith)).json()
        assert keyed["papers"] == 1  # B: "faithful" in its title, published today
        other = {"class": "other", "scopes": ["keywords"]}
        assert (await http.get("/api/jobs/reruns/offer", params=other)).json()["papers"] == 0

        body = {"class": "interpretability", "scopes": ["labels", "members"], "ceiling": 2.0}
        started = (await http.post("/api/jobs/reruns", json=body | {"run": True})).json()
        (row,) = started["running"]
        assert (row["of"], row["topic"]["slug"], row["papers"]) == ("class", "interpretability", 2)
        job = await job_of(conn, row["id"])
        tree = await live_tree(conn)
        pin = pinned(tree)
        assert (job["scope"]["taxonomy"], job["scope"]["rules"], job["scope"]["pin"]) == (
            pin.taxonomy, pin.rules, pin.fingerprint
        )  # fmt: skip
        assert await in_read(conn, jobs_store.rerunning) == set()  # queued, not running

        async with Bridge(conn).write("test: an edit", taxonomy="exclusive") as unit:
            await word.queue(unit, {A.id: [FAITH.slug]})
        assert (await http.get("/api/jobs/reruns/offer", params=params)).json()["resorting"]
        refused = await http.post("/api/jobs/reruns", json=body | {"run": False})
        assert refused.status_code == 409 and refused.json()["detail"] == jobs_api.RESORTING
        both = await http.post("/api/jobs/reruns", json=body | {"topic": FAITH.slug, "run": True})
        assert both.status_code == 422


async def test_a_class_rerun_holds_no_weekly(conn: Session, models):
    """A class re-run running its text phase (its papers classified, their passes left) leaves
    the weeklies of the topics at and under its class planned: only a topic re-run holds its
    topic's weekly (digests.md, timing)."""
    await classified(conn, A, FAITH.slug)
    body = {"class": "interpretability", "scopes": ["members"], "ceiling": 2.0, "run": True}
    async with api(conn) as http:
        (row,) = (await http.post("/api/jobs/reruns", json=body)).json()["running"]
    await conn.execute(
        "UPDATE jobs SET state = 'running', done = 1, deferred = %s WHERE id = %s",
        (json.dumps([A.id]), row["id"]),
    )
    assert await in_read(conn, jobs_store.rerunning) == set()
    planned = await in_read(conn, digests.tonight, await live_tree(conn), datetime.now(UTC).date())
    weeklies = {t.slug for t, period, _ in planned if period == DigestPeriod.WEEK}
    assert {FAITH.slug, INTERP.slug} <= weeklies


def rollback_of_class_reruns() -> str:
    """The plan's rollback statement for class re-runs (`Rolling back from P5`), as written."""
    plan = Path(__file__).parents[1] / "docs" / "plans" / "a3-lanes.md"
    section = plan.read_text().split("## Rolling back from P5", 1)[1]
    found = re.search(r"<<'SQL'\n(.*?)\nSQL\n", section, re.S)
    assert found is not None
    return found[1]


async def test_the_rollback_holds_class_reruns_from_the_image_before_and_gives_them_back(
    conn: Session, db, models
):
    """Rolled back to the image before P5, whose Worker and Jobs page read a re-run's topic,
    every class re-run is held: discarded, its state kept, its chunk's item ended, so nothing
    runs or lists it; a topic re-run is left as it is. Upgraded again, `serve` gives each back
    to the state it had, one running to the queue, and the sweep submits its chunk."""
    queued_ = await class_rerun(conn, AGENTS.slug, [A.id], ceiling=1.0)
    offered = await class_rerun(conn, "other", [B.id], ceiling=1.0, state="offered")
    topic = await rerun(conn, AGENTS.slug, [C.id], ceiling=1.0)
    await conn.execute("UPDATE jobs SET state = 'running' WHERE id = %s", (queued_,))
    assert await items_of(conn, "job", str(queued_))

    await conn.execute(rollback_of_class_reruns())  # as the plan runs it

    held = {j: await job_of(conn, j) for j in (queued_, offered, topic)}
    assert [(h["state"], h["scope"].get("held")) for h in held.values()] == [
        ("discarded", "running"),
        ("discarded", "offered"),
        ("queued", None),
    ]
    assert all(i["state"] == "ended" for i in await items_of(conn, "job", str(queued_)))
    assert await in_read(conn, jobs_store.open_ids) == [topic]
    async with api(conn) as http:
        listed = (await http.get("/api/jobs")).json()
    assert [r["id"] for g in listed.values() for r in g] == [topic]

    await app_module._unhold(db)  # as `serve` starts
    back = [await job_of(conn, j) for j in (queued_, offered)]
    assert [(b["state"], "held" in b["scope"]) for b in back] == [
        ("queued", False),
        ("offered", False),
    ]
    await worker.JobWorker(db, CONFIG, models.gate(CONFIG)).sweep()
    assert (await items_of(conn, "job", str(queued_)))[-1]["state"] == "pending"
