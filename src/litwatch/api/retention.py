"""One hourly cleanup item. Each chunk releases its connection and lease fence."""

from datetime import UTC, datetime

from litwatch.core.work import EXPIRY, WorkItem
from litwatch.gates.context import bookkeeping
from litwatch.gates.database import DatabaseGate
from litwatch.store import telemetry, work, work_history


class Retention:
    def __init__(self, db: DatabaseGate) -> None:
        self.db = db
        self.submitted: datetime | None = None

    async def upkeep(self) -> None:
        hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        if hour == self.submitted:
            return
        with bookkeeping("telemetry"):
            async with self.db.write("schedule expiry", work_gate=True) as unit:
                await work.submit(unit, EXPIRY, hour.isoformat(), lasting=True)
        self.submitted = hour

    async def __call__(self, item: WorkItem) -> None:
        limit = 500
        while True:
            async with self.db.write("expire telemetry", bounded=True) as unit:
                if await telemetry.summarize_work(unit, limit) == limit:
                    continue
                attempts = await work_history.expire(unit, limit)
                expired = await telemetry.expire(unit, limit)
            if max(attempts, expired) < limit:
                break
