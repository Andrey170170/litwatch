"""Process-local timings and pressure snapshots for the Database gate."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from time import monotonic
from typing import Literal

type Share = Literal["work_gate", "workers", "rest"]
type Stage = Literal["bounded", "share", "checkout"]


@dataclass(frozen=True, slots=True)
class WaitQueue:
    waiters: int
    oldest_wait_ms: float
    oldest_stage_ms: float


@dataclass(frozen=True, slots=True)
class DatabasePressure:
    waiters: int
    oldest_wait_ms: float
    bounded: WaitQueue
    share: dict[Share, WaitQueue]
    checkout: dict[Share, WaitQueue]


@dataclass(slots=True)
class UnitTiming:
    share: Share
    started: float
    stage: Stage | None
    stage_started: float
    bounded_ms: float = 0.0
    share_ms: float = 0.0
    checkout_ms: float = 0.0
    lock_ms: float = 0.0
    open_ms: float = 0.0
    slow: bool = False

    def advance(self, stage: Stage | None) -> None:
        now = monotonic()
        elapsed = (now - self.stage_started) * 1000
        if self.stage == "bounded":
            self.bounded_ms = elapsed
        elif self.stage == "share":
            self.share_ms = elapsed
        elif self.stage == "checkout":
            self.checkout_ms = elapsed
        self.stage = stage
        self.stage_started = now


def snapshot(waiting: Iterable[UnitTiming], shares: Iterable[Share]) -> DatabasePressure:
    now = monotonic()
    groups: dict[tuple[Stage, Share | None], tuple[int, float, float]] = {}
    for unit in waiting:
        stage = unit.stage
        if stage is None:
            continue
        key = (stage, None if stage == "bounded" else unit.share)
        count, first, entered = groups.get(key, (0, now, now))
        groups[key] = count + 1, min(first, unit.started), min(entered, unit.stage_started)

    def queue(stage: Stage, share: Share | None = None) -> WaitQueue:
        count, first, entered = groups.get((stage, share), (0, now, now))
        return WaitQueue(count, (now - first) * 1000, (now - entered) * 1000)

    return DatabasePressure(
        waiters=sum(group[0] for group in groups.values()),
        oldest_wait_ms=(now - min((group[1] for group in groups.values()), default=now)) * 1000,
        bounded=queue("bounded"),
        share={share: queue("share", share) for share in shares},
        checkout={share: queue("checkout", share) for share in shares},
    )
