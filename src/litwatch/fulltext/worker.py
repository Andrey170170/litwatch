"""The Workers of full-text and Deep passes (docs/plans/a2-work-gate.md, P2): each work item of
kind `fulltext` or `deep` is one try of one pass of the regular queue, keyed by the pass's id
(`store.fulltext`, which submits them).

An item decides what to do with its pass under the pass's row lock, waiting for a unit that
holds it (a settle relabelling it), and claims it there as every worker does, with the pass's
own lease (`store.fulltext.decide`); it works it as the queue's workers did: a text pass as a
wave of one on a `fulltext` run of its own, a Deep pass as one job on the deep service. A pass
it does not claim says what follows:
- one another owner holds (`litwatch fulltext`, or a process gone whose claim has not lapsed):
  the item waits until that claim's lease ends, and then takes it over or finds it done;
- one held back while the deep service is paused: the item waits and looks again;
- one done, gone, or no longer the regular queue's: there is nothing to do.

A text pass a nightly took on has a record of the night's (docs/plans/a3-lanes.md, D2;
`store.fulltext`). As an item claims the pass, the night's standing with it is decided once and
kept on the item (`store.fulltext.standing`, `attribute`): while the night is open to it (its
cutoff ahead) and has routed its records, the try journals its calls on the night's run and,
under the night's batch deadline, in its batches, its pass claimed until that deadline (and the
batches' drain) is past; an item taken back while that try is under way keeps it, and its call
still looks for the batch the earlier try left. A fresh try past the cutoff is an ordinary one.
The try's outcome is counted on the record in the unit that records it (`store.fulltext.tried`),
and the night's close sums those; once the night has ended, on its run, whose calls the item
then retallies.
A record the owner's cancel ended as the try read its text (`store.fulltext.cancelled`, looked
at again before the first call) sends no call on the night's run: with the schedule off its pass
is given back unrun; with it on, the try goes on as an ordinary one, off the night's run and
deadline.

A pass awaiting its text is tried again after `TEXT_WAIT`, and a Deep pass the service failed
after its pause, as the same item. An item whose
try raised (but for a lost database, which the gate tries again) is failed, and its pass's next
try submitted for when its claim lapses."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from litwatch import fulltext
from litwatch.archive import ArchiveClient
from litwatch.config import Config
from litwatch.core.fulltext import LEASE, TEXT_WAIT
from litwatch.core.work import Outcome, WorkItem
from litwatch.feedback import word
from litwatch.fulltext import deep as deep_passes
from litwatch.gates.database import DatabaseGate, LeaseLostError
from litwatch.gates.work import Done, Later, Settled, database_lost
from litwatch.integrations.deep import Deep
from litwatch.jobs.context import ModelRun, on_run
from litwatch.llm import ModelGate
from litwatch.llm.batches import DRAIN
from litwatch.llm.context import spending
from litwatch.store import fulltext as store_
from litwatch.store import integrations as cards
from litwatch.store import runs
from litwatch.store import work as queue
from litwatch.store.calls import tally
from litwatch.store.fulltext import Claimed, Decision


def _unclaimed(decision: Decision) -> Later | None:
    """What follows for an item that did not claim its pass (`store.fulltext.decide`): the end
    of another owner's claim; else nothing to do."""
    return None if decision.held_until is None else Later(decision.held_until)


async def _sweep(db: DatabaseGate, *, deep: bool) -> None:
    """Make sure each pass a claim can take, of Deep ones with `deep`, has an item, keeping
    one it has as it stands: each in a unit of its own, which locks the pass and looks at it
    again (`store.fulltext.submit_open`)."""
    kind = "deep" if deep else "text"
    async with db.read(f"{kind} passes: open") as unit:
        found = await store_.open_ids(unit, deep=deep)
    for pass_id in found:
        async with db.write(f"{kind} passes: sweep") as unit:
            await store_.submit_open(unit, pass_id, deep=deep)


async def _retally(db: DatabaseGate, run: ModelRun | None) -> None:
    """Under the run's `retally` lock: a try on a nightly's run that ended once the run had
    closed retallies the run's calls, which the close could not see (its counts went on the run
    with its outcome, `store.fulltext.tried`)."""
    if run is None:
        return
    async with db.write("text pass: retally", locks=[("retally", run.run_id)]) as unit:
        if await runs.closed(unit, run.run_id):
            await tally(unit, run.run_id)


@asynccontextmanager
async def _tried_again(
    db: DatabaseGate, item: WorkItem, c: Claimed, run: ModelRun | None = None
) -> AsyncGenerator[None]:
    """Submit the pass's next try for when its claim lapses if the block raises, as every
    submission of a pass's item is made (`store.fulltext.submit`), but for a lost database,
    with which the gate tries the item again itself; the try counts as its pass's first this
    night (`store.fulltext.tried`, outcome none), as its next is not due before the claim
    lapses; the calls it made on a nightly's `run` closed meanwhile retallied (`_retally`)."""
    try:
        yield
    except Exception as exc:
        if not database_lost(exc):
            async with db.write(f"{item.kind} pass: tried again") as unit:
                await store_.submit(unit, c.id, c.lease_until)
                await store_.tried(unit, c, None)
            await _retally(db, run)
        raise


