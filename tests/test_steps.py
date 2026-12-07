"""Classification and analysis as nightly steps: what they record, their events, failures and
the owner's actions on a paper classification keeps failing on. Models are scripted; grading
answers too, and is tested in test_grading."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from pydantic import ValidationError

from litwatch import analysis, classification
from litwatch.analysis import Output
from litwatch.api import create_app
from litwatch.api import settings as settings_api
from litwatch.config import Classification, Config
from litwatch.core import FAILED_RUNS, Cause, Paper
from litwatch.core.budget import CallStart
from litwatch.gates.database import WriteUnit
from litwatch.jobs import context as job_context
from litwatch.jobs import steps
from litwatch.jobs.context import model_run, run_record
from litwatch.llm import ModelGate, ProviderError, Usage
from litwatch.store import classifications as classifications_store
from litwatch.store import failures, runs
from litwatch.store import papers as papers_store
from litwatch.store import taxonomy as taxonomy_store
from tests import settling
from tests.conftest import TREE, AppClient, gate_on
from tests.fakes import ScriptedProvider
from tests.scripted import (
    ANALYSIS,
    CONFIG,
    GIST,
    LISTED,
    A,
    B,
    Scripted,
    calls_for,
    decision,
    night,
    refusal,
    rows,
)
from tests.sessions import Session, in_read, in_write
from tests.working import nightly_run


@pytest.fixture
async def models(conn: Session):
    await settling.save_tree(conn, TREE)
    await in_write(conn, papers_store.upsert, [A, B])
    return Scripted()


async def members(conn: Session, paper_id: str) -> set[tuple[str, str]]:
    found = await in_read(conn, classifications_store.memberships, paper_id)
    return {(m.slug, m.source.value) for m in found}


async def test_thresholds_the_band_the_primary_class_and_the_keyword_check(conn: Session, models):
    # Interpretability at the default 0.8; its Focus child CoT faithfulness in the band
    # [0.1, 0.5); Agents just under 0.8; the primary class whatever its own probability.
    models.decisions[A.title] = decision(
        "other", interpretability=0.85, **{"cot-faithfulness": 0.3}, agents=0.79
    )
    counts = await night(conn, models)
    assert counts["classified"] == 2
    assert await members(conn, A.id) == {
        ("interpretability", "classifier"),
        ("other", "classifier"),
        ("cot-faithfulness", "uncertain"),
    }
    # B: no probability anywhere, but its title matches a Focus topic's keyword.
    assert await members(conn, B.id) == {("other", "classifier"), ("cot-faithfulness", "keyword")}

    (row,) = await rows(conn, "SELECT * FROM classifications WHERE paper_id = %s", A.id)
    assert row["primary_class"] == "other" and row["paper_revision"] == 1
    assert row["response"]["probabilities"]["agents"] == 0.79  # every class's kept
    assert row["taxonomy_revision"] == TREE.classes_version
    (band,) = await rows(
        conn, "SELECT * FROM memberships WHERE paper_id = %s AND source = 'uncertain'", A.id
    )
    assert band["probability"] == 0.3
    assert band["class_version"] == TREE.get("cot-faithfulness").version

    (event,) = await rows(
        conn, "SELECT * FROM outbox WHERE type = 'paper.classified' AND paper_id = %s", A.id
    )
    assert event["payload"] == {
        "revision": 1,
        "primary": "other",
        "classes": ["cot-faithfulness", "interpretability", "other"],
        "by_owner": False,
    }


async def test_the_configured_thresholds_draw_membership(conn: Session, models):
    models.decisions[A.title] = decision("other", interpretability=0.85)
    stricter = Config(models=CONFIG.models, classification=Classification(default_threshold=0.9))
    await night(conn, models, stricter)
    assert await members(conn, A.id) == {("other", "classifier")}


async def test_the_owners_class_label_outranks_the_classifier(conn: Session, models):
    models.decisions[A.title] = decision("other", interpretability=0.95)
    version = TREE.get("interpretability").version
    await in_write(conn, classifications_store.put_owner, A, "interpretability", False, version)
    await in_write(
        conn, classifications_store.put_owner, A, "agents", True, TREE.get("agents").version
    )
    await night(conn, models)
    # The classifier's word is kept, but the owner's decides.
    assert ("interpretability", "classifier") in await members(conn, A.id)
    (event,) = await rows(
        conn, "SELECT * FROM outbox WHERE type = 'paper.classified' AND paper_id = %s", A.id
    )
    assert event["payload"]["classes"] == ["agents", "other"]


async def test_an_invalid_answer_fails_and_three_failed_runs_leave_the_paper_to_the_owner(
    conn: Session, models
):
    models.decisions[A.title] = decision("other", interpretability=1.4)  # outside [0, 1]
    for n in range(1, FAILED_RUNS + 1):
        counts = await night(conn, models)
        assert counts["classification_failed"] == 1
        (failure,) = await rows(conn, "SELECT * FROM step_failures WHERE paper_id = %s", A.id)
        assert failure["failed_runs"] == n and failure["last_error"].startswith("invalid")
    assert await rows(conn, "SELECT 1 FROM classifications WHERE paper_id = %s", A.id) == []
    assert await in_read(conn, classifications_store.due, FAILED_RUNS) == []
    models.asked.clear()
    await night(conn, models)
    assert ("classify", A.title) not in models.asked  # it waits for the owner now


async def test_a_rewrite_classifies_and_analyses_again_and_keeps_the_old_records(
    conn: Session, models
):
    await night(conn, models)
    rewritten = A.model_copy(update={"abstract": "An entirely different abstract about robots."})
    await in_write(conn, papers_store.upsert, [rewritten])
    models.decisions[A.title] = decision("agents", agents=0.9)
    counts = await night(conn, models)
    assert counts["classified"] == 1 and counts["analysed"] == 1
    query = "SELECT paper_revision, primary_class FROM {} WHERE paper_id = %s ORDER BY id"
    classified = await rows(conn, query.format("classifications"), A.id)
    assert classified == [
        {"paper_revision": 1, "primary_class": "other"},
        {"paper_revision": 2, "primary_class": "agents"},
    ]
    assert await members(conn, A.id) == {("agents", "classifier")}  # replaced, not added to
    analysed = await rows(conn, query.format("analyses"), A.id)
    assert analysed[-1] == {"paper_revision": 2, "primary_class": "agents"}


async def test_analysis_records_gist_weight_and_facets_with_its_event(conn: Session, models):
    counts = await night(conn, models)
    assert counts["analysed"] == 2
    (a,) = await rows(conn, "SELECT * FROM analyses WHERE paper_id = %s", A.id)
    assert (a["gist"], a["weight"], a["contribution"]) == (GIST, "solid", "analysis")
    assert (a["releases_code"], a["releases_weights"], a["primary_class"]) == (True, False, "other")
    (w,) = await rows(conn, "SELECT * FROM weights WHERE paper_id = %s", A.id)
    assert (w["weight"], w["source"], w["reason"]) == (
        "solid",
        "abstract",
        ANALYSIS["weight_reason"],
    )
    (g,) = await rows(conn, "SELECT * FROM gists WHERE paper_id = %s", A.id)
    assert (g["text"], g["source"], g["paper_revision"]) == (GIST, "abstract", 1)
    (event,) = await rows(
        conn, "SELECT * FROM outbox WHERE type = 'gist.written' AND paper_id = %s", A.id
    )
    assert event["payload"] == {"revision": 1, "source": "abstract", "gist_id": g["id"]}
    # Weight is judged in the paper's primary class, named in the request.
    asked = [u for u in models.users if u.startswith("Area: ")]
    assert len(asked) == 2 and all(u.startswith("Area: Other: ") for u in asked)
    await night(conn, models)
    assert len(await rows(conn, "SELECT 1 FROM analyses")) == 2  # done once per revision


def test_a_gist_over_the_target_is_kept_and_only_a_broken_one_fails():
    # 38 words, from the two-week run (2610.02632): over the 30 asked for, still a Gist.
    long = (
        "Introduces OMVV, which routes each step among a pool of weak verifiers with differing "
        "cost via exponential weights, giving distribution-free error guarantees and sublinear "
        "regret. It reaches higher accuracy at lower verification cost than any single fixed "
        "verifier."
    )
    assert len(long.split()) == 38
    assert Output.model_validate(ANALYSIS | {"gist": long}).gist == long
    for broken in ("Too short.", " ".join([GIST] * 3)):  # a fragment, an abstract's length
        with pytest.raises(ValidationError):
            Output.model_validate(ANALYSIS | {"gist": broken})


async def test_failed_analysis_stops_after_three_runs_until_the_owner_says_try_again(
    conn: Session, models
):
    models.analyses[A.title] = ANALYSIS | {"gist": "Too short."}  # not a Gist: invalid
    for _ in range(FAILED_RUNS):
        assert (await night(conn, models))["analysis_failed"] == 1
    (listed,) = await in_read(conn, failures.stuck, "analysis", FAILED_RUNS)
    assert listed["paper_id"] == A.id and listed["title"] == A.title
    del models.analyses[A.title]
    models.asked.clear()
    await night(conn, models)
    assert ("analyse", A.title) not in models.asked  # left for the owner, at no cost
    async with api(conn) as client:
        status = (await client.get("/api/summary")).json()["status"]
        assert status["state"] == "attention" and status["analysis_failed"] == 1
        url = "/api/settings/analysis/{}/retry"
        assert (await client.post(url.format(A.id), json={"revision": 2})).status_code == 409
        assert (await client.post(url.format(B.id), json=AT_1)).status_code == 409  # analysed
        assert (await client.post(url.format(A.id), json=AT_1)).status_code == 204
    assert (await night(conn, models))["analysed"] == 1
    assert await in_read(conn, failures.stuck, "analysis", FAILED_RUNS) == []


ANALYSE = [m.model for m in LISTED.models.analyse.models]


async def test_an_unusable_answer_moves_one_model_down_each_run_one_call_a_run(
    conn: Session, models
):
    for model in ANALYSE:
        models.said[(model, A.title)] = ANALYSIS | {"gist": "Too short."}  # invalid
    for _ in range(FAILED_RUNS):
        assert (await night(conn, models, LISTED))["analysis_failed"] == 1
    # One call a run, each run one model further down (D4), every one under the role's name.
    assert await calls_for(conn, A.id, "analyse") == ANALYSE
    (stuck,) = await in_read(conn, failures.stuck, "analysis", FAILED_RUNS)
    assert (stuck["paper_id"], stuck["refused"]) == (A.id, [])
    await night(conn, models, LISTED)
    assert len(await calls_for(conn, A.id, "analyse")) == FAILED_RUNS  # left for the owner


async def test_each_judging_step_records_what_it_took_on_with_its_results(conn: Session, models):
    """A's analysis is unusable: the night records, with each result in its own unit, every
    paper classify and analyse took on and whether it failed there, A failed in analysis, which
    D8 reads whatever the run's counts kept (review round 1 of P3e, item 6)."""
    for model in ANALYSE:
        models.said[(model, A.title)] = ANALYSIS | {"gist": "Too short."}  # invalid
    await night(conn, models, LISTED)
    found = await rows(conn, "SELECT step, paper_id, failed FROM judged ORDER BY step, paper_id")
    assert {(r["step"], r["paper_id"]) for r in found} >= {
        ("classify", A.id), ("classify", B.id), ("analyse", A.id)
    }  # fmt: skip
    assert {(r["step"], r["paper_id"]) for r in found if r["failed"]} == {("analyse", A.id)}


