"""The jobs API (docs/plans/jobs.md; DESIGN.md, Jobs): the owner's queue in four groups, with
the Deep cards they asked for read alongside from their passes; the actions on a job; Process,
which fetches a paper and queues the job that processes it now (D1); the re-run offer after a
topic or class edit, which starts a re-run or keeps it under Not run; and Overview's Run replay.
A failed digest's Write again queues its job from the digests' routes."""

from __future__ import annotations

import math
from collections import Counter
from datetime import date
from typing import Annotated, Any

from fastapi import HTTPException, Query, Request

from litwatch.api import schemas as s
from litwatch.api.deps import Db, Rules, protected
from litwatch.config import Config
from litwatch.core import FAILED_RUNS, Cause, Taxonomy, Topic
from litwatch.feedback import misses, word
from litwatch.gates.database import DatabaseGate, ReadUnit, WriteUnit
from litwatch.intake.search import NoAnswerError
from litwatch.jobs import replays, reruns, steps
from litwatch.store import failures, quality
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import settle as settle_store
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import word as word_store

router = protected("/api/jobs")

# The newest done jobs and cards the page lists.
DONE_SHOWN = 20

# Each group's states (`store.jobs`), and the order within it.
_GROUPS: dict[str, tuple[str, ...]] = {
    "not_run": jobs_store.NOT_RUN,
    "running": jobs_store.ACTIVE,
    "failed": ("failed",),
    "done": ("done",),
}
_STATE_ORDER = {"running": 0, "queued": 1, "tonight": 2}

# What each action moves a job from, and to.
MOVES: dict[s.JobAction, tuple[tuple[str, ...], str]] = {
    "run": (jobs_store.NOT_RUN, "queued"),
    "tonight": (jobs_store.NOT_RUN, "tonight"),
    "discard": (jobs_store.NOT_RUN, "discarded"),
    "again": (("failed",), "queued"),
}


# Why Process and Try again refuse a Process job whose paper waits on the owner: it would find
# nothing due and fail at once, and the owner's action on Needs you settles it (DESIGN.md, Jobs).
WAITS = "the paper waits on you on Needs you"
# A paper litwatch no longer processes (`papers.dropped`).
DROPPED = "the paper is dismissed or withdrawn"


def _actions(row: dict[str, Any], tree: Taxonomy | None, live: str | None) -> list[s.JobAction]:
    """The row's actions. A failed class re-run's Try again is the offer afresh (`offer`) once
    the taxonomy moved from its pin (`live`, the tree's fingerprint now), none once its class
    is gone: queued again it would judge under a snapshot gone."""
    if row["source"] == "card":  # Try again only once it waits on the owner, as on Needs you
        return ["again"] if row["stuck"] else []
    if row["of_class"] and row["state"] == "failed":
        if _retired(row, tree):
            return []
        return ["offer"] if row["pin"] != live else ["again"]
    return [
        a
        for a, (sources, _) in MOVES.items()
        if row["state"] in sources and not (a == "again" and row["stuck"])
    ]


def _retired(row: dict[str, Any], tree: Taxonomy | None) -> bool:
    """Whether a class re-run's class is no longer in the tree."""
    return tree is None or row["topic"] not in {c.slug for c in tree.classes}


def _error(row: dict[str, Any], tree: Taxonomy | None) -> str | None:
    """The row's error; a failed class re-run whose class is gone says so too."""
    error = row["error"]
    if not (row["of_class"] and row["state"] == "failed" and _retired(row, tree)):
        return error
    if error in (None, reruns.STALE, reruns.RETIRED):
        return reruns.RETIRED
    return f"{error}; {reruns.RETIRED}"


def _money(value: Any) -> float | None:
    return None if value is None else float(value)


