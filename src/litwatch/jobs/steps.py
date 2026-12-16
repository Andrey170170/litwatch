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

The nightly's judging steps also commit their counters and what they took on and how it
ended (D8), including judgment evidence for a failure another try recorded first. Process
judgments commit their counters to the chunk and job with each result."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from litwatch import analysis, classification, digests, fulltext, grading, intake, links
from litwatch.archive import ArchiveClient
from litwatch.config import Config
from litwatch.core import FAILED_RUNS, Cause, Paper, Taxonomy, Topic
from litwatch.core.classification import Thresholds, rules_version
from litwatch.core.fulltext import LEASE, RECONCILE_LOOKBACK
from litwatch.core.taxonomy import judging_version
from litwatch.core.work import WorkItem
from litwatch.feedback import word
from litwatch.gates.context import current_work
from litwatch.gates.database import DatabaseGate, ReadUnit, WriteUnit
from litwatch.intake.collect import missed
from litwatch.integrations import archive as archive_integration
from litwatch.jobs.context import ModelRun
from litwatch.store import analyses as analyses_store
from litwatch.store import classifications as classifications_store
from litwatch.store import failures as failures_store
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import night_progress, runs
from litwatch.store import papers as papers_store
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import verdicts as verdicts_store
from litwatch.store import work as queue

log = logging.getLogger(__name__)
_PASS_PROGRESS_CHUNK = 100  # open pass items checked between progress writes


async def timed(run: ModelRun, service: Awaitable[dict[str, Any] | None]) -> dict[str, Any]:
    """A step's result: its remaining in-memory counts, times and service output.

    Counts committed directly on the nightly's run stay out of this result: the parent's
    final turn adds only the deferred counts.
    """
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
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    since: datetime,
    today: date | None = None,
    *,
    night_step: int | None = None,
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
        night_step=night_step,
    )
    async with db.write("nightly: intake") as unit:
        await runs.harvested(
            unit,
            run.run_id,
            fetched=result.fetched,
            inserted=result.inserted if night_step is None else 0,
            updated=result.updated if night_step is None else 0,
            intake=result.details,
        )
        if night_step is not None and result.fetched == 0:
            await runs.add_counts(unit, run.run_id, {"rewritten": 0})
    if night_step is None:
        run.add("rewritten", len(result.rewritten))
    day = today or datetime.now(UTC).date()
    return {"coverage": {"day": day.isoformat(), "missed": missed(result.details, day)}}


def _judging_progress(
    unit: WriteUnit, counter: str, failed: bool, process_chunk: WorkItem | None
) -> None:
    if process_chunk is not None:
        jobs_store.count_process(unit, process_chunk, counter, failed=failed)
    elif not failed:
        night_progress.record_progress(unit)


async def classify(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    limit: int | None = None,
    ids: list[str] | None = None,
    *,
    night_step: int | None = None,
    process_chunk: WorkItem | None = None,
) -> None:
    """Classify every paper whose current text has no classification, up to `limit`, of `ids`
    when given (a job's papers). A paper whose answers were unusable `FAILED_RUNS` runs in a row
    is left for the owner (awaiting classification). With `night_step`, the nightly's: each
    result also records its judging evidence and progress. With `process_chunk`, results
    count towards the owner's Process job as they commit."""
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
            failed = c.error is not None
            counter = "classification_failed" if failed else "classified"
            async with word.change(
                db, c.paper.id, cause=Cause.VERDICT, rules=rules, name="record classification"
            ) as done:
                retried = night_step is not None and await _retried(
                    done.unit, run, c.paper, "classification"
                )
                recorded = await classification.record(done.unit, c)
                if night_step is not None and (recorded or c.duplicate):
                    await night_progress.judged(
                        done.unit, night_step, run.run_id, "classify", c.paper.id,
                        counter if recorded else None, failed=failed, retried=retried,
                    )  # fmt: skip
                elif recorded:
                    _judging_progress(done.unit, counter, failed, process_chunk)
            if recorded and night_step is None:
                run.add(counter)