async def test_a_paper_an_earlier_night_failed_on_counts_neither_way_in_the_share(
    conn: Session, models
):
    """A's analysis is unusable night after night: the first night's share counts it failed,
    beside B analysed; the second, trying again a paper an earlier night failed on, counts it
    neither way, so a quiet night retrying a stuck paper keeps its digests (owner decision 3 of
    P3e's review round 2)."""
    for model in ANALYSE:
        models.said[(model, A.title)] = ANALYSIS | {"gist": "Too short."}  # invalid
    await night(conn, models, LISTED)
    await night(conn, models, LISTED)
    first, second = [r["id"] for r in await rows(conn, "SELECT id FROM runs ORDER BY id")]
    assert (await in_read(conn, runs.judged_shares, first))["analyse"] == (2, 1)
    assert "analyse" not in await in_read(conn, runs.judged_shares, second)


async def test_a_failure_another_try_recorded_first_still_counts_for_the_night(
    conn: Session, models, monkeypatch
):
    """A's analysis is unusable, and another try's failure from the same rung is recorded just
    before the night's: the ladder moves once and the run counts no failure of its own, but the
    night's judging evidence has A failed (review round 2 of P3e, item 3)."""
    for model in ANALYSE:
        models.said[(model, A.title)] = ANALYSIS | {"gist": "Too short."}  # invalid
    real = analysis.record

    async def raced(unit: WriteUnit, a: analysis.Analysed) -> bool:
        if a.paper.id == A.id:  # the other try's, recorded first
            await failures.failed(unit, a.paper, "analysis", "invalid", counts=True)
        return await real(unit, a)

    monkeypatch.setattr(analysis, "record", raced)
    counts = await night(conn, models, LISTED)
    assert "analysis_failed" not in counts
    (row,) = await rows(conn, "SELECT failed_runs FROM step_failures WHERE paper_id = %s", A.id)
    assert row["failed_runs"] == 1
    found = await rows(conn, "SELECT paper_id, failed FROM judged WHERE step = 'analyse'")
    assert {(r["paper_id"], r["failed"]) for r in found} == {(A.id, True), (B.id, False)}


