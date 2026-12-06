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

An automatic text pass, while a nightly has started, is claimed only by the night's open
dispatch (docs/plans/a3-lanes.md, D2; `store.fulltext.decide`): its try is stamped with the night
and keeps it, a claim taking a lost one over included. The try journals its calls on the night's
run and, while the night batches, in its batches, its pass claimed until that deadline (and the
batches' drain) is past, and its outcome goes on the night's run with its pass write
(`store.fulltext.counted`); a call of a try taken over still looks for the batch the earlier try
left. One the night's dispatch does not take now (closed, or its `--limit` spent) waits and
looks again; once the night has ended, on its run, whose calls the item then retallies.

A pass awaiting its text is tried again after `TEXT_WAIT`, and a Deep pass the service failed
after its pause, as the same item. An item whose
try raised (but for a lost database, which the gate tries again) is failed, and its pass's next
try submitted for when its claim lapses."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta

from litwatch import fulltext
from litwatch.archive import ArchiveClient
from litwatch.config import Config
from litwatch.core.fulltext import LEASE, TEXT_WAIT
from litwatch.core.work import WorkItem
from litwatch.feedback import word
from litwatch.fulltext import deep as deep_passes
from litwatch.gates.database import DatabaseGate
from litwatch.gates.work import Later, database_lost
from litwatch.integrations.deep import Deep
from litwatch.jobs.context import ModelRun, on_run
from litwatch.llm import ModelGate
from litwatch.llm.batches import DRAIN
from litwatch.llm.context import spending
from litwatch.store import fulltext as store_
from litwatch.store import integrations as cards
from litwatch.store import runs
from litwatch.store.calls import tally
from litwatch.store.fulltext import Claimed, Decision


def _unclaimed(decision: Decision) -> Later | None:
    """What follows for an item that did not claim its pass (`store.fulltext.decide`): the end
    of another owner's claim; when only a night's dispatch claims it and does not now, due
    again at once, its `routed` need keeping it untaken until the dispatch claims it, and the
    night's first sweep seeing it due (`store.fulltext.night_idle`); else nothing to do (one no
    night of a `nights_only` Worker's claims included)."""
    if decision.held_until is not None:
        return Later(decision.held_until)
    if decision.held_back:
        return Later(datetime.now(UTC))
    return None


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
    closed retallies the run's calls, which the close could not see (its outcome went on the
    run with its pass write, `store.fulltext.counted`)."""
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
    with which the gate tries the item again itself; the calls it made on a nightly's `run`
    closed meanwhile retallied (`_retally`)."""
    try:
        yield
    except Exception as exc:
        if not database_lost(exc):
            async with db.write(f"{item.kind} pass: tried again") as unit:
                await store_.submit(unit, c.id, c.lease_until)
            await _retally(db, run)
        raise


class TextPassWorker:
    """Works text passes, reading their texts from `archive`, through `models`, the process's
    Model gate. With `nights_only` (the schedule off: only a CLI nightly runs), an automatic
    pass only on a night's account (`store.fulltext.decide`), the owner's at once; another
    automatic one ends with nothing done, and the startup sweep of a `serve` with the schedule
    on submits it again."""

    def __init__(
        self,
        db: DatabaseGate,
        config: Config,
        archive: ArchiveClient,
        models: ModelGate,
        *,
        nights_only: bool = False,
    ) -> None:
        self.db, self.config, self.archive, self.models = db, config, archive, models
        self.nights_only = nights_only

    async def sweep(self) -> None:
        """Make sure each text pass a claim can take has an item."""
        await _sweep(self.db, deep=False)

    async def __call__(self, item: WorkItem) -> Later | None:
        batching = _wide if self.models.can_batch else None
        async with self.db.write("claim a text pass") as unit:
            decision = await store_.decide(
                unit, int(item.key), LEASE, batching=batching, nights_only=self.nights_only
            )
        if (c := decision.claimed) is None:
            return _unclaimed(decision)
        night = c.night
        run = None if night is None else on_run(self.db, self.models, night.run_id)
        until = None if night is None or batching is None else night.batch_until
        with spending(deadline=until) if until is not None else nullcontext():
            async with _tried_again(self.db, item, c, run):
                done = await fulltext.wave(
                    self.db, self.config, self.archive, [c], run=run, models=self.models
                )
        await _retally(self.db, run)
        return _awaiting(done["awaiting_text"] > 0)


def _wide(until: datetime) -> timedelta:
    """How long a night's try is claimed for while its night batches: past the batch deadline
    `until`, and its drain, by a lease (`fulltext.work` claims a re-run's so)."""
    return LEASE + DRAIN + max(until - datetime.now(UTC), timedelta(0))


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