def _job(row: dict[str, Any], tree: Taxonomy | None = None, live: str | None = None) -> s.Job:
    card = row["source"] == "card"
    rerun = row["kind"] == "rerun"
    return s.Job(
        key=f"{row['source']}:{row['id']}",
        kind=row["kind"],
        id=None if card else row["id"],
        pass_id=row["id"] if card else None,
        state=row["state"],
        paper=s.JobPaper(id=row["paper_id"], title=row["title"])
        if row["title"] is not None
        else None,
        topic=s.JobTopic(
            slug=row["topic"],
            name=row["topic_name"] or row["topic"],
            revision=None if row["revision"] is None else int(row["revision"]),
        )
        if rerun
        else s.JobTopic(slug=row["digest_topic"], name=row["topic_name"] or row["digest_topic"])
        if row["digest_topic"] is not None
        else None,
        of=("class" if row["of_class"] else "topic") if rerun else None,
        digest=s.JobDigest(id=row["digest_id"], period=row["period"], day=row["day"])
        if row["digest_topic"] is not None
        else None,
        scopes=row["scopes"] or [],
        since=row["since"],
        until=row["until"],
        papers=row["papers"],
        done=row["done"],
        graded=row["counts"].get("graded", 0) if rerun else None,
        cost=_money(row["cost"]),
        estimate=_money(row["estimate"]),
        ceiling=_money(row["ceiling"]),
        error=_error(row, tree),
        at=row["at"],
        actions=_actions(row, tree, live),
    )


async def _listing(db: DatabaseGate, config: Config) -> s.Jobs:
    async with db.read("jobs") as unit:
        rows = await jobs_store.listing(unit, DONE_SHOWN, FAILED_RUNS)
        tree = await taxonomy_store.load(unit)
    live = None if tree is None else steps.fingerprint(tree, config.classification.thresholds)
    groups: dict[str, list[dict[str, Any]]] = {
        name: [r for r in rows if r["state"] in states] for name, states in _GROUPS.items()
    }
    # Waiting and running in the order they run; the others newest first, as read.
    groups["running"].sort(key=lambda r: (_STATE_ORDER[r["state"]], r["queued_at"], r["id"]))
    groups["not_run"].sort(key=lambda r: (r["queued_at"], r["id"]))
    return s.Jobs(**{name: [_job(r, tree, live) for r in found] for name, found in groups.items()})


@router.get("")
async def jobs(request: Request, db: Db) -> s.Jobs:
    """The jobs and the Deep cards asked for, in the Jobs page's groups."""
    return await _listing(db, request.app.state.config)


PROCESS_REFUSED = {
    404: {"description": "No such paper"},
    409: {
        "description": "The paper is in the collection already, dismissed or withdrawn, or "
        "waits on the owner, or no taxonomy"
    },
    503: {"description": "arXiv did not answer in time; nothing was stored"},
}


@router.post("/process", status_code=202, responses=PROCESS_REFUSED)
async def process(body: s.ProcessIn, request: Request, db: Db, rules: Rules) -> s.ProcessJob | None:
    """Process a paper outside the collection now (D1): fetch it from arXiv when litwatch lacks
    it, with no transaction open, then store it and queue its Process job in one. Asked again,
    it answers with the job already queued or running, changing nothing (its paper classified
    meanwhile included), and puts a failed one back in the queue, unless a step of the paper
    waits on the owner (409: it would find nothing due, and the owner's action on Needs you
    settles the job). Without a taxonomy there is nothing to sort the paper into: 409, nothing
    kept. With the schedule off no worker runs jobs: the paper is fetched only, for the next run,
    and the answer is null."""
    try:
        paper_id, fetched = await misses.resolve(db, body.paper_id)
    except misses.NotFoundError as exc:
        raise HTTPException(status_code=404, detail="no such paper") from exc
    except NoAnswerError as exc:
        raise HTTPException(status_code=503, detail=misses.SILENT) from exc
    # The owner's change of the paper, in a unit opened here and settled by hand, since a job
    # already under way is only answered, before any change: the owner's settle would ask a
    # running one again (`settle_process`), and it would run once more for nothing. Under the
    # paper's locks, so a Process in flight (a double click) has either committed its job or
    # not started.
    async with db.write("process paper", taxonomy="shared", papers=[paper_id]) as unit:
        found = await jobs_store.process_of(unit, paper_id, lock=True)
        if (
            found is not None
            and found["state"] in jobs_store.ACTIVE
            and not await papers_store.dropped(unit, paper_id)
        ):
            return s.ProcessJob(id=found["id"], state=found["state"], error=found["error"])
        if await taxonomy_store.load(unit) is None:  # nothing to sort the paper into
            raise HTTPException(status_code=409, detail="no taxonomy yet")
        await misses.keep(unit, paper_id, fetched, rules)
        if await word_store.in_collection(unit, paper_id):
            raise HTTPException(status_code=409, detail="already in the collection")
        if await papers_store.dropped(unit, paper_id):
            raise HTTPException(status_code=409, detail=DROPPED)
        if await failures.waits_on_owner(unit, [paper_id], FAILED_RUNS):
            raise HTTPException(status_code=409, detail=WAITS)
        job = None
        if request.app.state.config.schedule.enabled:
            job = await jobs_store.process(unit, paper_id)
        await word.settle_many(unit, [paper_id], cause=Cause.OWNER, rules=rules)
    if job is None:
        return None
    return s.ProcessJob(id=job["id"], state=job["state"], error=job["error"])