async def test_only_the_nightlys_judging_steps_record_judging_evidence(conn: Session, models):
    """A Process job's classification and analysis of A, run by the same step Services, record
    their results and no judging evidence: D8 reads the nightly's alone (review round 2 of
    P3e, item 13)."""
    async with gate_on(conn) as db, model_run(db, "job", models=models.gate(CONFIG)) as run:
        await steps.classify(db, CONFIG, run, ids=[A.id])
        await steps.analyse(db, CONFIG, run, ids=[A.id])
    assert await rows(conn, "SELECT 1 FROM analyses WHERE paper_id = %s", A.id) != []
    assert await rows(conn, "SELECT 1 FROM judged") == []


async def test_an_answer_further_down_is_kept_and_the_paper_settled(conn: Session, models):
    models.said[(ANALYSE[0], A.title)] = ANALYSIS | {"gist": "Too short."}
    await night(conn, models, LISTED)
    assert (await night(conn, models, LISTED))["analysed"] == 1
    assert await calls_for(conn, A.id, "analyse") == ANALYSE[:2]
    assert await rows(conn, "SELECT 1 FROM step_failures WHERE paper_id = %s", A.id) == []
    (analysed,) = await rows(conn, "SELECT model FROM analyses WHERE paper_id = %s", A.id)
    assert analysed["model"] == f"anthropic:{ANALYSE[1]}"


