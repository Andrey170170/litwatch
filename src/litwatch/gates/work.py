"""The Work gate (docs/specs/architecture/a2-work-gate.md; docs/plans/a2-work-gate.md, P1): it
admits work items, leases them to this process's Workers, renews and takes back their leases,
and records how each ended.

    gate = WorkGate(db)
    await gate.run({"fulltext": fulltext_worker, "deliver": deliver_worker})   # until cancelled

Work is submitted elsewhere, by `store.work.submit` in the submitter's own unit, of a class of
work its map declares (`core.work.DECLARED`). `run` takes what is due, the owner's level first,
as many items at once as each one's lane admits (`core.work.Lane`, its capacity in Postgres),
and among them only those whose holds conflict with nothing running (a kind's, a text pass's, an
integration's for deliveries) and whose needs hold. The run loop takes each claim through its
commit and hands it to a supervisor of its own, which owns it to the item's settling: it runs
the Worker in a task of its own under the work context (`gates.context`), where the item's lease
fences the task's write units (`gates.database`) and its gate calls are attributed to the item,
and it keeps the lease beating. A lease starts when its claim wins admission, and a claim whose
lease ran out before its Worker could start is given back. A renewal is bounded by the lease it
renews: one that fails, finds the lease lost, or does not confirm it before it lapses, cancels
the Worker, and whatever the Worker returns after that is ignored. An item whose lease expires
(its process died, or lost the database) is taken back and run again, by this process or
another.

A Worker returns how the item ended: `Done` (or None), `Later` to have it wait and run again,
or `Settled` when it settled the item itself, in its own unit (an Orchestrator's turn).
One that raises fails the item, with the cost a `TerminalError` carries, unless the database was
lost under it, or a statement lost a deadlock or a serialization conflict to another transaction
(`conflicted`): then the item is given back to be tried again, so a turn or a pass is never left
with no item to run it, after a delay that doubles with each such retry in a row (`backoff`),
logged as an error from the third on, so a database that stays away is neither hammered nor
retried in silence.
Settling needs the lease still live. A failed settling (the database lost) is logged, and the
item is left to its lease, so it is taken back once that lapses.

Stopping (`run` cancelled) has one path: each supervisor cancels its Worker, waits for it to
stop, and gives back the claim it still owns, and a claim whose commit the run loop was waiting
on is given back too; a settling under way finishes first.

The gate wakes when a submission or an item's settling is notified (LISTEN on its own
connection, `db.listen`), when an item's `not_before` comes or a lease is due to lapse, and on a
fallback poll that covers a dropped listener: a drop delays work and loses none.

Everything the gate does for itself (claims, leases, settling, the listener, its reads) is
attributed to the gate (`SYSTEM`) and runs outside any item's work context, so it is never
fenced, in units of the pool's share kept for it (`gates.database.Shares`): however many units
its Workers hold, a lease is renewed and an item taken or settled."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

import psycopg

from litwatch.core.work import Outcome, WorkItem
from litwatch.gates.context import Attribution, Work, attributed, working
from litwatch.gates.database import DatabaseGate, LeaseLostError, PoolTimeoutError, WriteUnit
from litwatch.store import work as queue

log = logging.getLogger(__name__)

# How long a lease lasts unrenewed. The heartbeat renews it every third of this, so a renewal
# kept waiting by an item's unit for seconds, or a database restart of a minute, loses
# nothing, while an item whose process died is taken back within this.
LEASE = timedelta(minutes=3)
# The fallback poll: the longest the gate sleeps without a notification.
POLL_SECONDS = 30.0
# How long the gate waits before looking again at work it found due but could not take (a row
# a unit holds, a claim a peer is making), and before registering again after the database
# was lost.
RETRY_SECONDS = 1.0
# How long retiring this process's `workers` row waits for a submission holding it, so a
# stopping gate's supervisors are not kept waiting on a command's unit.
RETIRE_WAIT = timedelta(seconds=5)
# The gate's own bookkeeping.
SYSTEM = Attribution.system("work gate")
# An item given back after a lost database or a lost conflict (`retryable`) waits before it is
# tried again: `RETRY_FIRST` the first time, double that each retry in a row, at most
# `RETRY_MOST`, so a database that stays away, or a pool that stays exhausted, is not tried
# every minute (2026-11-30: 292 tries in 5.5 hours). The wait runs from the give-back's commit.
RETRY_FIRST = timedelta(seconds=2)
RETRY_MOST = timedelta(minutes=5)
# From this retry in a row on, an item tried again is logged as an error: something is wrong
# for longer than a blip.
RETRY_ALARM = 3


def backoff(retries: int) -> timedelta:
    """How long an item waits before its `retries`th retry in a row (1 for the first)."""
    return min(RETRY_FIRST * 2 ** min(retries - 1, 16), RETRY_MOST)


@dataclass(frozen=True)
class Done:
    """The item did its work, spending `cost` dollars (None: unknown); `result`, a CLI
    command's outcome, is kept with the item, in the unit that ends it."""

    cost: Decimal | None = None
    result: Any = None