JOB_REFUSED = {
    404: {"description": "No such job"},
    409: {"description": "The job's state does not allow it, or its paper waits on the owner"},
}


# -- the re-run offer ---------------------------------------------------------------------------

RERUN_REFUSED = {
    404: {"description": "No such topic, or class"},
    409: {
        "description": "The topic is not active, its papers (a class's) are still re-sorting, "
        "the scopes name no paper, the same re-run stands otherwise than asked, or no worker "
        "runs"
    },
}


# Why a re-run is refused while its papers re-sort: its scopes read their old standing.
RESORTING = "the papers are still re-sorting after the edit: try again once they are done"
# Where a re-run found again stands, as a refusal names it.
WHERE = {"offered": "under Not run", "tonight": "on tonight's run"}


def _dates(
    scopes: list[s.RerunScope], since: date | None, until: date | None
) -> reruns.Range | None:
    if "range" in scopes and not (since and until and since <= until < date.max):
        raise HTTPException(status_code=422, detail="a date range needs its first and last day")
    return reruns.Range(since, until) if since and until and until < date.max else None


async def _offered(
    c: ReadUnit,
    config: Config,
    slug: str,
    scopes: list[s.RerunScope],
    since: date | None,
    until: date | None,
) -> tuple[Topic, s.RerunOffer, list[str]]:
    """The offer for the topic, and the papers of the chosen scopes, in id order."""
    tree = await taxonomy_store.load(c)
    topic = tree.topic(slug) if tree else None
    if tree is None or topic is None:
        raise HTTPException(status_code=404, detail="no such topic")
    if reruns.active_topic(tree, slug) is None:
        raise HTTPException(status_code=409, detail=f"the topic is {topic.status.value}")
    dates = _dates(scopes, since, until)
    found = {
        scope: await reruns.scope_papers(c, config, tree, topic, scope, dates)
        for scope in reruns.SCOPES
    }
    per_paper, missing = await reruns.per_paper(c, config, topic)
    offer, chosen = await _offer_of(
        c, config, tree, slug, scopes, found, per_paper, missing, reruns.roles(topic)
    )
    offer.topic.revision = (await quality.topic_revisions(c)).get(slug)
    return topic, offer, chosen


async def _class_offered(
    c: ReadUnit,
    config: Config,
    slug: str,
    scopes: list[s.RerunScope],
    since: date | None,
    until: date | None,
) -> tuple[Taxonomy, s.RerunOffer, list[str]]:
    """A class re-run's offer, and the papers of the chosen scopes, in id order."""
    tree = await taxonomy_store.load(c)
    if tree is None or slug not in {cls.slug for cls in tree.classes}:
        raise HTTPException(status_code=404, detail="no such class")
    dates = _dates(scopes, since, until)
    found = {
        scope: await reruns.class_scope_papers(c, config, tree, slug, scope, dates)
        for scope in reruns.SCOPES
    }
    per_paper, missing = await reruns.class_per_paper(c, config)
    offer, chosen = await _offer_of(
        c, config, tree, slug, scopes, found, per_paper, missing, reruns.class_roles(tree)
    )
    offer.of = "class"
    offer.topic.revision = await taxonomy_store.class_revision(c, slug)
    return tree, offer, chosen


