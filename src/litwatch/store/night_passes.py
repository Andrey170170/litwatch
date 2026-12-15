"""The pass and work item identities a nightly observed (A4 D4)."""

from collections.abc import Sequence
from typing import Literal

from litwatch.gates.database import WriteUnit

type PassLink = tuple[int, int | None]


async def record(
    unit: WriteUnit,
    night_id: int,
    passes: Sequence[PassLink],
    phase: Literal["dispatch", "wait", "blocked", "drain"],
) -> None:
    """Keep an observation as dispatch or a digest check, with the work item seen then.

    `blocked` marks a pre-cutoff check that put the parent back to wait. `drain` marks
    the same during the post-cutoff drain. A check can observe passes it does not wait for.
    """
    if not passes:
        return
    await unit.execute(
        """
        INSERT INTO night_passes (night_id, pass_id, work_id, dispatched, waited, blocked, drained)
        SELECT %s, pass_id, work_id, %s, %s, %s, %s
        FROM unnest(%s::bigint[], %s::bigint[]) AS found(pass_id, work_id)
        ON CONFLICT (night_id, pass_id, work_id) DO UPDATE SET
            dispatched = night_passes.dispatched OR EXCLUDED.dispatched,
            waited = night_passes.waited OR EXCLUDED.waited,
            blocked = night_passes.blocked OR EXCLUDED.blocked,
            drained = night_passes.drained OR EXCLUDED.drained
        WHERE (EXCLUDED.dispatched AND NOT night_passes.dispatched)
           OR (EXCLUDED.waited AND NOT night_passes.waited)
           OR (EXCLUDED.blocked AND NOT night_passes.blocked)
           OR (EXCLUDED.drained AND NOT night_passes.drained)
        """,
        (
            night_id,
            phase == "dispatch",
            phase != "dispatch",
            phase in ("blocked", "drain"),
            phase == "drain",
            [pass_id for pass_id, _ in passes],
            [work_id for _, work_id in passes],
        ),
    )