async def analyse(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    limit: int | None = None,
    ids: list[str] | None = None,
    *,
    night_step: int | None = None,
    process_chunk: WorkItem | None = None,
) -> None:
    """Analyse every paper whose current text is classified and not analysed, up to `limit`, of
    `ids` when given. A paper whose answers were unusable `FAILED_RUNS` runs in a row is left for
    the owner, who can have it tried again. A paper whose analysis says it releases code or
    weights has its links found, once per arXiv version (`links.due`). With `night_step`, the
    nightly's (`classify`)."""
    async with db.read("analyse: due") as unit:
        papers = await analyses_store.due(unit, FAILED_RUNS, limit, ids)
    rules = word.rules(config)
    async with analysis.analyse(papers, run.gateway) as found:
        async for a in found:
            failed = a.error is not None
            counter = "analysis_failed" if failed else "analysed"
            async with word.change(
                db, a.paper.id, cause=Cause.VERDICT, rules=rules, name="record analysis"
            ) as done:
                retried = night_step is not None and await _retried(
                    done.unit, run, a.paper, "analysis"
                )
                recorded = await analysis.record(done.unit, a)
                if night_step is not None and (recorded or a.duplicate):
                    await night_progress.judged(
                        done.unit, night_step, run.run_id, "analyse", a.paper.id,
                        counter if recorded else None, failed=failed, retried=retried,
                    )  # fmt: skip
                elif recorded:
                    _judging_progress(done.unit, counter, failed, process_chunk)
                if recorded and rules.find_links:
                    await links.due(done.unit, [a.paper.id])
            if recorded and night_step is None:
                run.add(counter)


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
    pin: Pin | None = None,
    ladder: dict[str, Any] | None = None,
    job: int | None = None,
    night_step: int | None = None,
    process_chunk: WorkItem | None = None,
) -> dict[str, Any]:
    """Grade every paper whose current text is due a grading for some topic, up to `limit`
    papers, of `ids` when given (`grading.due`). A grading whose answers were unusable
    `FAILED_RUNS` runs in a row is left for the owner, who can have it graded now.

    With `topic`, a topic re-run's (jobs.md, D3): the papers of `ids` that have no verdict under
    the topic's current version. With `pin`, a class re-run's: the gradings it owes (`owed`),
    each reached topic of a paper whose classification is current with no verdict under the
    topic's current version. A re-run's grading starts as far down its graders' lists as its
    `ladder` entry (`_rung`) says its earlier tries in job `job` reached on the same text (D4).
    Its recorded verdicts name the job, whose passes their settle queues; one recorded under
    the topic's version meanwhile drops the result (record once); a failure is not recorded but
    kept in the ladder for the next try. It leaves alone the papers a started nightly is still
    to grade (`_held_back`), decided as it reads them and again under each paper's lock as it
    records: those the night grades (for the topic, or any: `night`), whose passes stay the
    night's, outside the re-run's ceiling and inside the digests' wait, and those the night has
    yet to classify (`pending`), which classification may yet give it. A grading recorded after
    the topic was edited, or what a class re-run judges under moved (`stale`), is dropped.
    Returns the ladder after it (empty for the nightly's) and those three lists of papers. With
    `night_step`, the nightly's (`classify`)."""
    ladder = dict(ladder or {})
    held: dict[str, list[str]] = {"night": [], "pending": [], "stale": []}
    rerun = topic is not None or pin is not None
    thresholds = config.classification.thresholds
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
                owing = [(p, topic.slug) for p in todo]
            else:
                assert pin is not None
                owing = (await owed(unit, tree, pin, ids or [])).grade
                todo = sorted({p for p, _ in owing})
            why = await _held_back(unit, tree, topic, todo, pin, thresholds)
            for reason, papers in why.items():
                held[reason] += papers
            pairs = [(p, t) for p, t in owing if not any(p in papers for papers in held.values())]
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
            failed = g.verdict is None
            counter = "grading_failed" if failed else "graded"
            async with word.change(
                db, paper_id, cause=Cause.VERDICT, rules=rules, job=job, name="record grading"
            ) as done:
                if rerun and (
                    why := await _held_back(done.unit, tree, topic, [paper_id], pin, thresholds)
                ):
                    for reason in why:
                        held[reason].append(paper_id)
                    continue
                retried = night_step is not None and await _retried(
                    done.unit, run, g.due.paper, "grading", slug
                )
                recorded = await grading.record(done.unit, g, versioned=rerun)
                if night_step is not None and (recorded or g.duplicate):
                    await night_progress.judged(
                        done.unit, night_step, run.run_id, "grade", paper_id,
                        counter if recorded else None, failed=failed,
                        topic=slug, retried=retried,
                    )  # fmt: skip
                elif recorded:
                    _judging_progress(done.unit, counter, failed, process_chunk)
            if recorded:
                if night_step is None:
                    run.add(counter)
                ladder.pop(_rung(paper_id, slug, topic), None)
    if passes:
        async with db.write("grading passes") as unit:  # only once every grading is recorded
            await verdicts_store.passed(unit, passes)
    return {"ladder": ladder, **held}


