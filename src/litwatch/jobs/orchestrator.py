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
replayed each turn. A deadline passed is decided by the turn and recorded with the wait, which
replay reads back. A child keyed by its parent and step (a lasting key) is submitted once
however often its turn replays; a failed child returns its outcome and the body goes on. The
last turn's unit, which ends the parent, is also where what must commit with that end goes
(closing the parent's run, `Turn.run`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

from litwatch.core.work import NEVER, Child, Outcome, Release, Waited, WorkItem
from litwatch.gates.database import DatabaseGate, LeaseLostError, WriteUnit
from litwatch.gates.work import Settled
from litwatch.store import runs
from litwatch.store import work as queue


class Wait(Exception):  # noqa: N818 - the end of a turn, not an error
    """A turn reached a wait still open: it ends, and its parent waits, pending with no lease,
    until its children end or `until`, the wait's deadline (None: no deadline)."""

    def __init__(self, until: datetime | None) -> None:
        super().__init__("waits for its children" if until is None else f"waits until {until}")
        self.until = until


class Turn:
    """One turn of a parent (`item`), in the unit (`unit`) that holds its row and ends it. Its
    children and waits are read once the row is held: no child of it ends during the turn."""

    def __init__(
        self,
        unit: WriteUnit,
        item: WorkItem,
        now: datetime,
        children: Sequence[Child],
        waits: Sequence[Waited],
        run_id: int | None,
    ) -> None:
        self.unit, self.item, self.now = unit, item, now
        self._by_id = {c.id: c for c in children}
        self._by_key = {(c.kind, c.key): c for c in children}
        self._waits = {w.name: w for w in waits}
        self._run_id = run_id

    @classmethod
    async def begin(cls, unit: WriteUnit, item: WorkItem) -> Turn:
        now, run_id = await queue.lock_parent(unit, item)
        children = await queue.children(unit, item.id)
        return cls(unit, item, now, children, await queue.waits(unit, item.id), run_id)

    async def submit(self, name: str, scope: dict[str, Any], *, kind: str | None = None) -> Child:
        """The child of step `name`, of `kind` (`name` when not given), as it stands: submitted
        now, with `scope`, if it has none. Keyed by its parent and step, for good."""
        kind = name if kind is None else kind
        key = f"{self.item.id}:{name}"
        if (found := self._by_key.get((kind, key))) is not None:
            return found
        submitted = await queue.submit(
            self.unit, kind, key, scope=scope, lasting=True, parent=self.item.id
        )
        child = Child(id=submitted.id, kind=kind, key=key)
        self._by_id[child.id] = self._by_key[kind, key] = child
        return child

    async def wait(
        self, name: str, children: Sequence[Child], *, deadline: datetime | None = None
    ) -> list[Child]:
        """The parent's wait `name` on `children` (its own), until `deadline`: returns them once
        it is released, those it left open without an outcome, or raises `Wait`. Released by
        its children, or found past its deadline with some still open, as recorded, whatever
        they did since."""
        waited = self._waits.get(name)
        if waited is not None and waited.released is not None:
            return [self._as_released(c.id, waited) for c in children]
        current = [self._by_id[c.id] for c in children]
        left_open = [c.id for c in current if c.outcome is None]
        ids = [c.id for c in current]
        if not left_open:
            if waited is not None:  # every end committed before this turn locked the parent
                await queue.record_wait(
                    self.unit, self.item.id, name, ids, deadline=deadline, released=Release.CHILDREN
                )
            return current
        if deadline is not None and self.now >= deadline:
            await queue.record_wait(
                self.unit,
                self.item.id,
                name,
                ids,
                deadline=deadline,
                released=Release.DEADLINE,
                left_open=left_open,
            )
            return current
        await queue.record_wait(self.unit, self.item.id, name, ids, deadline=deadline)
        raise Wait(deadline)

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

    async def run(self, kind: str) -> int:
        """The run of `kind` the parent owns, opened in this turn if it has none: one run across
        its turns, alive until the parent ends (`store.runs.ALIVE`)."""
        if self._run_id is None:
            self._run_id = await runs.start(self.unit, kind)
            await queue.link_run(self.unit, self.item, self._run_id)
        return self._run_id

    def _as_released(self, child_id: int, waited: Waited) -> Child:
        child = self._by_id[child_id]
        if child_id in waited.left_open:
            return Child(id=child.id, kind=child.kind, key=child.key)
        return child


type Body = Callable[[Turn], Awaitable[Any]]


class OrchestratorWorker:
    """Runs a parent's turns by `body`, which returns the parent's result once it is done."""

    def __init__(self, db: DatabaseGate, body: Body) -> None:
        self.db, self.body = db, body

    async def __call__(self, item: WorkItem) -> Settled:
        async with self.db.write(f"{item.kind}: turn") as unit:
            turn = await Turn.begin(unit, item)
            try:
                result = await self.body(turn)
            except Wait as wait:
                settled = await queue.again(unit, item, NEVER if wait.until is None else wait.until)
            else:
                settled = await queue.end(unit, item, Outcome.DONE, result=result)
            if not settled:
                raise LeaseLostError(f"turn of work item {item.id}: its lease is lost")
        return Settled()
