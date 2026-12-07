"""The pipeline's step Services (docs/plans/a3-lanes.md, P3): intake, classification, analysis,
grading, the text passes and the digests. The nightly runs each as a step of its own,
a child item of its parent (`jobs.nightly`); a job's chunk runs classification, analysis,
grading and a re-run's text passes inline, on its own papers (`jobs.worker`, `jobs.reruns`: D3).

Each takes the run its calls and counts go on (`ModelRun`) and adds what it did to the run's
counts; its caller reports them (a step's result: `timed`). Each recorded result settles its
paper (effective grades, rarity, the library, its full-text pass) as it is recorded, in a
change of the paper, which rechecks under the paper's lock that the paper is still due for the
step (record once: `classification.record`, `analysis.record`, `grading.record`): two jobs that
take the same due paper (a Process job and the nightly) record one result, and one event.

The nightly's judging steps (`judging`) also record, with each result, what they took on and
how it ended (D8, `store.runs.judged`), a failure another try recorded first included; no
other caller's do."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from litwatch import analysis, classification, digests, fulltext, grading, intake, links
from litwatch.archive import ArchiveClient
from litwatch.config import Config
from litwatch.core import FAILED_RUNS, Cause, Paper, Taxonomy, Topic
from litwatch.core.fulltext import LEASE, RECONCILE_LOOKBACK
from litwatch.feedback import word
from litwatch.gates.database import DatabaseGate, ReadUnit
from litwatch.intake.collect import missed
from litwatch.integrations import archive as archive_integration
from litwatch.jobs.context import ModelRun
from litwatch.store import analyses as analyses_store
from litwatch.store import classifications as classifications_store
from litwatch.store import failures as failures_store
from litwatch.store import fulltext as fulltext_store
from litwatch.store import papers as papers_store
from litwatch.store import runs
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import verdicts as verdicts_store
from litwatch.store import work as queue

log = logging.getLogger(__name__)


async def timed(run: ModelRun, service: Awaitable[dict[str, Any] | None]) -> dict[str, Any]:
    """A step's result, its one shape: the counts its Service added to `run` (a run of the step's
    own record, `jobs.context.on_run`), when it started and ended, and what more it returned."""
    started = datetime.now(UTC)
    extra = await service or {}
    ended = datetime.now(UTC)
    return {
        "counts": dict(run.counts),
        "started": started.isoformat(),
        "ended": ended.isoformat(),
        **extra,
    }


async def collect(
    db: DatabaseGate, config: Config, run: ModelRun, since: datetime, today: date | None = None
) -> dict[str, Any]:
    """Harvest arXiv from `since`, recorded on the run: what it fetched, inserted and updated,
    and the harvest's details, a try again of the step adding to what an earlier one recorded
    (`store.runs.harvested`). An incomplete harvest does not stop the rest: what arrived is
    classified, analysed and graded, and the gap stays open for the next run. Returns its
    coverage of `today`'s listing (`coverage`: the day, and the categories it may have missed,
    `intake.collect.missed`), which withholds the night's digests (D8)."""
    result = await intake.collect(
        db,
        config.intake.categories,
        since,
        run.run_id,
        archive=archive_integration.harvester(config),
        rules=word.rules(config),
    )
    async with db.write("nightly: intake") as unit:
        await runs.harvested(
            unit,
            run.run_id,
            fetched=result.fetched,
            inserted=result.inserted,
            updated=result.updated,
            intake=result.details,
        )
    run.add("rewritten", len(result.rewritten))
    day = today or datetime.now(UTC).date()
    return {"coverage": {"day": day.isoformat(), "missed": missed(result.details, day)}}


