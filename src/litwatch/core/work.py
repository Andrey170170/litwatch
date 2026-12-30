"""Work items (docs/specs/architecture/a2-work-gate.md, "Work items"): one attempt at one unit
of work, as the Work gate records, admits and leases it; the declared map of work classes, each
with the lane it is admitted in, its level, what it holds while it runs and what it needs
(docs/specs/architecture/a3-lanes.md, "Lanes"; docs/plans/a3-lanes.md, "Declared work"); and a
parent's children and waits, as its Orchestrator's turns read them (ibid., "The
Orchestrator")."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Any
from uuid import UUID

from litwatch.core.fulltext import (
    AUTOMATIC_PRIORITY,
    BACKGROUND_PRIORITY,
    REQUEST_PRIORITY,
    TEXT_PRIORITY,
    TEXT_REQUEST_PRIORITY,
)


class ItemState(StrEnum):
    PENDING = "pending"  # waits for its `not_before` and to be admitted
    RUNNING = "running"  # leased to a worker
    ENDED = "ended"


class Outcome(StrEnum):
    DONE = "done"
    FAILED = "failed"


class Lane(StrEnum):
    """What a work item is admitted in: the Work gate runs a lane's items up to its capacity
    (the `lanes` table), and among them only items whose holds do not conflict."""

    NIGHTLY = "nightly"
    OWNER = "owner"
    BACKGROUND = "background"
    PASSES = "passes"
    DELIVERIES = "deliveries"


class Level(IntEnum):
    """Whose work an item is, which orders every due item first, across lanes: the owner's,
    then the nightly's, then background work. Within a level, a class's `priority` orders."""

    OWNER = 0
    NIGHTLY = 1
    BACKGROUND = 2


def by_priority(priority: int) -> Level:
    """The level of a class of work this image does not declare, by its priority alone (a row
    of a kind written by another image): nondecreasing in priority, as P7 gave every class."""
    return Level(min(max(priority, Level.OWNER), Level.BACKGROUND))


class Mode(StrEnum):
    """How an item holds a resource while it runs: an exclusive hold conflicts with any other
    hold on the resource, a shared one only with an exclusive one."""

    SHARED = "shared"
    EXCLUSIVE = "exclusive"


@dataclass(frozen=True)
class Hold:
    """A resource a class of work holds while it runs; `{key}` in its name stands for the
    item's key (a text pass's own pass, an integration's deliveries)."""

    resource: str
    mode: Mode = Mode.EXCLUSIVE

    def on(self, key: str) -> str:
        """The resource's name for the item of `key`."""
        return self.resource.replace("{key}", key)


@dataclass(frozen=True)
class WorkClass:
    """A class of work: a kind of work item (the Worker that runs it), or a kind with what its
    item is for (a job's subtype, a pass's purpose). Stored on its items by its name (`str`)."""

    kind: str
    purpose: str | None = None

    def __str__(self) -> str:
        return self.kind if self.purpose is None else f"{self.kind}/{self.purpose}"

    @classmethod
    def named(cls, name: str) -> WorkClass:
        """The class stored as `name`."""
        kind, slash, purpose = name.partition("/")
        return cls(kind, purpose if slash else None)


@dataclass(frozen=True)
class Declaration:
    """How a class of work shares the machine: its `lane` (whose capacity it counts against),
    its `level`, and within the level its `priority` (the lowest first), the resources it
    `holds` while it runs, all taken at once when it is admitted, and the `needs` (named
    conditions, `store.work.NEEDS`) that must hold before it is."""

    lane: Lane
    level: Level
    priority: int = 0
    holds: tuple[Hold, ...] = ()
    needs: tuple[str, ...] = ()

    @property
    def order(self) -> tuple[int, int]:
        """Its place in line among due items: by level, then priority."""
        return (self.level, self.priority)

    def held(self, key: str) -> dict[str, Mode]:
        """What the item of `key` holds, by resource; a resource named twice, exclusive if
        either is."""
        found: dict[str, Mode] = {}
        for hold in self.holds:
            name = hold.on(key)
            if found.get(name) != Mode.EXCLUSIVE:
                found[name] = hold.mode
        return found


class UndeclaredWorkError(LookupError):
    """A class of work with no declaration: it cannot be submitted."""


def _at(
    lane: Lane, level: Level, *holds: Hold, priority: int = 0, needs: tuple[str, ...] = ()
) -> Declaration:
    return Declaration(lane, level, priority, holds, needs)


def _owner(*holds: Hold, priority: int = 0) -> Declaration:
    return _at(Lane.OWNER, Level.OWNER, *holds, priority=priority)


