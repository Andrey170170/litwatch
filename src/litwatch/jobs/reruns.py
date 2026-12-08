"""Re-runs (pipeline.md, section 10; docs/plans/jobs.md, P2 and D3): after an edit, the owner
may judge a scope of papers again.

A topic re-run, after a topic edit, records a new verdict per paper under the topic's current
version, each settling its paper. A class re-run, after a class edit (docs/plans/a3-lanes.md,
P5), judges its papers under the taxonomy as it was made (`steps.Pin`) until it owes them
nothing (`steps.owed`): each classified under the tree's version (again, against the whole
tree, when its newest classification is not; its memberships derived again, no call, when only
the rules they come from moved), and graded for every active topic its memberships lead to
with no verdict under the topic's current version. Either then works the Brief and Weight
re-checks its verdicts queued, all through its own gateway under its one ceiling; its Deep
passes go to the Deep worker as background work.

The offer: each scope's papers, counted, and the estimate (calls by role times the mean cost of
the role's model over its last 200 calls billed at normal prices: a topic re-run's grading, a
class re-run's classification, the gradings it brings paid under its ceiling but not
estimated); the routes a ceiling cannot bound, whose calls a re-run does not send."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from litwatch import fulltext
from litwatch.archive import ArchiveClient
from litwatch.config import Config, RoleConfig
from litwatch.core import Depth, Status, Taxonomy, Topic
from litwatch.core.classification import Thresholds
from litwatch.core.grading import GRADERS
from litwatch.gates.database import DatabaseGate, ReadUnit
from litwatch.jobs import steps
from litwatch.jobs.context import ModelRun
from litwatch.llm.ceiling import Bound, Ceiling, listed_bound, route
from litwatch.llm.types import DEFAULT_MAX_TOKENS
from litwatch.store import calls, quality
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import verdicts as verdicts_store
from litwatch.store import work as work_store

type Scope = Literal["labels", "members", "keywords", "range"]
SCOPES: tuple[Scope, ...] = ("labels", "members", "keywords", "range")
CEILING = 5.0  # the offer's ceiling, until the owner changes it (DESIGN.md, the re-run offer)
WAKE = timedelta(seconds=30)  # a re-run whose passes all await their text looks again after

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Range:
    """A date range, both days included, in the schedule's zone."""

    since: date
    until: date


async def scope_papers(
    conn: ReadUnit,
    config: Config,
    tree: Taxonomy,
    topic: Topic,
    scope: Scope,
    dates: Range | None,
) -> list[str]:
    """The papers one scope names, not dismissed: those labelled for the topic or reported
    missed there; its members, as its page shows them; those its keywords match over the
    editor's 90 days; those published in the date range (none without one)."""
    return await _scope(conn, config, tree, topic.slug, [topic.slug], topic, scope, dates)


async def class_scope_papers(
    conn: ReadUnit,
    config: Config,
    tree: Taxonomy,
    slug: str,
    scope: Scope,
    dates: Range | None,
) -> list[str]:
    """The papers one scope of a class re-run names, not dismissed: those labelled for a topic
    at or under the class or reported missed there; the class's members, as a topic's page on
    it would show them; those the keywords of the topic following the class match over the
    editor's 90 days (none when it is not followed); those published in the date range."""
    under = [t.slug for t in tree.under(slug)]
    return await _scope(conn, config, tree, slug, under, tree.topic(slug), scope, dates)


async def _scope(
    conn: ReadUnit,
    config: Config,
    tree: Taxonomy,
    slug: str,
    labelled: list[str],
    topic: Topic | None,
    scope: Scope,
    dates: Range | None,
) -> list[str]:
    match scope:
        case "labels":
            return await jobs_store.labelled(conn, labelled)
        case "members":
            return await jobs_store.members(conn, tree.subtree(slug))
        case "keywords":
            keywords = list(topic.keywords) if topic else []
            return await quality.keyword_papers(conn, keywords) if keywords else []
        case "range":
            if dates is None:
                return []
            zone = config.schedule.zone
            since = datetime.combine(dates.since, time(), zone)
            until = datetime.combine(dates.until + timedelta(days=1), time(), zone)
            return await jobs_store.published_between(conn, since, until)