async def _offer_of(
    c: ReadUnit,
    config: Config,
    tree: Taxonomy,
    slug: str,
    scopes: list[s.RerunScope],
    found: dict[s.RerunScope, list[str]],
    per_paper: float | None,
    missing: list[str],
    roles: tuple[str, ...],
) -> tuple[s.RerunOffer, list[str]]:
    """The offer's rows from each scope's papers, and the chosen scopes' papers."""
    chosen = sorted({p for scope in scopes for p in found[scope]})
    # Read in the scopes' snapshot: a class of the subtree a queued paper names.
    resorting = not set(tree.subtree(slug)).isdisjoint(await settle_store.resorting(c))

    def cost(n: int) -> float | None:
        return None if per_paper is None else n * per_paper

    offer = s.RerunOffer(
        topic=s.JobTopic(slug=slug, name=tree.get(slug).name),
        rows=[
            s.RerunScopeRow(scope=scope, papers=len(ids), estimate=cost(len(ids)))
            for scope, ids in found.items()
        ],
        papers=len(chosen),
        estimate=cost(len(chosen)),
        missing=missing,
        unpriced=await reruns.unpriced(c, config, roles),
        ceiling=reruns.CEILING,
        resorting=resorting,
    )
    return offer, chosen


@router.get("/reruns/offer", responses=RERUN_REFUSED)
async def rerun_offer(
    request: Request,
    db: Db,
    topic: str | None = None,
    taxonomy_class: Annotated[str | None, Query(alias="class")] = None,
    scopes: Annotated[list[s.RerunScope], Query()] = [],  # noqa: B006 (FastAPI copies it)
    since: date | None = None,
    until: date | None = None,
) -> s.RerunOffer:
    """The re-run offer after an edit of the topic, or of the class (`class`, one of the two):
    each scope with its papers and estimate, and the chosen `scopes` together (a date range
    from `since` to `until`, both included)."""
    config = request.app.state.config
    async with db.read("re-run offer") as unit:
        if taxonomy_class is not None and topic is None:
            _, offer, _ = await _class_offered(unit, config, taxonomy_class, scopes, since, until)
        elif topic is not None and taxonomy_class is None:
            _, offer, _ = await _offered(unit, config, topic, scopes, since, until)
        else:
            raise HTTPException(status_code=422, detail="name a topic or a class, one of the two")
    return offer


