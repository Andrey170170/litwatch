"""Settings, the kitchen behind the gear: the taxonomy and its topics, Quality and the papers
awaiting classification, Calibrate, the misses, runs, and the configuration (read-only, spec
decision 11)."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import yaml
from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ValidationError

from litwatch import classification, grading, seeds
from litwatch.api import schemas as s
from litwatch.api.deps import Db, Rules, budget_lines, protected
from litwatch.core import FAILED_RUNS, Cause, Fit, Paper, Status, Taxonomy, TaxonomyClass, Topic
from litwatch.core.budget import month_start
from litwatch.core.classification import thresholds
from litwatch.core.grading import GRADERS
from litwatch.core.work import SETTLE, SETTLE_KEY
from litwatch.feedback import calibrate, resort, word
from litwatch.gates.database import DatabaseGate, ReadUnit, WriteUnit
from litwatch.jobs import scheduler
from litwatch.jobs.context import model_run
from litwatch.store import digests as digests_store
from litwatch.store import failures, quality
from litwatch.store import fulltext as fulltext_store
from litwatch.store import integrations as integrations_store
from litwatch.store import papers as papers_store
from litwatch.store import settle as settle_store
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import verdicts as verdicts_store
from litwatch.store import work as work_store

router = protected("/api/settings")

SECRET_WORDS = ("key", "token", "password", "secret", "authorization", "credential")


# -- the taxonomy ----------------------------------------------------------------------------------


@router.get("/taxonomy")
async def taxonomy(db: Db) -> Taxonomy | None:
    """The class tree and the followed topics; null before one is imported."""
    async with db.read("taxonomy") as unit:
        return await taxonomy_store.load(unit)


@router.get(
    "/taxonomy.yaml",
    response_class=PlainTextResponse,
    responses={404: {"description": "No taxonomy yet"}},
)
async def taxonomy_yaml(db: Db) -> str:
    """The taxonomy as YAML, in the format `litwatch taxonomy import` reads (Export YAML)."""
    async with db.read("taxonomy yaml") as unit:
        tree = await taxonomy_store.load(unit)
    if tree is None:
        raise HTTPException(status_code=404, detail="no taxonomy yet")
    return seeds.dump_taxonomy(tree)


class Resort(BaseModel):
    """The settling of what taxonomy edits queued once a chunk of it has failed
    `feedback.resort.SHOWN` times in a row: it is tried again, its papers still re-sorting."""

    failures: int
    error: s.Diagnostic
    failed_at: datetime


class TaxonomyStats(BaseModel):
    """What the Taxonomy and Topics pages show beside the tree: papers standing in each class or
    under it, the threshold each class is admitted at (its own, or the configured default for
    its depth), and the current revision of each followed topic; `resorting`, each class a
    taxonomy edit reached whose papers are still to settle again, with how many, and
    `resort_failing`, the settling's failures once it keeps failing, else null."""

    members: dict[str, int]
    thresholds: dict[str, float]
    topic_revisions: dict[str, int]
    resorting: dict[str, int]
    resort_failing: Resort | None


def _thresholds(request: Request, tree: Taxonomy | None) -> dict[str, float]:
    """The threshold each class is admitted at, under the loaded configuration."""
    return thresholds(tree, request.app.state.config.classification.thresholds) if tree else {}


@router.get("/taxonomy/stats")
async def taxonomy_stats(request: Request, db: Db) -> TaxonomyStats:
    async with db.read("taxonomy stats") as unit:
        tree = await taxonomy_store.load(unit)
        members = await quality.class_members(unit, tree) if tree else {}
        revisions = await quality.topic_revisions(unit)
        resorting = await settle_store.resorting(unit)
        settling = await work_store.open_item(unit, SETTLE.kind, SETTLE_KEY)
    # The failures only while papers are queued: a queue drained without the item (the CLI's
    # `taxonomy settle`) leaves nothing failing.
    failing = resort.failing(settling) if resorting else None
    return TaxonomyStats(
        members=members,
        thresholds=_thresholds(request, tree),
        topic_revisions=revisions,
        resorting=resorting,
        resort_failing=None if failing is None else Resort.model_validate(failing),
    )