async def per_paper(conn: ReadUnit, config: Config, topic: Topic) -> tuple[float | None, list[str]]:
    """What grading one paper for the topic costs, by its graders' mean costs (an Area's `check`
    by the share of its verdicts that escalated), and the roles with no calls to estimate by:
    with any, no estimate."""
    total, missing = 0.0, []
    share = 1.0
    if topic.depth == Depth.AREA:
        share = await verdicts_store.escalated_share(conn, topic.slug)
    for role in GRADERS[topic.depth]:
        served = config.models.role(role)
        mean = await calls.mean_cost(conn, role, served.provider, served.model, served.effort)
        if mean is None:
            missing.append(role)
            continue
        total += mean * (share if topic.depth == Depth.AREA and role == "check" else 1.0)
    return (None if missing else total), missing


async def class_per_paper(conn: ReadUnit, config: Config) -> tuple[float | None, list[str]]:
    """What classifying one paper again costs, by the `classify` role's mean cost, and the roles
    with no calls to estimate by. The gradings a class re-run brings are not estimated."""
    served = config.models.role("classify")
    mean = await calls.mean_cost(conn, "classify", served.provider, served.model, served.effort)
    return (None, ["classify"]) if mean is None else (mean, [])


def _per_million(price: float) -> float:
    """A price per token as OpenRouter's per-million price, rounded up, so the bound sent never
    excludes the price it was read from."""
    return math.ceil(price * 1e6 * 1e6) / 1e6


async def bound(conn: ReadUnit, role: RoleConfig) -> Bound | None:
    """An OpenRouter route's price bound from what its model's last 200 calls were charged
    (`store.calls.charged_prices`), sent as `provider.max_price`: a chat route with its output
    cap where the role sets none (`DEFAULT_MAX_TOKENS`, as Anthropic's); a Decisions route
    bills its input only (models.md), so its output price is held at zero. None without
    history."""
    price_in, price_out = await calls.charged_prices(conn, role.provider, role.model)
    if price_in is None:
        return None
    if role.decisions:
        return Bound(price_in, 0.0, None, {"prompt": _per_million(price_in), "completion": 0})
    if price_out is None:
        return None
    sent = {"prompt": _per_million(price_in), "completion": _per_million(price_out)}
    return Bound(sent["prompt"] / 1e6, sent["completion"] / 1e6, DEFAULT_MAX_TOKENS, sent)


def roles(topic: Topic) -> tuple[str, ...]:
    """The roles a re-run of the topic calls: its graders, and `brief` for its passes."""
    return (*GRADERS[topic.depth], "brief")


def class_roles(tree: Taxonomy) -> tuple[str, ...]:
    """The roles a class re-run calls: `classify`, the graders of every active topic (its papers
    may lead to any), and `brief` for its passes."""
    graders = [r for t in tree.topics if t.status == Status.ACTIVE for r in GRADERS[t.depth]]
    return ("classify", *dict.fromkeys(graders), "brief")


def job_roles(job: dict[str, Any], tree: Taxonomy) -> tuple[str, ...]:
    """The roles the re-run `job` calls, whose routes its ceiling bounds."""
    if "class" in job["scope"]:
        return class_roles(tree)
    topic = tree.topic(job["scope"]["topic"])
    assert topic is not None  # the worker ends a re-run whose topic is gone (`gone`)
    return roles(topic)


async def bounds(conn: ReadUnit, config: Config, names: Iterable[str]) -> dict[str, Bound | None]:
    """The OpenRouter routes' bounds, for every model of the lists of a job's roles (`names`):
    a re-run's (`roles`), a replay's."""
    found: dict[str, Bound | None] = {}
    for name in names:
        for model in config.models.role(name).models:
            if model.provider == "openrouter" and route(model) not in found:
                found[route(model)] = await bound(conn, model)
    return found


async def unpriced(conn: ReadUnit, config: Config, names: Iterable[str]) -> list[str]:
    """The models of the lists of a job's roles (`names`) that have no price bound, as `role:
    model`: a job under a ceiling does not send their calls."""
    names = tuple(names)
    found = await bounds(conn, config, names)
    out = []
    for name in names:
        for model in config.models.role(name).models:
            if model.provider == "openrouter":
                missing = found.get(route(model)) is None
            else:
                missing = listed_bound(model, 0) is None
            if missing:
                out.append(f"{name}: {model.model}")
    return out


async def ceiling(
    conn: ReadUnit, config: Config, job: dict[str, Any], names: Iterable[str]
) -> Ceiling:
    """The job's ceiling as its run opens: what is left of it after what its runs spent, over
    the routes of its roles (`names`)."""
    left = float(job["ceiling"]) - await jobs_store.spent(conn, job["id"])
    return Ceiling(max(left, 0.0), await bounds(conn, config, names))