async def test_a_call_with_no_answer_never_moves_down_nor_counts(conn: Session, models):
    models.said[(ANALYSE[0], A.title)] = ProviderError("APITimeoutError", timeout=True)
    for _ in range(FAILED_RUNS + 1):
        await night(conn, models, LISTED)
    assert await calls_for(conn, A.id, "analyse") == [ANALYSE[0]] * (FAILED_RUNS + 1)
    (failure,) = await rows(conn, "SELECT * FROM step_failures WHERE paper_id = %s", A.id)
    assert (failure["failed_runs"], failure["refused"]) == (0, [])


async def test_a_paper_every_model_refused_stops_at_once_until_the_owner_tries_again(
    conn: Session, models
):
    for model in ANALYSE:
        models.said[(model, A.title)] = refusal(model)
    assert (await night(conn, models, LISTED))["analysis_failed"] == 1
    assert await calls_for(conn, A.id, "analyse") == ANALYSE  # down the list in one run
    (stuck,) = await in_read(
        conn, failures.stuck, "analysis", FAILED_RUNS
    )  # after one run, not three
    assert (stuck["failed_runs"], stuck["refused"]) == (FAILED_RUNS, ["analyse"])
    assert stuck["last_error"] == "refused: bio"
    await night(conn, models, LISTED)
    assert len(await calls_for(conn, A.id, "analyse")) == 3  # nothing asked again
    # The owner's Try again starts from the role's own model.
    del models.said[(ANALYSE[0], A.title)]
    async with api(conn) as client:
        url = f"/api/settings/analysis/{A.id}/retry"
        assert (await client.post(url, json=AT_1)).status_code == 204
    assert (await night(conn, models, LISTED))["analysed"] == 1
    assert (await calls_for(conn, A.id, "analyse"))[3:] == [ANALYSE[0]]


