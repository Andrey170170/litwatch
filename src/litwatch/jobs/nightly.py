"""The nightly (docs/plans/a3-lanes.md, P3): an Orchestrator (`jobs.orchestrator`) of six steps,
intake, classification, analysis, grading, the text passes and the digests, each a child item of
the nightly's parent run by `StepWorker` on a step Service (`jobs.steps`), in order. A scheduled
fire (`nightly`, `jobs.scheduler`) and the CLI's (`command:nightly`) are both parents of this
body, holding `nightly` and `digests` from their first claim to their end (`core.work.DECLARED`):
one nightly at a time, no intake command beside it, and no other digest writer (Write again,
`litwatch digests write`) until it ends. Background work runs beside it, behind it in line.

The parent's first turn fixes the night's inputs in its scope (`Turn.fixed`): its window, its
digest day, its deadline, the night's (`Schedule.night`) when it started inside the night's
window, else its own start, so it sends no batch, and whether an archive reads the passes'
texts. While a provider batches and the deadline is ahead, the night batches: each step's calls
go in the gate's batches for it (`llm.context`). It opens the run, one per nightly, the parent's
across its turns (`Turn.run`).

The night's text passes are queue work (docs/plans/a3-lanes.md, D2): its passes step reconciles
the full-text queue and retries the failed passes once (`steps.text_passes`); each pass, queued
before the night or during it, is worked by its item in the passes lane, a try not the owner's
taken while the night batches sent in the night's batches (`store.work.take`), each try on a
`fulltext` run of its own. The digest cutoff is the night's deadline when it batches, else
`[digests] wait_minutes` from the grade step's end, a failed one's too, never past the night's
deadline (`jobs.steps.cutoff`), fixed in the parent's scope as grading ends.

Before the digests, the parent waits for the open Briefs and Weight re-checks of the papers the
night's digests would take, as their writer selects them (`digests.waiting_pass_links`), whenever
and by whomever they were queued. It looks every `WAIT_TICK`, each look a turn, until none is
left or the cutoff. Past the cutoff it waits for those running at it, for at most the batches' drain
(`DRAIN`). With no archive no pass can run, so it does not wait. How long it waited, and how
many were left, are fixed in its scope (`waited`) and recorded on the digests step's result;
when some were left, `digest_wait_ended` is counted on the run in the turn that fixes it.

A step that fails does not stop the night: the later steps run on what exists, and the nightly
ends done, its run's error naming the step. The digests are written only when the night's
judging held (D8): intake, classification, analysis and grading each ended done, intake covered
the night's listing in every category, and none failed on more than `FAILED_SHARE` of the papers
it took on, each paper once (`_withheld`, from what each result recorded with it); otherwise the
run's error names the step and its share, and it neither waits for the digests' passes nor
writes or records a digest: the papers stay due for the next night's dailies, and the next
night whose judging holds writes the last full week's weekly a topic has none of
(`digests.nightly`).

Judging, intake, the text-pass sweep and digests count what commits on the run itself. Its last turn
adds any counts still reported in the steps' results and releases the jobs on tonight's run
(`store.jobs.release`), in the unit that ends the parent, under the `tonight` lock.

Without digests (`--no-digests`) the night neither waits for the digests' passes nor writes
digests: a window's are written by `jobs.digests.window` (the restart), which today's would
otherwise take the papers of.

A step tried again counts its `--limit` afresh. Its committed counts survive the failed try,
and a step that raises also keeps any remaining in-memory counts (`StepWorker._kept`)."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from litwatch import digests
from litwatch.config import Config
from litwatch.core.work import NIGHTLY, STEPS, Child, Outcome, WorkItem, step, step_of
from litwatch.fulltext.brief import ROLE as BRIEF
from litwatch.gates.database import DatabaseGate, Named, WriteUnit
from litwatch.gates.work import Done, Settled
from litwatch.jobs import steps
from litwatch.jobs.context import ModelRun, on_run
from litwatch.jobs.orchestrator import OrchestratorWorker, Turn, Wait
from litwatch.llm import ModelGate
from litwatch.llm.batches import DRAIN
from litwatch.llm.context import spending
from litwatch.store import jobs as jobs_store
from litwatch.store import night_passes, night_progress, runs
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store import work as queue
from litwatch.store.calls import tally
from litwatch.store.work import CANCELLED

log = logging.getLogger(__name__)

OFF = "the schedule is off"  # why a fire runs nothing (`jobs.scheduler.unserved`)
# How often the parent looks again at the passes the digests wait for.
WAIT_TICK = timedelta(minutes=2)
# The share of the papers a judging step took on that may fail with the digests still written
# (D8).
FAILED_SHARE = 0.10
# The judging steps whose failures withhold the digests: intake by its outcome and its coverage
# of the night's listing, the others by the papers they took on (`store.runs.judged`).
JUDGING = ("intake", "classify", "analyse", "grade")

# What keeps a scheduled fire from running: why, or None (`jobs.scheduler`).
# Why a scheduled fire runs nothing, or None, decided as its item is first claimed
# (`NightlyWorker.admitted`), in the claim's unit.
type Check = Callable[[WriteUnit, WorkItem], Awaitable[str | None]]
# In a fire's scope: its first claim's `Check`, which every try of it reads ("" when it runs).
UNRUN = "unrun"


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _night(value: list[str] | None) -> tuple[datetime, datetime] | None:
    """A night given in the parent's scope (a test's): its start and deadline, or None."""
    return (
        None
        if value is None
        else (datetime.fromisoformat(value[0]), datetime.fromisoformat(value[1]))
    )


async def _inputs(
    turn: Turn, config: Config, models: ModelGate, archived: bool = True
) -> dict[str, Any]:
    """The night's inputs, as its first turn fixes them from the parent's scope (the CLI's
    flags; a test's `night` and `today`) and the clock: its window, its digest day, its
    deadline, when it batches its batch deadline, and that deadline again for the
    text passes when the Brief's route batches too (`passes_batch_until`, which `store.work.take`
    admits their tries to; a Brief sent as a normal call takes a slot of the passes lane), and
    whether an archive reads the passes' texts (`archived`)."""
    o = turn.item.scope
    until = datetime.now(UTC)
    since = until - timedelta(days=o.get("days") or config.intake.window_days)
    night = _night(o["night"]) if "night" in o else config.schedule.night(until)
    today = o.get("today") or until.astimezone(config.schedule.zone).date().isoformat()
    # Outside the night's window, its own start: past, so it sends no batch, and a dead run's
    # batch it asks again is cancelled at once and waited for (`batches.DRAIN`).
    deadline = night[1] if night else until
    batching = night is not None and models.can_batch and deadline > until
    passes = batching and models.role_batches(BRIEF)
    return {
        "since": since.isoformat(),
        "until": until.isoformat(),
        "today": today,
        "deadline": deadline.isoformat(),
        "night_deadline": night[1].isoformat() if night else None,
        "batch_until": deadline.isoformat() if batching else None,
        "passes_batch_until": deadline.isoformat() if passes else None,
        "passes_eligible": await queue.passes_eligible(turn.unit, until) if passes else None,
        "limit": o.get("limit"),
        "fetch": o.get("fetch", True),
        "digests": o.get("digests", True),
        "archived": archived,
    }