@router.post("/reruns", status_code=201, responses=RERUN_REFUSED)
async def rerun(body: s.RerunIn, request: Request, db: Db) -> s.Jobs:
    """Run the offer's re-run now (`run`), or keep it under Not run (Not now). Its papers are
    those of its scopes as they stand now. A topic re-run grades them under the topic's version
    now (D3), and fails should the topic be edited before its grading is done; a class re-run
    (`class`) judges them under the taxonomy now (`steps.Pin`) until it owes them nothing
    (`steps.owed`: classified under the tree, memberships under the rules, every topic they
    reach graded under its version), and fails should the taxonomy move before it is done. The
    same re-run not ended yet is not made again: Run goes on with one not run, under the new
    ceiling; else the one found answers only as asked, under its ceiling, queued or running for
    Run, not run for Not now (409 otherwise, saying where it is). Run needs the schedule on,
    whose worker runs jobs; neither runs while the papers of the topic's or class's subtree
    re-sort after an edit (409, `RESORTING`), as its scopes would read their old standing.
    Answers with the Jobs page's groups."""
    config = request.app.state.config
    if body.run and not config.schedule.enabled:
        raise HTTPException(status_code=409, detail="the schedule is off: no worker runs jobs")
    scope: dict[str, Any]
    async with db.read("re-run: offer") as unit:
        if body.taxonomy_class is not None:
            tree, offer, chosen = await _class_offered(
                unit, config, body.taxonomy_class, body.scopes, body.since, body.until
            )
            pin = steps.Pin.made(tree, config.classification.thresholds)
            scope = {
                "class": body.taxonomy_class,
                "revision": offer.topic.revision,
                # What it judges under (`steps.Pin`), which Try again checks.
                "taxonomy": pin.taxonomy,
                "rules": pin.rules,
                "pin": pin.fingerprint,
                # Its weekly digests wait for it (`store.jobs.rerunning`).
                "topics": [t.slug for t in tree.under(body.taxonomy_class)],
            }
        else:
            assert body.topic is not None  # one of the two (`RerunIn`)
            topic, offer, chosen = await _offered(
                unit, config, body.topic, body.scopes, body.since, body.until
            )
            scope = {
                "topic": topic.slug,
                "revision": offer.topic.revision,
                "version": topic.version,
            }
    if offer.resorting:
        raise HTTPException(status_code=409, detail=RESORTING)
    if not chosen:
        raise HTTPException(status_code=409, detail="the scopes name no paper")
    scope |= {
        "scopes": [k for k in reruns.SCOPES if k in body.scopes],  # one order, so one identity
        "since": body.since.isoformat() if body.since else None,
        "until": body.until.isoformat() if body.until else None,
        "papers": chosen,
    }
    state = "queued" if body.run else "offered"
    async with db.write("re-run", locks=[("rerun", offer.topic.slug)]) as c:
        # Asked again after a lost reply, the same re-run is found, not made twice; Run puts
        # one under Not run in the queue, under the ceiling given, as Run now on Jobs does.
        # Else the one found is adopted only when it already is what was asked, so the answer's
        # toast holds.
        found = await jobs_store.open_rerun(c, scope)
        if found is None:
            await jobs_store.create(
                c, "rerun", scope, len(chosen), state, ceiling=body.ceiling, estimate=offer.estimate
            )
        elif body.run and found["state"] in jobs_store.NOT_RUN:
            await _above_spent(c, found, body.ceiling)
            await jobs_store.move(c, found["id"], jobs_store.NOT_RUN, "queued", body.ceiling)
        else:
            kept = float(found["ceiling"])
            asked = ("queued", "running") if body.run else jobs_store.NOT_RUN
            # the column keeps a float to 15 digits
            if found["state"] not in asked or not math.isclose(kept, body.ceiling):
                where = WHERE.get(found["state"], found["state"])
                raise HTTPException(
                    status_code=409,
                    detail=f"the same re-run is {where} already, its ceiling ${kept:.2f}",
                )
    return await _listing(db, config)


# -- Overview's Run replay -----------------------------------------------------------------------

REPLAY_REFUSED = {
    409: {"description": "No taxonomy, no labelled paper in the database, or no worker runs"}
}


def _replay_offer(o: replays.Offer) -> s.ReplayOffer:
    if o.running is not None:
        return s.ReplayOffer(running=s.JobRef.model_validate(o.running), ceiling=replays.CEILING)
    assert o.replay is not None
    return s.ReplayOffer(
        continues=o.job["id"] if o.job else None,
        spent=o.spent,
        labels=dict(Counter(x.cohort for x in o.replay.labels)),
        papers=len(o.replay.to_classify),
        pairs=len(o.replay.to_grade),
        left_out=len(o.replay.left_out),
        estimate=o.estimate,
        unpriced=o.unpriced,
        ceiling=replays.CEILING,
    )


async def _offer(c: WriteUnit, config: Config) -> replays.Offer:
    try:
        return await replays.offer(c, config)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/replays/offer", responses=REPLAY_REFUSED)
async def replay_offer(request: Request, db: Db) -> s.ReplayOffer:
    """What Overview's Run replay would do: answer with the replay already running, go on with
    one its ceiling stopped, or start a new one of every cohort's labels, with what it would
    cost."""
    # Read under the replay lock, as Run replay acts on what it reads.
    async with db.write("replay offer", taxonomy="shared", locks=["replay"]) as unit:
        o = await _offer(unit, request.app.state.config)
    return _replay_offer(o)