async def test_a_result_for_text_that_changed_meanwhile_records_nothing(conn: Session, models):
    tree = await in_read(conn, taxonomy_store.load)
    gateway = models.gate(CONFIG).on()
    async with classification.classify([A], tree, gateway) as results:
        (found,) = [c async for c in results]
    rewritten = A.model_copy(update={"abstract": "An entirely different abstract about robots."})
    await in_write(conn, papers_store.upsert, [rewritten])
    async with settling.change(conn, A.id, cause=Cause.VERDICT) as change:
        assert not await classification.record(change.unit, found)
    assert await rows(conn, "SELECT 1 FROM classifications") == []
    assert await rows(conn, "SELECT 1 FROM outbox WHERE type = 'paper.classified'") == []


@pytest.mark.parametrize("step", ["classify", "analyse"])
@pytest.mark.parametrize(
    "error",
    [
        ProviderError("APITimeoutError", timeout=True),
        ProviderError("AuthenticationError: no key"),
    ],
)
async def test_a_model_that_did_not_answer_is_retried_without_counting(
    conn: Session, models, step, error
):
    (models.decisions if step == "classify" else models.analyses)[A.title] = error
    table = "classification" if step == "classify" else "analysis"
    for _ in range(FAILED_RUNS + 1):
        models.asked.clear()
        await night(conn, models)
        assert (step, A.title) in models.asked  # tried again every run
    (failure,) = await rows(conn, "SELECT * FROM step_failures WHERE paper_id = %s", A.id)
    assert (failure["step"], failure["failed_runs"]) == (table, 0)
    assert failure["last_error"].startswith(("timeout", "provider"))
    assert await in_read(conn, failures.stuck, table, FAILED_RUNS) == []


async def test_a_failure_whose_text_the_database_refuses_is_recorded_cut(conn: Session, models):
    """A provider's error with a lone surrogate, which the database's encoding refuses, and
    longer than a text column keeps: the failure is stored as a text column takes it."""
    said = "AuthenticationError: bad \ud800 key " + "x" * 3000
    models.decisions[A.title] = ProviderError(said)
    await night(conn, models)
    (failure,) = await rows(conn, "SELECT * FROM step_failures WHERE paper_id = %s", A.id)
    assert "bad ? key" in failure["last_error"] and len(failure["last_error"]) == 2000