def body(
    config: Config, models: ModelGate, check: Check | None = None, *, archived: bool = True
) -> Callable[[Turn], Any]:
    """The nightly's turns, through `models`, the process's Model gate; `archived`: an archive
    reads the passes' texts. A scheduled fire's turn ends it unrun when its first claim's
    `check` said why (served already, too late; `UNRUN`), whenever the turn runs: a try after a
    restart past its catch-up, or after the schedule changed, reads the decision its claim made.
    A fire claimed with no decision kept (an image before this one claimed it) decides now."""

    async def nightly(turn: Turn) -> list[dict[str, Any]]:
        fixed = "inputs" in turn.item.scope
        if not fixed and check is not None:
            why = turn.item.scope.get(UNRUN)
            if why is None:
                why = await check(turn.unit, turn.item) or ""
            if why:
                log.info("nightly %s: not run, %s", turn.item.key, why)
                return [{"say": f"not run: {why}"}]
        night = await turn.fixed("inputs", lambda: _inputs(turn, config, models, archived))
        window = (datetime.fromisoformat(night["since"]), datetime.fromisoformat(night["until"]))
        run_id = await turn.run("nightly", window)
        scope = {"run_id": run_id, "night": night}
        done: list[Child] = []
        names = [*(("intake",) if night["fetch"] else ()), "classify", "analyse", "grade"]
        for name in names:
            done.append(await turn.step(name, scope, work=step(name)))
        graded = done[-1]
        cut = await turn.fixed("cutoff", lambda: _cutoff(turn, config, night, graded))
        done.append(await turn.step("passes", scope, work=step("passes")))
        withheld = await turn.fixed("withheld", lambda: _withheld(turn, run_id, done))
        if night["digests"] and withheld is None:
            waited = await _waited(turn, run_id, night, datetime.fromisoformat(cut))
            digests = {**scope, "waited": waited}
            done.append(await turn.step("digests", digests, work=step("digests")))
        return await _close(turn, run_id, done, withheld or [])

    return nightly