_PREFIX = "command:"  # a CLI command's kind (`jobs.commands.kind`)

# The classes the code names, each declared in `DECLARED`.
EXPIRY = WorkClass("telemetry")  # hourly retention of operational evidence
SCHEDULE = WorkClass("schedule")  # the scheduler's one item (`jobs.scheduler`)
NIGHTLY = WorkClass("nightly")  # a scheduled nightly fire
NIGHTLY_COMMAND = WorkClass(_PREFIX + "nightly")  # the CLI's nightly
PUBLICATIONS = WorkClass("publications")  # a scheduled publication lookup
DELIVERY = WorkClass("deliver")  # an integration's delivery turn, keyed by its name
RECHECK = WorkClass("link check")  # a release link's re-check
FIND_BY_OWNER = WorkClass("links", "owner")  # a find of a paper's release links
FIND = WorkClass("links", "automatic")
# The text passes' and Deep passes' items, by why their pass runs (`pass_work`).
TEXT_REQUEST = WorkClass("fulltext", "request")
TEXT_AUTOMATIC = WorkClass("fulltext", "automatic")
TEXT_BACKGROUND = WorkClass("fulltext", "background")
DEEP_REQUEST = WorkClass("deep", "request")
DEEP_AUTOMATIC = WorkClass("deep", "automatic")
DEEP_BACKGROUND = WorkClass("deep", "background")
PUBLICATIONS_OF_ONE = WorkClass(_PREFIX + "publications", "paper")  # `publications --paper`
# Settling the papers taxonomy edits queued (`feedback.resort`): one key, so one item is open at
# a time, whatever the edits.
SETTLE = WorkClass("settle")
SETTLE_KEY = "queue"

# The nightly's parents, a scheduled fire and the CLI's, each run in turns (`jobs.nightly`),
# and its steps, each a child of its parent keyed by it and the step's name.
NIGHTLY_PARENTS = (NIGHTLY, NIGHTLY_COMMAND)
NIGHTLIES = tuple(w.kind for w in NIGHTLY_PARENTS)
STEPS = ("intake", "classify", "analyse", "grade", "passes", "digests")


def step(name: str) -> WorkClass:
    """The class of the nightly's step `name`."""
    return WorkClass(f"nightly:{name}")


def step_of(kind: str) -> str | None:
    """The nightly's step an item of `kind` is, by its name; None for any other kind."""
    name = kind.removeprefix("nightly:")
    return name if name != kind and name in STEPS else None


# What a nightly holds from its first claim to its end: one nightly at a time, no intake beside
# it, and no digest written beside it (docs/plans/a3-lanes.md, "Declared work").
_NIGHT = (Hold("nightly"), Hold("digests"))


def _night(*holds: Hold) -> Declaration:
    return _at(Lane.NIGHTLY, Level.NIGHTLY, *holds)


