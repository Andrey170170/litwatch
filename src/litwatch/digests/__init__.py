"""Digests (docs/specs/v1/digests.md): each followed topic's written overview of a day or a week,
by its depth. A Focus topic's daily digest lists its due papers at Fit central and related; an
Area's names one or two picks among the papers graded must read; every topic gets a weekly one,
written on Monday for the week before, or by the next night that writes digests when a night
whose judging failed wrote none (docs/plans/a3-lanes.md, D8).

A digest covers the papers due when it is written (`store.digests.due`), so a paper that became
eligible late is in the next one. Published digests are final; one whose writer call failed is
failed, its papers stay due, and the next run writes it again, one model further down `writer`'s
list after each failed answer in a row, until a digest of the topic is published (models.md,
roles). A digest with nothing due is published as nothing new, without a call. Its picks are
settled as it is published, so an Area pick gets its Deep card (`feedback.word.settle_many`).

An old paper back with a new arXiv version is listed once more as updated
(`store.digests.due_updated`), after the digest's papers and apart from them: the writer is not
given it, and it is in none of the digest's counts of new papers, best rarity or picks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from litwatch.core import FAILED_RUNS, Cause, Depth, Rarity, Status, Taxonomy, Topic
from litwatch.core.digests import (
    DAILY,
    DUE_WINDOW,
    PUBLISHED,
    DigestPeriod,
    DigestRole,
    DigestState,
    marked,
)
from litwatch.digests import writer
from litwatch.feedback import word
from litwatch.gates.database import DatabaseGate, ReadUnit
from litwatch.jobs.context import ModelRun
from litwatch.llm import CallError, Request
from litwatch.store import digests as store_
from litwatch.store import jobs as jobs_store
from litwatch.store.digests import Due, Outcome, Shown

log = logging.getLogger(__name__)


def _outcome(
    topic: str,
    period: DigestPeriod,
    day: date,
    covered: list[Shown],
    *,
    gist: str | None = None,
    text: str | None = None,
    extra: Sequence[Shown] = (),
    updated: Sequence[Shown] = (),
    model: str | None = None,
) -> Outcome:
    """A published digest: written when it has a text, else nothing new. Its Mark counts the
    papers it covered (`extra`, an earlier paper brought back, is not one), and its `updated`
    papers apart: they are in neither its counts of new papers nor its best rarity."""
    best = max((Rarity(s.due.rarity) for s in covered), key=lambda r: r.level, default=None)
    return Outcome(
        topic,
        period,
        day,
        DigestState.WRITTEN if text is not None else DigestState.NOTHING_NEW,
        gist=gist,
        text=text,
        papers=[*covered, *extra, *updated],
        counts={
            "papers": len(covered),
            "picks": sum(s.role == DigestRole.PICK for s in covered),
            "central": sum(s.due.fit == "central" for s in covered),
            "related": sum(s.due.fit == "related" for s in covered),
            "must_read": sum(s.due.grade == "must_read" for s in covered),
            "updated": len(updated),
        },
        best_rarity=best.value if best else None,
        model=model,
    )


def _covered(
    found: Sequence[Due], picks: Sequence[writer.Pick] = (), mentioned: Sequence[str] = ()
) -> list[Shown]:
    """Every paper the digest covers, in its order: its picks as the writer gave them, the other
    papers its text names, then the rest, central before related and rarest first."""
    by_id = {d.paper_id: d for d in found}
    first = [Shown(by_id[p.paper], DigestRole.PICK, p.why) for p in picks]
    first += [Shown(by_id[m], DigestRole.MENTIONED) for m in mentioned]
    taken = {s.due.paper_id for s in first}
    rest = [Shown(d, DigestRole.LISTED) for d in found if d.paper_id not in taken]
    return first + sorted(rest, key=lambda s: s.due.fit != "central")


class _Writer:
    """The topic's writer calls, from one model further down `writer`'s list than its latest
    failed digest's (the last model is kept), and which model answered."""

    def __init__(self, run: ModelRun, failed: str | None) -> None:
        self.labels = [m.label for m in run.gateway.models.role(writer.ROLE).models]
        self.run, self.failed = run, failed
        self.start = self.labels.index(failed) + 1 if failed in self.labels else 0
        self.model: str | None = None

    async def ask(self, request: Request) -> writer.Written:
        """The answer; when it breaks a rule, the model that gave it is asked once more, told
        what was wrong (digests.md, writing)."""
        try:
            answer = await self.run.gateway.ask(writer.ROLE, request, start=self.start)
        except CallError as exc:
            if exc.kind != "invalid":
                raise
            log.info("%s's digest answer was rejected, asking again: %s", exc.model, exc.detail)
            again = self.labels.index(exc.model) if exc.model in self.labels else self.start
            request = writer.again(request, exc.detail or exc.kind)
            try:
                answer = await self.run.gateway.ask(writer.ROLE, request, start=again)
            except CallError as second:
                if second.unusable:
                    raise
                raise exc from second  # no answer this time: the first still moves the list

        self.model = answer.model
        return answer.value

    def failure(self, exc: CallError) -> str | None:
        """The model a failed digest records: the one its attempt started from when a model
        answered unusably or refused (a refusal can go on past the last model to the top, so
        the next attempt still starts further down), or the one before when no model answered
        (a call with no answer moves nothing down)."""
        if not exc.unusable:
            return self.failed
        return self.labels[min(self.start, len(self.labels) - 1)]


