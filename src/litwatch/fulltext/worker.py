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

A text pass's try not the owner's taken while a nightly batches runs to the night's batch
deadline (docs/plans/a3-lanes.md, D2): its take decided so, outside the passes lane's capacity,
and its lease carries it (`WorkItem.batch_until`, kept when the item is taken back after its
process died). The Worker reads it there, never the night: it claims the pass until that
deadline, and the batches' drain, is past, and sends its calls in the batches for it, on a
`fulltext` run of its own as every try's. A claim that takes over a pass a try sent in batches
left (its process gone) finds the batch the earlier try left. A try admitted so whose pass the
owner asked for before it claimed it is admitted again at once, as the owner's: its gate puts it
back, the deadline dropped and its class the owner's (`store.work.again`). Such a try sends only
batched calls: one that would go as a normal call (a fallback rung that does not batch, a batch
that would not take it, the deadline past) gives its pass back unworked and is put back to take
the lane's ordinary admission first (`llm.context.NeedsAdmission`, `store.work.NORMAL_CALLS`).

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
from litwatch.llm import ModelGate
from litwatch.llm.batches import DRAIN
from litwatch.llm.context import NeedsAdmission, spending
from litwatch.store import fulltext as store_
from litwatch.store import integrations as cards
from litwatch.store import work as queue
from litwatch.store.fulltext import Claimed, Decision


def _unclaimed(decision: Decision) -> Later | None:
    """What follows for an item that did not claim its pass (`store.fulltext.decide`): the end
    of another owner's claim; else nothing to do."""
    if decision.held_until is not None:
        return Later(decision.held_until, reason="hold")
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


@asynccontextmanager
async def _tried_again(db: DatabaseGate, item: WorkItem, c: Claimed) -> AsyncGenerator[None]:
    """Submit the pass's next try for when its claim lapses if the block raises, as every
    submission of a pass's item is made (`store.fulltext.submit`), but for a lost database,
    with which the gate tries the item again itself."""
    try:
        yield
    except Exception as exc:
        if not database_lost(exc) and not isinstance(exc, NeedsAdmission):
            async with db.write(f"{item.kind} pass: tried again") as unit:
                await store_.submit(unit, c.id, c.lease_until)
        raise


class TextPassWorker:
    """Works text passes, reading their texts from `archive`, through `models`, the process's
    Model gate. With `nights_only` (the schedule off: only a CLI nightly runs), a pass not the
    owner's and not started only while a nightly runs (`store.fulltext.decide`), the owner's and
    a started one at once; another ends with nothing done, and the next nightly's passes step,
    or the startup sweep of a `serve` with the schedule on, submits it again."""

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
        until = item.batch_until
        lease = LEASE if until is None else _wide(until)
        async with self.db.write("claim a text pass") as unit:
            decision = await store_.decide(
                unit, int(item.key), lease, nights_only=self.nights_only, batched=until is not None
            )
        if decision.again:  # the owner's now: admitted again, as theirs
            return Later(datetime.now(UTC), reason="turn")
        if (c := decision.claimed) is None:
            return _unclaimed(decision)
        batched = spending(deadline=until, normal=False) if until is not None else nullcontext()
        try:
            with batched:
                async with _tried_again(self.db, item, c):
                    done = await fulltext.wave(
                        self.db,
                        self.config,
                        self.archive,
                        [c],
                        models=self.models,
                        batched=until is not None,
                    )
        except NeedsAdmission:  # its next take is admitted as the lane's, its calls normal
            async with self.db.write("text pass: normal calls") as unit:
                await store_.release(unit, c, ready=True)  # it had its text; it goes on
                await queue.merge_scope(unit, item.id, {queue.NORMAL_CALLS: True})
            return Later(datetime.now(UTC), reason="lane")
        return await _awaiting(self.db, c, done["awaiting_text"] > 0)


def _wide(until: datetime) -> timedelta:
    """How long a try sent in a night's batches claims its pass: past the batch deadline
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
            return Later(until, reason="provider")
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
            return Later(
                await deep_passes.paused(self.db) or datetime.now(UTC),
                reason="provider",
                failed=True,
            )
        return await _awaiting(self.db, c, why == "awaiting_text")


async def _awaiting(db: DatabaseGate, c: Claimed, waits: bool) -> Later | None:
    """A try that left its pass awaiting its text (`waits`) is tried again after
    `TEXT_WAIT`."""
    if not waits:
        return None
    async with db.read("text pass: archive status") as unit:
        failed = await store_.unavailable(unit, c.id)
    return Later(
        datetime.now(UTC) + TEXT_WAIT, reason="archive" if failed else "poll", failed=failed
    )