# Every class of work (docs/plans/a3-lanes.md, "Structure"): its lane, its level by whose work
# it is, its priority within the level (today's), and what it holds while it runs.
# - A nightly, a fire or the CLI's, holds `nightly` and `digests` to its end, so the intake
#   commands (holding `nightly`) and the other digest writers (Write again, `digests write`,
#   holding `digests`) wait for it; each step holds its own step, and the digests step holds
#   nothing, running under its parent's `digests`.
# - Jobs' chunks by subtype: what the owner waits on in the owner lane, re-runs and replays in
#   the background lane at the lowest level, during a night too, each subtype under a hold of
#   its own, so one never holds another's share.
# - Text passes in the passes lane, by who asked (a try sent in a night's batches outside its
#   capacity, `store.work._admitted`); Deep passes in the lane and level of who
#   asked, all holding `deep`, as the deep service runs one read at a time: a freed read goes
#   to the highest level waiting.
# - Settling after a taxonomy edit in the owner lane, holding its own resource; inside its units
#   it takes the taxonomy lock shared and its papers' locks, as every settle does.
# - A CLI command's item holds nothing unless it waits for other work (one Deep job at a time;
#   a publication lookup never beside the scheduled one).
DECLARED: dict[WorkClass, Declaration] = {
    EXPIRY: _at(Lane.BACKGROUND, Level.BACKGROUND, Hold("telemetry"), priority=2),
    SCHEDULE: _owner(Hold("schedule")),
    NIGHTLY: _night(*_NIGHT),
    NIGHTLY_COMMAND: _night(*_NIGHT),
    **{step(name): _night(Hold(f"nightly:{name}")) for name in STEPS if name != "digests"},
    step("digests"): _night(),
    PUBLICATIONS: _owner(Hold("publications")),
    DELIVERY: _at(Lane.DELIVERIES, Level.NIGHTLY, Hold("deliver:{key}")),
    RECHECK: _owner(Hold("link check")),
    SETTLE: _owner(Hold("settle")),
    # Owner before automatic finds, within the owner's level.
    FIND_BY_OWNER: _owner(Hold("links")),
    FIND: _owner(Hold("links"), priority=1),
    WorkClass("job", "process"): _owner(Hold("job:process")),
    WorkClass("job", "digest"): _owner(Hold("digests")),
    WorkClass("job", "rerun"): _at(
        Lane.BACKGROUND, Level.BACKGROUND, Hold("job:rerun"), priority=1
    ),
    WorkClass("job", "replay"): _at(
        Lane.BACKGROUND, Level.BACKGROUND, Hold("job:replay"), priority=1
    ),
    TEXT_REQUEST: _at(
        Lane.PASSES, Level.OWNER, Hold("fulltext:{key}"), priority=TEXT_REQUEST_PRIORITY
    ),
    TEXT_AUTOMATIC: _at(Lane.PASSES, Level.NIGHTLY, Hold("fulltext:{key}"), priority=TEXT_PRIORITY),
    TEXT_BACKGROUND: _at(
        Lane.PASSES, Level.BACKGROUND, Hold("fulltext:{key}"), priority=BACKGROUND_PRIORITY
    ),
    DEEP_REQUEST: _owner(Hold("deep"), priority=REQUEST_PRIORITY),
    DEEP_AUTOMATIC: _at(Lane.PASSES, Level.NIGHTLY, Hold("deep"), priority=AUTOMATIC_PRIORITY),
    DEEP_BACKGROUND: _at(
        Lane.BACKGROUND, Level.BACKGROUND, Hold("deep"), priority=BACKGROUND_PRIORITY
    ),
    WorkClass(_PREFIX + "digests"): _owner(Hold("digests")),
    WorkClass(_PREFIX + "intake"): _night(Hold("nightly")),
    WorkClass(_PREFIX + "intake-catalog"): _night(Hold("nightly")),
    WorkClass(_PREFIX + "intake-archive"): _night(Hold("nightly")),
    WorkClass(_PREFIX + "fulltext"): _owner(),
    WorkClass(_PREFIX + "deep"): _owner(Hold("deep")),
    WorkClass(_PREFIX + "publications"): _owner(Hold("publications")),
    PUBLICATIONS_OF_ONE: _owner(),
    WorkClass(_PREFIX + "replay"): _owner(),
    WorkClass(_PREFIX + "ping"): _owner(),
    WorkClass(_PREFIX + "classify"): _owner(),
    WorkClass(_PREFIX + "briefs"): _owner(),
    WorkClass(_PREFIX + "ladders"): _owner(),
}


def declared(work: WorkClass) -> Declaration:
    """The declaration of `work`; `UndeclaredWorkError` when it has none."""
    try:
        return DECLARED[work]
    except KeyError:
        raise UndeclaredWorkError(f"no declaration for the work class {work}") from None


def command(name: str) -> WorkClass:
    """The class of the CLI command `name`'s item."""
    return WorkClass(_PREFIX + name)


def job(kind: str) -> WorkClass:
    """The class of a chunk of a job of `kind`."""
    return WorkClass("job", kind)


def find(by_owner: bool) -> WorkClass:
    """The class of a find of a paper's release links: the owner's, or the finder's."""
    return FIND_BY_OWNER if by_owner else FIND


def pass_work(deep: bool, priority: int) -> WorkClass:
    """The class of a pass's item, by the pass's kind and its priority (`core.fulltext`): the
    owner's request, an automatic pass, or a re-run's."""
    if deep:
        if priority <= REQUEST_PRIORITY:
            return DEEP_REQUEST
        return DEEP_AUTOMATIC if priority < BACKGROUND_PRIORITY else DEEP_BACKGROUND
    if priority < TEXT_PRIORITY:
        return TEXT_REQUEST
    return TEXT_AUTOMATIC if priority < BACKGROUND_PRIORITY else TEXT_BACKGROUND


