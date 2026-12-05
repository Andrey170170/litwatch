"""Work items (docs/specs/architecture/a2-work-gate.md, "Work items"): one attempt at one unit
of work, as the Work gate records, admits and leases it; and the lane each is admitted in
(docs/specs/architecture/a3-lanes.md, "Lanes")."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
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