async def classify(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    limit: int | None = None,
    ids: list[str] | None = None,
    *,
    judging: bool = False,
) -> None:
    """Classify every paper whose current text has no classification, up to `limit`, of `ids`
    when given (a job's papers). A paper whose answers were unusable `FAILED_RUNS` runs in a row
    is left for the owner (awaiting classification). With `judging`, the nightly's: each
    result also records the judging evidence (`_judged`)."""
    async with db.read("classify: due") as unit:
        tree = await taxonomy_store.load(unit)
        due = [] if tree is None else await classifications_store.due(unit, FAILED_RUNS, limit, ids)
    if tree is None:
        log.warning("no taxonomy: nothing is classified until one is imported")
        return
    thresholds = config.classification.thresholds
    rules = word.rules(config)
    papers, runs_ = [p for p, _ in due], {p.id: n for p, n in due}
    async with classification.classify(
        papers, tree, run.gateway, thresholds, failed_runs=runs_
    ) as found:
        async for c in found:
            async with word.change(
                db, c.paper.id, cause=Cause.VERDICT, rules=rules, name="record classification"
            ) as done:
                retried = judging and await _retried(done.unit, run, c.paper, "classification")
                recorded = await classification.record(done.unit, c)
                if judging and (recorded or c.duplicate):
                    await runs.judged(
                        done.unit, run.run_id, "classify", c.paper.id,
                        failed=c.error is not None, retried=retried,
                    )  # fmt: skip
            if recorded:
                run.add("classified" if c.error is None else "classification_failed")


async def analyse(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    limit: int | None = None,
    ids: list[str] | None = None,
    *,
    judging: bool = False,
) -> None:
    """Analyse every paper whose current text is classified and not analysed, up to `limit`, of
    `ids` when given. A paper whose answers were unusable `FAILED_RUNS` runs in a row is left for
    the owner, who can have it tried again. A paper whose analysis says it releases code or
    weights has its links found, once per arXiv version (`links.due`). With `judging`, the
    nightly's (`classify`)."""
    async with db.read("analyse: due") as unit:
        papers = await analyses_store.due(unit, FAILED_RUNS, limit, ids)
    rules = word.rules(config)
    async with analysis.analyse(papers, run.gateway) as found:
        async for a in found:
            async with word.change(
                db, a.paper.id, cause=Cause.VERDICT, rules=rules, name="record analysis"
            ) as done:
                retried = judging and await _retried(done.unit, run, a.paper, "analysis")
                recorded = await analysis.record(done.unit, a)
                if judging and (recorded or a.duplicate):
                    await runs.judged(
                        done.unit, run.run_id, "analyse", a.paper.id,
                        failed=a.error is not None, retried=retried,
                    )  # fmt: skip
                if recorded and rules.find_links:
                    await links.due(done.unit, [a.paper.id])
            if recorded:
                run.add("analysed" if a.error is None else "analysis_failed")


async def retry_links(db: DatabaseGate, config: Config) -> None:
    """The automatic finds of release links that failed lately, tried again: the nightly's, once
    a night, after its analysis."""
    if word.rules(config).find_links:
        await links.retry(db)


