"""One batch of operational evidence. Identifiers belong to details, never series labels."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

# Exclusive upper bounds in milliseconds. -1 is the overflow bucket.
BUCKETS = (1, 5, 10, 50, 100, 250, 500, 1000, 5000, 15000, 60000, 300000, 900000)


@dataclass(frozen=True, slots=True)
class Flush:
    id: UUID
    session: UUID
    started_at: datetime
    observations: list[bytes]
    dropped: int
    closing: bool