async def test_two_failed_analyses_begun_on_one_rung_count_one_run(conn: Session, models):
    """Two tries analyse A at once from the same rung and both fail: the second's failure
    finds the ladder moved and adds no run (review round 1, item 10)."""
    for landed in (True, False):
        failed = analysis.Analysed(A, "interpretability", error="x", unusable=True)
        async with settling.change(conn, A.id, cause=Cause.VERDICT) as change:
            assert await analysis.record(change.unit, failed) is landed
    (row,) = await rows(conn, "SELECT failed_runs FROM step_failures WHERE paper_id = %s", A.id)
    assert row["failed_runs"] == 1


async def test_two_failed_classifications_begun_on_one_rung_count_one_run(conn: Session, models):
    """Two tries classify A at once from the same rung and both fail: the second's failure
    finds the ladder moved and adds no run, as for analysis and grading (review round 1 of
    P3e, item 10)."""
    for landed in (True, False):
        failed = classification.Classification(A, "x", {}, error="x", unusable=True)
        async with settling.change(conn, A.id, cause=Cause.VERDICT) as change:
            assert await classification.record(change.unit, failed) is landed
    (row,) = await rows(conn, "SELECT failed_runs FROM step_failures WHERE paper_id = %s", A.id)
    assert row["failed_runs"] == 1


async def test_a_retry_that_did_not_count_still_comes_after_new_papers(conn: Session, models):
    # A is older than B by id; a failure that adds no failed run still sends it to the back.
    await in_write(conn, failures.failed, A, "classification", "timeout: x", counts=False)
    assert [
        p.id for p, _ in await in_read(conn, classifications_store.due, FAILED_RUNS, limit=1)
    ] == [B.id]


async def test_a_failing_record_stops_every_call_and_the_night_names_its_step(
    conn: Session, db, models, monkeypatch
):
    """B's call never returns; recording A fails. The classify step fails without B still
    asking, and the night goes on: its run closes done, its error naming the step."""
    stalled, cancelled = asyncio.Event(), []

    class Stalling(ScriptedProvider):
        async def complete(self, role, request):
            if B.title not in request.user:
                return await super().complete(role, request)
            stalled.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(B.id)
                raise

    providers = {n: Stalling(n, models.respond) for n in ("anthropic", "openrouter")}
    gate = ModelGate(CONFIG.models, dict(providers), retry_delays=(0.0,))

    async def boom(unit: WriteUnit, found):
        await stalled.wait()
        raise RuntimeError("the database went away")

    monkeypatch.setattr(classification, "record", boom)
    await nightly_run(db, CONFIG, fetch=False, models=gate)
    assert cancelled == [B.id]
    (run,) = await rows(conn, "SELECT error, finished_at FROM runs")
    assert run["finished_at"]
    assert run["error"] == (  # and so no digests (D8)
        "classify failed: RuntimeError: the database went away"
        "; no digests written: the night's judging failed"
    )
    steps = await rows(conn, "SELECT kind, outcome FROM work_items WHERE parent_id IS NOT NULL")
    assert {s["kind"]: s["outcome"] for s in steps} == {
        "nightly:classify": "failed",
        "nightly:analyse": "done",
        "nightly:grade": "done",
        "nightly:passes": "done",  # no digests step: the night's judging failed (D8)
    }


@pytest.mark.parametrize(
    "failure", [RuntimeError("the journal's connection went away"), asyncio.CancelledError()]
)
async def test_a_tally_that_fails_after_the_job_keeps_the_jobs_error_and_the_calls_charge(
    conn: Session, db, monkeypatch, failure
):
    """The run's cost is its calls' rows, tallied in the unit that closes it: when that unit
    fails after the job did, the job's error is the one raised, and each charge stands on its
    row for the next tally."""

    async def lost(unit, run_id):
        raise failure

    monkeypatch.setattr(job_context, "tally", lost)
    with pytest.raises(ValueError, match="the job's own"):
        async with model_run(db, "nightly", models=ModelGate(CONFIG.models, {})) as run:
            call = await run.journal.start(
                CallStart(run_id=run.run_id, work_id=None, operation="judge", model="m", key="k")
            )
            await run.journal.record(call, Usage(model="m", cost=0.25))
            raise ValueError("the job's own")
    (row,) = await rows(conn, "SELECT usage->>'cost' AS cost FROM inference_calls")
    assert float(row["cost"]) == 0.25