async def selection(
    unit: ReadUnit,
    tree: Taxonomy,
    topic: Topic,
    period: DigestPeriod,
    day: date,
    through: date | None = None,
    *,
    ready: bool = True,
) -> tuple[list[Due], list[Due]]:
    """The papers the topic's digest of `period` on `day` takes now, and its updated papers: a
    weekly of a topic with dailies recaps them, up to `through` (`store.digests.of_week`); any
    other takes its due papers. Not `ready`: an Area's papers whose re-check is still to finish
    too, which the digests' wait waits for (`waiting`); its writer reads them `ready`."""
    weekly = period == DigestPeriod.WEEK
    last = day + timedelta(days=6) if weekly else day
    recap = weekly and topic.depth in DAILY
    if recap:  # its week's daily digests' papers
        found = await store_.of_week(unit, tree, topic, day, through)
    else:
        found = await store_.due(unit, tree, topic, period, last, FAILED_RUNS, ready=ready)
    back = await store_.due_updated(
        unit, tree, topic, period, last, FAILED_RUNS, week=day if recap else None,
        through=through, ready=ready,
    )  # fmt: skip
    return found, back


async def compose(
    db: DatabaseGate,
    run: ModelRun,
    tree: Taxonomy,
    topic: Topic,
    period: DigestPeriod,
    day: date,
    through: date | None = None,
) -> Outcome:
    """The topic's digest of `period` on `day` (a week's Monday) over the papers due now, not
    stored. With nothing due it is nothing new, without a call; a failed call, or an answer
    that does not parse, makes it failed. Its updated papers are listed after the rest, and
    the writer is not given them: alone, they make a nothing new digest. A weekly that recaps
    its dailies recaps those written up to `through`, the day it is written (`store.digests.
    of_week`). What it is written from is read in one read unit, before the writer is
    called."""
    name = tree.get(topic.slug).name
    weekly = period == DigestPeriod.WEEK
    recap = weekly and topic.depth in DAILY
    dailies: list[dict] = []
    carried: list[Due] = []
    earlier: list[Due] = []
    async with db.read(f"digest {topic.slug}: papers") as unit:
        found, back = await selection(unit, tree, topic, period, day, through)
        if found:
            failed = await store_.failed_writer(unit, topic.slug)
            if weekly:
                dailies = await store_.daily_texts(unit, topic.slug, day)
                if recap:
                    carried = await store_.carried(unit, topic.slug, day)
                if topic.depth == Depth.FOCUS:
                    earlier = await store_.earlier_central(unit, topic.slug, day)
    updated = [Shown(d, DigestRole.UPDATED) for d in back]
    if not found:
        return _outcome(topic.slug, period, day, [], updated=updated)
    w = _Writer(run, failed)
    try:
        if not weekly and topic.depth == Depth.FOCUS:
            out = await w.ask(writer.focus_day(topic, name, day, found))
            return _outcome(
                topic.slug,
                period,
                day,
                _covered(found),
                gist=out.gist,
                text=out.text,
                updated=updated,
                model=w.model,
            )
        if not weekly:
            out = await w.ask(writer.area_day(topic, name, day, found))
        else:
            ids = {d.paper_id for d in found} | {c.paper_id for c in carried}
            if topic.depth == Depth.FOCUS:
                earlier = [e for e in earlier if e.paper_id not in ids]
                request = writer.focus_week(topic, name, day, found, dailies, earlier, carried)
                out = await w.ask(request)
                named = set(marked(out.text))
                extra = [Shown(c, DigestRole.MENTIONED) for c in carried if c.paper_id in named]
                extra += [
                    Shown(e, DigestRole.MENTIONED) for e in earlier if e.paper_id == out.recalled
                ]
                return _outcome(
                    topic.slug,
                    period,
                    day,
                    _covered(found),
                    gist=out.gist,
                    text=out.text,
                    extra=extra,
                    updated=updated,
                    model=w.model,
                )
            out = await w.ask(writer.week(topic, name, day, found, dailies, carried))
    except CallError as exc:
        failed = w.failure(exc)
        return Outcome(topic.slug, period, day, DigestState.FAILED, error=str(exc), model=failed)
    late = {c.paper_id: c for c in carried}
    covered = _covered(found, out.picks, [m for m in out.mentioned if m not in late])
    extra = [Shown(late[m], DigestRole.MENTIONED) for m in out.mentioned if m in late]
    return _outcome(
        topic.slug,
        period,
        day,
        covered,
        gist=out.gist,
        text=out.text,
        extra=extra,
        updated=updated,
        model=w.model,
    )