@router.get("/topics/{slug}/keywords", responses={404: {"description": "No such topic"}})
async def keyword_matches(slug: str, db: Db) -> dict[str, int]:
    """How many papers of the last 90 days each of the topic's keywords matches (the editor)."""
    async with db.read("keyword matches") as unit:
        tree = await taxonomy_store.load(unit)
        topic = tree.topic(slug) if tree else None
        if topic is None:
            raise HTTPException(status_code=404, detail="no such topic")
        return await quality.keyword_matches(unit, topic.keywords)


class Saved(BaseModel):
    """What a topic's Save did: the topic as saved, and how many papers it queued to re-sort
    (DESIGN.md, "The re-run offer": "Saved. Re-sorting N papers")."""

    topic: Topic
    resorting: int


def _invalid(exc: ValidationError) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=exc.errors(include_url=False, include_context=False, include_input=False),
    )


def _topic(body: dict[str, Any]) -> Topic | None:
    """`body` as a topic, or None when it is not one."""
    try:
        return Topic.model_validate(body)
    except ValidationError:
        return None


# What the topic's Save answers besides success, for the API schema.
TOPIC_REFUSED: dict[int | str, dict[str, Any]] = {
    404: {"description": "No such class"},
    409: {"description": "Moving: the topic is not followed, or its new class is followed"},
}


@router.put("/topics/{slug}", responses=TOPIC_REFUSED)
async def save_topic(slug: str, body: dict[str, Any], db: Db) -> Saved:
    """Follow class `slug`, or edit its topic; with `class` naming another class, move the
    topic there: it follows that class instead, keeping its place in the owner's order, and
    `slug` is unfollowed (409 when `slug` is not followed or the other class is). The class
    followed takes the subject as its description. Edits apply forward; a change of depth or
    content, and a move (both classes' papers), queues the papers to settle again, which the
    `settle` item does after Save answers (see feedback.word.save_taxonomy)."""
    to = body.get("class", slug)
    # The tree is read and saved under the taxonomy lock, held exclusively.
    async with db.write("save topic", taxonomy="exclusive") as unit:
        tree = await taxonomy_store.load(unit)
        classes = {cls.slug for cls in tree.classes} if tree else set()
        if tree is None or slug not in classes or to not in classes:
            raise HTTPException(status_code=404, detail="no such class")
        if to != slug and tree.topic(slug) is None:
            # The same move asked for again after a lost reply: it is done already.
            if (moved := tree.topic(to)) is not None and moved == _topic(body | {"class": to}):
                return Saved(topic=moved, resorting=0)
            raise HTTPException(status_code=409, detail="only a followed topic moves")
        if to != slug and tree.topic(to) is not None:
            raise HTTPException(status_code=409, detail="a topic follows that class already")
        try:
            topic = Topic.model_validate(body | {"class": to})
            changed = tree.following(topic) if to == slug else tree.moving(slug, topic)
        except ValidationError as exc:
            raise _invalid(exc) from exc
        _, queued = await word.save_taxonomy(unit, changed)
    return Saved(topic=topic, resorting=queued)


NO_CLASS: dict[int | str, dict[str, Any]] = {404: {"description": "No such class"}}
NOT_A_TAXONOMY: dict[int | str, dict[str, Any]] = {422: {"description": "Not a valid taxonomy"}}


class ClassIn(BaseModel):
    """A class's edit in place (DESIGN.md, "Taxonomy"): its name, its description (a followed
    class's is its topic's subject) and its threshold, null for the configured default."""

    name: str
    description: str
    threshold: float | None = None


class ClassSaved(BaseModel):
    """What a class's Save did: the class as saved, and how many papers it queued to re-sort."""

    taxonomy_class: TaxonomyClass
    resorting: int


