"""The jobs Worker (docs/plans/jobs.md; docs/plans/a2-work-gate.md, P3): each work item of kind
`job` is one chunk of one job of the owner's queue, keyed by the job's id (`store.jobs`, which
submits it wherever the job becomes runnable). `litwatch serve` runs it under `[schedule]
enabled`.

A chunk works up to `CHUNK` papers. Its class is its job's kind's (`core.work.job`,
docs/plans/a3-lanes.md, P3): Process jobs and digests written again in the owner's lane, beside
the nightly, a digest written again holding `digests`, which a nightly holds to its end;
re-runs and replays in the background lane, during a night too, behind it in line (pipeline.md,
section 10). The chunk claims its job, the
job's row locked, and works it. One whose look before the claim fails ends as a chunk's error
does: the job failed, or, that not recorded, the chunk kept to look again. Each write to the
job's row arranges its next chunk in its own unit (`store.jobs.arrange`), so the chunk's item
ends with the decision of the job's last write; an error the chunk's own handling did not
record fails the job, which arranges none. One chunk of each kind of job runs at a time (each
holds its kind), and the due one most urgent goes first: Process jobs and digests written again
(the owner waits on them), then the oldest in the queue.

Each time this process runs a job, from its first chunk to its end, is one run of kind `job`,
however many chunks that takes: the Worker keeps it open between them, and it is alive while its
latest chunk's claim holds its lease (`store.runs.ALIVE`). A chunk whose item was taken back (its
process died), or that another process ran meanwhile, runs again on a run of its own (the job's
`run_id` names its latest), and its steps pick only what is still due; a run this process kept
for a job that moved on is closed, but never while a chunk of that job runs here, which may
still record on it (its failure, say). What this process keeps (`open`, `starting`, `active`)
changes under one short lock, held across no I/O. Closing a run only records it: a failure
there is logged. A
chunk that loses the database, or a deadlock or a serialization conflict, raises it, and the
gate tries the item again; its other errors end the job failed.

A Process job runs the nightly's own step Services (`jobs.steps`: classification, analysis,
grading) on its papers only, inline; each recorded result settles its paper as in the nightly,
one the nightly recorded first dropped (record once), and the passes it queued are
then worked by their work items, as the owner's requests (`feedback.word.settle_many`).
A job is done once its papers have no step left failed; else it fails, and settles when they
do (`store.jobs.settle_process`).

A re-run (`jobs.reruns`) grades its scope for its topic, or classifies it again and grades what
it reaches for its class, then works the text passes it queued,
each chunk under the job's ceiling (`llm.context`): one ceiling for the job while this process
keeps its run, set as the run opens from what the job's runs spent, a charge still unknown
counted at its reservation (`store.jobs.spent`). One stopped by it waits on the owner as
`stopped`. A replay (`jobs.replays`) works its papers the same way under its ceiling, writing
the evaluation tables only. A digest written again (`jobs.digests.again`) is one chunk, and goes
first, as a Process job does.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from litwatch.archive import ArchiveClient
from litwatch.config import Config
from litwatch.core import FAILED_RUNS
from litwatch.core.work import WorkItem
from litwatch.feedback import word
from litwatch.gates.context import current_work
from litwatch.gates.database import DatabaseGate, LeaseLostError, WriteUnit
from litwatch.gates.work import Later, retryable
from litwatch.jobs import digests as digest_jobs
from litwatch.jobs import replays, reruns, steps
from litwatch.jobs.context import ModelRun, model_run
from litwatch.llm import ModelGate
from litwatch.llm.ceiling import Ceiling
from litwatch.llm.context import spending
from litwatch.quality import replay
from litwatch.store import failures
from litwatch.store import fulltext as fulltext_store
from litwatch.store import jobs as jobs_store
from litwatch.store import papers as papers_store
from litwatch.store import taxonomy as taxonomy_store
from litwatch.store.calls import EVAL

log = logging.getLogger(__name__)

CHUNK = 50  # papers a chunk takes, each chunk a claim of its own
# How long a chunk that cannot start (this process holding its most runs open) waits before it
# looks again.
WAIT = timedelta(seconds=30)
# The most runs this process holds open: re-runs whose passes await their text stay open while
# others run. Past it only the jobs it runs already and those the owner waits on start.
OPEN_MOST = 4


def failure(open_: dict[str, tuple[int, int]]) -> str | None:
    """Why a job whose papers have these failures left (`store.failures.open_on`) failed, or
    None: some paper's step failed, and the paper waits for the next run or, after three runs in
    a row, the owner."""
    failed = [
        f"{step} failed on {n}" + (" (waits on Needs you)" if stuck == n else "")
        for step, (n, stuck) in open_.items()
    ]
    return "; ".join(sorted(failed)) or None


def _retried(exc: BaseException) -> bool:
    """Whether the gate tries the chunk's item again for `exc` rather than the job failing: the
    database went away under it, a statement lost a conflict, or its lease is lost (the item
    is no longer this task's)."""
    return retryable(exc) or isinstance(exc, LeaseLostError)


@dataclass
class _Open:
    stack: AsyncExitStack
    run: ModelRun
    tried: set[str] = field(default_factory=set)  # a replay's papers this run has tried
    ceiling: Ceiling | None = None  # the job's, its chunks' calls reserve against, once set


async def _ended(unit: WriteUnit, job: dict[str, Any], error: str | None = None) -> None:
    """End the job, in `unit`, which holds its papers' settle locks, so an owner's action on
    them meanwhile settles the job after this: failed with `error`, or failed while a paper has
    a step left failed (one tried again with nothing due, since it waits for the owner, fails
    again), else done, or queued again when the owner acted on its paper while it ran
    (`store.jobs.finish`); a Process job whose paper was dropped meanwhile (dismissed or
    withdrawn) is discarded."""
    papers = job["scope"]["papers"]
    if job["kind"] == "process" and await papers_store.dropped(unit, papers[0]):
        state, why = "discarded", None
    else:
        why = error or failure(await failures.open_on(unit, papers, FAILED_RUNS))
        state = "failed" if why else "done"
    await jobs_store.finish(unit, job["id"], state, why)


class JobWorker:
    """Works the chunks of the owner's jobs through `db`, their calls through `models`, the
    process's Model gate; a re-run's text passes read from `archive` (without, the re-run
    stops)."""

    def __init__(
        self,
        db: DatabaseGate,
        config: Config,
        models: ModelGate,
        archive: ArchiveClient | None = None,
    ) -> None:
        self.db, self.config, self.models, self.archive = db, config, models, archive
        # The jobs this process runs, each with its run, there once the job names it (`link`).
        self.open: dict[int, _Open] = {}
        # The jobs claimed afresh here whose run is not open yet: they hold one of `OPEN_MOST`.
        self.starting: set[int] = set()
        # The jobs a chunk of which runs here now, whose runs are never evicted (`_evict`).
        self.active: set[int] = set()
        # Held while `open`, `starting` and `active` are read or changed, across no I/O.
        self.registry = asyncio.Lock()

    async def sweep(self) -> None:
        """Make sure each job that may run has its chunk's item, keeping one it has as it
        stands: each in a unit of its own, which locks the job's row and looks again."""
        async with self.db.read("jobs: open") as unit:
            found = await jobs_store.open_ids(unit)
        for job_id in found:
            async with self.db.write("jobs: sweep") as unit:
                await jobs_store.submit(unit, job_id, how="ensure")

    async def __call__(self, item: WorkItem) -> Later | None:
        waited = Later(datetime.now(UTC) + WAIT, reason="hold")
        job_id = int(item.key)
        async with self.registry:
            self.active.add(job_id)
        try:
            return await self._chunk_for(item, waited)
        except Exception as exc:
            if _retried(exc):
                raise
            try:
                await self._fail(job_id, exc)
            except Exception:
                # Its end not recorded, the job may still run: the chunk is kept, to try again.
                log.exception("jobs: job %s's failure could not be recorded", item.key)
                return Later(waited.at, reason="retry", failed=True)
            raise
        finally:
            async with self.registry:
                self.active.discard(job_id)

    async def _chunk_for(self, item: WorkItem, waited: Later) -> Later | None:
        await self._evict()
        return await self._claimed(item, waited)

    async def _claimed(self, item: WorkItem, waited: Later) -> Later | None:
        """Claim the item's job, its row locked, and work its chunk. A job claimed afresh holds
        one of `OPEN_MOST` (`starting`) from before any wait until its chunk ends, however the
        claim's unit ends, its commit included."""
        job_id = int(item.key)
        try:
            async with self.db.write("claim a job") as unit:
                job = await jobs_store.get(unit, job_id, lock=True)
                if job is None or not await jobs_store.may_run(unit, job):
                    if job is not None:
                        await jobs_store.arrange(unit, job_id)
                    return None  # ended, or not run, meanwhile: nothing to do
                if job["wake_at"] is not None and job["wake_at"] > datetime.now(UTC):
                    return Later(job["wake_at"], reason="schedule")
                async with self.registry:  # decided and reserved at once
                    mine = self._mine(job)
                    ours = len(self.open.keys() | self.starting) - (job_id in self.open)
                    first = job["kind"] in jobs_store.FIRST
                    if not mine and ours >= OPEN_MOST and not first:
                        return waited
                    if not mine:  # reserved before any wait: another kind's chunk counts it
                        self.starting.add(job_id)
                job = await jobs_store.claim(unit, job_id, afresh=not mine)
            if not mine:  # one this process kept for the job is no longer its run (stale)
                await self._close(job_id)
            await self._chunk_of(job, item)
        finally:
            async with self.registry:
                self.starting.discard(job_id)
        return None

    def _mine(self, job: dict[str, Any], found: _Open | None = None) -> bool:
        """Whether the run this process keeps for the job (`found`, by default the one kept now)
        is still the job's: running on it, no other process's chunk having run it since."""
        found = found or self.open.get(job["id"])
        return found is not None and job["state"] == "running" and job["run_id"] == found.run.run_id

    async def _evict(self) -> None:
        """Close the runs this process keeps for jobs that moved on without it (ended, put back,
        or run by another process since), so they hold none of its `OPEN_MOST`: each run it
        looked at, and only that one, if it is still the one kept (another kind's chunk may
        replace it meanwhile), and no chunk of its job runs here (`active`: one failing records
        its failure on it, `_close`). A run is kept only once its job names it (`_run_of`), so
        one being opened is never taken for a stale one."""
        async with self.registry:
            kept = {j: o for j, o in self.open.items() if j not in self.active}
        if not kept:
            return
        async with self.db.read("jobs: still ours") as unit:
            jobs = {j: await jobs_store.get(unit, j) for j in kept}
        for job_id, job in jobs.items():
            if job is None or not self._mine(job, kept[job_id]):
                await self._close(job_id, only=kept[job_id])

    async def _fail(self, job_id: int, exc: Exception) -> None:
        """Fail the job whose chunk raised `exc`, which its handling did not record, if it may
        still run, letting go of a re-run's passes, and close its run: so its chunk's item ends
        with no next chunk, rather than leaving it running with none, or retrying it for good."""
        log.exception("jobs: job %s's chunk failed", job_id)
        async with self.db.write("job failed", taxonomy="shared") as unit:
            failed = await jobs_store.fail(unit, job_id, f"{type(exc).__name__}: {exc}")
            if failed is not None and failed["kind"] == "rerun":
                await fulltext_store.release_job(unit, job_id)
        await self._close(job_id, exc)

    async def _chunk_of(self, job: dict[str, Any], item: WorkItem) -> None:
        match job["kind"]:
            case "rerun":
                await self._rerun(job, item)
            case "replay":
                await self._replay(job, item)
            case "digest":
                await self._digest(job, item)
            case _:
                await self._process(job, item)

    async def _process(self, job: dict[str, Any], item: WorkItem) -> None:
        try:
            after = await self._chunk(job, await self._run_of(job, item))
        except Exception as exc:
            if _retried(exc):
                raise
            log.exception("jobs: job %s failed", job["id"])
            await self._end(job, f"{type(exc).__name__}: {exc}")
            await self._close(job["id"], exc)
            return
        if after is None or after["done"] >= after["papers"]:  # no longer running, or ended
            await self._close(job["id"])

    async def _end(self, job: dict[str, Any], error: str | None = None) -> None:
        """End the job (`_ended`) in a unit of its own, under its papers' settle locks."""
        papers = job["scope"]["papers"]
        async with self.db.write("end job", taxonomy="shared", papers=papers) as unit:
            await _ended(unit, job, error)

    async def _finish(self, job: dict[str, Any], state: str, error: str | None = None) -> None:
        async with self.db.write(f"job {state}") as unit:
            await jobs_store.finish(unit, job["id"], state, error)

    async def _chunk(self, job: dict[str, Any], run: ModelRun) -> dict[str, Any] | None:
        """The job's next chunk of papers through classification, analysis and grading; returns
        the job as recorded after it. A paper whose text changed while the chunk ran (intake
        committed a new revision, as nothing excludes it now) keeps the chunk from counting as
        done, read under the papers' locks with its progress: its next chunk works the papers
        again, on their new text, the steps skipping what is recorded. The chunk that completes
        the job ends it in that same unit (`_ended`), under every one of its papers' locks, so
        no revision committed between the check and the end is missed."""
        papers = job["scope"]["papers"]
        ids = papers[job["done"] : job["done"] + CHUNK]
        work = current_work()
        assert work is not None  # the Process chunk runs under its work item's lease
        async with self.db.read("job: the papers' texts") as unit:
            began = await papers_store.revisions(unit, ids)
        await steps.classify(self.db, self.config, run, ids=ids, process_chunk=work.item)
        await steps.analyse(self.db, self.config, run, ids=ids, process_chunk=work.item)
        await steps.grade(self.db, self.config, run, ids=ids, process_chunk=work.item)
        last = job["done"] + len(ids) >= len(papers)
        locked = papers if last else ids
        async with self.db.write("job progress", taxonomy="shared", papers=locked) as unit:
            changed = await papers_store.revisions(unit, ids) != began
            done = job["done"] + (0 if changed else len(ids))
            after = await jobs_store.progress(unit, job["id"], done, counts=None)
            if after is not None and after["done"] >= after["papers"]:
                await _ended(unit, job)
        return after

    async def _ceiling(self, job: dict[str, Any], roles: tuple[str, ...]) -> Ceiling:
        """The job's ceiling while this process keeps its run: set once, as the run opens, to
        what is left of it after what its runs spent (`reruns.ceiling`), and the same object for
        each of its chunks here, so what a chunk reserved and spent counts in the next."""
        kept = self.open[job["id"]]
        if kept.ceiling is None:
            async with self.db.read("job ceiling") as unit:
                kept.ceiling = await reruns.ceiling(unit, self.config, job, roles)
        return kept.ceiling

    async def _rerun(self, job: dict[str, Any], item: WorkItem) -> None:
        """A re-run's next chunk. One that can no longer run (`reruns.gone`: its topic no longer
        followed and active, its class gone, or edited since) fails; one its ceiling stopped
        waits on the owner; one that ends lets go of the text passes it left (failed, or
        awaiting text too long) to the regular queue."""
        async with self.db.read("re-run: taxonomy") as unit:
            tree = await taxonomy_store.load(unit)
        thresholds = self.config.classification.thresholds
        if (why := reruns.gone(job, tree, thresholds)) is not None or tree is None:
            await self._end_rerun(job, "failed", why)
            await self._close(job["id"])
            return
        try:
            run = await self._run_of(job, item)
            # The item is the chunk, the ceiling the job's.
            with spending(ceiling=await self._ceiling(job, reruns.job_roles(job, tree))):
                chunk = await reruns.work(self.db, self.config, run, job, tree, self.archive, CHUNK)
        except Exception as exc:
            if _retried(exc):
                raise
            log.exception("jobs: re-run %s failed", job["id"])
            await self._end_rerun(job, "failed", f"{type(exc).__name__}: {exc}")
            await self._close(job["id"], exc)
            return
        match chunk.outcome:
            case "more":
                return
            case "waiting":  # its passes await their text, or its papers the night: others go first
                async with self.db.write("re-run waits") as unit:
                    await jobs_store.wait(unit, job["id"], datetime.now(UTC) + reruns.WAKE)
                return
            case "stopped":
                await self._finish(job, "stopped", chunk.where)
            case "done":
                await self._end_rerun(job, "failed" if chunk.failed else "done", chunk.failed)
        await self._close(job["id"])

    async def _replay(self, job: dict[str, Any], item: WorkItem) -> None:
        """A replay's next chunk, under its ceiling; one its ceiling stopped waits on the owner.
        Its run is an evaluation's: it observes nothing of the providers."""
        try:
            run = await self._run_of(job, item)
            tried = self.open[job["id"]].tried
            with spending(ceiling=await self._ceiling(job, replay.ROLES)):
                chunk = await replays.work(self.db, self.config, run, job, tried, CHUNK)
        except Exception as exc:
            if _retried(exc):
                raise
            await self._failed(job, exc)
            return
        match chunk.outcome:
            case "more":
                return
            case "stopped":
                await self._finish(job, "stopped", chunk.where)
            case "done":
                await self._finish(job, "done")
        await self._close(job["id"])

    async def _digest(self, job: dict[str, Any], item: WorkItem) -> None:
        """A failed digest written again (`jobs.digests.again`), in one chunk."""
        try:
            run = await self._run_of(job, item)
            state, why = await digest_jobs.again(
                self.db, run, job["scope"]["digest"], rules=word.rules(self.config)
            )
            async with self.db.write("digest job") as unit:
                await jobs_store.progress(unit, job["id"], 1, dict(run.tally()))
                await jobs_store.finish(unit, job["id"], state, why)
        except Exception as exc:
            if _retried(exc):
                raise
            await self._failed(job, exc)
            return
        await self._close(job["id"])

    async def _failed(self, job: dict[str, Any], exc: Exception) -> None:
        """End a job that raised as failed, with its error, and close its run with it."""
        log.exception("jobs: %s job %s failed", job["kind"], job["id"])
        await self._finish(job, "failed", f"{type(exc).__name__}: {exc}")
        await self._close(job["id"], exc)

    async def _end_rerun(self, job: dict[str, Any], state: str, error: str | None) -> None:
        """End the re-run and let go of its passes, in one unit, if it is still running."""
        async with self.db.write("end re-run", taxonomy="shared") as unit:
            if await jobs_store.finish(unit, job["id"], state, error):
                await fulltext_store.release_job(unit, job["id"])

    async def _run_of(self, job: dict[str, Any], item: WorkItem) -> ModelRun:
        """The run this process records the job's work on, of kind `job` (`eval` for a replay):
        opened at the job's first chunk here, kept across its chunks, each of whose items it is
        alive by. Its calls have no deadline, so send no batch; one a dead run left in a batch
        is answered from that batch if it has ended (`llm.gateway`). A replay's runs are
        evaluation runs: they observe nothing of the providers, and leave batches alone."""
        if (found := self.open.get(job["id"])) is not None:
            await self._link(job, item, found.run)
            return found.run
        stack = AsyncExitStack()
        kind = EVAL if job["kind"] == "replay" else "job"
        run = await stack.enter_async_context(
            model_run(self.db, kind, models=self.models, job_id=job["id"])
        )
        try:
            await self._link(job, item, run)
        except BaseException as exc:
            await stack.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        async with self.registry:
            self.open[job["id"]] = _Open(stack, run)  # kept once the job names it
        return run

    async def _link(self, job: dict[str, Any], item: WorkItem, run: ModelRun) -> None:
        async with self.db.write("job: the chunk's run") as unit:
            await jobs_store.link(unit, job["id"], item, run.run_id)

    async def _close(
        self, job_id: int, error: BaseException | None = None, *, only: _Open | None = None
    ) -> None:
        """Close the run this process keeps for the job, with the error that ended it: its own
        chunk's close, or, with `only`, an eviction's, if that run is still the one kept and no
        chunk of the job runs here (`active`), as decided under the registry's lock. It only
        records the run's end, the job's own writes having arranged what comes next, so a
        failure here (the database lost) is logged, and the run left open, no longer alive."""
        async with self.registry:
            found = self.open.get(job_id)
            if found is None or (only is not None and (found is not only or job_id in self.active)):
                return
            del self.open[job_id]
        try:
            if error is None:
                await found.stack.aclose()
            else:
                await found.stack.__aexit__(type(error), error, error.__traceback__)
        except Exception:
            log.exception("jobs: closing job %s's run failed", job_id)

    async def close(self, error: BaseException) -> None:
        """Close every run this process has open, as ended by `error` (the service stopping):
        their jobs stay running, and their chunks' items, given back, go on with them on runs
        of their own."""
        async with self.registry:
            found = list(self.open)
        for job_id in found:
            await self._close(job_id, error)