async def write(
    db: DatabaseGate,
    run: ModelRun,
    tree: Taxonomy,
    topic: Topic,
    period: DigestPeriod,
    day: date,
    *,
    rules: word.Rules,
    through: date | None = None,
) -> DigestState | None:
    """Write and store the digest, unless it is published already (None: a re-run of the same
    day rewrites nothing), as one change of its picks (`word.change`): an Area pick's Deep pass
    is queued with it, as `rules` say; a weekly recapping its dailies up to `through`
    (`compose`). Returns the state stored."""
    async with db.read(f"digest {topic.slug}: state") as unit:
        if await store_.state_of(unit, topic.slug, period, day) in PUBLISHED:
            return None
    o = await compose(db, run, tree, topic, period, day, through)
    picks = {s.due.paper_id for s in o.papers if s.role == DigestRole.PICK}
    async with word.change(  # its picks locked together, in id order
        db, *picks, cause=Cause.VERDICT, rules=rules, name="record digest"
    ) as done:
        if await store_.record(done.unit, o, run.run_id) is None:
            return None
    if o.error:
        log.warning("%s digest of %s for %s failed: %s", period, day, topic.slug, o.error)
    run.add(f"digests_{o.state.value}")
    return o.state


def _active(tree: Taxonomy, depths: Sequence[Depth] = tuple(Depth)) -> list[Topic]:
    """The active topics at `depths`, in the fixed order: a draft or paused topic gets none."""
    return [t for t in tree.shown() if t.status == Status.ACTIVE and t.depth in depths]


async def write_day(
    db: DatabaseGate, run: ModelRun, tree: Taxonomy, day: date, *, rules: word.Rules
) -> bool:
    """The daily digests of `day`, every active Focus and Area topic's in the fixed order, when
    arXiv listed papers on it; a day it listed none has no digests. Returns whether it did."""
    async with db.read("digests: released") as unit:
        if not await store_.released(unit, day):
            return False
    for topic in _active(tree, DAILY):
        await write(db, run, tree, topic, DigestPeriod.DAY, day, rules=rules)
    return True


async def write_week(
    db: DatabaseGate,
    run: ModelRun,
    tree: Taxonomy,
    monday: date,
    *,
    rules: word.Rules,
) -> None:
    """The weekly digests of the week from `monday`, every active topic's in the fixed order."""
    for topic in _active(tree):
        await write(db, run, tree, topic, DigestPeriod.WEEK, monday, rules=rules)


async def retry_failed(
    db: DatabaseGate, run: ModelRun, tree: Taxonomy, *, rules: word.Rules
) -> None:
    """Write every failed digest of an active topic again, oldest first, each over the papers
    due for it now, so a later digest does not take its papers first."""
    active = {t.slug: t for t in _active(tree)}
    async with db.read("digests: failed") as unit:
        failed = await store_.failed(unit)
    for row in failed:
        period = DigestPeriod(row["period"])
        await write(db, run, tree, active[row["topic"]], period, row["day"], rules=rules)