async def _withheld(turn: Turn, run_id: int, done: Sequence[Child]) -> list[str] | None:
    """Why the night writes no digests (D8), or None when its judging held: a judging step
    (`JUDGING`) that ended failed; intake that may have missed the night's listing in a category
    (`coverage`, its result); or a step that failed on more than `FAILED_SHARE` of the papers it
    took on, each paper once, as its latest try there ended (`store.runs.judged_shares`, written
    with each result, so neither a step's tries nor a lost connection change it). Fixed in the
    parent's scope as the passes step has ended, so every later turn reads the same. Returns
    what to name on the run."""
    shares = await runs.judged_shares(turn.unit, run_id)
    why: list[str] = []
    for c in done:
        name = step_of(c.kind)
        if name is None or name not in JUDGING:
            continue
        if c.outcome == Outcome.FAILED:
            why.append(f"{name} failed")
            continue
        if name == "intake":
            coverage = (c.result or {}).get("coverage") or {}
            if missing := coverage.get("missed"):
                listing = f"{coverage['day']}'s listing of {', '.join(missing)}"
                why.append(f"intake may have missed {listing}")
            continue
        taken, bad = shares.get(name, (0, 0))
        if bad > FAILED_SHARE * taken:
            why.append(f"{name} failed for {bad} of {taken} papers ({bad / taken:.0%})")
    return why or None


async def _waited(
    turn: Turn, run_id: int, night: dict[str, Any], cutoff: datetime
) -> dict[str, Any]:
    """The digests' wait for their passes (D2), fixed in the parent's scope once over: looked at
    every `WAIT_TICK`, each look a turn of its own (`Wait`), until `digests.waiting_pass_links`
    reads none or the cutoff; past it, while those running at the cutoff are still open, for at
    most `DRAIN`. With no archive, none. Returns how long it waited (`seconds`, from its first
    look) and how many passes were left (`left`); when some were, the turn that fixes it counts
    `digest_wait_ended` on the run, in its unit, so a close by cancel, failure or rollback keeps
    it. Each look keeps the actual pass and work item IDs it observed and the next check, if
    any, in the same unit as the turn."""
    unit, today = turn.unit, date.fromisoformat(night["today"])
    began = datetime.fromisoformat(await turn.fixed("wait_began", _now))

    async def over() -> dict[str, Any]:
        now = datetime.now(UTC)
        tree = await taxonomy_store.load(unit) if night["archived"] else None
        found = [] if tree is None else await digests.waiting_pass_links(unit, tree, today)
        left, drain_until = len(found), cutoff + DRAIN
        next_check = None
        draining: list[night_passes.PassLink] = []
        before_cutoff = now < cutoff
        if left and before_cutoff:
            next_check = min(now + WAIT_TICK, cutoff)
        elif tree is not None and left and now < drain_until:
            draining = await digests.waiting_pass_links(unit, tree, today, running_by=cutoff)
            if draining:
                next_check = min(now + WAIT_TICK, drain_until)
        await night_passes.record(unit, turn.item.id, found, "blocked" if before_cutoff else "wait")
        await night_passes.record(unit, turn.item.id, draining, "drain")
        observed = {
            "checked_at": now.isoformat(),
            "drain_until": drain_until.isoformat(),
            "next_check": None if next_check is None else next_check.isoformat(),
            "left": left,
        }
        await queue.merge_scope(unit, turn.item.id, {"digest_wait": observed})
        if next_check is not None:
            raise Wait(next_check)
        if left:  # some passes still not run: the digests go on
            await runs.add_counts(unit, run_id, {"digest_wait_ended": 1})
        return {"seconds": round((now - began).total_seconds()), "left": left}

    return await turn.fixed("waited", over)


async def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _cutoff(turn: Turn, config: Config, night: dict[str, Any], graded: Child) -> str:
    """The digests' cutoff (`steps.cutoff`), measured from the grade step's recorded end."""
    ended = await queue.ended_at(turn.unit, graded.id)
    assert ended is not None  # a step is returned once it ended
    batching = night["batch_until"] is not None
    deadline = _time(night["night_deadline"])
    return steps.cutoff(config, deadline, batching, ended).isoformat()


def _counts(children: Sequence[Child]) -> Counter[str]:
    """Counts deferred to child results, including results written by an older image."""
    total: Counter[str] = Counter()
    for c in children:
        if isinstance(c.result, dict) and isinstance(c.result.get("counts"), dict):
            total.update({k: v for k, v in c.result["counts"].items() if isinstance(v, int)})
    return total