@dataclass
class Chunk:
    """How one chunk of a re-run ended: `more` to do, `waiting` (its passes for their text, or
    the papers it left to a night for that night's grading), `stopped` by its ceiling
    (`where`), `done` (`failed`: why, when some of its papers failed), or `gone` (no longer
    running)."""

    outcome: Literal["more", "waiting", "stopped", "done", "gone"]
    where: str | None = None
    failed: str | None = None


# Why a class re-run can no longer run: what it judges under moved, or its class is gone.
STALE = "the taxonomy was edited since; re-run it from there"
RETIRED = "the class is no longer in the tree"


def edited_since(job: dict[str, Any], tree: Taxonomy, thresholds: Thresholds) -> bool:
    """Whether what the re-run judges under was edited since it was made, its judging not done
    (papers past its cursor, or kept, `deferred`: left to a night, or made stale by the edit):
    its results would be under two versions. A topic re-run's topic; a class re-run's
    fingerprint (`stale`). The editor offers a re-run of the new one."""
    scope = job["scope"]
    left = _judging(job)
    if "class" in scope:
        return left and stale(scope, tree, thresholds)
    topic = tree.topic(scope["topic"])
    made = scope.get("version")
    return left and made is not None and topic is not None and made != topic.version


def _judging(job: dict[str, Any]) -> bool:
    """Whether the re-run's judging remains: papers past its cursor, or kept (`deferred`; a
    class re-run's as `still_owed` leaves them)."""
    return job["done"] < len(job["scope"]["papers"]) or bool(job.get("deferred"))


async def still_owed(db: DatabaseGate, job: dict[str, Any], tree: Taxonomy) -> dict[str, Any]:
    """The class re-run with only the kept papers (`deferred`) it still owes under its pin
    (`steps.owed`): one the night has judged since is no longer its judging, so its class
    retired or the tree edited after leaves it to work its text passes under its ceiling
    (`gone`), as one it judged itself would. Read before those checks; a topic re-run, or one
    with none kept, is as it was."""
    deferred = list(job.get("deferred") or [])
    if "class" not in job["scope"] or not deferred:
        return job
    async with db.read("re-run: kept papers") as unit:
        owed = await steps.owed(unit, tree, steps.Pin.of(job["scope"]), deferred)
    due = {*owed.classify, *owed.rederive, *(p for p, _ in owed.grade)}
    return job | {"deferred": [p for p in deferred if p in due]}


def stale(scope: dict[str, Any], tree: Taxonomy, thresholds: Thresholds) -> bool:
    """Whether a class re-run's pin (`steps.Pin`: the tree, every topic's version and status,
    the membership rules) is no longer the tree's, whatever it has left: Try again would judge
    under a snapshot gone, so Jobs offers it afresh."""
    return steps.Pin.of(scope).fingerprint != steps.fingerprint(tree, thresholds)


def gone(job: dict[str, Any], tree: Taxonomy | None, thresholds: Thresholds) -> str | None:
    """Why the re-run can no longer run, or None: its topic is no longer followed and active,
    its class no longer in the tree while its judging remains (one judged works the text passes
    it queued, under its ceiling), or what it judges under was edited (`edited_since`)."""
    scope = job["scope"]
    if "class" in scope:
        if tree is None:
            return RETIRED
        if scope["class"] not in {c.slug for c in tree.classes} and _judging(job):
            return RETIRED
        if edited_since(job, tree, thresholds):
            return STALE
        return None
    if tree is None or active_topic(tree, scope["topic"]) is None:
        return "the topic is no longer followed and active"
    if edited_since(job, tree, thresholds):
        return "the topic was edited since; re-run it from there"
    return None


def active_topic(tree: Taxonomy | None, slug: str) -> Topic | None:
    topic = tree.topic(slug) if tree else None
    return topic if topic and topic.status == Status.ACTIVE else None


