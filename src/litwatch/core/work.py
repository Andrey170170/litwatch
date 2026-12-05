"""Work items (docs/specs/architecture/a2-work-gate.md, "Work items"): one attempt at one unit
of work, as the Work gate records, admits and leases it; the lane each is admitted in
(docs/specs/architecture/a3-lanes.md, "Lanes"); and a parent's children and waits, as its
Orchestrator's turns read them (ibid., "The Orchestrator")."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID


class ItemState(StrEnum):
    PENDING = "pending"  # waits for its `not_before` and its admission
    RUNNING = "running"  # leased to a worker
    ENDED = "ended"


class Outcome(StrEnum):
    DONE = "done"
    FAILED = "failed"


class Lane(StrEnum):
    """What a work item is admitted in: the Work gate runs a lane's items up to its capacity
    (the `lanes` table), and within it one item at a time per admission."""

    NIGHTLY = "nightly"
    OWNER = "owner"
    BACKGROUND = "background"
    PASSES = "passes"
    DELIVERIES = "deliveries"


# The kinds outside the owner lane, by the names their stores give them (`jobs.commands` for
# the CLI's). A3's P3 routes jobs by subtype and Deep passes by purpose; until then, by kind,
# and Deep passes stay in the owner lane, so one never takes a text pass's place. The CLI's
# nightly stays there too while the run lock keeps one nightly at a time: a scheduled one left
# running by a `serve` killed, which a `serve` without the schedule never takes back, must not
# hold it out.
_LANES = {
    "nightly": Lane.NIGHTLY,
    "fulltext": Lane.PASSES,
    "deliver": Lane.DELIVERIES,
}


def lane(kind: str) -> Lane:
    """The lane an item of `kind` is admitted in: the owner's for every kind not named in
    `_LANES` (jobs, finds, the scheduler's upkeep, the CLI's other commands)."""
    return _LANES.get(kind, Lane.OWNER)


@dataclass(frozen=True)
class WorkItem:
    """A work item as stored. While it runs, `lease_token` and `lease_until` are its lease: the
    worker holding that token holds the item until then, unless renewed. A CLI command's item
    keeps its outcome in `result` and its owner's cancel in `cancel_asked`."""

    id: int
    kind: str
    key: str
    admission: str
    state: ItemState
    not_before: datetime
    attempts: int
    scope: dict[str, Any] = field(default_factory=dict)
    lease_token: UUID | None = None
    lease_until: datetime | None = None
    outcome: Outcome | None = None
    error: str | None = None
    priority: int = 0  # its place in line among those due: the lowest first
    result: Any = None
    cancel_asked: datetime | None = None


# The `not_before` of a parent that waits on its children with no deadline: only the unit that
# ends the last of them makes it due again.
NEVER = datetime(9999, 12, 31, tzinfo=UTC)


class Release(StrEnum):
    """How a parent's wait was released."""

    CHILDREN = "children"  # every child it waits on ended
    DEADLINE = "deadline"  # its deadline passed first; the children still open run on


@dataclass(frozen=True)
class Child:
    """A parent's child item as its turn reads it. `outcome` (and `result`, `error`) is None
    while it is open, or when the wait it was read at was released by its deadline while it
    was open, as that release recorded, whatever it did since; `in_flight`, then, whether it
    was running at that release (a pass under way at the cutoff, which may still finish)."""

    id: int
    kind: str
    key: str
    outcome: Outcome | None = None
    result: Any = None
    error: str | None = None
    in_flight: bool = False


@dataclass(frozen=True)
class Waited:
    """A wait of a parent's, named in its body, as recorded when it was first reached: on
    `children`, until they have all ended or `deadline` passes. `released` says how it was,
    None while it holds: by its children, or by its deadline, with the children still open at
    that release (`left_open`) and those of them running then (`in_flight`). Replay reads its
    answer from this record alone."""

    name: str
    children: tuple[int, ...]
    deadline: datetime | None
    released: Release | None
    left_open: frozenset[int] = frozenset()
    in_flight: frozenset[int] = frozenset()