def _rung(paper_id: str, topic: str, of: Topic | None) -> str:
    """A re-run's ladder key: the paper for a topic re-run, which grades one topic; the topic
    and the paper for a class re-run, which may grade several."""
    return paper_id if of is not None else f"{topic} {paper_id}"


@dataclass(frozen=True)
class Pin:
    """What a class re-run judges under, pinned in its scope as it was made: the tree's classes
    (`taxonomy`, `Taxonomy.classes_version`), the rules memberships are derived under (`rules`,
    `core.classification.rules_version`) and the fingerprint over every input of what it owes
    (`fingerprint`, `core.taxonomy.judging_version`: those two and every topic's version and
    status)."""

    taxonomy: str
    rules: str
    fingerprint: str

    @classmethod
    def of(cls, scope: dict[str, Any]) -> Pin:
        return cls(scope["taxonomy"], scope["rules"], scope["pin"])

    @classmethod
    def made(cls, tree: Taxonomy, thresholds: Thresholds) -> Pin:
        """The pin of a class re-run made under the tree as it is."""
        rules = rules_version(tree.topics, thresholds)
        taxonomy = tree.classes_version
        return cls(taxonomy, rules, judging_version(taxonomy, tree.topics, rules))


@dataclass
class Owed:
    """What a class re-run still owes its papers (`owed`), not dismissed, each in one list:
    a classification (`classify`: its newest is not under the tree), memberships derived again
    from its newest classification, no call (`rederive`: under the tree, its memberships under
    other rules), gradings (`grade`, as (paper, topic): classified so, a topic it reaches with
    no verdict on its current text under the topic's current version), or nothing (`done`)."""

    classify: list[str] = field(default_factory=list)
    rederive: dict[str, dict[str, Any]] = field(default_factory=dict)
    grade: list[tuple[str, str]] = field(default_factory=list)
    done: list[str] = field(default_factory=list)


async def owed(unit: ReadUnit, tree: Taxonomy, pin: Pin, ids: list[str]) -> Owed:
    """What a class re-run pinned at `pin` still owes the papers of `ids` (docs/plans/
    a3-lanes.md, P5): its one rule of what is due, which selects a chunk's work (`reclassify`,
    `grade`) and counts its coverage and progress (`jobs.reruns`); its results are written
    under the paper's lock only while still due (`classification.record`, `grading.record`,
    versioned, and `reclassify`'s derivation). `tree` is the live tree, the pin's while its
    fingerprint holds (`_held_back`)."""
    found = Owed()
    current = []
    for paper_id, row in (await classifications_store.newest(unit, ids)).items():
        if row is None or row["taxonomy_revision"] != pin.taxonomy:
            found.classify.append(paper_id)
        elif row["rules"] != pin.rules:
            found.rederive[paper_id] = row
        else:
            current.append(paper_id)
    found.grade = await grading.reached(unit, tree, current)
    graded = {p for p, _ in found.grade}
    found.done = [p for p in current if p not in graded]
    return found


