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

The night takes on the text passes queued while it is open for them, from its first steps to
its digest cutoff, with one record each (docs/plans/a3-lanes.md, D2; `store.fulltext`), as
many automatic ones as `--limit` allows. An attempt of a recorded pass is given the night's
standing as it claims the pass, and keeps it (`store.fulltext.standing`, `attribute`): before
its cutoff, once the night has routed its records, the night's run and, while it batches, its
batch deadline, which runs it in the passes lane's uncapped sub-lane; a fresh attempt past the
cutoff is an ordinary one. A record counts what its pass's tries did, and ends with the pass.
The passes step reconciles the full-text queue, makes failed passes ready again (not those the
night's own attempts failed), takes on the passes open from before, and from then lends the
records their routing (`routed`; before it, an attempt runs as ordinary work, and an automatic
one waits for it). The digest cutoff is the night's deadline when it batches, else
`[digests] wait_minutes` from the grade step's end, a failed one's too, never past the night's
deadline (`jobs.steps.cutoff`), fixed in the parent's scope as grading ends, before the passes
step is submitted.

After the passes step the parent waits, until the cutoff, for the first try of each record
whose pass's attempt is running or due (`tries`, `store.fulltext.untried`; a wait on its
children's starts), as the nightly tried each due pass once before; digests or not. The digests
then wait for the records of the night's Briefs and Weight re-checks as an ordinary fan-in
(`texts`), released by their ends or at the cutoff; its members are the open records that stand
for it, kept in step as records are made and their passes change (`store.fulltext._oblige`).
When the cutoff stopped either wait, every record whose pass had an attempt under way at the
cutoff (`store.fulltext.in_flight`) may still finish: a third wait (`drain`) gives them until
the cutoff and `batches.DRAIN`, as long as a cancelled batch is waited for, before the night
goes on without them; one whose attempt went back to the queue meanwhile holds it to that bound.
Each wait's children are found once, as it is recorded, and read from its record after.

A step that fails does not stop the night: the later steps run on what exists, the digests are still
written, and the nightly ends done, its run's error naming the step. Its last turn closes the run
with the counts summed from its children's results, its steps' and its records' (a try recorded
after adds to the run itself), ends the records still open, and releases the jobs on tonight's
run (`store.jobs.release`), in the unit that ends the parent, under the `tonight` lock.

Without digests (`--no-digests`) the night neither waits for the digests' records nor writes
digests: a window's are written by `jobs.digests.window` (the restart), which today's would
otherwise take the papers of. It still waits for the first tries, and drains as above, before
the parent ends: `litwatch digests write` run after it finds their Briefs written.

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
    NIGHT_PASS,
    NIGHTLY,
    STEPS,
    Child,
    Outcome,
    Release,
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
from litwatch.llm.batches import DRAIN
from litwatch.llm.context import spending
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
        # Fixed before the passes step is submitted: no record is made past it (`store.fulltext.
        # _OPEN_NIGHT`), the step's first tries included.
        graded = done[-1]
        cut = await turn.fixed("cutoff", lambda: _cutoff(turn, config, night, graded))
        cutoff = datetime.fromisoformat(cut)
        passes = {**scope, "cutoff": cut}
        done.append(await turn.step("passes", passes, work=step("passes")))
        archived = (done[-1].result or {}).get("texts", True)  # else none is worked
        if archived:
            await turn.wait(
                "tries", lambda: fulltext_store.untried(turn.unit, turn.item.id),
                deadline=cutoff, started=True,
            )  # fmt: skip
        texts: list[Child] = []
        if night["digests"]:
            first = datetime.fromisoformat(night["first"])
            texts = await turn.wait(
                "texts", lambda: _waited(turn, first, archived=archived), deadline=cutoff
            )
        left = await _drained(turn, [c for c in texts if c.outcome is None], cutoff)
        if night["digests"]:
            done.append(await turn.step("digests", scope, work=step("digests")))
        return await _close(turn, run_id, done, len(left))

    return nightly


async def _waited(turn: Turn, first: datetime, *, archived: bool) -> list[Child]:
    """The records the digests' wait starts on (`store.fulltext.waited`): none when no archive
    reads their texts."""
    return await fulltext_store.waited(turn.unit, turn.item.id, first) if archived else []


async def _cutoff(turn: Turn, config: Config, night: dict[str, Any], graded: Child) -> str:
    """The digests' cutoff (`steps.cutoff`), measured from the grade step's recorded end."""
    ended = await queue.ended_at(turn.unit, graded.id)
    assert ended is not None  # a step is returned once it ended
    batching = night["batch_until"] is not None
    deadline = _time(night["night_deadline"])
    return steps.cutoff(config, deadline, batching, ended).isoformat()


async def _drained(turn: Turn, left: list[Child], cutoff: datetime) -> list[Child]:
    """Once the cutoff stopped a wait (the first tries', the digests'), the drain: a wait until
    the cutoff and `DRAIN` on every record whose pass had an attempt under way at the cutoff
    (`store.fulltext.in_flight`), as its record, once made, names them. Of `left`, the digests'
    wait's records it left open, those still open after. With no wait stopped by the cutoff,
    or nothing under way then, no drain."""
    waits = {w.name: w for w in await queue.waits(turn.unit, turn.item.id)}
    flying: Sequence[Child] = []
    if "drain" not in waits:
        stopped = [waits[n].released for n in ("tries", "texts") if n in waits]
        if Release.DEADLINE not in stopped:
            return left
        flying = await fulltext_store.in_flight(turn.unit, turn.item.id, cutoff)
        if not flying:
            return left
    drained = await turn.wait("drain", flying, deadline=cutoff + DRAIN)
    flown = {c.id for c in drained}
    still = {c.id for c in drained if c.outcome is None}
    return [c for c in left if c.id not in flown or c.id in still]


def _counts(children: Sequence[Child]) -> Counter[str]:
    """What the nightly's children counted, summed: its steps' results and its records'
    (`store.fulltext.tried`)."""
    total: Counter[str] = Counter()
    for c in children:
        if isinstance(c.result, dict) and isinstance(c.result.get("counts"), dict):
            total.update({k: v for k, v in c.result["counts"].items() if isinstance(v, int)})
    return total


async def _close(turn: Turn, run_id: int, done: Sequence[Child], left: int) -> list[dict[str, Any]]:
    """In the unit that ends the parent: close its run with what its children counted (and the
    wait's end, when the digests went on with passes open), its error naming the steps that
    failed, end its records still open, and release the jobs on tonight's run. Returns what the
    CLI's command shows."""
    counts = _counts(await turn.children())
    await queue.forgo(turn.unit, turn.item.id, NIGHT_PASS)
    if left:
        counts["digest_wait_ended"] = 1  # some passes still running: the digests went on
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
    children counted and the cancel as its error, and the jobs on tonight's run go. Its steps
    still open were asked to cancel with it, and its records ended, so its passes run as the
    regular queue's (`store.work.cancel`)."""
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
    with the failure and what its children counted, its records still open end, and the jobs on
    tonight's run go, rather than wait for the next nightly's close."""
    await queue.forgo(turn.unit, turn.item.id, NIGHT_PASS)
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