@dataclass(frozen=True)
class Later:
    """The item cannot run yet (its pass is held by another owner, say): it waits until `at`
    and runs again. A failed check counts even if the Worker supplies its own retry
    time. Only a known operational reason code is retained."""

    at: datetime
    reason: str | None = field(default=None, kw_only=True)
    failed: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class Settled:
    """The Worker settled its item itself, under its lease, in a unit of its own: an
    Orchestrator's turn (`jobs.orchestrator`), whose submissions commit with its end. Nothing is
    left for the gate to record."""


class TerminalError(Exception):
    """A Worker's item failed for good after spending `cost` dollars (None: unknown): raised,
    the item ends failed with its cost, as `Done` ends one done with it."""

    def __init__(self, message: str, cost: Decimal | None = None) -> None:
        super().__init__(message)
        self.cost = cost


type Result = Done | Later | Settled
# A Worker runs one item of its kind and says how it ended; None is `Done()`.
type Worker = Callable[[WorkItem], Awaitable[Result | None]]


@runtime_checkable
class Admitting(Protocol):
    """A Worker that keeps, in the unit that claims its item, what every try of it must read
    the same (`WorkGate._take`): a scheduled fire's first decision whether it runs
    (`jobs.nightly.NightlyWorker`). Returns the item as it now stands."""

    async def admitted(self, unit: WriteUnit, item: WorkItem) -> WorkItem: ...


# The database errors that say the database went away, whatever class psycopg gives them: an
# idle-in-transaction and a transaction timeout end the session (`InternalError`).
_SESSION_ENDED = ("25P03", "25P04")


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def failure(exc: BaseException) -> tuple[str, Decimal | None]:
    """How an item its Worker's `exc` failed ends: the error recorded, and the cost a
    `TerminalError` names (None: unknown)."""
    return _describe(exc), exc.cost if isinstance(exc, TerminalError) else None


def database_lost(exc: BaseException) -> bool:
    """Whether `exc` says the database went away under the work (its connection dropped, the
    server shut down or ended the session, the pool had none to give), not that a statement
    failed: such an item is tried again after a delay (`backoff`), not failed. A group of
    errors says so when each of them does."""
    if isinstance(exc, BaseExceptionGroup):
        return all(database_lost(e) for e in exc.exceptions)
    if isinstance(exc, PoolTimeoutError):
        return True
    if isinstance(exc, psycopg.Error) and exc.sqlstate in _SESSION_ENDED:
        return True
    if not isinstance(exc, psycopg.OperationalError):
        return False
    return exc.sqlstate is None or exc.sqlstate.startswith(("08", "57P"))


# The errors of a statement another transaction made fail, which succeeds when tried again: a
# deadlock it lost, a serialization conflict.
_CONFLICTS = ("40P01", "40001")


def conflicted(exc: BaseException) -> bool:
    """Whether `exc` says a statement lost a deadlock or a serialization conflict to another
    transaction: such an item is tried again, not failed. A group of errors says so when each
    of them does."""
    if isinstance(exc, BaseExceptionGroup):
        return all(conflicted(e) for e in exc.exceptions)
    return isinstance(exc, psycopg.Error) and exc.sqlstate in _CONFLICTS


class TryAgain(Exception):  # noqa: N818 - a request to the gate, not a failure of its own
    """A Worker asks for its item to be tried again, as a retryable error has it (`retryable`):
    what its failed end must write did not commit (a parent's `finish`), so the item stays open
    rather than end with that left undone. Its cause is the error that stopped it."""


