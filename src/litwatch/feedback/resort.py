"""Re-sorting after a taxonomy edit (docs/specs/architecture/a3-lanes.md, "Taxonomy edits"): the
`settle` item's Worker, which settles the papers edits queued (`word.queue`), a chunk per try.

Each try settles the first `word.CHUNK` queued papers in a unit of their own
(`word.settle_queued`), then asks to run again at once while more may wait, so other owner work
takes its turn between chunks, and ends once a chunk finds fewer. A chunk that fails, whatever
the error, is tried again after a delay that doubles with each failure in a row
(`gates.work.backoff`), its papers still queued and so still re-sorting. The count of failures in
a row, the last error and when it came are kept on the item (`scope`), so they outlast a restart;
from the `SHOWN`th on, the item is failing (`failing`), which the Taxonomy API reports to the
owner while papers are queued, and the log records as an error. A chunk that settles clears them
in the unit that settles it. A failure that cannot even be recorded gives the item back to be
tried again (`gates.work.TryAgain`), so the queue never loses its item; and `serve` makes sure an
item is open for what is queued as it starts (`sweep`), whatever left the queue without one."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, TypedDict

from litwatch.core.privacy import diagnostic
from litwatch.core.work import SETTLE, SETTLE_KEY, ItemState, WorkItem
from litwatch.feedback import word
from litwatch.gates.database import DatabaseGate, LeaseLostError
from litwatch.gates.work import Done, Later, TryAgain, backoff
from litwatch.store import settle as settle_store
from litwatch.store import work as work_store
from litwatch.store.text import stored

log = logging.getLogger(__name__)

# From this failure in a row on, a chunk that keeps failing is shown to the owner.
SHOWN = 5


class Failing(TypedDict):
    """The `settle` item's failures in a row, the last error and when it came."""

    failures: int
    error: str
    failed_at: str


def failing(item: WorkItem | None) -> Failing | None:
    """The failures of the `settle` item `item` while it is open, once it has failed `SHOWN`
    times in a row, else None."""
    if item is None or item.state == ItemState.ENDED:
        return None
    scope: dict[str, Any] = item.scope
    failures = scope.get("failures", 0)
    if not isinstance(failures, int) or failures < SHOWN:
        return None
    return Failing(
        failures=failures, error=diagnostic(str(scope.get("error"))), failed_at=scope["failed_at"]
    )


class SettleWorker:
    """Settles the settle queue on `db`, by the configuration's `rules` (`word.rules`)."""

    def __init__(self, db: DatabaseGate, rules: word.Rules) -> None:
        self.db, self.rules = db, rules

    async def sweep(self) -> None:
        """Make sure an item is open while papers are queued, as `serve` starts: one that is
        open keeps its time, its backoff included (`store.work.ensure`)."""
        async with self.db.write("settle queue: sweep") as unit:
            if await settle_store.first(unit, 1):
                await work_store.ensure(unit, SETTLE, SETTLE_KEY)

    async def __call__(self, item: WorkItem) -> Done | Later:
        failures = item.scope.get("failures", 0)
        clear = item.id if failures else None
        try:
            found = await word.settle_queued(self.db, self.rules, clear=clear)
        except LeaseLostError:
            raise  # no longer this try's to record
        except Exception as exc:
            failures += 1
            error = stored(f"{type(exc).__name__}: {exc}")
            try:
                async with self.db.write("settle queue: failed") as unit:
                    await work_store.merge_scope(
                        unit,
                        item.id,
                        {
                            "failures": failures,
                            "error": error,
                            "failed_at": datetime.now(UTC).isoformat(),
                        },
                    )
            except LeaseLostError:
                raise
            except Exception as recording:
                raise TryAgain(f"settle queue: a failed chunk not recorded: {error}") from recording
            log.log(
                logging.ERROR if failures >= SHOWN else logging.WARNING,
                "settle queue: a chunk failed (%s in a row), tried again: %s",
                failures,
                error,
                exc_info=exc if failures >= SHOWN else None,
            )
            return Later(datetime.now(UTC) + backoff(failures), reason="backoff", failed=True)
        if found == word.CHUNK:
            return Later(datetime.now(UTC), reason="turn")
        return Done()
