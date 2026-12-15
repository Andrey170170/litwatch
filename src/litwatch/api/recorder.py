"""One service-lifetime writer for gate and request observations, outside their transactions."""

import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from litwatch.core.telemetry import Flush
from litwatch.core.work import EXPIRY, Lane
from litwatch.gates.context import attribution, bookkeeping, claim_id, current_work, request_id
from litwatch.gates.database import DatabaseGate
from litwatch.store import telemetry

log = logging.getLogger(__name__)
SLOW_REQUEST_MS = 1000
PRESSURE_MS = 5000
MAX_ENTRIES = 8192
MAX_BYTES = 32 * 1024**2
BATCH_ENTRIES = 256
BATCH_BYTES = 1024**2
DRAIN_SECONDS = 2


class Recorder:
    def __init__(self, db: DatabaseGate, *, debug: bool = False) -> None:
        self.record_debug = debug
        self.db = db
        self.session = uuid4()
        self.started = datetime.now(UTC)
        self.regular: deque[bytes] = deque()
        self.debug: deque[bytes] = deque()
        self.size = 0
        self.dropped = 0
        self.wake = asyncio.Event()
        self.stopping = False
        self._saved_drops = 0
        self.ready = asyncio.Event()
        self._marked = False
        self._started = False
        self.next_sample = self.started

    @property
    def queued(self) -> int:
        return len(self.regular) + len(self.debug)

    def _drop(self, count: int) -> None:
        self.dropped += count
        if self.dropped and self.dropped.bit_length() != (self.dropped - count).bit_length():
            log.warning("telemetry: dropped %d observations since startup", self.dropped)

    def observe(
        self,
        gate: str,
        operation: str,
        duration_ms: float,
        outcome: str,
        detail: dict[str, int | float | str],
        *,
        debug: bool = False,
    ) -> None:
        """Nonblocking. Producers supply stable names and selected fields, never request data."""
        work = current_work()
        who = attribution()
        claim = claim_id.get()
        if self.stopping or (work and work.item.kind == EXPIRY.kind):
            return
        keep = (
            outcome != "ok"
            or (gate == "api" and duration_ms >= SLOW_REQUEST_MS)
            or (
                gate == "database"
                and (
                    duration_ms >= PRESSURE_MS
                    or float(detail.get("lock_ms", 0)) >= 100
                    or detail.get("slow")
                )
            )
        )
        debug = (debug or self.record_debug) and not keep
        row = {
            "at": datetime.now(UTC).isoformat(),
            "gate": gate,
            "operation": operation,
            "outcome": outcome,
            "duration_ms": duration_ms,
            "detail": detail,
            "keep_days": 30 if keep else 7 if debug else 0,
            "work_id": claim[0] if claim else None,
            "attempt": claim[1] if claim else None,
            "request_id": str(rid) if (rid := request_id.get()) else None,
            "system_name": who.name if who and who.kind == "system" else None,
        }
        encoded = json.dumps(row, separators=(",", ":")).encode()
        if len(encoded) > MAX_BYTES:
            self._drop(1)
            return
        while self.queued >= MAX_ENTRIES or self.size + len(encoded) > MAX_BYTES:
            if debug or not self.debug:
                self._drop(1)
                return
            self.size -= len(self.debug.popleft())
            self._drop(1)
        (self.debug if debug else self.regular).append(encoded)
        self.size += len(encoded)
        if self.queued >= BATCH_ENTRIES or self.size >= BATCH_BYTES:
            self.wake.set()

    def batch(self) -> Flush | None:
        if (
            not self.queued
            and self._started
            and self._saved_drops == self.dropped
            and not self.stopping
        ):
            return None
        rows: list[bytes] = []
        size = 0
        while self.queued and len(rows) < BATCH_ENTRIES:
            source = self.regular or self.debug
            if rows and size + len(source[0]) > BATCH_BYTES:
                break
            row = source.popleft()
            rows.append(row)
            size += len(row)
        self.size -= size
        return Flush(
            uuid4(),
            self.session,
            self.started,
            rows,
            self.dropped,
            self.stopping and not self.queued,
        )

    async def _save(self, batch: Flush) -> None:
        for attempt in range(3):
            try:
                # Keep our place in bounded admission. Starting the write deadline
                # there would send us to the back of a wide journal queue on every retry.
                async with (
                    asyncio.timeout(None) as deadline,
                    self.db.write("telemetry", bounded=True) as unit,
                ):
                    deadline.reschedule(asyncio.get_running_loop().time() + 1.5)
                    if not self._marked:
                        await telemetry.start(unit, self.session, self.started)
                    await telemetry.flush(unit, batch)
                    now = datetime.now(UTC)
                    if now >= self.next_sample and not self.stopping:
                        depths = await telemetry.queues(unit)
                        for lane in Lane:
                            self.observe("queue", lane, 0, "ok", {"depth": depths.get(lane, 0)})
                        self.next_sample = now + timedelta(seconds=30)
            except Exception as exc:
                if attempt == 2:
                    log.warning("telemetry: flush failed (%s)", type(exc).__name__)
                    self._drop(len(batch.observations))
                    return
                await asyncio.sleep(0.1 * (attempt + 1))
            else:
                self._marked = True
                self._saved_drops = batch.dropped
                self._started = True
                return

    async def _writer(self) -> None:
        with bookkeeping("telemetry"):
            try:
                async with asyncio.timeout(1), self.db.write("telemetry", bounded=True) as unit:
                    await telemetry.start(unit, self.session, self.started)
                self._marked = True
            except Exception:
                log.warning("telemetry: could not mark startup, possible gap")
            finally:
                self.ready.set()
            while True:
                self.wake.clear()
                batch = self.batch()
                if batch:
                    await self._save(batch)
                    if batch.closing:
                        return
                if (
                    self.stopping
                    or self.wake.is_set()
                    or self.queued >= BATCH_ENTRIES
                    or self.size >= BATCH_BYTES
                ):
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), timeout=1)

    async def _sample(self) -> None:
        """Keep watching even if the writer cannot get a connection."""
        alarm = False
        while True:
            await asyncio.sleep(1)
            pressure = self.db.pressure()
            if pressure.waiters or alarm:
                stalled = pressure.oldest_wait_ms >= PRESSURE_MS
                if stalled != alarm:
                    log.log(
                        logging.WARNING if stalled else logging.INFO,
                        "database: %d waiting, oldest %.2fs",
                        pressure.waiters,
                        pressure.oldest_wait_ms / 1000,
                    )
                self.observe(
                    "pressure",
                    "connections",
                    pressure.oldest_wait_ms,
                    "stalled" if stalled else "ok",
                    {
                        "depth": pressure.waiters,
                        "bounded": pressure.bounded.waiters,
                        "share": sum(q.waiters for q in pressure.share.values()),
                        "checkout": sum(q.waiters for q in pressure.checkout.values()),
                    },
                )
                alarm = stalled

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        self._writing = writer = asyncio.create_task(self._writer())
        sampler = asyncio.create_task(self._sample())
        self.db.observe = self.observe
        try:
            # Service startup can proceed even when the writer cannot get a connection.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.ready.wait(), timeout=1)
            yield
        finally:
            self.db.observe = None
            sampler.cancel()
            self.stopping = True
            self.wake.set()
            _, pending = await asyncio.wait({writer}, timeout=DRAIN_SECONDS)
            if pending:
                log.warning("telemetry: final drain timed out, possible gap")
                writer.cancel()
                # The cancelled driver may still be unwinding. Keep ownership
                # without holding up service shutdown or starting another writer.
                writer.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            else:
                await asyncio.gather(writer, return_exceptions=True)
            await asyncio.gather(sampler, return_exceptions=True)