@router.put("/classes/{slug}", responses=NO_CLASS)
async def save_class(slug: str, body: ClassIn, db: Db) -> ClassSaved:
    """Edit class `slug`'s name, description and threshold, its place in the tree kept. A
    followed class's topic takes a new description as its subject, a new version of it, 422
    when it is no topic's subject (`Taxonomy.editing`); a rename or a new threshold leaves the
    topic as it was. As a topic's Save: it applies forward, and the papers of the topics at or
    under the class are queued to settle again (`feedback.word.save_taxonomy`)."""
    async with db.write("save class", taxonomy="exclusive") as unit:
        tree = await taxonomy_store.load(unit)
        if tree is None or slug not in {cls.slug for cls in tree.classes}:
            raise HTTPException(status_code=404, detail="no such class")
        try:
            edited = TaxonomyClass.model_validate(
                body.model_dump() | {"slug": slug, "parent": tree.get(slug).parent}
            )
            changed = tree.editing(edited)
        except ValidationError as exc:
            raise _invalid(exc) from exc
        _, queued = await word.save_taxonomy(unit, changed)
    return ClassSaved(taxonomy_class=changed.get(slug), resorting=queued)


class YamlIn(BaseModel):
    """A taxonomy as YAML, in the format Export YAML writes and `litwatch taxonomy import`
    reads."""

    text: str


class Imported(BaseModel):
    """What an import changed, by slug, whether it put the classes or the topics in another
    order, and how many papers it queued to re-sort."""

    classes: int
    topics: int
    revised_classes: list[str]
    retired_classes: list[str]
    revised_topics: list[str]
    unfollowed_topics: list[str]
    classes_reordered: bool
    topics_reordered: bool
    resorting: int