async def grade(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    limit: int | None = None,
    ids: list[str] | None = None,
    *,
    topic: Topic | None = None,
    classes: str | None = None,
    grading_at: str | None = None,
    ladder: dict[str, Any] | None = None,
    job: int | None = None,
    judging: bool = False,
) -> dict[str, Any]:
    """Grade every paper whose current text is due a grading for some topic, up to `limit`
    papers, of `ids` when given (`grading.due`). A grading whose answers were unusable
    `FAILED_RUNS` runs in a row is left for the owner, who can have it graded now.

    With `topic`, a topic re-run's (jobs.md, D3): the papers of `ids` that have no verdict under
    the topic's current version. With `classes`, a class re-run's, the tree's version it
    classifies under (`reclassify`) and `grading_at`, the active topics' it grades under
    (`Taxonomy.grading_version`): the papers of `ids` classified under it, for each active
    topic their memberships lead to now with no verdict on their current text
    (`grading.reached`). A re-run's grading starts as far down its graders' lists as its
    `ladder` entry (`_rung`) says its earlier tries in job `job` reached on the same text (D4).
    Its recorded verdicts name the job, whose passes their settle queues; one recorded under
    that version (a topic re-run's), or on that text (a class re-run's), meanwhile drops the
    result; a failure is not recorded but kept in the ladder for the next try. It leaves alone
    the papers a started nightly is still to grade (`_held_back`), decided as it reads them and
    again under each paper's lock as it records: those the night grades (for the topic, or any:
    `night`), whose passes stay the night's, outside the re-run's ceiling and inside the digests'
    wait, and those the night has yet to classify (`pending`), which classification may yet give
    it. A grading recorded after the topic, the tree or its active topics were edited (`stale`)
    is dropped. Returns
    the ladder after it (empty for the nightly's) and those three lists of papers. With
    `judging`, the nightly's (`classify`)."""
    ladder = dict(ladder or {})
    held: dict[str, list[str]] = {"night": [], "pending": [], "stale": []}
    rerun = topic is not None or classes is not None
    pinned = (classes, grading_at)
    async with db.read("grade: due") as unit:
        tree = await taxonomy_store.load(unit)
        if tree is None:
            return {"ladder": ladder, **held}
        if not rerun:
            due, passes = await grading.due(unit, tree, FAILED_RUNS, limit, ids)
        else:
            if topic is not None:
                todo = await verdicts_store.ungraded_under(
                    unit, topic.slug, topic.version, ids or []
                )
            else:
                assert classes is not None
                todo = await classifications_store.under(unit, ids or [], classes)
            for why, papers in (await _held_back(unit, tree, topic, todo, pinned)).items():
                held[why] += papers
            todo = [p for p in todo if not any(p in papers for papers in held.values())]
            if topic is not None:
                pairs = [(p, topic.slug) for p in todo]
            else:
                pairs = await grading.reached(unit, tree, todo)
            found = {
                p.id: p for p in await papers_store.get_many(unit, sorted({p for p, _ in pairs}))
            }
            # A topic re-run grades under the topic it was given; a class re-run under each
            # active topic as the tree has it now.
            graders = {t.slug: t for t in tree.topics} | ({topic.slug: topic} if topic else {})
            due = [
                _due(found[p], graders[t], tree.get(t).name, ladder.get(_rung(p, t, topic)))
                for p, t in pairs
                if p in found
            ]
            passes = []
    rules = word.rules(config)
    async with grading.grade(due, run.gateway, config.grading) as graded:
        async for g in graded:
            paper_id, slug = g.due.paper.id, g.due.topic.slug
            if rerun and g.verdict is None:
                log.warning("re-run %s: %s for %s failed: %s", job, paper_id, slug, g.error)
                ladder[_rung(paper_id, slug, topic)] = {
                    "revision": g.due.paper.revision,
                    "runs": g.due.failed_runs + (1 if g.unusable else 0),
                    # Both sides refused stops the grading: the next try asks both again.
                    "refused": [] if g.stops else sorted(g.refused),
                }
                continue
            async with word.change(
                db, paper_id, cause=Cause.VERDICT, rules=rules, job=job, name="record grading"
            ) as done:
                if rerun and (why := await _held_back(done.unit, tree, topic, [paper_id], pinned)):
                    for reason in why:
                        held[reason].append(paper_id)
                    continue
                retried = judging and await _retried(done.unit, run, g.due.paper, "grading", slug)
                recorded = await grading.record(done.unit, g, versioned=topic is not None)
                if judging and (recorded or g.duplicate):
                    await runs.judged(
                        done.unit, run.run_id, "grade", paper_id, failed=g.verdict is None,
                        topic=slug, retried=retried,
                    )  # fmt: skip
            if recorded:
                run.add("graded" if g.verdict is not None else "grading_failed")
                ladder.pop(_rung(paper_id, slug, topic), None)
    if passes:
        async with db.write("grading passes") as unit:  # only once every grading is recorded
            await verdicts_store.passed(unit, passes)
    return {"ladder": ladder, **held}


def _rung(paper_id: str, topic: str, of: Topic | None) -> str:
    """A re-run's ladder key: the paper for a topic re-run, which grades one topic; the topic
    and the paper for a class re-run, which may grade several."""
    return paper_id if of is not None else f"{topic} {paper_id}"