@router.post("/replays", status_code=201, responses=REPLAY_REFUSED)
async def run_replay(body: s.ReplayIn, request: Request, db: Db) -> s.Jobs:
    """Run replay under the ceiling given: a dry run that writes the evaluation tables only.
    Asked again while a replay is queued or running, it answers with it, changing nothing; a
    replay its ceiling stopped goes on, under a ceiling above what it spent; else a new replay
    freezes every cohort's labels now and is queued (one not run that no longer resumes under
    the configuration now is discarded). Needs the schedule on, whose worker runs jobs. Answers
    with the Jobs page's groups."""
    config = request.app.state.config
    if not config.schedule.enabled:
        raise HTTPException(status_code=409, detail="the schedule is off: no worker runs jobs")
    async with db.write("run replay", taxonomy="shared", locks=["replay"]) as c:
        o = await _offer(c, config)
        if o.running is None:
            if o.job is not None and body.ceiling <= o.spent:
                raise HTTPException(
                    status_code=409,
                    detail=f"the ceiling must be above what it spent, ${o.spent:.2f}",
                )
            assert o.replay is not None
            if not o.replay.papers:
                raise HTTPException(status_code=409, detail="no labelled paper in the database")
            await replays.make(c, config, o, body.ceiling)
    return await _listing(db, config)


async def _above_spent(c: ReadUnit, job: dict[str, Any], ceiling: float | None) -> None:
    """A stopped re-run goes on only under a ceiling above what it spent."""
    if job["state"] != "stopped":
        return
    spent = await jobs_store.spent(c, job["id"])
    if (ceiling or float(job["ceiling"])) <= spent:
        raise HTTPException(
            status_code=409, detail=f"the ceiling must be above what it spent, ${spent:.2f}"
        )


@router.post("/{job_id}/{action}", responses=JOB_REFUSED)
async def act(
    job_id: int, action: s.JobMove, request: Request, db: Db, body: s.JobRun | None = None
) -> s.Jobs:
    """Run now, With tonight's run or Discard a job not run; Try again (`again`) a failed one,
    a Process job only while no step of its paper waits on the owner, checked under the paper's
    settle lock, a class re-run only while its class is in the tree and the taxonomy is what it
    judged under (else 409: its Try again is the offer afresh, `offer` on its row). Run now and
    With tonight's run take a re-run's or a replay's new ceiling, which a job its ceiling
    stopped needs above what it spent; a job other than Process runs only with the schedule on,
    as in `rerun`, and a replay only while no other is under way. A discarded re-run lets go of
    its text passes. Answers with the page's groups as they stand after it."""
    sources, to = MOVES[action]
    ceiling = body.ceiling if body else None
    config = request.app.state.config
    schedule_on = config.schedule.enabled
    # Read first for the locks its unit names: a job's kind and papers never change.
    async with db.read(f"job {action}: kind") as unit:
        job = await jobs_store.get(unit, job_id)
    again = job is not None and action == "again" and job["kind"] == "process"
    papers = job["scope"]["papers"] if again else []
    # One replay under way at a time: the replay lock before the row, as Run replay.
    replaying = job is not None and job["kind"] == "replay" and to in ("queued", "tonight")
    locks = ["replay"] if replaying else []
    if to == "tonight":  # as a nightly releases the jobs there (`store.jobs.release`)
        locks.append("tonight")
    async with db.write(f"job {action}", taxonomy="shared", papers=papers, locks=locks) as unit:
        if again and await failures.waits_on_owner(unit, papers, FAILED_RUNS):
            raise HTTPException(status_code=409, detail=WAITS)
        if replaying:
            found = await jobs_store.open_replay(unit)
            if found is not None and found["id"] != job_id:
                raise HTTPException(status_code=409, detail="another replay is under way")
        # The job's row after its paper's settle lock, the order a settle takes them in.
        job = await jobs_store.get(unit, job_id, lock=True)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        if job["state"] not in sources:
            raise HTTPException(status_code=409, detail=f"the job is {job['state']} now")
        if action == "again" and "class" in job["scope"]:
            tree = await taxonomy_store.load(unit)
            why = reruns.gone(job | {"done": 0}, tree, config.classification.thresholds)
            if why is not None:  # it would fail at once: its Try again is the offer afresh
                raise HTTPException(status_code=409, detail=why)
        if job["kind"] != "process" and to in ("queued", "tonight") and not schedule_on:
            raise HTTPException(status_code=409, detail="the schedule is off: no worker runs jobs")
        if to in ("queued", "tonight"):
            await _above_spent(unit, job, ceiling)
        held = ceiling if job["ceiling"] is not None else None  # a re-run's or a replay's
        await jobs_store.move(unit, job_id, sources, to, held)
        if to == "discarded":
            await fulltext_store.release_job(unit, job_id)
    return await _listing(db, config)
