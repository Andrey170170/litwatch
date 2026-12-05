"""Orchestrators (docs/specs/architecture/a3-lanes.md, "The Orchestrator"): a flow of steps run
as a parent work item, in short turns replayed from its children's records.

    async def body(turn: Turn) -> dict:
        intake = await turn.step("intake", {"day": day})
        texts = await turn.step("passes", {"day": day}, deadline=cutoff)
        return {"intake": intake.outcome, "texts": texts.outcome}

    gate.run({"nightly": OrchestratorWorker(db, body), "intake": ..., "passes": ...})

A parent is submitted with `turns` (`store.work.submit`). Each turn runs its body from the top,
in one write unit holding the parent's row. Each step it names returns that child's outcome if
the child ended, submits the child if it has none, or ends the turn if it is still open
(`Wait`): the parent goes back to pending with no lease, due again when the unit that ends the
last child it waits on commits, or at the wait's deadline. The turn's submissions and its wait
commit with its end, in that one unit, so a turn cut off anywhere leaves nothing of itself and
the next one replays it. Between turns nothing runs and nothing is held in memory: any process
could run the next turn.

The body decides only from its children's outcomes and its scope (the night's deadline among
them), never from the clock, and calls no model: it is sequential code that orchestrates,
replayed each turn. A wait is released under the parent's row lock, as things stand then, and
recorded, and replay reads that record back: by its children, in whichever unit finds them all
ended (a child's end, or a turn); by its deadline, in the parent's own turn, due at it. A child
keyed by its parent and step (a lasting key) is submitted once however often its turn replays;
a failed child returns its outcome and the body goes on. The last turn's unit, which ends the
parent, is also where what must commit with that end goes (closing the parent's run,
`Turn.run`), under the locks its Orchestrator declares. A turn that fails for good (an error not
`retryable`) rolls back, and the parent ends failed in a unit of its own, under the same locks,
where its Orchestrator's `finish` writes what that end needs; a retryable one gives the turn
back, replayed later."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

from litwatch.core.work import NEVER, Child, Outcome, Waited, WorkItem
from litwatch.gates.database import DatabaseGate, LeaseLostError, Named, WriteUnit
from litwatch.gates.work import Settled, failure, retryable
from litwatch.store import runs
from litwatch.store import work as queue

log = logging.getLogger(__name__)


class Wait(Exception):  # noqa: N818 - the end of a turn, not an error
    """A turn reached a wait still open: it ends, and its parent waits, pending with no lease,
    until its children end or `until`, the wait's deadline (None: no deadline)."""

    def __init__(self, until: datetime | None) -> None:
        super().__init__("waits for its children" if until is None else f"waits until {until}")
        self.until = until


class Turn:
    """One turn of a parent (`item`), in the unit (`unit`) that holds its row and ends it, so no
    other unit ends a child of it meanwhile. Its steps' children are read as it begins, each it
    submits added; a wait and its children are read when the wait is reached, so what the turn
    itself did before (a child it ended, `store.work.done_elsewhere`; one it adopted) is seen."""

    def __init__(
        self, unit: WriteUnit, item: WorkItem, children: Sequence[Child], run_id: int | None
    ) -> None:
        self.unit, self.item = unit, item
        prefix = f"{item.id}:"
        self._steps = {c.key.removeprefix(prefix): c for c in children if c.key.startswith(prefix)}
        self._run_id = run_id

    @property
    def run_id(self) -> int | None:
        """The run the parent owns, None until a turn opens it (`run`)."""
        return self._run_id

    @classmethod
    async def begin(cls, unit: WriteUnit, item: WorkItem) -> Turn:
        run_id = await queue.lock_parent(unit, item)
        return cls(unit, item, await queue.children(unit, item.id), run_id)

    async def submit(self, name: str, scope: dict[str, Any], *, kind: str | None = None) -> Child:
        """The child of step `name`, of `kind` (`name` when not given), as it stood when the
        turn began: submitted now, with `scope`, if it has none (`wait` reads it as it stands).
        Keyed by its parent and step alone, for good: a step keeps the kind it was first
        submitted with, and naming another raises."""
        kind = name if kind is None else kind
        if (found := self._steps.get(name)) is not None:
            if found.kind != kind:
                raise ValueError(f"step {name!r} is of kind {found.kind!r}, not {kind!r}")
            return found
        key = f"{self.item.id}:{name}"
        submitted = await queue.submit(
            self.unit, kind, key, scope=scope, lasting=True, parent=self.item.id
        )
        child = Child(id=submitted.id, kind=kind, key=key)
        self._steps[name] = child
        return child

    async def wait(
        self, name: str, children: Sequence[Child], *, deadline: datetime | None = None
    ) -> list[Child]:
        """The parent's wait `name` on `children` (its own), until `deadline`, as recorded the
        first time it is reached (`store.work.record_wait`): once it is released, its children
        as the record says, whatever they did since and whatever this call names, those its
        deadline left open without an outcome and marked `in_flight` if they were running then;
        while it holds, `Wait`. Released by its children once they have all ended, deadline or
        not; by its deadline, in this turn, once that has passed with some still open
        (`store.work.release_wait`). A wait over already when first reached is recorded
        released at once. The wait and its children are read now, under the parent's lock."""
        waited = await queue.read_wait(self.unit, self.item.id, name)
        if waited is None:
            ids = [c.id for c in children]
            await queue.record_wait(self.unit, self.item.id, name, ids, deadline=deadline)
        if waited is None or waited.released is None:
            released = await queue.release_wait(self.unit, self.item.id, by_deadline=True)
            if released is None:
                raise Wait(deadline if waited is None else waited.deadline)
            if released.name != name:
                raise RuntimeError(f"released wait {released.name!r}, not {name!r}")
            waited = released
        found = await queue.children(self.unit, self.item.id, ids=waited.children)
        by_id = {c.id: c for c in found}
        return [_as_released(by_id[child_id], waited) for child_id in waited.children]

    async def step(
        self,
        name: str,
        scope: dict[str, Any],
        *,
        kind: str | None = None,
        deadline: datetime | None = None,
    ) -> Child:
        """Step `name`: its child once it ended, or without an outcome once `deadline` passed
        first; submitted with `scope` if it has no child (`submit`); `Wait` while it is open."""
        child = await self.submit(name, scope, kind=kind)
        (waited,) = await self.wait(name, [child], deadline=deadline)
        return waited

    async def run(self, kind: str, window: tuple[datetime, datetime] | None = None) -> int:
        """The run of `kind` the parent owns, opened in this turn, over `window` (a nightly's
        harvest window), if it has none: one run across its turns, alive until the parent ends
        (`store.runs.ALIVE`). A replay finds it, as it was opened."""
        if self._run_id is None:
            self._run_id = await runs.start(self.unit, kind, *(window or (None, None)))
            await queue.link_run(self.unit, self.item, self._run_id)
        return self._run_id