async def _keep_counts(turn: Turn, run_id: int) -> None:
    """Fold in deferred child results, then check interrupted legacy attempts against D8."""
    counts = _counts(await turn.children())
    await runs.add_counts(turn.unit, run_id, dict(counts))
    await night_progress.reconcile_legacy(turn.unit, turn.item.id, run_id)


async def _close(
    turn: Turn, run_id: int, done: Sequence[Child], withheld: Sequence[str]
) -> list[dict[str, Any]]:
    """In the unit that ends the parent: close its run with what its steps counted, its error
    naming the steps that failed and, when the night's judging failed (`withheld`), the shares
    and that no digests were written; and release the jobs on tonight's run. Returns what the
    CLI's command shows."""
    failed = [f"{step_of(c.kind)} failed: {c.error}" for c in done if c.outcome == Outcome.FAILED]
    failed += [w for w in withheld if not w.endswith(" failed")]
    if withheld:
        failed.append("no digests written: the night's judging failed")
    await _keep_counts(turn, run_id)
    await runs.finish(turn.unit, run_id, error="; ".join(failed) or None)
    await tally(turn.unit, run_id)
    await jobs_store.release(turn.unit)
    return await _shown(turn, run_id)


async def _shown(turn: Turn, run_id: int) -> list[dict[str, Any]]:
    """What the CLI's command shows of the closed run: its cost, its error (the steps that
    failed, or the cancel) when it has one, and its counts."""
    run = await runs.get(turn.unit, run_id)
    assert run is not None  # the run the parent opened
    said = [{"say": f"run {run_id}: cost ${run['cost']}"}]
    if run["error"]:
        said.append({"say": run["error"]})
    return [*said, {"data": run["counts"]}]


async def cancelled(turn: Turn) -> list[dict[str, Any]]:
    """The owner cancelled the CLI's nightly: its run, if it opened one, closes with what its
    steps counted and the cancel as its error, and the jobs on tonight's run go. Its steps
    still open were asked to cancel with it (`store.work.cancel`)."""
    if turn.run_id is None:
        await jobs_store.release(turn.unit)
        return [{"say": "cancelled before its run opened"}]
    await _keep_counts(turn, turn.run_id)
    await runs.finish(turn.unit, turn.run_id, error=CANCELLED)
    await tally(turn.unit, turn.run_id)
    await jobs_store.release(turn.unit)
    return await _shown(turn, turn.run_id)


async def failed(turn: Turn, error: Exception) -> None:
    """A turn failed for good (a retryable failure is tried again, and its turn redone), in the
    unit that ends the parent failed (`OrchestratorWorker`'s `finish`): the run it opened closes
    with the failure and what its steps counted, and the jobs on tonight's run go, rather than
    wait for the next nightly's close."""
    if turn.run_id is not None:
        message = f"nightly failed: {type(error).__name__}: {error}"
        await _keep_counts(turn, turn.run_id)
        await runs.finish(turn.unit, turn.run_id, error=message)
        await tally(turn.unit, turn.run_id)
    await jobs_store.release(turn.unit)


def locks(item: WorkItem) -> list[Named]:
    """The locks each of the nightly's turns takes, for what its last one writes: the `tonight`
    lock its release of the jobs takes, and its run's `retally` lock, which closing it takes
    (once a turn opened it)."""
    return ["tonight", *([("retally", item.run_id)] if item.run_id is not None else [])]


class NightlyWorker:
    """The Worker of a nightly's parents, scheduled (with `check`) or the CLI's: each turn an
    Orchestrator's (`jobs.orchestrator`), its unit opened with the item's `locks` and the
    taxonomy lock shared, as the digests' wait reads the topics."""

    def __init__(
        self,
        db: DatabaseGate,
        config: Config,
        models: ModelGate,
        check: Check | None = None,
        *,
        archived: bool = True,
    ) -> None:
        self.db, self.body = db, body(config, models, check, archived=archived)
        self.check = check

    async def admitted(self, unit: WriteUnit, item: WorkItem) -> WorkItem:
        """As a scheduled fire is first claimed (`gates.work.Admitting`): whether it runs,
        decided by `check` and kept in its scope (`UNRUN`) with the claim, so a later try,
        whatever the clock or the schedule says by then, reads the same."""
        if self.check is None or UNRUN in item.scope or "inputs" in item.scope:
            return item
        kept = {UNRUN: await self.check(unit, item) or ""}
        await queue.merge_scope(unit, item.id, kept)
        return replace(item, scope={**item.scope, **kept})

    async def __call__(self, item: WorkItem) -> Settled:
        turns = OrchestratorWorker(
            self.db, self.body, locks=locks(item), taxonomy="shared", finish=failed,
            cancel=cancelled,
        )  # fmt: skip
        return await turns(item)