async def work(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    job: dict[str, Any],
    tree: Taxonomy,
    archive: ArchiveClient | None,
    size: int,
) -> Chunk:
    """The re-run's next chunk: judge the next `size` papers of its scope (`_judge`: a topic
    re-run grades those with no verdict under the topic's current version, D3; a class re-run
    does what it owes them, `steps.owed`), each recorded result settling its paper; once its
    scope is judged, work the text
    passes it queued. Calls go through the run's gateway, under the job's ceiling.

    The papers a started nightly is still to grade or to classify (`steps.grade`: `night`,
    `pending`) are left alone and kept (`deferred`) while the cursor moves on, so the rest of
    the scope goes on beside the night, its failures failing for Try again. Once the night's
    grade step has ended (`store.work.night_grading`), the next chunk takes them again: one the
    night judged as the re-run would is done, and the others are judged, one that fails failing
    for Try again. The passes wait for them."""
    counts: Counter[str] = Counter()
    papers = job["scope"]["papers"]
    deferred: list[str] = list(job.get("deferred") or [])
    resuming = bool(deferred) and not await _night_grading(db)
    if resuming or job["done"] < len(papers):
        ids = deferred[:size] if resuming else papers[job["done"] : job["done"] + size]
        before = run.tally()
        judged = await _judge(db, config, run, job, tree, ids)
        ladder = judged["ladder"]
        counts.update(run.tally() - before)
        reached = run.gateway.ceiling is not None and run.gateway.ceiling.reached
        held = list(dict.fromkeys([*judged["night"], *judged["pending"]]))
        kept = deferred if reached or not resuming else deferred[size:]
        deferred_after = list(dict.fromkeys([*kept, *held]))
        # The coverage check and the cursor it moves, in one unit under the chunk's papers'
        # locks: a revision intake commits meanwhile is either seen here (its paper unjudged on
        # its current text) or settles after the cursor moved.
        async with db.write("re-run: graded", taxonomy="shared", papers=ids) as unit:
            stale_left: list[str] = []
            if not reached:  # a judging the ceiling cut short is done on
                # What the chunk leaves unjudged on its current text (a classification or a
                # grading that failed, or one whose text changed meanwhile) fails, for Try
                # again; but those it left alone beside the night, kept for after it, and those
                # whose judging the edit made stale.
                left = await _unjudged(unit, job, tree, ids)
                moved = set(judged["stale"])
                if "class" in job["scope"] and await _moved(unit, config, job):
                    moved = set(ids)  # judged under two snapshots: the job fails as stale
                # A stale one stays outstanding (`deferred`): the edit fails the job before its
                # next chunk (`edited_since`), and edited back, that chunk judges it.
                stale_left = [p for p in ids if p in moved and _in(left, p)]
                failed = {
                    name: len([p for p in found if p not in moved and p not in held])
                    for name, found in left.items()
                }
                for name, n in [*failed.items(), ("stale", len(stale_left))]:
                    if n or name == "grading_failed":  # the others named once they occur
                        counts[name] += n
                        run.add(name, n)
            # How far it is, from the results themselves: Try again and a run taken back count
            # what earlier tries judged.
            graded = await _judged(unit, job, tree, papers)
            onward = not (resuming or reached)
            done_n = job["done"] + (len(ids) if onward else 0)
            merged = _merged(job, counts, graded)
            outstanding = list(dict.fromkeys([*deferred_after, *stale_left]))
            after = await jobs_store.progress(unit, job["id"], done_n, merged, ladder, outstanding)
        if after is None:
            return Chunk("gone")
        if reached:
            return Chunk("stopped", f"stopped at the ceiling after {graded} of {len(papers)}")
        return Chunk("more")
    if deferred:  # the scope's other papers judged: those left alone wait for the night's grading
        return Chunk("waiting")
    if archive is None:  # nothing reads the full text: the passes stay the job's, for Run now
        if left_n := await _open_passes(db, job):
            return Chunk("stopped", f"stopped with {left_n} full-text passes left: no archive")
    else:
        # The passes count on the run as each commits; the job takes them from there, from
        # where its chunk began (`chunk_began`), so a chunk tried again after its progress was
        # not recorded counts the passes its first try committed too, which it then skips.
        before = run.chunk_began()
        # The text-pass step's Service, on the re-run's passes (D3).
        done = await steps.text_passes(db, config, run, job=job["id"], archive=archive, limit=size)
        passes = run.tally() - before
        counts.update({k: v for k, v in passes.items() if k != "awaiting_text"})
        after = await _progress(db, job, counts, job["done"])
        run.chunk_recorded()
        if after is None:
            return Chunk("gone")
        if run.gateway.ceiling is not None and run.gateway.ceiling.reached:
            left_n = await _open_passes(db, job)
            return Chunk("stopped", f"stopped at the ceiling with {left_n} full-text passes left")
        if await _open_passes(db, job):
            return Chunk("more" if fulltext.worked(done) else "waiting")
    return Chunk("done", failed=_failures(Counter(job["counts"]) + counts))


def _in(left: dict[str, list[str]], paper_id: str) -> bool:
    return any(paper_id in found for found in left.values())