async def reclassify(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    ids: list[str],
    *,
    classes: str,
    grading_at: str,
    job: int,
) -> dict[str, list[str]]:
    """A class re-run's classification (pipeline.md, section 10): the papers of `ids`, not
    dismissed, whose current text's newest classification is not under the tree's version
    `classes` (`store.classifications.under`), classified against
    the whole tree, each recorded classification (`classification.record`, versioned) replacing
    the paper's machine memberships and settling it under the job, whose passes the settle
    queues. A failure is the job's, not the paper's: nothing is recorded, and the job's
    coverage check counts it. It leaves alone the papers a started nightly is still to grade or
    to classify, and drops all once the tree is no longer at `classes` or its active topics at
    `grading_at` (`_held_back`), as `grade` does; returns those papers by why."""
    pinned = (classes, grading_at)
    held: dict[str, list[str]] = {"night": [], "pending": [], "stale": []}
    async with db.read("re-classify: due") as unit:
        tree = await taxonomy_store.load(unit)
        if tree is None:
            return held | {"stale": list(ids)}
        todo = await classifications_store.under(unit, ids, classes, classified=False)
        for why, papers in (await _held_back(unit, tree, None, todo, pinned)).items():
            held[why] += papers
        todo = [p for p in todo if not any(p in papers for papers in held.values())]
        papers = await papers_store.get_many(unit, todo)
    rules = word.rules(config)
    thresholds = config.classification.thresholds
    async with classification.classify(papers, tree, run.gateway, thresholds) as found:
        async for c in found:
            if c.error is not None:
                log.warning("re-run %s: classifying %s failed: %s", job, c.paper.id, c.error)
                continue
            async with word.change(
                db, c.paper.id, cause=Cause.VERDICT, rules=rules, job=job, name="record class"
            ) as changed:
                if why := await _held_back(changed.unit, tree, None, [c.paper.id], pinned):
                    for reason in why:
                        held[reason].append(c.paper.id)
                    continue
                recorded = await classification.record(changed.unit, c, versioned=True)
            if recorded:
                run.add("classified")
    return held


async def _retried(
    unit: ReadUnit, run: ModelRun, paper: Paper, step: failures_store.Step, topic: str = ""
) -> bool:
    """Whether an earlier night's failure of `step` on the paper's text stood as this night
    took it on: a stuck paper tried again, which D8's share leaves out. Read before the
    result is recorded, which replaces that failure."""
    return await failures_store.before_run(unit, paper, step, run.run_id, topic)


async def _held_back(
    unit: ReadUnit,
    tree: Taxonomy,
    topic: Topic | None,
    paper_ids: list[str],
    pinned: tuple[str | None, str | None] = (None, None),
) -> dict[str, list[str]]:
    """Of a re-run's papers, those it leaves alone now, by why: `stale`, all of them, once what
    it judges under has moved: a topic re-run's `topic`'s live version, or a class re-run's
    tree and active topics, no longer at the versions `pinned` (`classes_version`,
    `grading_version`; a Process grading under the new ones must stand);
    else, while a started nightly has not ended its grade step (`store.work.night_grading`),
    `night`, those `grading.due` gives the night (for the topic, or any topic for a class
    re-run), and `pending`, those the night has yet to classify, which classification may yet
    give it (`store.classifications.unclassified`). Read under the taxonomy's lock, and under
    the papers' as a result is recorded, each by its key."""
    if not paper_ids:
        return {}
    if topic is not None:
        live = await taxonomy_store.topic(unit, topic.slug)
        if live is not None and live.version != topic.version:
            return {"stale": list(paper_ids)}
    elif await _live(unit) != pinned:
        return {"stale": list(paper_ids)}
    if not await queue.night_grading(unit):
        return {}
    tonight, _ = await grading.due(unit, tree, FAILED_RUNS, None, paper_ids)
    night = sorted({d.paper.id for d in tonight if topic is None or d.topic.slug == topic.slug})
    pending = [p for p in await classifications_store.unclassified(unit, paper_ids)
               if p not in night]  # fmt: skip
    return {k: v for k, v in (("night", night), ("pending", pending)) if v}