def _as_released(child: Child, waited: Waited) -> Child:
    """`child` as the released wait answers it: without an outcome if its deadline left it
    open, marked `in_flight` if it was running then."""
    if child.id in waited.left_open:
        flight = child.id in waited.in_flight
        return Child(id=child.id, kind=child.kind, key=child.key, in_flight=flight)
    return child


type Body = Callable[[Turn], Awaitable[Any]]
# What a parent's failed end writes with it, given the turn of that end and the error.
type Finish = Callable[[Turn, Exception], Awaitable[None]]


class OrchestratorWorker:
    """Runs a parent's turns by `body`, which returns the parent's result once it is done. Each
    turn's unit opens with `locks` (`DatabaseGate.write`): those what the last turn writes with
    the parent's end needs (the nightly's release of its `tonight` jobs). A turn that fails for
    good ends the parent failed, after `finish` (when given) has written what that end needs
    (closing its run, releasing those jobs), in one unit of its own opened with `locks`."""

    def __init__(
        self,
        db: DatabaseGate,
        body: Body,
        *,
        locks: Iterable[Named] = (),
        finish: Finish | None = None,
    ) -> None:
        self.db, self.body, self.locks, self.finish = db, body, tuple(locks), finish

    async def __call__(self, item: WorkItem) -> Settled:
        try:
            await self._turn(item)
        except Exception as error:
            if isinstance(error, LeaseLostError) or retryable(error):
                raise  # the gate's: given back, or tried again (`WorkGate._settle`)
            await self._fail(item, error)
        return Settled()

    async def _turn(self, item: WorkItem) -> None:
        async with self.db.write(f"{item.kind}: turn", locks=self.locks) as unit:
            turn = await Turn.begin(unit, item)
            try:
                result = await self.body(turn)
            except Wait as wait:
                until = NEVER if wait.until is None else wait.until
                settled = await queue.again(unit, item, until, in_turn=True)
            else:
                settled = await queue.end(unit, item, Outcome.DONE, result=result, in_turn=True)
            if not settled:
                raise LeaseLostError(f"turn of work item {item.id}: its lease is lost")

    async def _fail(self, item: WorkItem, error: Exception) -> None:
        """End the parent failed by `error`, its turn rolled back, after `finish`. An error
        here goes to the gate as the Worker's, which ends the parent failed by it alone, or
        tries the turn again when it is `retryable`."""
        log.error("work: %s %s (item %s) failed", item.kind, item.key, item.id, exc_info=error)
        failed, spent = failure(error)
        async with self.db.write(f"{item.kind}: failed", locks=self.locks) as unit:
            turn = await Turn.begin(unit, item)
            if self.finish is not None:
                await self.finish(turn, error)
            ended = await queue.end(
                unit, item, Outcome.FAILED, error=failed, cost=spent, in_turn=True
            )
            if not ended:
                raise LeaseLostError(f"end of work item {item.id}: its lease is lost")