@router.post("/taxonomy/import", responses=NOT_A_TAXONOMY)
async def import_taxonomy(body: YamlIn, db: Db) -> Imported:
    """Import YAML: make the file the taxonomy, as `litwatch taxonomy import` does. A changed
    class or topic gets a new revision and applies forward; a class left out is retired, a topic
    left out unfollowed. It answers once it has committed, the papers it reaches queued to
    settle again by the `settle` item, where the CLI's import settles them itself. 422 with
    every problem when the file is not a valid taxonomy."""
    try:
        tree = seeds.taxonomy_from_text(body.text)
    except ValidationError as exc:
        # As one line, for the toast that says it.
        problems = (
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}".lstrip(": ") for e in exc.errors()
        )
        raise HTTPException(status_code=422, detail="; ".join(problems)) from exc
    except (ValueError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with db.write("import taxonomy", taxonomy="exclusive") as unit:
        saved, queued = await word.save_taxonomy(unit, tree)
    return Imported(
        classes=len(tree.classes),
        topics=len(tree.topics),
        revised_classes=saved.revised_classes,
        retired_classes=saved.retired_classes,
        revised_topics=saved.revised_topics,
        unfollowed_topics=saved.unfollowed_topics,
        classes_reordered=saved.classes_reordered,
        topics_reordered=saved.reordered,
        resorting=queued,
    )


class Order(BaseModel):
    slugs: list[str]


@router.put("/topics-order", status_code=204)
async def order(body: Order, db: Db) -> None:
    """The owner's order, which topic lists and cards follow. The list must name every topic
    once. The papers whose best topic it decides are queued to settle again."""
    try:
        async with db.write("reorder topics", taxonomy="exclusive") as unit:
            await word.reorder(unit, body.slugs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# -- quality ---------------------------------------------------------------------------------------


# The Settings reads below answer with the store's rows as they are: a key a row leaves out
# stays out (`response_model_exclude_unset`) instead of being written null.
@router.get("/quality", response_model_exclude_unset=True)
async def quality_page(request: Request, db: Db) -> s.Quality:
    """At the top, what last night left; below, how well the Focus topics are doing."""
    async with db.read("quality") as unit:
        return s.Quality.model_validate(await _quality(request, unit))


async def _quality(request: Request, c: ReadUnit) -> dict[str, Any]:
    night = await quality.last_night(c)
    since = quality.splits_window(night)
    return {
        "night": {
            "run": night["id"] if night else None,
            "error": night["error"] if night else None,
            "splits": await quality.splits_since(c, since),
            # Classification failed three runs in a row: these wait for the owner.
            "awaiting_classification": await failures.stuck(c, "classification", FAILED_RUNS),
            # Analysis failed three runs in a row; it is not tried again until the owner says.
            "analysis_failed": await failures.stuck(c, "analysis", FAILED_RUNS),
            # A grading failed three runs in a row: ungraded there until the owner grades it.
            "ungraded": await failures.stuck(c, "grading", FAILED_RUNS),
            # A full-text pass failed three runs in a row, or awaits its text over a week.
            "fulltext": await fulltext_store.stuck(c, FAILED_RUNS),
            # A digest whose writer call failed: the next run writes it again.
            "digests": await digests_store.failed(c),
            # Deep cards with process notes: nothing waits, and they count in no status.
            "deep_notes": await integrations_store.deep_notes(c),
        },
        "cost": [
            line.model_dump() for line in await budget_lines(c, request.app.state.config.budget)
        ],
        # Deep cards' month to date at list prices, observed and not budgeted: a lower bound
        # while any attempt's usage is unknown.
        "deep": await integrations_store.usage_since(c, month_start(datetime.now(UTC))),
        "recall": await quality.replay_recall(c),
        "calibration": await calibrate.precision(c),
        "matters_no_topic": await calibrate.matters_no_topic(c),
        "collected": await quality.collected_reactions(c),
        "reactions": await quality.reactions_by_topic(c),
    }


class StepSeen(BaseModel):
    """A stopped step as Needs you showed it: the paper, its revision then, a grading's topic,
    and when it last failed, which names this failure."""

    step: failures.Step
    paper_id: str
    revision: int
    topic: str | None = None
    failed_at: datetime


class PassSeen(BaseModel):
    """A full-text pass as Needs you showed it, and since when it waited, which names this
    failure."""

    id: int
    since: datetime


class CardSeen(BaseModel):
    """A Deep card's process notes as Needs you showed them: the paper, and when its card was
    written, which names the card."""

    paper_id: str
    written_at: datetime


class Acknowledgement(BaseModel):
    """Items of Needs you, each as shown: stopped steps, full-text passes, failed digests (by
    id) and Deep cards with process notes. The owner's Acknowledge names them; the answer names
    those it marked."""

    steps: list[StepSeen] = []
    passes: list[PassSeen] = []
    digests: list[int] = []
    cards: list[CardSeen] = []


@router.post("/acknowledge")
async def acknowledge(body: Acknowledgement, db: Db) -> Acknowledgement:
    """Acknowledge on Needs you: the owner has seen these items, and the failures stop counting
    in the run status (Deep notes count in none). An item is marked only while it still waits on
    the owner as shown (the same failure, not a later one; the same card, not one written
    again); one that recovers and fails again comes back unacknowledged. It moves no paper. A
    failed nightly run is not an item and is never acknowledged. Answers with the items marked,
    for the page to fold those and only those; naming one again (a retry, another tab) answers
    it again and keeps the first mark."""
    steps = [(x.step, x.paper_id, x.topic or "", x.revision, x.failed_at) for x in body.steps]
    passes = [(x.id, x.since) for x in body.passes]
    cards = [(x.paper_id, x.written_at) for x in body.cards]
    async with db.write("acknowledge") as c:
        return Acknowledgement(
            steps=await failures.acknowledge(c, steps, FAILED_RUNS),
            passes=await fulltext_store.acknowledge(c, passes, FAILED_RUNS),
            digests=await digests_store.acknowledge(c, body.digests),
            cards=await integrations_store.acknowledge_notes(c, cards),
        )


# -- misses ----------------------------------------------------------------------------------------


class Grader(BaseModel):
    """One grader's answer in the verdict: its role, and its Fit, or for `area_check` whether
    the judge's Fit holds."""

    role: str
    fit: Fit | None = None
    holds: bool | None = None


class MissTrace(BaseModel):
    """What each stage concluded for the owner's topic when the reported paper went through the
    pipeline (feedback.md, misses), on the paper's current text. `classified`: classification
    has run; then `probability` is the classifier's for the topic's class against the class's
    `threshold`, and `classifier`, `uncertain` and `keyword` say which way in admitted it;
    `below` says the classifier admitted it to a class under the topic's only, not to the
    topic's own class.
    `graded`: a verdict exists; then `fit` is the Fit that stands by the rule of the depth it
    was graded at (core.grading), and `graders` the answers it stands on, in the order the
    topic's current depth asks its graders (the roles a verdict from another depth holds
    after). The page reads where the paper was let go from `fit`, not from the graders."""

    classified: bool
    probability: float | None = None
    threshold: float
    classifier: bool | None = None
    below: bool | None = None
    uncertain: bool | None = None
    keyword: bool | None = None
    graded: bool
    fit: Fit | None = None
    graders: list[Grader] = []


class Miss(BaseModel):
    id: int
    paper_id: str
    title: str
    topic: str
    reported_at: datetime
    trace: MissTrace


@router.get("/misses")
async def misses(request: Request, db: Db) -> list[Miss]:
    """Reported misses, newest first, each with its trace."""
    async with db.read("misses") as unit:
        tree = await taxonomy_store.load(unit)
        reported = await quality.misses(unit, tree)
    at = _thresholds(request, tree)
    found = []
    for r in reported:
        opinions = r["opinions"] or {}
        topic = tree.topic(r["topic"]) if tree else None
        asked = GRADERS[topic.depth] if topic else ()
        roles = [*asked, *(k for k in opinions if k not in asked)]
        sources = set(r["sources"])
        classified = r["classified"]
        found.append(
            Miss(
                id=r["id"],
                paper_id=r["paper_id"],
                title=r["title"],
                topic=r["topic"],
                reported_at=r["reported_at"],
                trace=MissTrace(
                    classified=classified,
                    probability=r["probability"],
                    threshold=at.get(r["topic"], classification.CHOSEN.default),
                    classifier=bool(sources & {"classifier", "below"}) if classified else None,
                    below="below" in sources and "classifier" not in sources
                    if classified
                    else None,
                    uncertain="uncertain" in sources if classified else None,
                    keyword="keyword" in sources if classified else None,
                    graded=r["opinions"] is not None,
                    fit=r["verdict_fit"],
                    graders=[
                        Grader(role=k, fit=opinions[k].get("fit"), holds=opinions[k].get("holds"))
                        for k in roles
                        if k in opinions
                    ],
                ),
            )
        )
    return found


# -- papers classification kept failing on (pipeline.md, section 9) -------------------------------


class Awaiting(BaseModel):
    """What every action on a paper awaiting classification names: the paper revision the
    owner saw on Quality. The action applies only to that text."""

    revision: int


# What `_awaiting` answers besides success, for the API schema.
WAITING = {
    404: {"description": "No such paper"},
    409: {"description": "The paper's text changed, or it no longer waits for the owner"},
}


async def _waiting(
    unit: WriteUnit,
    paper_id: str,
    revision: int,
    step: failures.Step = "classification",
    topic: str = "",
) -> Paper:
    """The paper, if `step` still waits for the owner on it at `revision` (`failures.waiting`);
    409 if its text changed or it no longer waits (a nightly rewrite, another action, its topic
    paused). Read in the unit that acts, under the paper's lock."""
    paper = await papers_store.lock(unit, paper_id)
    if paper is None:
        raise HTTPException(status_code=404, detail="no such paper")
    if paper.revision != revision:
        raise HTTPException(status_code=409, detail="the paper's text changed meanwhile")
    if not await failures.waiting(unit, paper, step, FAILED_RUNS, topic):
        raise HTTPException(status_code=409, detail=f"{step} is not waiting for the owner")
    return paper


@asynccontextmanager
async def _awaiting(
    db: DatabaseGate,
    rules: Rules,
    paper_id: str,
    revision: int,
    step: failures.Step = "classification",
    topic: str = "",
) -> AsyncIterator[tuple[WriteUnit, Paper]]:
    """A change of the paper (`word.change`) that is the action's, if `step` still waits for the
    owner on it (`_waiting`): its unit, which the action writes in, and the paper. Eligibility
    is read after the locks, in the unit that acts, and the paper is settled at its end."""
    async with word.change(
        db, paper_id, cause=Cause.OWNER, rules=rules, name=f"owner on {step}"
    ) as done:
        yield done.unit, await _waiting(done.unit, paper_id, revision, step, topic)


@router.post("/classification/{paper_id:path}/dismiss", status_code=204, responses=WAITING)
async def dismiss(paper_id: str, body: Awaiting, db: Db, rules: Rules) -> None:
    """Litwatch drops the paper from processing; it stays searchable in the archive."""
    async with _awaiting(db, rules, paper_id, body.revision) as (unit, _):
        await papers_store.dismiss(unit, paper_id)


class ClassesIn(Awaiting):
    classes: list[str]  # class slugs, the primary one first unless `primary` names it
    primary: str | None = None


@router.put("/classification/{paper_id:path}", responses=WAITING)
async def classify_by_hand(paper_id: str, body: ClassesIn, db: Db, rules: Rules) -> dict[str, Any]:
    """The owner names the paper's classes, which go on as usual with source `owner`."""
    # The change's shared taxonomy lock holds the tree still until the classification is
    # recorded, and the paper is classified and settled together.
    async with _awaiting(db, rules, paper_id, body.revision) as (unit, paper):
        tree = await taxonomy_store.load(unit)
        if tree is None:
            raise HTTPException(status_code=409, detail="no taxonomy")
        try:
            await classification.by_hand(unit, paper, tree, body.classes, body.primary)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "classes": list(dict.fromkeys(body.classes)),
        "primary": body.primary or body.classes[0],
    }


class CorrectionIn(Awaiting):
    title: str | None = None
    abstract: str | None = None


@router.post("/classification/{paper_id:path}/correction", status_code=204, responses=WAITING)
async def correct(paper_id: str, body: CorrectionIn, db: Db, rules: Rules) -> None:
    """Fix the text classification choked on. It counts as a rewrite: the next run classifies
    the corrected paper."""
    title = (body.title or "").strip() or None
    abstract = (body.abstract or "").strip() or None
    if not (title or abstract):
        raise HTTPException(status_code=422, detail="give a title or an abstract")
    # The new text and the grades without its old Weight, together.
    async with _awaiting(db, rules, paper_id, body.revision) as (unit, _):
        await papers_store.correct(unit, paper_id, title, abstract)


@router.post("/analysis/{paper_id:path}/retry", status_code=204, responses=WAITING)
async def retry_analysis(paper_id: str, body: Awaiting, db: Db, rules: Rules) -> None:
    """Analysis failed three runs in a row on this text: give it three more, from the next run."""
    async with _awaiting(db, rules, paper_id, body.revision, "analysis") as (unit, _):
        await failures.succeeded(unit, paper_id, "analysis")  # forgets the count


class GradedOut(BaseModel):
    """What grading now found: the Fit that stands, or why there is no verdict."""

    graded: bool
    fit: Fit | None = None
    error: s.Diagnostic | None = None


@router.post("/grading/{topic}/{paper_id:path}/now", responses=WAITING)
async def grade_now(
    topic: str, paper_id: str, body: Awaiting, request: Request, db: Db, rules: Rules
) -> GradedOut:
    """A grading failed three runs in a row on this text: grade it now, as a run of its own.
    It counts as the first of three more runs. Until it is recorded the grading stays a pending
    failure, so a request cut short leaves it to the next nightly run; 409 when the paper's text
    changed, it was dismissed or the topic was paused while it was graded. One whose verdict
    another grading (the nightly's) recorded first on the same text answers with its Fit."""
    # The topic is read under the taxonomy lock, shared, in the change that resets the count.
    async with word.change(
        db, paper_id, cause=Cause.OWNER, rules=rules, name="grade now: reset"
    ) as done:
        tree = await taxonomy_store.load(done.unit)
        followed = tree.topic(topic) if tree else None
        if tree is None or followed is None:
            raise HTTPException(status_code=404, detail="no such topic")
        if followed.status != Status.ACTIVE:
            raise HTTPException(status_code=409, detail=f"{topic} is {followed.status}: not graded")
        paper = await _waiting(done.unit, paper_id, body.revision, "grading", topic)
        await failures.reset(done.unit, paper_id, "grading", topic)
    config = request.app.state.config
    due = [grading.Due(paper, followed, tree.get(topic).name)]
    recorded = False
    async with (
        model_run(db, "grading", models=request.app.state.models) as run,
        grading.grade(due, run.gateway, config.grading) as found,
    ):
        async for g in found:
            async with word.change(
                db, paper.id, cause=Cause.VERDICT, rules=rules, name="grade now: record"
            ) as done:
                recorded = await grading.record(done.unit, g)
            if recorded:
                run.add("graded" if g.verdict is not None else "grading_failed")
    if not recorded:  # another grading (the nightly's) recorded first: its verdict stands
        async with db.read("grade now: the verdict that stands") as unit:
            fit = await verdicts_store.standing(unit, paper.id, topic, paper.revision)
        if fit is not None:
            return GradedOut(graded=True, fit=fit)
        raise HTTPException(
            status_code=409, detail="the paper's text changed, or the topic was paused, meanwhile"
        )
    v = g.verdict
    return GradedOut(graded=v is not None, fit=v.fit if v else None, error=g.error)


# What `run_pass_now` answers besides success, for the API schema.
PASS_WAITING = {
    404: {"description": "No such full-text pass"},
    409: {"description": "The pass no longer waits for the owner"},
}


@router.post("/fulltext/{pass_id}/now", status_code=204, responses=PASS_WAITING)
async def run_pass_now(pass_id: int, db: Db, rules: Rules) -> None:
    """A full-text pass (a Deep card's included) failed three runs in a row, or awaits its text
    over a week: run it now. It is first in line for its worker, with three more runs; its text
    is asked for again at urgent priority. 409 when it no longer waits for the owner (it ran,
    the paper's text changed, it was dropped)."""
    await _run_now(pass_id, db, rules, pdf=False)


@router.post("/fulltext/{pass_id}/pdf", status_code=204, responses=PASS_WAITING)
async def use_pdf(pass_id: int, db: Db, rules: Rules) -> None:
    """ "Use the PDF", for a paper whose LaTeX reads badly: run the pass now, as above, reading
    the paper's PDF from then on instead of its LaTeX."""
    await _run_now(pass_id, db, rules, pdf=True)


async def _run_now(pass_id: int, db: DatabaseGate, rules: Rules, *, pdf: bool) -> None:
    async with db.read("run pass now: paper") as unit:
        paper_id = await fulltext_store.paper_of(unit, pass_id)  # a pass never changes paper
    if paper_id is None:
        raise HTTPException(status_code=404, detail="no such full-text pass")
    async with word.change(  # as every write to a paper's passes
        db, paper_id, cause=Cause.OWNER, rules=rules, name="run pass now"
    ) as done:
        if not await fulltext_store.run_now(done.unit, pass_id, FAILED_RUNS, pdf=pdf):
            raise HTTPException(status_code=409, detail="the pass is not waiting for the owner")


# -- calibrate -------------------------------------------------------------------------------------


class DrawIn(BaseModel):
    seed: int | None = None


@router.post("/calibrate")
async def draw(body: DrawIn, db: Db) -> s.Drawn:
    """Draw a session of about twenty papers. The seed is recorded with it."""
    seed = body.seed if body.seed is not None else secrets.randbelow(2**31)
    return s.Drawn(id=await calibrate.draw(db, seed))


@router.get("/calibrate", response_model_exclude_unset=True)
async def sessions(db: Db) -> list[s.SessionRow]:
    async with db.read("calibrate sessions") as unit:
        rows = await calibrate.sessions(unit)
    return [s.SessionRow.model_validate(r) for r in rows]


# What the session endpoints answer besides success, for the API schema.
NO_SESSION = {404: {"description": "No such session"}}
NO_ITEM = {404: {"description": "No such session, or no paper at that position in it"}}


@router.get("/calibrate/{session_id}", responses=NO_SESSION, response_model_exclude_unset=True)
async def session(session_id: int, db: Db) -> s.Session:
    async with db.read("calibrate session") as unit:
        found = await calibrate.session(unit, session_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such session")
    return s.Session.model_validate(found)


@router.post("/calibrate/{session_id}/more", responses=NO_SESSION)
async def more(session_id: int, db: Db) -> s.Added:
    """Continue with the papers waiting for a word: splits, misses and thumbed papers."""
    async with db.read("calibrate more: session") as unit:
        found = await calibrate.session(unit, session_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such session")
    return s.Added(added=await calibrate.more(db, session_id))


@router.put("/calibrate/{session_id}/items/{position}", status_code=204, responses=NO_ITEM)
async def answer(
    session_id: int, position: int, body: calibrate.Answer, db: Db, rules: Rules
) -> None:
    try:
        await calibrate.answer(db, session_id, position, body, rules=rules)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# -- runs and configuration ------------------------------------------------------------------------


@router.get("/runs", response_model_exclude_unset=True)
async def runs(db: Db) -> list[s.NightRun]:
    async with db.read("runs") as unit:
        rows = await quality.runs(unit)
    return [s.NightRun.model_validate(r) for r in rows]


class NextFire(BaseModel):
    kind: str
    cron: str
    next: datetime  # aware, in the schedule's zone


class ScheduleOut(BaseModel):
    """The schedule as the Runs page shows it: whether it is on, the zone the cron times are
    read in, and when each job next fires (or would, if it were on)."""

    enabled: bool
    zone: str
    jobs: list[NextFire]


@router.get("/schedule")
async def schedule(request: Request) -> ScheduleOut:
    cfg = request.app.state.config
    zone = cfg.schedule.zone
    now = datetime.now(zone)
    return ScheduleOut(
        enabled=cfg.schedule.enabled,
        zone=getattr(zone, "key", None) or str(zone),
        jobs=[
            NextFire(kind=job.kind, cron=job.cron, next=scheduler.next_fire(job.cron, now))
            for job in scheduler.jobs(cfg)
        ],
    )


@router.get("/config")
async def config(request: Request) -> dict[str, Any]:
    """The loaded configuration, secrets masked. Read-only: litwatch.toml is the source."""
    return _mask(request.app.state.config.model_dump(mode="json"))


def _mask(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {k: _mask(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask(v, key) for v in value]
    if value and _secret(key):
        return "••••"
    if isinstance(value, str) and (key == "url" or key.endswith("_url")):
        return _mask_url(value)
    return value


def _secret(key: str) -> bool:
    """Whether a setting's key names a credential: one of the secret words in it, unless the
    key names a limit (`max_output_tokens`, `max_*`), which the Configuration page shows."""
    k = key.lower()
    if k.startswith("max_") or k.endswith("_tokens"):
        return False
    return any(w in k for w in SECRET_WORDS)


def _mask_url(url: str) -> str:
    """A URL as far as its host: a webhook's path, query or user part may carry its token."""
    parts = urlsplit(url)
    if not parts.hostname:
        return "••••"
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    rest = parts.username or parts.password or parts.path.strip("/") or parts.query
    return f"{parts.scheme}://{host}" + ("/••••" if rest else "")