async def tonight(
    unit: ReadUnit, tree: Taxonomy, today: date
) -> list[tuple[Topic, DigestPeriod, date]]:
    """The digests the night of `today` writes (`nightly`), not published yet, each active
    topic's in order: its failed ones again, oldest first; today's daily when arXiv listed
    papers on it; and its missing weeklies, oldest first (`_missing_weeks`): on a Monday the
    week before's, and on a later day those a night whose judging failed withheld or that
    waited for a re-run (docs/plans/a3-lanes.md, D8). A topic's weeklies wait while a re-run
    of the topic is running (`store.jobs.rerunning`): a later night writes them, still
    missing."""
    failed = await store_.failed(unit)
    released = await store_.released(unit, today)
    rerunning = await jobs_store.rerunning(unit)
    planned: list[tuple[Topic, DigestPeriod, date]] = []
    for topic in _active(tree):
        wanted = [(DigestPeriod(r["period"]), r["day"]) for r in failed if r["topic"] == topic.slug]
        if released and topic.depth in DAILY:
            wanted.append((DigestPeriod.DAY, today))
        for monday in await _missing_weeks(unit, topic, today):
            if (DigestPeriod.WEEK, monday) not in wanted:  # a failed one is written again first
                wanted.append((DigestPeriod.WEEK, monday))
        for period, day in wanted:
            if period == DigestPeriod.WEEK and topic.slug in rerunning:
                continue
            if await store_.state_of(unit, topic.slug, period, day) not in PUBLISHED:
                planned.append((topic, period, day))
    return planned


async def _missing_weeks(unit: ReadUnit, topic: Topic, today: date) -> list[date]:
    """The Mondays of the full weeks after the topic's newest published weekly up to the last
    full week (Monday to Sunday) before `today`, at most as many as `DUE_WINDOW` holds, oldest
    first: a paper a weekly left out is lost only once it falls out of the next one's window,
    so every weekly a withheld night or a re-run skipped is written. A topic with no published
    weekly has the last full week's alone."""
    last = today - timedelta(days=today.weekday() + 7)
    newest = await store_.newest_weekly(unit, topic.slug)
    if newest is None:
        return [last]
    first = max(newest + timedelta(days=7), last - timedelta(days=DUE_WINDOW.days - 7))
    return [first + timedelta(days=7 * n) for n in range((last - first).days // 7 + 1)]


async def waiting(
    unit: ReadUnit, tree: Taxonomy, today: date, *, running_by: datetime | None = None
) -> int:
    """The Briefs and Weight re-checks the night's digests wait for (D2): those of the papers
    each digest it writes (`tonight`) would take (`selection`), an Area's waiting for its
    re-check included, whenever they were queued (`store.digests.waiting_passes`; with
    `running_by`, only those running under a claim made by then). Each digest's writer reads its
    papers again as it writes, ready or not."""
    ids: set[str] = set()
    for topic, period, day in await tonight(unit, tree, today):
        found, back = await selection(unit, tree, topic, period, day, today, ready=False)
        ids.update(d.paper_id for d in (*found, *back))
    return await store_.waiting_passes(unit, sorted(ids), running_by=running_by)


async def nightly(
    db: DatabaseGate, run: ModelRun, tree: Taxonomy, today: date, *, rules: word.Rules
) -> None:
    """The night's digests (`tonight`): each topic's written in that order, the topics
    concurrently, each in units of its own, so a batching run's writer calls go out together
    (digests.md, writing). A weekly written tonight recaps the dailies written up to today,
    tonight's included, so a late one or a failed one written again keeps the papers they took
    (`compose`). A topic's weekly is skipped, still missing, when a re-run of the topic began
    since the night planned it (`store.jobs.rerunning`, read again after its daily)."""
    async with db.read("digests: the night") as unit:
        planned = await tonight(unit, tree, today)

    async def topic_night(topic: Topic) -> None:
        for t, period, day in planned:
            if t.slug != topic.slug:
                continue
            if period == DigestPeriod.WEEK:
                async with db.read("digests: a re-run of the topic") as unit:
                    if topic.slug in await jobs_store.rerunning(unit):
                        continue
            await write(db, run, tree, topic, period, day, rules=rules, through=today)

    async with asyncio.TaskGroup() as group:
        for topic in {t.slug: t for t, _, _ in planned}.values():
            group.create_task(topic_night(topic))
