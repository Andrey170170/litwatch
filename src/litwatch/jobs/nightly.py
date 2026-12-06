"""The nightly (docs/plans/a3-lanes.md, P3): an Orchestrator (`jobs.orchestrator`) of six steps,
intake, classification, analysis, grading, the text passes and the digests, each a child item of
the nightly's parent run by `StepWorker` on a step Service (`jobs.steps`), in order. A scheduled
fire (`nightly`, `jobs.scheduler`) and the CLI's (`command:nightly`) are both parents of this
body, holding `nightly` and `digests` from their first claim to their end (`core.work.DECLARED`):
one nightly at a time, no intake command beside it, and no other digest writer (Write again,
`litwatch digests write`) until it ends. Background work runs beside it, behind it in line.

The parent's first turn fixes the night's inputs in its scope (`Turn.fixed`): its window, its
digest day, and its deadline, the night's (`Schedule.night`) when it started inside the night's
window, else its own start, so it sends no batch. While a provider batches and the deadline is
ahead, the night batches: each step's calls go in the gate's batches for it (`llm.context`). It
opens the run, one per nightly, the parent's across its turns (`Turn.run`).

The night dispatches its text passes (docs/plans/a3-lanes.md, D2): its passes step reconciles
the full-text queue, retries the failed passes once for the night, and opens its dispatch
(`steps.text_passes`); while that is open, the take of a due pass not the owner's reserves it
for the night (`store.work.take`), as many as `--limit` allows in the base nightly's order, and
its item claims it so (`store.fulltext.decide`), each try stamped with the night, its calls on
the night's run and in its batches while it batches, and its outcome on the night's run with its
pass write. A fresh try of such a pass while a night has started is its dispatch's alone
(`store.work.NEEDS`); the owner's are claimed at once, beside it. The digest cutoff is the
night's deadline when it batches, else `[digests] wait_minutes` from the grade step's end, a
failed one's too, never past the night's deadline (`jobs.steps.cutoff`), fixed in the parent's
scope as grading ends, before the passes step is submitted.

After the passes step the parent waits, until the cutoff, for the tries of the first sweep
(`tries`: no try of the night reserved or under way, none its dispatch takes now,
`store.fulltext.night_idle`),
digests or not. With digests, dispatch goes on past the first sweep, a pass claimed as it comes
due, and the digests wait (`texts`) until that is idle too and none of the Briefs and Weight
re-checks queued since the night's first run is still to run (`store.digests.waiting_passes`),
whoever queued it, or until the cutoff; dispatch closes then (without digests, after the first
sweep). Both are live waits (`Turn.until`), read again in the parent's turn under its row lock,
which a change to a pass or its paper makes due (the night wake, migration 0060). When the
cutoff stopped either, the tries of the night under way then finish first (`drain`, with no
deadline: a try's calls that a cancelled batch hands to normal calls are waited for); the
digests' wait's end is counted (`digest_wait_ended`) when the passes it waits for are still not
all run after that, on the run as the parent records it.

A step that fails does not stop the night: the later steps run on what exists, the digests are still
written, and the nightly ends done, its run's error naming the step. Its last turn closes the run
with the counts summed from its steps' results (the tries' outcomes are on the run already),
and releases the jobs on tonight's run (`store.jobs.release`), in the unit that ends the
parent, under the `tonight` lock.

Without digests (`--no-digests`) the night neither waits for the digests' passes nor writes
digests: a window's are written by `jobs.digests.window` (the restart), which today's would
otherwise take the papers of. It still waits for the first sweep's tries, and drains as above,
before the parent ends: `litwatch digests write` run after it finds their Briefs written.

A step that raises keeps what it counted (`StepWorker._kept`); a step whose process is killed
mid-step, or whose database connection is lost as the gate settles it done, loses its counts
(taken back, it is tried again), and a step tried again counts its `--limit` afresh."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from litwatch.config import Config
from litwatch.core.work import (
    NIGHTLY,
    STEPS,
    Child,
    Outcome,
    Release,
    Waited,
    WorkItem,
    step,
    step_of,
)
from litwatch.gates.database import DatabaseGate, Named
from litwatch.gates.work import Done, Settled
from litwatch.jobs import steps
from litwatch.jobs.context import ModelRun, on_run
from litwatch.jobs.orchestrator import OrchestratorWorker, Turn
from litwatch.llm import ModelGate
from litwatch.llm.context import spending
from litwatch.store import digests as digests_store
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import runs
from litwatch.store import work as queue
from litwatch.store.calls import tally
from litwatch.store.work import CANCELLED

log = logging.getLogger(__name__)

OFF = "the schedule is off"  # why a fire runs nothing (`jobs.scheduler.unserved`)

# What keeps a scheduled fire from running: why, or None (`jobs.scheduler`).
type Check = Callable[[Turn], Awaitable[str | None]]


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _night(value: list[str] | None) -> tuple[datetime, datetime] | None:
    """A night given in the parent's scope (a test's): its start and deadline, or None."""
    return (
        None
        if value is None
        else (datetime.fromisoformat(value[0]), datetime.fromisoformat(value[1]))
    )


async def _inputs(turn: Turn, config: Config, models: ModelGate) -> dict[str, Any]:
    """The night's inputs, as its first turn fixes them from the parent's scope (the CLI's
    flags; a test's `night` and `today`) and the clock: its window, its digest day, the night's
    first run, its deadline and, when it batches, its batch deadline."""
    o = turn.item.scope
    until = datetime.now(UTC)
    since = until - timedelta(days=o.get("days") or config.intake.window_days)
    night = _night(o["night"]) if "night" in o else config.schedule.night(until)
    today = o.get("today") or until.astimezone(config.schedule.zone).date().isoformat()
    first = until
    if night:  # a run started in the night's window waits for the passes since its first run
        first = await runs.first_since(turn.unit, "nightly", night[0]) or until
    # Outside the night's window, its own start: past, so it sends no batch, and a dead run's
    # batch it asks again is cancelled at once and waited for (`batches.DRAIN`).
    deadline = night[1] if night else until
    batching = night is not None and models.can_batch and deadline > until
    return {
        "since": since.isoformat(),
        "until": until.isoformat(),
        "today": today,
        "first": first.isoformat(),
        "deadline": deadline.isoformat(),
        "night_deadline": night[1].isoformat() if night else None,
        "batch_until": deadline.isoformat() if batching else None,
        "limit": o.get("limit"),
        "fetch": o.get("fetch", True),
        "digests": o.get("digests", True),
    }


def body(config: Config, models: ModelGate, check: Check | None = None) -> Callable[[Turn], Any]:
    """The nightly's turns, through `models`, the process's Model gate. A scheduled fire's
    first turn ends it unrun when `check` says why (served already, too late)."""

    async def nightly(turn: Turn) -> list[dict[str, Any]]:
        fixed = "inputs" in turn.item.scope
        if not fixed and check is not None and (why := await check(turn)) is not None:
            log.info("nightly %s: not run, %s", turn.item.key, why)
            return [{"say": f"not run: {why}"}]
        night = await turn.fixed("inputs", lambda: _inputs(turn, config, models))
        window = (datetime.fromisoformat(night["since"]), datetime.fromisoformat(night["until"]))
        run_id = await turn.run("nightly", window)
        scope = {"run_id": run_id, "night": night}
        done: list[Child] = []
        names = [*(("intake",) if night["fetch"] else ()), "classify", "analyse", "grade"]
        for name in names:
            done.append(await turn.step(name, scope, work=step(name)))
        # Fixed before the passes step is submitted, which opens the night's dispatch until it.
        graded = done[-1]
        cut = await turn.fixed("cutoff", lambda: _cutoff(turn, config, night, graded))
        passes = {**scope, "cutoff": cut}
        done.append(await turn.step("passes", passes, work=step("passes")))
        if (done[-1].result or {}).get("texts", True):
            await _waited(turn, run_id, night, datetime.fromisoformat(cut))
        elif night["digests"]:  # no archive, no pass worked: released at once, with none
            await turn.until("texts", _none, deadline=datetime.fromisoformat(cut))
        if night["digests"]:
            done.append(await turn.step("digests", scope, work=step("digests")))
        return await _close(turn, run_id, done)

    return nightly


async def _waited(turn: Turn, run_id: int, night: dict[str, Any], cutoff: datetime) -> None:
    """The night's waits on its passes (D2), each live (`Turn.until`) and released by `cutoff`
    at the latest: the first sweep's tries (`tries`), then, with digests, the digests' passes
    (`texts`), dispatch going on until then; then, if the cutoff stopped either, the drain.
    When the digests go on with passes they wait for not run, the turn after the drain fixes
    how many (`wait_ended`) and counts it on the night's run (`digest_wait_ended`), in its unit:
    a close by cancel, failure or rollback keeps it."""
    unit, parent, digests = turn.unit, turn.item.id, night["digests"]
    first = datetime.fromisoformat(night["first"])

    async def idle() -> bool:
        return await fulltext_store.night_idle(unit, parent)

    async def swept(w: Waited) -> None:
        on = digests and w.released == Release.CHILDREN
        await fulltext_store.first_swept(unit, parent, dispatch=on)

    async def texts_over() -> bool:
        return await idle() and not await digests_store.waiting_passes(unit, first)

    async def closed(_: Waited) -> None:
        await fulltext_store.close_dispatch(unit, parent)

    tries = await turn.until("tries", idle, deadline=cutoff, released=swept)
    texts = None
    if digests:
        texts = await turn.until("texts", texts_over, deadline=cutoff, released=closed)
    stopped = [w for w in (tries, texts) if w is not None and w.released == Release.DEADLINE]
    if not stopped:
        return
    await _drained(turn)
    if texts is None or texts.released != Release.DEADLINE:
        return

    async def left() -> int:
        found = await digests_store.waiting_passes(unit, first)
        if found > 0:  # some passes still running: the digests go on
            await runs.add_counts(unit, run_id, {"digest_wait_ended": 1})
        return found

    await turn.fixed("wait_ended", left)


async def _cutoff(turn: Turn, config: Config, night: dict[str, Any], graded: Child) -> str:
    """The digests' cutoff (`steps.cutoff`), measured from the grade step's recorded end."""
    ended = await queue.ended_at(turn.unit, graded.id)
    assert ended is not None  # a step is returned once it ended
    batching = night["batch_until"] is not None
    deadline = _time(night["night_deadline"])
    return steps.cutoff(config, deadline, batching, ended).isoformat()


async def _none() -> bool:
    return True


async def _drained(turn: Turn) -> None:
    """Once the cutoff stopped a wait on the night's passes, the drain: a live wait, with no
    deadline, for the tries of the night still under way (`night_flying`), as no try of the night
    starts past the cutoff: through their batches' cancelling and the normal calls those hand
    on to (the Model gate bounds those). One that failed, its pass parked for a later retry, is
    under way no longer. With none under way when it is first reached, none."""
    unit, parent = turn.unit, turn.item.id

    async def landed() -> bool:
        return not await fulltext_store.night_flying(unit, parent)

    if await queue.read_wait(unit, parent, "drain") is None and await landed():
        return
    await turn.until("drain", landed, deadline=None)


def _counts(children: Sequence[Child]) -> Counter[str]:
    """What the nightly's steps counted, summed from their results."""
    total: Counter[str] = Counter()
    for c in children:
        if isinstance(c.result, dict) and isinstance(c.result.get("counts"), dict):
            total.update({k: v for k, v in c.result["counts"].items() if isinstance(v, int)})
    return total


async def _close(turn: Turn, run_id: int, done: Sequence[Child]) -> list[dict[str, Any]]:
    """In the unit that ends the parent: close its run with what its steps counted, its error
    naming the steps that failed, and release the jobs on tonight's run. Returns what the CLI's
    command shows."""
    counts = _counts(await turn.children())
    failed = [f"{step_of(c.kind)} failed: {c.error}" for c in done if c.outcome == Outcome.FAILED]
    await runs.add_counts(turn.unit, run_id, dict(counts))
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
    still open were asked to cancel with it (`store.work.cancel`); its dispatch closed with the
    cancel (`store.work.dispatch_ctes`), and its tries under way go on, on its run."""
    if turn.run_id is None:
        await jobs_store.release(turn.unit)
        return [{"say": "cancelled before its run opened"}]
    counts = _counts(await turn.children())
    await runs.add_counts(turn.unit, turn.run_id, dict(counts))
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
        counts = _counts(await turn.children())
        message = f"nightly failed: {type(error).__name__}: {error}"
        await runs.add_counts(turn.unit, turn.run_id, dict(counts))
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
    Orchestrator's (`jobs.orchestrator`), its unit opened with the item's `locks`."""

    def __init__(
        self, db: DatabaseGate, config: Config, models: ModelGate, check: Check | None = None
    ) -> None:
        self.db, self.body = db, body(config, models, check)

    async def __call__(self, item: WorkItem) -> Settled:
        turns = OrchestratorWorker(
            self.db, self.body, locks=locks(item), finish=failed, cancel=cancelled
        )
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
    db: DatabaseGate, config: Config, models: ModelGate, check: Check | None = None
) -> NightlyWorker:
    """The Worker of a nightly's parents, scheduled (with `check`) or the CLI's."""
    return NightlyWorker(db, config, models, check)