class TextPassWorker:
    """Works text passes, reading their texts from `archive`, through `models`, the process's
    Model gate. With `adopted_only` (the schedule off: only a CLI nightly runs), only those a
    nightly stands for (`store.fulltext.standing`), decided as each try claims its pass, routed
    or not; another ends with nothing done, and the startup sweep of a `serve` with the
    schedule on submits it again."""

    def __init__(
        self,
        db: DatabaseGate,
        config: Config,
        archive: ArchiveClient,
        models: ModelGate,
        *,
        adopted_only: bool = False,
    ) -> None:
        self.db, self.config, self.archive, self.models = db, config, archive, models
        self.adopted_only = adopted_only

    async def sweep(self) -> None:
        """Make sure each text pass a claim can take has an item."""
        await _sweep(self.db, deep=False)

    async def __call__(self, item: WorkItem) -> Done | Later | Settled | None:
        async with self.db.write("claim a text pass") as unit:
            standing = await store_.standing(unit, item)
            if standing is None and self.adopted_only:
                if not await queue.end(unit, item, Outcome.DONE):
                    raise LeaseLostError(f"end of work item {item.id}: its lease is lost")
                return Settled()
            # Before the night routes its records, an attempt it stands for (the owner's pass)
            # runs as ordinary work.
            night = standing if standing is not None and standing.routed else None
            until = self._batch_until(night)
            lease = LEASE
            if until is not None:
                lease += DRAIN + max(until - datetime.now(UTC), timedelta(0))
            decision = await store_.decide(unit, int(item.key), lease)
            if decision.claimed is not None:
                await store_.attribute(unit, item.id, night)
            if decision.claimed is None and decision.held_until is None:
                # Nothing to do: the item ends in the unit that ended the pass's records.
                if not await queue.end(unit, item, Outcome.DONE):
                    raise LeaseLostError(f"end of work item {item.id}: its lease is lost")
                return Settled()
        if (c := decision.claimed) is None:
            return _unclaimed(decision)
        run = None
        if night is not None:
            run, c = on_run(self.db, self.models, night.run_id), replace(c, night=night.record)
        cancelled = False
        async with _tried_again(self.db, item, c, run):
            done, texts = await fulltext.read_wave(self.db, self.config, self.archive, [c], run=run)
            if texts and night is not None:  # looked at again before the first call
                async with self.db.read("text pass: still the night's") as unit:
                    cancelled = await store_.cancelled(unit, night.record)
        if cancelled and self.adopted_only:  # given back unrun
            async with self.db.write("text pass: given back") as unit:
                await store_.release(unit, c)
                if not await queue.end(unit, item, Outcome.DONE):
                    raise LeaseLostError(f"end of work item {item.id}: its lease is lost")
            return Settled()
        if cancelled:  # an ordinary try now, off the night's run and deadline
            run, until = None, None
            texts = [replace(a, claimed=replace(a.claimed, night=None)) for a in texts]
        batching = spending(deadline=until) if until is not None else nullcontext()
        async with _tried_again(self.db, item, c, run):
            with batching:
                written = await fulltext.write_wave(
                    self.db, self.config, texts, run=run, models=self.models
                )
        done.update(written)
        await _retally(self.db, run)
        if done["awaiting_text"] > 0:
            return _awaiting(True)
        return Done(result={"counts": dict(done)})

    def _batch_until(self, night: store_.Standing | None) -> datetime | None:
        """The batch deadline the night's record lends the pass, while some provider batches:
        ahead, the try's calls go in the night's batches; passed, a call still looks for the
        batch an earlier try left (a try taken back after a restart) before it goes as a normal
        call. Else None."""
        if night is None or not self.models.can_batch:
            return None
        return night.batch_until


class DeepPassWorker:
    """Works Deep passes on the deep service `deep`, reading their texts from `archive`."""

    def __init__(
        self, db: DatabaseGate, config: Config, archive: ArchiveClient, deep: Deep
    ) -> None:
        self.db, self.config, self.archive, self.deep = db, config, archive, deep

    async def sweep(self) -> None:
        """Make sure each Deep pass a claim can take has an item."""
        await _sweep(self.db, deep=True)

    async def __call__(self, item: WorkItem) -> Later | None:
        if until := await deep_passes.paused(self.db):
            return Later(until)
        async with self.db.write("claim a deep pass") as unit:
            decision = await store_.decide(unit, int(item.key), self.deep.lease, deep=True)
            # A pass with an attempt open has started: its job is followed whatever the paper
            # wants.
            c = decision.claimed
            attempt = await cards.open_attempt(unit, c.id) if c else None
        if c is None:
            return _unclaimed(decision)
        async with _tried_again(self.db, item, c):
            why = await deep_passes.work_one(
                self.db, self.archive, self.deep, c, attempt, word.rules(self.config)
            )
        if why == "card_service_failed":  # the pass waits out the pause the others wait out
            return Later(await deep_passes.paused(self.db) or datetime.now(UTC))
        return _awaiting(why == "awaiting_text")


def _awaiting(waits: bool) -> Later | None:
    """A try that left its pass awaiting its text (`waits`) is tried again after
    `TEXT_WAIT`."""
    return Later(datetime.now(UTC) + TEXT_WAIT) if waits else None