async def reclassify(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    ids: list[str],
    *,
    pin: Pin,
    job: int,
) -> dict[str, list[str]]:
    """A class re-run's classification (pipeline.md, section 10): the papers of `ids` it owes a
    classification (`owed`) classified against the whole tree, each recorded classification
    (`classification.record`, versioned: once per tree) replacing the paper's machine
    memberships and settling it under the job, whose passes the settle queues; and those it
    owes memberships derived again from their newest classification, under the rules now, no
    call (`classification.rederive`), each under the paper's lock only while still owed. A
    failure is the job's, not the paper's: nothing is recorded, and the job's coverage check
    counts it. It leaves alone the papers a started nightly is still to grade or to classify,
    and drops all once what it judges under moved from `pin` (`_held_back`), as `grade` does;
    returns those papers by why."""
    held: dict[str, list[str]] = {"night": [], "pending": [], "stale": []}
    thresholds = config.classification.thresholds
    async with db.read("re-classify: due") as unit:
        tree = await taxonomy_store.load(unit)
        if tree is None:
            return held | {"stale": list(ids)}
        found = await owed(unit, tree, pin, ids)
        todo = [*found.classify, *found.rederive]
        for why, papers in (await _held_back(unit, tree, None, todo, pin, thresholds)).items():
            held[why] += papers
        todo = [p for p in todo if not any(p in papers for papers in held.values())]
        papers = {p.id: p for p in await papers_store.get_many(unit, todo)}
    rules = word.rules(config)
    for paper_id in [p for p in todo if p in found.rederive]:
        async with word.change(
            db, paper_id, cause=Cause.VERDICT, rules=rules, job=job, name="derive memberships"
        ) as changed:
            if why := await _held_back(changed.unit, tree, None, [paper_id], pin, thresholds):
                for reason in why:
                    held[reason].append(paper_id)
                continue
            now = (await owed(changed.unit, tree, pin, [paper_id])).rederive.get(paper_id)
            if now is None or not await papers_store.still_current(changed.unit, papers[paper_id]):
                continue  # derived, or classified again, meanwhile; or its text changed
            await classification.rederive(changed.unit, papers[paper_id], tree, now, thresholds)
            night_progress.record_progress(changed.unit)
    asked = [papers[p] for p in found.classify if p in papers]
    async with classification.classify(asked, tree, run.gateway, thresholds) as answers:
        async for c in answers:
            if c.error is not None:
                log.warning("re-run %s: classifying %s failed: %s", job, c.paper.id, c.error)
                continue
            async with word.change(
                db, c.paper.id, cause=Cause.VERDICT, rules=rules, job=job, name="record class"
            ) as changed:
                if why := await _held_back(changed.unit, tree, None, [c.paper.id], pin, thresholds):
                    for reason in why:
                        held[reason].append(c.paper.id)
                    continue
                recorded = await classification.record(changed.unit, c, versioned=True)
                if recorded:
                    night_progress.record_progress(changed.unit)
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
    pin: Pin | None = None,
    thresholds: Thresholds | None = None,
) -> dict[str, list[str]]:
    """Of a re-run's papers, those it leaves alone now, by why: `stale`, all of them, once what
    it judges under has moved: a topic re-run's `topic`'s live version, or a class re-run's
    live fingerprint (`fingerprint`) no longer its `pin`'s (a Process result under the new
    taxonomy must stand); else, while a started nightly has not ended its grade step
    (`store.work.night_grading`), `night`, those `grading.due` gives the night (for the topic,
    or any topic for a class re-run), and `pending`, those the night has yet to classify, which
    classification may yet give it (`store.classifications.unclassified`). Read under the
    taxonomy's lock, and under the papers' as a result is recorded, each by its key."""
    if not paper_ids:
        return {}
    if topic is not None:
        live = await taxonomy_store.topic(unit, topic.slug)
        if live is not None and live.version != topic.version:
            return {"stale": list(paper_ids)}
    elif pin is not None:
        assert thresholds is not None  # a class re-run's rules read the configured thresholds
        if await live_fingerprint(unit, thresholds) != pin.fingerprint:
            return {"stale": list(paper_ids)}
    if not await queue.night_grading(unit):
        return {}
    tonight, _ = await grading.due(unit, tree, FAILED_RUNS, None, paper_ids)
    night = sorted({d.paper.id for d in tonight if topic is None or d.topic.slug == topic.slug})
    pending = [p for p in await classifications_store.unclassified(unit, paper_ids)
               if p not in night]  # fmt: skip
    return {k: v for k, v in (("night", night), ("pending", pending)) if v}