def retryable(exc: BaseException) -> bool:
    """Whether the item `exc` ended is tried again, after a delay that grows with each retry
    in a row (`backoff`), rather than failed: the database was lost under it, or a statement
    lost a conflict (`database_lost`, `conflicted`), or its Worker asked (`TryAgain`); a group
    of errors when each of them is one of these (a task group's, the digests'). A command's
    item fails instead (`store.work.once`)."""
    if isinstance(exc, BaseExceptionGroup):
        return all(retryable(e) for e in exc.exceptions)
    return isinstance(exc, TryAgain) or database_lost(exc) or conflicted(exc)


def _reason(exc: BaseException) -> str:
    """A stable category for an observed failure. Never copy exception text."""
    if isinstance(exc, BaseExceptionGroup):
        reasons = {_reason(e) for e in exc.exceptions}
        return reasons.pop() if len(reasons) == 1 else "multiple"
    if isinstance(exc, PoolTimeoutError):
        return "pool_timeout"
    if database_lost(exc):
        return "database_lost"
    if conflicted(exc):
        return (
            "deadlock"
            if isinstance(exc, psycopg.Error) and exc.sqlstate == "40P01"
            else "serialization"
        )
    if isinstance(exc, TryAgain):
        return _reason(exc.__cause__) if exc.__cause__ is not None else "retry"
    return "worker"


async def _finished[T](task: asyncio.Task[T]) -> None:
    """Wait for `task` to finish, and for it alone: cancelled meanwhile, still wait, then raise."""
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise
    except Exception:
        pass  # the task's own error is its owner's to read


def _stop(handler: asyncio.Task, why: str) -> None:
    """Cancel `handler` unless it was cancelled already: a second cancel would cut its cleanup
    (its run's close, its claims' release) short. `why` is the cancellation's message, which a
    run it cuts off records as its error (`jobs.context.run_record`)."""
    if not handler.cancelling():
        handler.cancel(why)


async def _stop_when(cancelling: asyncio.Event, handler: asyncio.Task) -> None:
    """Cancel `handler` once its owner asked to cancel its item."""
    await cancelling.wait()
    _stop(handler, queue.CANCELLED)


def _cancelled(unit: WriteUnit, item: WorkItem) -> Awaitable[bool]:
    """End the item its owner cancelled, once its Worker has stopped, its lease live or not."""
    return queue.end(unit, item, Outcome.FAILED, error=queue.CANCELLED, live=False)


def _settled(handler: asyncio.Task) -> bool:
    """Whether the Worker settled its item itself (`Settled`)."""
    return (
        handler.done()
        and not handler.cancelled()
        and handler.exception() is None
        and isinstance(handler.result(), Settled)
    )


def _reap(item: WorkItem, handler: asyncio.Task) -> None:
    """Log the error a Worker stopped by the gate raised as it stopped, if it raised one."""
    if not handler.cancelled() and (error := handler.exception()) is not None:
        log.warning("work: %s %s (item %s) raised as it stopped", *_name(item), exc_info=error)