async def _live(unit: ReadUnit) -> tuple[str | None, str]:
    """The live tree's classes' version and its active topics' (`_held_back`'s `pinned`)."""
    return await taxonomy_store.classes_version(unit), await taxonomy_store.grading_version(unit)


def _due(paper: Paper, topic: Topic, name: str, ladder: dict[str, Any] | None) -> grading.Due:
    """A re-run's grading of the paper, starting as far down its graders' lists as its earlier
    tries in the job reached on the same text (D4); new text starts at the top."""
    if ladder is None or ladder.get("revision") != paper.revision:
        return grading.Due(paper, topic, name)
    return grading.Due(paper, topic, name, ladder["runs"], frozenset(ladder["refused"]))


async def text_passes(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    *,
    night: int | None = None,
    archived: bool = True,
    job: int | None = None,
    archive: ArchiveClient | None = None,
    limit: int | None = None,
) -> Counter[str]:
    """The text-pass step's Service (D3), on its scope.

    A re-run's (`job`): its passes, tried once each, up to `limit`, on `run` under its ceiling,
    reading their texts from `archive` (`fulltext.work`); returns how the tries ended.

    The nightly's (`night`, its parent; docs/plans/a3-lanes.md, D2): the long claims an image
    before's batching nightly left taken back, counted on the night's run as that commits
    (`store.fulltext.take_back`); the full-text queue
    reconciled with the database: every candidate paper settled (`store.fulltext.candidates`:
    those with a pass open, those the rule may give one, those read for an older version or
    revision), so a trigger missed costs at most a night (pipeline.md, sections 6 and 8), and
    every open pass given an item; then, once for the night, the failed passes with fewer than
    `FAILED_RUNS` failed runs made ready, and how many papers were reconciled and passes retried
    counted on the night's run as that commits (`store.fulltext.night_swept`). The passes
    themselves are the passes lane's queue work, worked by their items (`fulltext.worker`);
    with no archive (`archived`) none is, and they wait. Its other counts are on `run`."""
    if job is not None:
        if archive is None:
            return Counter()
        return await fulltext.work(db, config, archive, run=run, job=job, limit=limit)
    assert night is not None  # a step's scope is a night or a re-run
    async with db.write("take back text passes", taxonomy="shared") as unit:
        await fulltext_store.take_back(unit, LEASE, run.run_id)
    async with db.read("reconcile text passes") as unit:
        reconciled = await fulltext_store.candidates(unit, RECONCILE_LOOKBACK)
    await word.settle_all(db, reconciled, cause=Cause.VERDICT, rules=word.rules(config))
    async with db.read("text passes: open") as unit:
        found = await fulltext_store.open_ids(unit)
    for pass_id in found:  # each in a unit of its own, as a sweep does
        async with db.write("text passes: items") as unit:
            await fulltext_store.submit_open(unit, pass_id)
    async with db.write("text passes: retry", taxonomy="shared") as unit:
        await fulltext_store.night_swept(unit, night, reconciled=len(reconciled), runs=FAILED_RUNS)
    if not archived:
        log.warning("no archive configured: full-text passes wait")
    return Counter()


def cutoff(config: Config, deadline: datetime | None, batching: bool, graded: datetime) -> datetime:
    """When the digests stop waiting for the passes (digests.md, timing): the night's deadline
    when the night batches; else `[digests] wait_minutes` from when grading ended (`graded`; the
    passes go as normal calls), though never past the night's deadline when there is one."""
    waited = graded + timedelta(minutes=config.digests.wait_minutes)
    if deadline is None:
        return waited
    return deadline if batching else min(deadline, waited)


async def write_digests(db: DatabaseGate, config: Config, run: ModelRun, today: date) -> None:
    """The night's digests, those of `today`."""
    async with db.read("digests: taxonomy") as unit:
        tree = await taxonomy_store.load(unit)
    if tree is None:
        return
    await digests.nightly(db, run, tree, today, rules=word.rules(config))