class StepWorker:
    """Runs the nightly's step `name` on its Service (`jobs.steps`), its calls through `models`
    under the night's deadline, journalled on the parent's run, its counts its result
    (`steps.timed`). `archived`: an archive reads the passes' texts, so the passes step says
    so, and the nightly waits for their first tries and the digests for them."""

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
        """A step that raised (it ends failed, is tried again or was cancelled) adds what it
        recorded to its run's counts itself, in a unit of its own, as the nightly closed its run
        with them whatever happened: it ends with no result for the close to sum. A failure
        here is logged, and those counts are lost, as a process killed mid-step loses them."""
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
                await steps.collect(db, config, run, datetime.fromisoformat(night["since"]))
            case "classify":
                await steps.classify(db, config, run, limit)
            case "analyse":
                await steps.analyse(db, config, run, limit)
                await steps.retry_links(db, config)
            case "grade":
                await steps.grade(db, config, run, limit)
            case "passes":
                assert item.parent is not None  # a step is its nightly's child
                passes = steps.Night(item.parent, self.archived)
                await steps.text_passes(db, config, run, night=passes)
                return {"texts": self.archived}
            case "digests":
                await steps.write_digests(db, config, run, date.fromisoformat(night["today"]))
                await run.gateway.settle()  # its batches, a dead run's it took over included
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