class WorkGate:
    """The work items of one database, as this process serves them. `lease` and `poll` are
    `LEASE` and `POLL_SECONDS` but in tests."""

    def __init__(
        self, db: DatabaseGate, *, lease: timedelta = LEASE, poll: float = POLL_SECONDS
    ) -> None:
        self.db, self.lease, self.poll = db, lease, poll
        self.listening = asyncio.Event()  # set while the listener is on
        self.registered = asyncio.Event()  # set once its `workers` row is written
        self._wake = asyncio.Event()
        self._waiting = False
        # Renewals cut off at their lease's end, kept until they have unwound.
        self._unwinding: set[asyncio.Task[bool | None]] = set()
        self._keys: Mapping[str, Collection[str]] | None = None  # as `run` was given them
        # The items running here, each with what is set when its owner asks to cancel it.
        self._running: dict[int, asyncio.Event] = {}
        # How many times in a row each item was tried again (`retryable`), until it is claimed
        # here once more. This sets backoff only. The independent operational
        # failure streak on the item survives restarts and includes failed Later checks.
        self._retries: dict[int, int] = {}
        self._retire: Callable[[], Awaitable[None]] | None = None  # while `run` serves

    @property
    def idle(self) -> bool:
        """Whether `run` sleeps with nothing to wake it yet."""
        return self._waiting and not self._wake.is_set()

    @asynccontextmanager
    async def _write(self, name: str) -> AsyncGenerator[WriteUnit]:
        """A unit of the gate's own bookkeeping."""
        with attributed(SYSTEM):
            async with self.db.write(f"work: {name}", work_gate=True) as unit:
                yield unit

    async def _take(
        self, kinds: list[str], workers: Mapping[str, Worker]
    ) -> tuple[WorkItem, float] | None:
        """Lease the next item of `kinds` that is due and admitted, if any, with a time on the
        event loop's clock no later than its lease's start: the lease runs from it. Its Worker,
        if `Admitting`, keeps what it decides in the same unit, so it commits with the claim."""
        async with self._write("take") as unit:
            claimed = await queue.take(unit, kinds, self.lease, self._keys)
            if claimed is None:
                return None
            since = asyncio.get_running_loop().time()
            item = await queue.stamp(unit, claimed, self.lease)
            if isinstance(worker := workers.get(item.kind), Admitting):
                item = await worker.admitted(unit, item)
            return item, since

    async def _unwound(self) -> None:
        """Wait for the renewals cut off at their lease's end (`_heartbeat`) to unwind."""
        await asyncio.gather(*self._unwinding, return_exceptions=True)

    async def renew(self, item: WorkItem, *, provider_until: datetime | None = None) -> bool | None:
        """Renew the lease on `item`; False when it is lost, None when a unit holds its row for a
        change, to be tried again shortly."""
        assert item.lease_token is not None  # a taken item has its lease
        try:
            async with self._write("renew") as unit:
                return await queue.renew(
                    unit, item.id, item.lease_token, self.lease, provider_until=provider_until
                )
        except psycopg.errors.LockNotAvailable:
            return None

    async def take_back(self, kinds: list[str]) -> list[WorkItem]:
        """Take back the items of `kinds` whose lease expired."""
        async with self._write("take back") as unit:
            taken = await queue.take_back(unit, kinds, self._keys)
        for item in taken:
            log.warning("work: took back %s %s (item %s), whose lease lapsed", *_name(item))
        return taken

    async def run(
        self,
        workers: Mapping[str, Worker],
        *,
        keys: Mapping[str, Collection[str]] | None = None,
        supersede: bool = False,
        upkeep: Sequence[Callable[[], Awaitable[None]]] = (),
    ) -> None:
        """Serve the kinds of `workers`, each by its Worker, until cancelled; of a kind in
        `keys`, only the items of those keys (an integration's deliveries, which only a process
        that loads it can run). Each of `upkeep` runs with every take-back, woken or on the
        poll: work a Worker submits for itself that nothing else would (a delivery's catch-up,
        `events.worker.DeliveryWorker.catch_up`). Cancelled, each claim's supervisor stops its
        Worker and gives back the claim it still owns; a command's, tried once, ends failed instead
        (`store.work.once`). With `supersede` (`serve`'s gate), this process's `workers` row
        replaces every earlier one: under D4 one `serve` serves, so a row left by one killed,
        whatever its host's name (a container recreated), advertises nothing any more.
        `registered` is set once its row is written."""
        kinds = sorted(workers)
        self._keys = keys
        supervisors: set[asyncio.Task[None]] = set()
        with attributed(SYSTEM):
            async with self._serving(kinds, supersede=supersede):
                log.info("work gate on: %s", ", ".join(kinds))
                try:
                    while True:
                        self._wake.clear()
                        wait: float | None = None
                        try:
                            await self._cancels()
                            await self.take_back(kinds)
                            for each in upkeep:
                                try:
                                    await each()
                                except asyncio.CancelledError:
                                    raise
                                except Exception:  # its own failure holds back no claim
                                    log.exception("work: upkeep failed")
                            while await self._claim(kinds, workers, supervisors):
                                pass
                            async with self.db.read("work: next wait", work_gate=True) as unit:
                                wait = await queue.wait_seconds(unit, kinds, self._keys)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.exception("work: taking items failed")
                        # Due but not taken: a row a unit holds, or a peer's claim. Look again
                        # shortly rather than at once.
                        if wait is not None:
                            wait = max(wait, RETRY_SECONDS)
                        self._waiting = True
                        try:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(
                                    self._wake.wait(), min(self.poll, wait or self.poll)
                                )
                        finally:
                            self._waiting = False
                finally:
                    # No more taken from now: no command is accepted for a kind no one runs.
                    if self._retire is not None:
                        await self._retire()
                    for task in supervisors:
                        task.cancel()
                    await asyncio.gather(*supervisors, return_exceptions=True)
                    # Renewals cut off are cancelled already; their Workers have stopped.
                    await self._unwound()

    async def _claim(
        self, kinds: list[str], workers: Mapping[str, Worker], supervisors: set[asyncio.Task[None]]
    ) -> bool:
        """Take the next claim, through its commit, and hand it to a supervisor of its own;
        whether there was one to take. Stopped meanwhile, a claim that committed is given
        back."""
        taking = asyncio.create_task(self._take(kinds, workers))
        try:
            await _finished(taking)
        except asyncio.CancelledError:
            if not taking.cancelled() and taking.exception() is None and (taken := taking.result()):
                await self._give_back(taken[0])
            raise
        if (taken := taking.result()) is None:
            return False
        item, since = taken
        task = asyncio.create_task(self._supervise(item, workers[item.kind], since))
        supervisors.add(task)
        task.add_done_callback(supervisors.discard)
        task.add_done_callback(lambda _: self._wake.set())  # its holds are free again
        return True

    async def _cancels(self) -> None:
        """Tell the items running here whose owner asked to cancel them (`store.work.cancel`)."""
        if not self._running:
            return
        async with self.db.read("work: cancels asked", work_gate=True) as unit:
            asked = await queue.asked_to_cancel(unit, list(self._running))
        for item_id in asked:
            if (cancelling := self._running.get(item_id)) is not None:
                cancelling.set()

    async def _supervise(self, item: WorkItem, worker: Worker, since: float) -> None:
        """Own one committed claim to its settling: run its Worker under its lease, unless the
        lease ran out before it could start, or its owner cancelled it before (a parent's turn
        runs, and ends it as its Orchestrator does). Its count of retries in a row goes with
        the claim: only `_settle` trying it again puts it back."""
        retries = self._retries.pop(item.id, 0)
        if item.cancel_asked is not None and not item.turns:
            await self._change("cancel", lambda unit: _cancelled(unit, item))
            return
        if asyncio.get_running_loop().time() >= since + self.lease.total_seconds():
            # Its lease ran out before it could start: whoever runs next takes it.
            log.warning("work: %s %s (item %s) leased too late to start", *_name(item))
            await self._give_back(item)
            return
        await self._run(item, worker, since, retries)

    async def _run(self, item: WorkItem, worker: Worker, since: float, retries: int) -> None:
        """Run `item` by `worker` under its lease and settle it, `retries` the times it was
        tried again in a row before this run (`_settle`). The Worker is cancelled once at
        most, so its cleanup runs to its end under the claim: by the gate stopping, its lease
        lost, or (a command's) its owner's cancel, after which the item ends failed."""
        lost, cancelling = asyncio.Event(), asyncio.Event()
        work = Work(item)
        handler = asyncio.create_task(self._handle(work, worker))
        beat = asyncio.create_task(self._heartbeat(work, handler, lost, since))
        stopper = None
        if queue.cancellable(item):  # only a command's owner cancels it; a parent's turn ends it
            stopper = asyncio.create_task(_stop_when(cancelling, handler))
            self._running[item.id] = cancelling
        try:
            try:
                await asyncio.wait({handler})
            except asyncio.CancelledError:
                _stop(handler, queue.STOPPED)  # unless the heartbeat or the cancel did
                await asyncio.wait({handler})
                _reap(item, handler)
                if cancelling.is_set():
                    await self._change("cancel", lambda unit: _cancelled(unit, item))
                elif not lost.is_set() and not _settled(handler):
                    await self._give_back(item)
                raise
            if _settled(handler):  # its lease went with it: a renewal since finds none
                return
            if lost.is_set():
                log.warning("work: %s %s (item %s) stopped: its lease is lost", *_name(item))
                _reap(item, handler)
                return
            if cancelling.is_set() and (handler.cancelled() or handler.exception() is not None):
                log.warning("work: %s %s (item %s) cancelled by its owner", *_name(item))
                _reap(item, handler)
                await self._change("cancel", lambda unit: _cancelled(unit, item))
                return
            if handler.cancelled():  # by no one here: it stopped, so it is given back
                await self._give_back(item)
                return
            await self._settle(item, handler, retries)
        finally:
            # Only this claim's listener: a newer claim of the item, taken once this one
            # settled, may have put its own in place while this supervisor was still exiting.
            if self._running.get(item.id) is cancelling:
                del self._running[item.id]
            if stopper is not None:
                stopper.cancel()
            beat.cancel()
            try:
                await asyncio.wait({beat})
            except asyncio.CancelledError:  # its renewal still ends before `run` returns
                await asyncio.wait({beat})
                raise

    async def _handle(self, work: Work, worker: Worker) -> Result | None:
        """The Worker, in the item's own task, under its work context and attribution."""
        with working(work), attributed(Attribution.work(work.item.id)):
            return await worker(work.item)

    async def _settle(
        self, item: WorkItem, handler: asyncio.Task[Result | None], retries: int
    ) -> None:
        """Record how the Worker's run ended. Tried again (`retryable`), it waits `backoff`
        of its retries in a row, `retries` before this one, and counts this one."""
        error = handler.exception()
        if isinstance(error, LeaseLostError):
            log.warning("work: %s %s (item %s) lost its lease", *_name(item))
        elif error is not None and retryable(error) and queue.tried_once(item):
            log.warning("work: %s %s (item %s) stopped: %s", *_name(item), error)
            lost_db = f"{queue.STOPPED}: {_describe(error)}"
            await self._change(
                "fail",
                lambda unit: queue.end(
                    unit, item, Outcome.FAILED, error=lost_db, reason=_reason(error)
                ),
            )
        elif error is not None and retryable(error):
            retries += 1
            wait = backoff(retries)
            alarm = retries >= RETRY_ALARM
            log.log(
                logging.ERROR if alarm else logging.WARNING,
                "work: %s %s (item %s) is tried again in %ss (retry %s in a row, attempt %s): %s",
                *_name(item),
                f"{wait.total_seconds():g}",
                retries,
                item.attempts,
                error,
                exc_info=error if alarm else None,  # a group's message hides its cause
            )
            self._retries[item.id] = retries
            await self._change(
                "try again",
                lambda unit: queue.again(
                    unit, item, after=wait, reason=_reason(error), failed=True
                ),
            )
        elif error is not None:
            log.error("work: %s %s (item %s) failed", *_name(item), exc_info=error)
            failed, spent = failure(error)
            await self._change(
                "fail",
                lambda unit: queue.end(unit, item, Outcome.FAILED, error=failed, cost=spent),
            )
        elif isinstance(result := handler.result(), Later):
            at = result.at
            await self._change(
                "wait",
                lambda unit: queue.again(
                    unit, item, at, reason=result.reason, failed=result.failed
                ),
            )
        else:
            assert not isinstance(result, Settled)  # `_run` returns before settling it
            cost, kept = (None, None) if result is None else (result.cost, result.result)
            await self._change(
                "end", lambda unit: queue.end(unit, item, Outcome.DONE, cost=cost, result=kept)
            )

    async def _give_back(self, item: WorkItem) -> None:
        """Give back a claim whose Worker has stopped (or never started), its lease live or not,
        so whoever runs next takes it at once; a command's ends failed instead (`STOPPED`), and
        its command submits it again."""
        if queue.tried_once(item):
            await self._change(
                "end",
                lambda unit: queue.end(unit, item, Outcome.FAILED, error=queue.STOPPED, live=False),
            )
            return
        await self._change("give back", lambda unit: queue.again(unit, item, live=False))

    async def _change(self, what: str, change: Callable[[WriteUnit], Awaitable[bool]]) -> None:
        """Make a change to a claim in a unit of the gate's own, carried through if the gate
        stops meanwhile. One that fails (the database lost) is logged, and the item waits out
        its lease."""

        async def changing() -> None:
            try:
                async with self._write(what) as unit:
                    if not await change(unit):
                        log.warning("work: could not %s the item: its lease is gone", what)
            except Exception as exc:
                log.warning("work: could not %s the item, taken back later: %s", what, exc)

        await _finished(asyncio.create_task(changing()))

    async def _heartbeat(
        self, work: Work, handler: asyncio.Task, lost: asyncio.Event, since: float
    ) -> None:
        """Renew the item's lease every third of it. Each renewal, from asking the pool for a
        connection to its commit, must confirm the lease before the lease last confirmed lapses
        (counted from `since`, a time no later than the lease's start); one that finds the row
        held for a change is tried again shortly, within that lease. When a renewal fails,
        finds the lease lost, or the lease lapses first, set `lost` and cancel the handler at
        once."""
        clock = asyncio.get_running_loop().time
        item = work.item
        lease = self.lease.total_seconds()
        busy = False
        while True:
            lapses = since + lease
            due = clock() + RETRY_SECONDS if busy else since + lease / 3
            await asyncio.sleep(max(0.0, min(due, lapses) - clock()))
            asked = clock()
            renewal = asyncio.create_task(self.renew(item, provider_until=work.provider_deadline()))
            try:
                done, _ = await asyncio.wait({renewal}, timeout=lapses - asked)
            except asyncio.CancelledError:
                renewal.cancel()  # its unit ends before the gate's `run` returns
                await asyncio.wait({renewal})
                raise
            if not done:
                renewal.cancel()  # left to unwind on its own: the handler stops first
                self._unwinding.add(renewal)
                renewal.add_done_callback(self._unwinding.discard)
                break
            if (error := renewal.exception()) is not None:
                log.warning("work: renewing item %s's lease failed: %s", item.id, error)
                break
            renewed = renewal.result()
            if renewed is False:
                break
            busy = renewed is None  # a unit holds the row for a change: again shortly
            if not busy:
                since = asked
        lost.set()
        _stop(handler, "its lease was lost")

    @asynccontextmanager
    async def _serving(self, kinds: list[str], *, supersede: bool) -> AsyncGenerator[None]:
        """This process's `workers` row, kept beating, and the listener, for the block. The row
        goes when the block ends, or sooner, as the gate stops taking work (`_retire`), so no
        command is accepted for a kind no one will run; a process killed leaves it until its
        heartbeat is a lease old."""
        me = await self._register(kinds, supersede=supersede)
        self.registered.set()
        tasks = [asyncio.create_task(self._listen()), asyncio.create_task(self._beat(me))]
        retired = False

        async def retire() -> None:
            nonlocal retired
            if retired:
                return
            retired = True
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                async with self._write("retire") as unit:
                    await queue.retire(unit, me, RETIRE_WAIT)
            except Exception:
                log.warning("work: this process's worker row stays", exc_info=True)

        self._retire = retire
        try:
            yield
        finally:
            self._retire = None
            await retire()

    async def _register(self, kinds: list[str], *, supersede: bool) -> int:
        """Record this process as serving `kinds` (in place of every earlier registration, with
        `supersede`), trying again while the database is lost."""
        name = f"{socket.gethostname()}:{os.getpid()}"
        while True:
            try:
                async with self._write("register") as unit:
                    return await queue.register(unit, name, kinds, self._keys, supersede=supersede)
            except Exception as exc:
                if not database_lost(exc):
                    raise
                log.warning("work: registering failed, trying again: %s", exc)
            await asyncio.sleep(RETRY_SECONDS)

    async def _beat(self, me: int) -> None:
        while True:
            await asyncio.sleep(self.lease.total_seconds() / 3)
            try:
                async with self._write("beat") as unit:
                    await queue.beat(unit, me)
            except Exception:
                log.warning("work: this process's heartbeat failed", exc_info=True)

    async def _listen(self) -> None:
        """Wake the gate on each notification, listening again after a drop."""
        while True:
            try:
                async with self.db.listen(queue.CHANNEL) as notes:
                    self._wake.set()  # what was notified while it was off
                    self.listening.set()
                    async for _ in notes:
                        self._wake.set()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("work: the listener dropped; polling until it is back", exc_info=True)
            finally:
                self.listening.clear()
            await asyncio.sleep(self.poll)


def _name(item: WorkItem) -> tuple[str, str, int]:
    return item.kind, item.key, item.id