def level_of(kind: str, priority: int, work_class: str | None) -> Level:
    """The level an open item of `kind` stands at, from its kind and its priority as they are
    now, as `serve` sets it on starting (`store.work.relevel`): the image before declared work,
    run after a rollback, writes rows with no class or level, and raises a pass's priority (an
    automatic Deep pass the owner asked for) without its class or level. A pass by its
    priority (`pass_work`); a job's chunk by its class, or with none by its priority (the owner's
    first, `store.jobs.FIRST`) and a find likewise (the owner's at 0); any other by its class, or
    its kind's; one this image does not declare by its priority (`by_priority`)."""
    if kind in ("deep", "fulltext"):
        return declared(pass_work(kind == "deep", priority)).level
    if kind == "job" and work_class is None:
        return Level.OWNER if priority <= 0 else Level.BACKGROUND
    if kind == FIND.kind and work_class is None:
        return declared(find(priority <= 0)).level
    work = WorkClass(kind) if work_class is None else WorkClass.named(work_class)
    found = DECLARED.get(work)
    return by_priority(priority) if found is None else found.level


@dataclass(frozen=True)
class WorkItem:
    """A work item as stored. While it runs, `lease_token` and `lease_until` are its lease: the
    worker holding that token holds the item until then, unless renewed. A CLI command's item
    keeps its outcome in `result` and its owner's cancel in `cancel_asked`."""

    id: int
    kind: str
    key: str
    state: ItemState
    not_before: datetime
    attempts: int
    scope: dict[str, Any] = field(default_factory=dict)
    lease_token: UUID | None = None
    lease_until: datetime | None = None
    outcome: Outcome | None = None
    error: str | None = None
    priority: int = 0  # its place in line within its level: the lowest first
    level: int = 0  # its place in line among those due (`Level`): the lowest first
    result: Any = None
    cancel_asked: datetime | None = None
    parent: int | None = None  # the parent whose child it is
    turns: bool = False  # a parent, run in turns (`jobs.orchestrator`)
    run_id: int | None = None  # the run it works (a job's chunk, a parent's across its turns)
    # The night's batch deadline its calls are sent in batches to, as its take decided (a text
    # pass's try, `store.work.take`); None: normal calls.
    batch_until: datetime | None = None


# The `not_before` of a parent that waits on its children with no deadline: only the unit that
# ends the last of them makes it due again.
NEVER = datetime(9999, 12, 31, tzinfo=UTC)


class Release(StrEnum):
    """How a parent's wait was released."""

    CHILDREN = "children"  # every child it waits on ended; a live wait's turn found it over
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


_REASONS = {
    "archive",
    "backoff",
    "cancelled",
    "children",
    "database_lost",
    "deadlock",
    "hold",
    "lane",
    "lease_expired",
    "multiple",
    "need",
    "older_writer",
    "poll",
    "pool_timeout",
    "provider",
    "retry",
    "schedule",
    "serialization",
    "stopped",
    "text_passes",
    "turn",
    "unserved",
    "wait",
    "worker",
}


def reason_code(reason: str | None) -> str | None:
    """Only operational categories may enter history, never a Worker's free text."""
    return reason if reason in _REASONS else None


@dataclass(frozen=True)
class Harvest:
    """One external intake run and its observed coverage and lease state."""

    run_id: int
    started_at: datetime
    finished_at: datetime | None
    alive: bool
    error: str | None
    coverage: str | None

    @property
    def running(self) -> bool:
        return self.finished_at is None and self.alive and not self.error


@dataclass(frozen=True)
class Incident:
    """One current operational warning. Age is in seconds."""

    work_id: int
    kind: str
    code: str
    age: float


@dataclass(frozen=True)
class Attempt:
    """One claim, from queue entry to release. An interrupted end is when loss was observed."""

    attempt: int
    queued_at: datetime | None
    due_at: datetime
    eligible_at: datetime
    admitted_after: str | None
    started_at: datetime
    batch_until: datetime | None
    provider_until: datetime | None
    ended_at: datetime | None
    outcome: str | None
    reason: str | None
    next_at: datetime | None
    service_error: str | None = None


@dataclass(frozen=True)
class WorkHistory:
    """Safe item summary and retained claims. Missing claims predate the recording writer."""

    work_id: int
    kind: str
    parent_id: int | None
    run_id: int | None
    state: str
    submitted_at: datetime
    not_before: datetime
    started_at: datetime | None
    ended_at: datetime | None
    outcome: str | None
    cost: Decimal | None
    progress: dict[str, int]
    progress_at: datetime | None
    wait_reason: str | None
    deadline: datetime | None
    consecutive_failures: int
    failure_since: datetime | None
    recovered_at: datetime | None
    attempts: int
    failures: int
    interruptions: int
    queue_seconds: float
    running_seconds: float
    run_ids: tuple[int, ...]
    expired: int
    omitted: int
    missing: int
    details: tuple[Attempt, ...]
    service_error: str | None = None