def _failures(counts: Counter[str]) -> str | None:
    """Why a re-run whose judging is done failed, from its counts, or None."""
    found = [
        f"{what} failed on {counts[name]}"
        for name, what in (
            ("classification_failed", "classification"),
            ("grading_failed", "grading"),
        )
        if counts[name]
    ]
    return "; ".join(found) or None


async def _judge(
    db: DatabaseGate,
    config: Config,
    run: ModelRun,
    job: dict[str, Any],
    tree: Taxonomy,
    ids: list[str],
) -> dict[str, Any]:
    """Judge the chunk's papers through the step Services (D3), their results naming the job,
    whose passes their settles queue and whose run counts them as each is recorded: the grade
    step's, for the topic (a topic re-run); what a class re-run owes them (`steps.owed`), the
    classifications and derivations first (`steps.reclassify`), then the gradings. Returns the
    ladder after it and the papers left alone, by why (`steps.grade`)."""
    scope = job["scope"]
    if "class" not in scope:
        topic = active_topic(tree, scope["topic"])
        assert topic is not None  # the worker ends a re-run whose topic is not active
        return await steps.grade(
            db, config, run, ids=ids, topic=topic, ladder=job["ladder"], job=job["id"]
        )
    pin = steps.Pin.of(scope)
    held = await steps.reclassify(db, config, run, ids, pin=pin, job=job["id"])
    graded = await steps.grade(
        db, config, run, ids=ids, pin=pin, ladder=job["ladder"], job=job["id"]
    )
    return graded | {k: list(dict.fromkeys([*held[k], *graded[k]])) for k in held}


async def _unjudged(
    unit: ReadUnit, job: dict[str, Any], tree: Taxonomy, ids: list[str]
) -> dict[str, list[str]]:
    """Those of `ids`, not dismissed, that the re-run has still to judge on their current text,
    by the count their failure goes to: a topic re-run's with no verdict under the topic's
    version (`grading_failed`); a class re-run's it still owes a classification or memberships
    derived again (`classification_failed`), or gradings (`grading_failed`; `steps.owed`)."""
    scope = job["scope"]
    if "class" not in scope:
        topic = active_topic(tree, scope["topic"])
        assert topic is not None
        found = await verdicts_store.ungraded_under(unit, topic.slug, topic.version, ids)
        return {"grading_failed": found}
    owed = await steps.owed(unit, tree, steps.Pin.of(scope), ids)
    return {
        "classification_failed": sorted([*owed.classify, *owed.rederive]),
        "grading_failed": sorted({p for p, _ in owed.grade}),
    }


async def _moved(unit: ReadUnit, config: Config, job: dict[str, Any]) -> bool:
    """Whether what a class re-run judges under moved from its pin, read under the taxonomy's
    lock as its coverage is checked."""
    live = await steps.live_fingerprint(unit, config.classification.thresholds)
    return live != steps.Pin.of(job["scope"]).fingerprint


async def _judged(unit: ReadUnit, job: dict[str, Any], tree: Taxonomy, papers: list[str]) -> int:
    """How many of the re-run's papers it has judged: a topic re-run's graded under the topic's
    version; a class re-run's it owes nothing (`steps.owed`)."""
    scope = job["scope"]
    if "class" not in scope:
        topic = active_topic(tree, scope["topic"])
        assert topic is not None
        return await verdicts_store.graded_under(unit, topic.slug, topic.version, papers)
    return len((await steps.owed(unit, tree, steps.Pin.of(scope), papers)).done)


async def _night_grading(db: DatabaseGate) -> bool:
    """Whether a started nightly has not ended its grade step (`store.work.night_grading`)."""
    async with db.read("re-run: a night grading") as unit:
        return await work_store.night_grading(unit)


async def _open_passes(db: DatabaseGate, job: dict[str, Any]) -> int:
    async with db.read("re-run: passes open") as unit:
        return await fulltext_store.job_open(unit, job["id"])


def _merged(job: dict[str, Any], counts: Counter[str], graded: int | None) -> dict[str, Any]:
    """The job's counts with the chunk's added, and its scope's papers `graded` so far, when
    counted."""
    merged = dict(job["counts"])
    for k, v in counts.items():
        merged[k] = merged.get(k, 0) + v
    if graded is not None:
        merged["graded"] = graded
    return merged


async def _progress(
    db: DatabaseGate, job: dict[str, Any], counts: Counter[str], done: int
) -> dict[str, Any] | None:
    """Record the chunk on the job (its counts on its run already); None when the job is no
    longer running."""
    async with db.write("re-run: progress") as unit:
        return await jobs_store.progress(unit, job["id"], done, _merged(job, counts, None))