async def test_a_run_that_cannot_close_after_the_job_failed_raises_the_jobs_error(
    conn: Session, db, monkeypatch
):
    async def unclosable(*args, **kwargs):
        raise RuntimeError("could not close")

    monkeypatch.setattr(runs, "finish", unclosable)
    with pytest.raises(ValueError, match="the job's own"):
        async with run_record(db, "intake"):
            raise ValueError("the job's own")
    with pytest.raises(RuntimeError, match="could not close"):  # nothing else to report
        async with run_record(db, "intake"):
            pass


# -- the owner's three actions on a paper awaiting classification --------------------------------

TOKEN = "s3cret"
AT_1 = {"revision": 1}  # the revision Quality listed the paper at


@pytest.fixture
async def client(conn: Session, models):
    models.decisions[A.title] = {"broken": True}  # never valid
    for _ in range(FAILED_RUNS):
        await night(conn, models)
    async with api(conn) as c:
        yield c


@asynccontextmanager
async def api(conn: Session) -> AsyncIterator[httpx.AsyncClient]:
    dsn = f"{conn.test_dsn}?options=-csearch_path%3D{conn.test_schema}"
    headers = {"authorization": f"Bearer {TOKEN}"}
    app = create_app(dsn, TOKEN, CONFIG)
    async with AppClient(app, base_url="http://t", headers=headers) as c:
        yield c


async def awaiting(client) -> list[str]:
    quality = (await client.get("/api/settings/quality")).json()
    return [r["paper_id"] for r in quality["night"]["awaiting_classification"]]


async def test_a_classifier_refusal_stops_at_once(conn: Session, models):
    # The decision roles have no fallbacks (models.md, roles): its model refusing is every model.
    classify = CONFIG.models.classify.model
    models.said[(classify, A.title)] = refusal(classify)
    await night(conn, models)
    (stuck,) = await in_read(conn, failures.stuck, "classification", FAILED_RUNS)  # after one night
    assert (stuck["paper_id"], stuck["refused"], stuck["stopped_by_refusal"]) == (
        A.id,
        ["classify"],
        True,
    )


async def test_a_paper_awaiting_classification_is_counted_and_listed(client):
    status = (await client.get("/api/summary")).json()["status"]
    # Its last night tried again only A, which earlier nights failed on: it counts neither way,
    # so that night's judging held, and A waits for the owner (D8, as amended).
    assert status["state"] == "attention" and status["awaiting_classification"] == 1
    assert await awaiting(client) == [A.id]
    quality = (await client.get("/api/settings/quality")).json()
    assert quality["night"]["awaiting_classification"][0]["revision"] == 1
    url = "/api/settings/classification/{}/dismiss"
    elsewhere = await client.post(url.format(B.id), json={"revision": 1})
    assert elsewhere.status_code == 409  # B was classified: nothing to act on
    assert (await client.post(url.format("2610.99999"), json={"revision": 1})).status_code == 404


async def test_dismissing_drops_the_paper_from_processing(client, conn: Session, models):
    dismissed = await client.post(f"/api/settings/classification/{A.id}/dismiss", json=AT_1)
    assert dismissed.status_code == 204
    assert await awaiting(client) == []
    assert (await client.get("/api/summary")).json()["status"]["awaiting_classification"] == 0
    rewritten = A.model_copy(update={"abstract": "An entirely different abstract about robots."})
    await in_write(conn, papers_store.upsert, [rewritten])
    models.asked.clear()
    await night(conn, models)
    assert ("classify", A.title) not in models.asked  # not even after a rewrite


