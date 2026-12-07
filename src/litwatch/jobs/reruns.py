"""Topic re-runs (pipeline.md, section 10; docs/plans/jobs.md, P2 and D3): after a topic edit,
the owner may grade a scope of papers for that topic again. A re-run records a new verdict per
paper under the topic's current version, each settling its paper, then works the Brief and
Weight re-checks its verdicts queued, all through its own gateway under its ceiling; its Deep
passes go to the Deep worker as background work.

The offer: each scope's papers, counted, and the estimate (calls by role times the mean cost of
the role's model over its last 200 calls billed at normal prices); the routes a ceiling cannot
bound, whose calls a re-run does not send."""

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
    match scope:
        case "labels":
            return await jobs_store.labelled(conn, topic.slug)
        case "members":
            return await jobs_store.members(conn, tree.subtree(topic.slug))
        case "keywords":
            return await quality.keyword_papers(conn, list(topic.keywords))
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
    (`where`), `done` (`failed` its papers whose grading failed), or `gone` (no longer
    running)."""

    outcome: Literal["more", "waiting", "stopped", "done", "gone"]
    where: str | None = None
    failed: int = 0


def edited_since(job: dict[str, Any], topic: Topic) -> bool:
    """Whether the topic was edited since the re-run was made, its grading not done (papers past
    its cursor, or kept, `deferred`: left to a night, or their grading made stale by the edit):
    its verdicts would be under two versions. The editor offers a re-run of the new one."""
    made = job["scope"].get("version")
    left = job["done"] < len(job["scope"]["papers"]) or bool(job.get("deferred"))
    return left and made is not None and made != topic.version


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
    """The re-run's next chunk: grade the next `size` papers of its scope that have no verdict
    under the topic's current version (D3), each recorded verdict settling its paper; once its
    scope is graded, work the text passes it queued. Calls go through the run's gateway, under
    the job's ceiling.

    The papers a started nightly is still to grade or to classify (`steps.grade`: `night`,
    `pending`) are left alone and kept (`deferred`) while the cursor moves on, so the rest of
    the scope goes on beside the night, its failures failing for Try again. Once the night's
    grade step has ended (`store.work.night_grading`), the next chunk takes them again: one the
    night gave a verdict under the topic's version is done, and the others are graded, a
    grading that fails failing for Try again. The passes wait for them."""
    slug = job["scope"]["topic"]
    topic = active_topic(tree, slug)
    assert topic is not None  # the worker ends a re-run whose topic is not active
    counts: Counter[str] = Counter()
    papers = job["scope"]["papers"]
    deferred: list[str] = list(job.get("deferred") or [])
    resuming = bool(deferred) and not await _night_grading(db)
    if resuming or job["done"] < len(papers):
        ids = deferred[:size] if resuming else papers[job["done"] : job["done"] + size]
        # The grade step's Service, for the topic (D3): its verdicts name the job, whose passes
        # their settles queue, and count on the run as each is recorded.
        before = run.tally()
        graded_now = await steps.grade(
            db, config, run, ids=ids, topic=topic, ladder=job["ladder"], job=job["id"]
        )
        ladder = graded_now["ladder"]
        counts.update(run.tally() - before)
        reached = run.gateway.ceiling is not None and run.gateway.ceiling.reached
        held = [*graded_now["night"], *graded_now["pending"]]
        kept = deferred if reached or not resuming else deferred[size:]
        deferred_after = list(dict.fromkeys([*kept, *held]))
        # The coverage check and the cursor it moves, in one unit under the chunk's papers'
        # locks: a revision intake commits meanwhile is either seen here (its paper ungraded on
        # its current text) or settles after the cursor moved.
        async with db.write("re-run: graded", taxonomy="shared", papers=ids) as unit:
            stale_left: list[str] = []
            if not reached:  # a grading the ceiling cut short is done on
                # What the chunk leaves without a verdict under the version on its current text
                # (a grading that failed, or one whose text changed meanwhile) fails, for Try
                # again; but those it left alone beside the night, kept for after it, and those
                # whose grading the topic's edit made stale.
                ungraded = await verdicts_store.ungraded_under(unit, slug, topic.version, ids)
                stale = set(graded_now["stale"])
                # A stale one stays outstanding (`deferred`): the edit fails the job before its
                # next chunk (`edited_since`), and the topic edited back, that chunk grades it.
                stale_left = [p for p in ungraded if p in stale]
                left = {
                    "grading_failed": len(
                        [p for p in ungraded if p not in stale and p not in held]
                    ),
                    "stale": len(stale_left),
                }
                for name, n in left.items():
                    if n or name == "grading_failed":  # the others named once they occur
                        counts[name] += n
                        run.add(name, n)
            # How far it is, from the verdicts themselves: Try again and a run taken back count
            # what earlier tries graded.
            graded = await verdicts_store.graded_under(unit, slug, topic.version, papers)
            moved = not (resuming or reached)
            done_n = job["done"] + (len(ids) if moved else 0)
            merged = _merged(job, counts, graded)
            outstanding = list(dict.fromkeys([*deferred_after, *stale_left]))
            after = await jobs_store.progress(unit, job["id"], done_n, merged, ladder, outstanding)
        if after is None:
            return Chunk("gone")
        if reached:
            return Chunk("stopped", f"stopped at the ceiling after {graded} of {len(papers)}")
        return Chunk("more")
    if deferred:  # the scope's other papers graded: those left alone wait for the night's grading
        return Chunk("waiting")
    if archive is None:  # nothing reads the full text: the passes stay the job's, for Run now
        if left := await _open_passes(db, job):
            return Chunk("stopped", f"stopped with {left} full-text passes left: no archive")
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
            left = await _open_passes(db, job)
            return Chunk("stopped", f"stopped at the ceiling with {left} full-text passes left")
        if await _open_passes(db, job):
            return Chunk("more" if fulltext.worked(done) else "waiting")
    failed_n = job["counts"].get("grading_failed", 0) + counts["grading_failed"]
    return Chunk("done", failed=failed_n)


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