async def sweep(db: DatabaseGate, config: Config) -> None:
    """As `serve` starts, before any item is taken: the nightlies an earlier image left open,
    made parents as this one submits them (`store.work.earlier_nightlies`); with the schedule
    off, the fires not yet started ended unrun, their keys freed, so the schedule turned on again
    before their time submits them afresh, while a started one goes on."""
    async with db.write("nightly: earlier items") as unit:
        if changed := await queue.earlier_nightlies(unit):
            log.info("nightly: %s item(s) of an earlier image made parents", changed)
        if not config.schedule.enabled:
            said = [{"say": f"not run: {OFF}"}]
            if ended := await queue.end_unstarted(unit, NIGHTLY.kind, said):
                log.info("nightly: %s fire(s) not started ended unrun, %s", ended, OFF)


def worker(
    db: DatabaseGate,
    config: Config,
    models: ModelGate,
    check: Check | None = None,
    *,
    archived: bool = True,
) -> NightlyWorker:
    """The Worker of a nightly's parents, scheduled (with `check`) or the CLI's; `archived`: an
    archive reads the passes' texts."""
    return NightlyWorker(db, config, models, check, archived=archived)


class StepWorker:
    """Runs the nightly's step `name` on its Service (`jobs.steps`), its calls through `models`
    under the night's deadline, journalled on the parent's run, its counts its result
    (`steps.timed`). `archived`: an archive reads the passes' texts (without one the passes
    step says they wait)."""

    def __init__(
        self, db: DatabaseGate, config: Config, models: ModelGate, name: str, *, archived: bool
    ) -> None:
        self.db, self.config, self.models, self.name = db, config, models, name
        self.archived = archived

    async def __call__(self, item: WorkItem) -> Done:
        night = item.scope["night"]
        run = on_run(self.db, self.models, item.scope["run_id"])
        try:
            with spending(deadline=_time(night["deadline"])):
                return Done(result=await steps.timed(run, self._service(item, run, night)))
        except BaseException:
            await self._kept(run)
            raise

    async def _kept(self, run: ModelRun) -> None:
        """Keep remaining in-memory counts on a failed try without a result for the close.
        Counts recorded by the service's transactions already live on the run."""
        counts = {k: v for k, v in run.counts.items() if isinstance(v, int)}
        if not counts:
            return
        try:
            async with self.db.write(f"nightly {self.name}: its counts") as unit:
                await runs.add_counts(unit, run.run_id, counts)
        except Exception:
            log.warning("nightly %s: its counts were not kept", self.name, exc_info=True)

    async def _service(
        self, item: WorkItem, run: ModelRun, night: dict[str, Any]
    ) -> dict[str, Any] | None:
        db, config, limit = self.db, self.config, night["limit"]
        match self.name:
            case "intake":
                since, today = datetime.fromisoformat(night["since"]), night["today"]
                return await steps.collect(
                    db, config, run, since, date.fromisoformat(today), night_step=item.id
                )
            case "classify":
                await steps.classify(db, config, run, limit, night_step=item.id)
            case "analyse":
                await steps.analyse(db, config, run, limit, night_step=item.id)
                await steps.retry_links(db, config)
            case "grade":
                await steps.grade(db, config, run, limit, night_step=item.id)
            case "passes":
                assert item.parent is not None  # a step is its nightly's child
                await steps.text_passes(db, config, run, night=item.parent, archived=self.archived)
            case "digests":
                await steps.write_digests(
                    db, config, run, date.fromisoformat(night["today"]), night_step=item.id
                )
                await run.gateway.settle()  # its batches, a dead run's it took over included
                return {"waited": item.scope.get("waited")}  # the wait for its passes
        return None


def step_workers(
    db: DatabaseGate, config: Config, models: ModelGate, *, archived: bool
) -> dict[str, StepWorker]:
    """The Workers of the nightly's steps, by kind."""
    return {
        step(name).kind: StepWorker(db, config, models, name, archived=archived) for name in STEPS
    }


def scope(
    *, fetch: bool = True, days: int | None = None, limit: int | None = None, digests: bool = True
) -> dict[str, Any]:
    """The CLI nightly's scope, as `litwatch nightly` writes it; a scheduled fire's is empty."""
    return {"fetch": fetch, "days": days, "limit": limit, "digests": digests}