async def test_classifying_by_hand_goes_on_as_usual_with_source_owner(
    client, conn: Session, models
):
    bad = await client.put(
        f"/api/settings/classification/{A.id}", json=AT_1 | {"classes": ["nope"]}
    )
    assert bad.status_code == 422
    done = await client.put(
        f"/api/settings/classification/{A.id}",
        json=AT_1 | {"classes": ["interpretability", "agents"], "primary": "agents"},
    )
    assert done.json() == {"classes": ["interpretability", "agents"], "primary": "agents"}
    assert await members(conn, A.id) == {("interpretability", "owner"), ("agents", "owner")}
    (row,) = await rows(conn, "SELECT * FROM classifications WHERE paper_id = %s", A.id)
    assert (row["model"], row["primary_class"], row["response"]) == ("owner", "agents", None)
    assert await awaiting(client) == []
    (event,) = await rows(
        conn, "SELECT * FROM outbox WHERE type = 'paper.classified' AND paper_id = %s", A.id
    )
    assert event["payload"]["by_owner"] is True
    models.asked.clear()
    await night(conn, models)
    assert ("analyse", A.title) in models.asked  # and analysis follows
    assert ("classify", A.title) not in models.asked


async def test_fixing_the_text_counts_as_a_rewrite_and_classifies_again(
    client, conn: Session, models
):
    empty = await client.post(f"/api/settings/classification/{A.id}/correction", json=AT_1)
    assert empty.status_code == 422
    fixed = await client.post(
        f"/api/settings/classification/{A.id}/correction", json=AT_1 | {"title": "Probes, fixed"}
    )
    assert fixed.status_code == 204
    stored: Paper = await in_read(conn, papers_store.get, A.id)
    assert (stored.title, stored.revision) == ("Probes, fixed", 2)
    (event,) = await rows(
        conn, "SELECT * FROM outbox WHERE type = 'paper.revised' AND paper_id = %s", A.id
    )
    assert event["payload"] == {"rewritten": True, "corrected": True}
    assert await awaiting(client) == []
    await night(conn, models)
    assert ("other", "classifier") in await members(conn, A.id)


async def test_a_correction_that_cannot_settle_is_not_kept(client, conn: Session, monkeypatch):
    """The new text and the grades without the old text's Weight are stored together, so a
    failed settle leaves the old text current and the correction can be made again."""

    async def broken(*_, **__):
        raise RuntimeError("settle failed")

    monkeypatch.setattr(settings_api.word, "settle_many", broken)
    url = f"/api/settings/classification/{A.id}/correction"
    with pytest.raises(RuntimeError):
        await client.post(url, json=AT_1 | {"title": "Probes, fixed"})
    assert (await in_read(conn, papers_store.get, A.id)).revision == 1
    monkeypatch.undo()
    assert (await client.post(url, json=AT_1 | {"title": "Probes, fixed"})).status_code == 204


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/dismiss", {}),
        ("PUT", "", {"classes": ["agents"]}),
        ("POST", "/correction", {"title": "Probes, fixed"}),
    ],
)
async def test_an_action_on_text_that_changed_meanwhile_is_refused(
    client, conn: Session, method, path, body
):
    url = f"/api/settings/classification/{A.id}{path}"
    # A revision the owner never saw.
    assert (await client.request(method, url, json=body | {"revision": 2})).status_code == 409
    # The nightly run rewrote the paper after Quality listed it at revision 1.
    rewritten = A.model_copy(update={"abstract": "An entirely different abstract about robots."})
    await in_write(conn, papers_store.upsert, [rewritten])
    refused = await client.request(method, url, json=body | AT_1)
    assert refused.status_code == 409
    # Nor does the new text wait for the owner: its classification never failed.
    assert (await client.request(method, url, json=body | {"revision": 2})).status_code == 409
    stored = await in_read(conn, papers_store.get, A.id)
    assert (stored.title, stored.abstract, stored.revision) == (A.title, rewritten.abstract, 2)
    assert await rows(conn, "SELECT 1 FROM papers WHERE dismissed_at IS NOT NULL") == []
    assert await rows(conn, "SELECT 1 FROM classifications WHERE paper_id = %s", A.id) == []