def fingerprint(tree: Taxonomy, thresholds: Thresholds) -> str:
    """The tree's fingerprint as a class re-run pins it (`Pin`)."""
    return Pin.made(tree, thresholds).fingerprint


async def live_fingerprint(unit: ReadUnit, thresholds: Thresholds) -> str:
    """The live tree's fingerprint (`Pin.fingerprint`), read by key, without loading the tree:
    a class re-run's check under each paper's lock."""
    topics = await taxonomy_store.topics(unit)
    rules = rules_version(topics, thresholds)
    return judging_version(await taxonomy_store.classes_version(unit), topics, rules)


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
    counted on the night's run and the step as that commits (`store.fulltext.night_swept`).
    The passes themselves are the passes lane's queue work, worked by their items
    (`fulltext.worker`); with no archive (`archived`) none is, and they wait.
    Its other counts are on `run`."""
    if job is not None:
        if archive is None:
            return Counter()
        return await fulltext.work(db, config, archive, run=run, job=job, limit=limit)
    assert night is not None  # a step's scope is a night or a re-run
    work = current_work()
    step_id = work.item.id if work is not None and work.item.parent == night else None
    async with db.write("take back text passes", taxonomy="shared") as unit:
        await fulltext_store.take_back(unit, LEASE, run.run_id, night_id=night)
    async with db.read("reconcile text passes") as unit:
        reconciled = await fulltext_store.candidates(unit, RECONCILE_LOOKBACK)
    await word.settle_all(
        db, reconciled, cause=Cause.VERDICT, rules=word.rules(config),
        on_chunk=night_progress.record_progress,
    )  # fmt: skip
    async with db.read("text passes: open") as unit:
        found = await fulltext_store.open_ids(unit)
    for checked, pass_id in enumerate(found, 1):  # each in a unit of its own
        async with db.write("text passes: items") as unit:
            await fulltext_store.submit_open(unit, pass_id, night_id=night)
            if checked % _PASS_PROGRESS_CHUNK == 0 or checked == len(found):
                night_progress.record_progress(unit)
    async with db.write("text passes: retry", taxonomy="shared") as unit:
        await fulltext_store.night_swept(
            unit, night, reconciled=len(reconciled), runs=FAILED_RUNS, step_id=step_id
        )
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


async def write_digests(
    db: DatabaseGate, config: Config, run: ModelRun, today: date, *, night_step: int | None = None
) -> None:
    """The night's digests, those of `today`."""
    async with db.read("digests: taxonomy") as unit:
        tree = await taxonomy_store.load(unit)
    if tree is None:
        return
    await digests.nightly(db, run, tree, today, rules=word.rules(config), night_step=night_step)
