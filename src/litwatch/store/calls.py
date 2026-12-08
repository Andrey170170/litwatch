"""The model call journal: durable accounting and exact-request reuse; and what each provider
last said, its latest account error and reply (`provider_observations`).

A call's row opens before it is sent (`start`; a batch's calls all at once, with the batch's
reference, `start_many`) and is settled once. A normal call's by its reply's charge (`record`),
then its output (`accept`) or why it could not be used (`reject`). A batched call's by its
batch's one settlement (`settle_batch`, or `unsent` for a batch not made); the call that waits
on it then saves only its output or why that could not be used, on that row. A row settled is
not settled again, so a batch read twice is accounted for once.

Every unit is the Model gate's bookkeeping (`gates.context.bookkeeping`), not fenced: a call's
charge stands whatever becomes of its item's lease; and bounded (`DatabaseGate.read`): a
batching step has every call in flight at once, and their units queue for half the Workers'
share of the pool rather than take it all. A run's cost and calls by role are derived from its
rows under its `retally` lock (`tally`), by its close and by each batch settlement that reaches
it alike, so whichever writes last has seen every row. A batch settlement commits its calls'
outcomes, what the provider said with them and the totals of the runs it reached in one unit,
which takes those runs' `retally` locks (in the gate's order) as it opens, before it touches a
row (`_settling`)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, LiteralString

from psycopg.types.json import Jsonb

from litwatch.core.budget import (
    MAY_HAVE_BEEN_MADE,
    NOT_MADE,
    CallOutcome,
    CallStart,
    Found,
    Usage,
)
from litwatch.gates.context import bookkeeping
from litwatch.gates.database import DatabaseGate, Query, ReadUnit, WriteUnit
from litwatch.store.text import stored

RESULTS_KEPT = timedelta(days=28)  # how long a batch's calls are waited on and accounted for
EVAL = "eval"  # an evaluation run's kind: its calls say nothing to the status document
# A call not of an evaluation run (one of no run included): production's reuse and its price
# estimates read only these (docs/plans/a2-work-gate.md); an evaluation's journal reads all.
_NOT_EVAL = f"NOT EXISTS (SELECT 1 FROM runs e WHERE e.id = run_id AND e.kind = '{EVAL}')"
_READ = f"(%(any)s OR {_NOT_EVAL})"
# The same (every call has a run: `inference_calls.run_id` is NOT NULL), with the evaluation
# runs read once (an InitPlan) instead of once per call: for a scan over a model's every call,
# whose count the planner cannot estimate from `usage` (it guesses one, and walks `runs` for
# each of 39k calls, ~2 s on production's data, A3 P5's V6). A lookup that stops at its first
# rows keeps `_NOT_EVAL`, which is cheaper there.
_NOT_EVAL_ALL = f"run_id <> ALL (ARRAY(SELECT id FROM runs WHERE kind = '{EVAL}'))"
GATE = "model gate"  # the system attribution the journal's units run under

# The live claims that sent batch `{batch}`'s calls (`w`): each call's run is alive by the claim
# it was opened under (`store.runs.ALIVE`, its `lease_token`), which a take-back of the same item
# replaces, and a P3 row's run too (its calls name no item). A claim of the asking item
# (`%(me)s`) does not count: it is this process's own.
_CLAIMS = (
    "FROM inference_calls l JOIN runs r ON r.id = l.run_id "
    "JOIN work_items w ON w.lease_token = r.lease_token WHERE l.batch_id = {batch} "
    "AND w.state = 'running' AND w.lease_until > clock_timestamp() "
    "AND w.id IS DISTINCT FROM %(me)s"
)
# A batch's identity, from its rows' opening on: its first call's id, whatever it is known by
# (its staged reference, then its id; the same rows move from one to the other together). Read
# as the batch's first entry in `inference_calls_batch_first_idx` (0056, `(batch_id, id)`). Not
# `min(id)` nor `batch_id = …`: with an equality the planner drops `batch_id` from the order,
# then may walk `inference_calls_pkey` from the table's start for the batch's first row (~50 ms
# on a production copy, the open batch's rows last); bounded on both sides, only that index
# gives the order without sorting the table.
_FIRST = (
    "(SELECT f.id FROM inference_calls f WHERE f.batch_id >= {batch} AND f.batch_id <= {batch} "
    "ORDER BY f.batch_id, f.id LIMIT 1)"
)
# A batch's terminal answer to a call, which a call asking again in the same item consumes
# rather than paying for the same answer twice: a refusal, a truncation.
_STOPPED = "(c.error LIKE 'refused%%' OR c.error = 'truncated')"
# The item call `c` served: its own, or, for a P3 row (its calls name no item), its run's.
_ITEM = "coalesce(c.work_id, (SELECT i.work_id FROM runs i WHERE i.id = c.run_id))"
# What a provider said, kept in `provider_observations` by the same statement as the call rows
# it came with (`c`, returning `via`, `replied` and `responded_at`), so the two never part and
# the reply's time is its row's own. Observations from other processes can commit out of
# order: each keeps the later.
_REPLIED = (
    "o AS (INSERT INTO provider_observations AS o (provider, replied_at) "
    "SELECT via, max(responded_at) FROM c WHERE replied AND via IS NOT NULL GROUP BY via "
    "ON CONFLICT (provider) DO UPDATE SET "
    "replied_at = greatest(o.replied_at, EXCLUDED.replied_at))"
)
_ACCOUNT_ERROR = (
    "INSERT INTO provider_observations AS o (provider, account_error, account_error_at) "
    "SELECT %(provider)s::text, %(account)s, clock_timestamp() {source} "
    "ON CONFLICT (provider) DO UPDATE SET "
    "account_error = CASE WHEN o.account_error_at > EXCLUDED.account_error_at "
    "THEN o.account_error ELSE EXCLUDED.account_error END, "
    "account_error_at = greatest(o.account_error_at, EXCLUDED.account_error_at)"
)
# A settlement's usage (`a.usage`, None fields left out) merged into its row's (`c`): the row
# keeps its configured model and effort, as the answer knows its provider's name for the model,
# and no effort.
_MERGED = (
    "c.usage || coalesce(a.usage, '{}') || "
    "jsonb_build_object('model', c.usage->'model', 'effort', c.usage->'effort')"
)
# Settlements as rows (`a`): by request key or by call id.
_SETTLED = (
    "jsonb_to_recordset(%(settled)s) AS a({of}, usage jsonb, error text, reply text, "
    "replied boolean)"
)
# The rows not yet settled (`u`): no output, no error, no reply's time.
_UNSETTLED = "u.output IS NULL AND u.error IS NULL AND u.responded_at IS NULL"


def _settled(outcomes: Iterable[tuple[Any, CallOutcome]], name: str) -> Jsonb:
    """Settlements as `_SETTLED` reads them, each under `name` (its key or its call's id)."""
    return Jsonb(
        [
            {
                name: of,
                "usage": o.usage and o.usage.model_dump(mode="json", exclude_none=True),
                "error": o.error and stored(o.error),
                "reply": o.reply and stored(o.reply, None),
                "replied": o.replied,
            }
            for of, o in outcomes
        ]
    )


class CallJournal:
    """The calls of run `run_id`, or with none the Model gate's own journal, which opens and
    settles the calls of every run's batches. Each read and write is a short unit of its own on
    `db`: calls finish while the job works, and no model call runs inside a unit. Its units are
    bounded (`DatabaseGate.read`): every journal of the process shares the gate's one bound, so
    however many calls are in flight, their bookkeeping holds at most half the Workers' share
    of the pool. Without
    `observes` (an evaluation run, which writes its own tables only) it keeps no provider
    observations, and its calls neither batch nor wait on a batch. A run that observes reuses no
    evaluation run's answer, nor counts its refusals (`lookup`, `cached`, `refused`); without
    `reuses` (a harness that measures each candidate afresh: `eval classify`, `briefs`,
    `ladders`), a journal reuses nothing at all."""

    def __init__(
        self,
        db: DatabaseGate,
        run_id: int | None = None,
        *,
        observes: bool = True,
        reuses: bool = True,
    ) -> None:
        self.db, self.run_id, self.observes, self.reuses = db, run_id, observes, reuses

    async def _one(self, name: str, query: Query, params: Any = None) -> dict[str, Any] | None:
        """The first row of a read, in a bounded read unit of its own."""
        with bookkeeping(GATE):
            async with self.db.read(f"journal: {name}", bounded=True) as unit:
                return await (await unit.execute(query, params)).fetchone()

    async def _all(self, name: str, query: Query, params: Any = None) -> list[dict[str, Any]]:
        with bookkeeping(GATE):
            async with self.db.read(f"journal: {name}", bounded=True) as unit:
                return await (await unit.execute(query, params)).fetchall()

    @asynccontextmanager
    async def _writing(self, name: str, locks: Iterable[Any] = ()) -> AsyncGenerator[WriteUnit]:
        with bookkeeping(GATE):
            async with self.db.write(f"journal: {name}", locks=locks, bounded=True) as unit:
                yield unit

    async def _write(self, name: str, query: Query, params: Any = None) -> list[dict[str, Any]]:
        """A write, in a write unit of its own; the rows it returns, if any."""
        async with self._writing(name) as unit:
            cur = await unit.execute(query, params)
            return await cur.fetchall() if cur.description else []

    async def cached(self, key: str) -> dict[str, Any] | None:
        if not self.reuses:
            return None
        return await self._one(
            "cached",
            "SELECT id, output, usage FROM inference_calls "
            "WHERE request_key = %(key)s AND output IS NOT NULL AND invalidated_at IS NULL "
            f"AND {_READ} ORDER BY id LIMIT 1",
            {"key": key, "any": not self.observes},
        )

    async def start(self, call: CallStart) -> int:
        """A call about to be sent: its row, before any reply."""
        (call_id,) = await self.start_many([call])
        return call_id

    async def start_many(
        self,
        calls: list[CallStart],
        batch_id: str | None = None,
        opened: Callable[[list[int]], None] | None = None,
    ) -> list[int]:
        """The rows of calls of distinct requests, in their order, opened in one statement, so
        all are or none is; with `batch_id`, naming the batch they go out in (its staged
        reference, before it has an id). `opened` is given their ids before they are
        committed, so whatever it records is there before another unit can read them."""
        async with self._writing("start") as unit:
            cur = await unit.execute(
                "INSERT INTO inference_calls "
                "(run_id, work_id, operation, request_key, usage, paper_id, reserved, batch_id) "
                "SELECT run_id, work_id, operation, key, usage, paper_id, reserved, %(batch)s "
                "FROM jsonb_to_recordset(%(calls)s) AS s(run_id bigint, work_id bigint, "
                "operation text, key text, usage jsonb, paper_id text, reserved double precision) "
                "RETURNING id, request_key",
                {
                    "batch": batch_id,
                    "calls": Jsonb(
                        [
                            c.model_dump(mode="json", exclude={"model", "via", "effort"})
                            | {"usage": _opened(c).model_dump(mode="json")}
                            for c in calls
                        ]
                    ),
                },
            )
            found = {r["request_key"]: r["id"] for r in await cur.fetchall()}
            ids = [found[c.key] for c in calls]
            if opened is not None:
                opened(ids)
        return ids

    async def batched(self, call_ids: list[int], batch_id: str, provider: str) -> None:
        """The calls went out in `provider`'s batch `batch_id`."""
        await self._write(
            "batched",
            "UPDATE inference_calls SET batch_id = %s, "
            "usage = usage || jsonb_build_object('via', %s::text) WHERE id = ANY(%s)",
            (batch_id, provider, call_ids),
        )

    async def adopted(self, reference: str, batch_id: str) -> None:
        """The batch staged as `reference` was found: its calls' rows name its id."""
        await self._write(
            "batch adopted",
            "UPDATE inference_calls SET batch_id = %s WHERE batch_id = %s",
            (batch_id, reference),
        )

    async def lookup(
        self, keys: list[str], me: int | None, *, batched: Sequence[str] = ()
    ) -> dict[str, Found]:
        """What the journal holds for each of `keys` and `batched`, asked by work item `me`, in
        one read (`Found`): for `keys`, its saved, validated answer (as `cached` gives it; none
        without `reuses`); for `batched` (the key a flight may batch), the refusal or truncation a
        batch gave a call of it that `me` sent (the
        row's item, or a P3 row's run's: its calls name no item; its attempt before was killed,
        or taken back), which `me` consumes rather than asking the same model again; and every
        row of it in a batch not yet settled, newest first, so a run started again waits on a
        batch instead of paying again, each with whether a live claim but `me`'s sent it: the
        Model gate leaves another process's live item's batch to it unless it follows it, and
        looks at the next row (`llm.gateway.Gateway._batched`). Anthropic keeps a batch's
        results for 29 days; `RESULTS_KEPT` stays inside that. Each part reads by its index:
        the saved answer by `inference_calls_cache_idx`, the batch rows by
        `inference_calls_unanswered_idx`, their batch's identity and live claims by
        `inference_calls_batch_first_idx`."""
        every = list(dict.fromkeys([*keys, *batched]))
        if not every or not (self.reuses and keys or batched):
            return {key: Found() for key in every}
        claims = _CLAIMS.format(batch="c.batch_id")
        first = _FIRST.format(batch="c.batch_id")
        rows = await self._all(
            "lookup",
            "SELECT 'cached' AS kind, h.request_key, h.id, h.output, h.usage, "
            "NULL::text AS error, NULL::text AS batch_id, NULL::bigint AS batch, false AS live "
            "FROM unnest(%(keys)s::text[]) AS k(key) CROSS JOIN LATERAL ("
            "SELECT id, request_key, output, usage FROM inference_calls "
            "WHERE request_key = k.key AND output IS NOT NULL AND invalidated_at IS NULL "
            f"AND {_READ} ORDER BY id LIMIT 1) h WHERE %(reuses)s "
            "UNION ALL "
            "SELECT CASE WHEN c.error IS NULL THEN 'batch' ELSE 'stop' END, c.request_key, c.id, "
            f"NULL, c.usage, c.error, c.batch_id, CASE WHEN c.error IS NULL THEN {first} END, "
            f"CASE WHEN c.error IS NULL THEN EXISTS (SELECT 1 {claims}) ELSE false END "
            "FROM inference_calls c WHERE c.request_key = ANY(%(batched)s::text[]) "
            "AND c.batch_id IS NOT NULL AND c.output IS NULL "
            "AND c.started_at > now() - %(kept)s "
            f"AND (c.error IS NULL OR {_ITEM} = %(me)s AND {_STOPPED}) ORDER BY id DESC",
            {
                "keys": keys,
                "reuses": self.reuses,
                "any": not self.observes,
                "batched": list(batched),
                "kept": RESULTS_KEPT,
                "me": me,
            },
        )
        cached: dict[str, dict[str, Any]] = {}
        stops: dict[str, dict[str, Any]] = {}
        candidates: dict[str, list[dict[str, Any]]] = {key: [] for key in every}
        for row in rows:  # newest first
            key, kind = row.pop("request_key"), row.pop("kind")
            if kind == "cached":
                cached[key] = {"id": row["id"], "output": row["output"], "usage": row["usage"]}
            elif kind == "stop":
                stops.setdefault(key, row)
            else:
                candidates[key].append(row)
        return {key: Found(cached.get(key), stops.get(key), candidates[key]) for key in every}

    async def batch_rows(self, batch: int) -> dict[str, Any]:
        """The rows of the batch of identity `batch`, summed up: the name the batch goes by now
        (`batch_id`: its staged reference, or its id; None when it has no rows) and whether any
        was settled as may have been made (`given_up`: looked for and not found, or its
        creation's outcome unknown and no way to find it). Read once, as the batch is adopted
        (`llm.batches.Batcher.adopt`)."""
        (row,) = await self._all(
            "batch rows",
            "SELECT min(c.batch_id) AS batch_id, "
            "coalesce(bool_or(c.error LIKE %(gone)s), false) AS given_up "
            "FROM inference_calls c "
            "WHERE c.batch_id = (SELECT f.batch_id FROM inference_calls f WHERE f.id = %(batch)s)",
            {"gone": f"{MAY_HAVE_BEEN_MADE}%", "batch": batch},
        )
        return row

    async def open_batches(self, batches: list[int] | None = None) -> list[dict[str, Any]]:
        """The batches with calls not yet settled (of the identities `batches`, else all): each
        one's identity (`batch`), the name it goes by now (`batch_id`), the provider it went to
        and, while a live claim sent it, when the latest such lease lapses (`live_until`; None
        for a dead run's batch, or one given up on): a live claim's batch is left to it, and
        taken over once that claim's lease lapses unrenewed (`ModelGate.recover`)."""
        among = "" if batches is None else "AND b.batch = ANY(%(among)s) "
        claims = _CLAIMS.format(batch="b.batch_id")
        return await self._all(
            "open batches",
            "SELECT b.batch, b.batch_id, b.provider, "
            f"(SELECT max(w.lease_until) {claims}) AS live_until FROM ("
            "SELECT c.batch_id, min(c.id) AS batch, min(c.usage->>'via') AS provider, "
            "bool_or(c.output IS NULL AND c.error IS NULL AND c.responded_at IS NULL) AS open "
            "FROM inference_calls c WHERE c.batch_id IS NOT NULL "
            "AND c.started_at > now() - %(kept)s GROUP BY c.batch_id) b "
            f"WHERE b.open {among}ORDER BY b.batch",
            {"kept": RESULTS_KEPT, "among": batches, "me": None},
        )

    @asynccontextmanager
    async def _settling(
        self, name: str, where: LiteralString, params: Any
    ) -> AsyncGenerator[WriteUnit]:
        """A settlement's unit: holding the `retally` locks of the runs whose rows `where` (on
        `u`) picks and are not yet settled, read just before it opens (a batch's rows are all
        opened before it is made, so none joins them), each of those runs retallied before it
        commits. A row settled meanwhile is left alone, and its run's tally is the same."""
        found = await self._all(
            f"{name}: runs",
            f"SELECT DISTINCT u.run_id FROM inference_calls u WHERE {where} AND {_UNSETTLED}",
            params,
        )
        runs = sorted(r["run_id"] for r in found)
        async with self._writing(name, [("retally", r) for r in runs]) as unit:
            yield unit
            for run_id in runs:
                await tally(unit, run_id)

    async def settle_batch(
        self, batch_id: str, answers: dict[str, CallOutcome], *, rest: str | None = None
    ) -> None:
        """Batch `batch_id`'s outcome, in one unit with its runs' totals (`_settling`): each
        request's answer (`answers`, by request key) on the call that asked for it, if not yet
        settled; with `rest`, every other call of it not yet settled fails with that, its charge
        unknown (the batch ended without naming it, or is gone). An account error it settles
        fails its provider, observed with it: a batch read again settles nothing, and observes
        nothing again. A refusal or truncation on a row whose charge and reply time are
        recorded without it (P3 kept a batch's reply so when no call waited) is put on that row,
        its charge and time kept, so the refusal is known and is not asked for again."""
        replied = "" if self.observes else "AND false"
        async with self._settling("settle batch", "u.batch_id = %s", (batch_id,)) as unit:
            cur = await unit.execute(
                f"WITH a AS (SELECT * FROM {_SETTLED.format(of='key text')}), "
                f"c AS (UPDATE inference_calls c SET usage = {_MERGED}, error = a.error, "
                "reply = coalesce(a.reply, c.reply), responded_at = clock_timestamp() FROM a "
                "WHERE c.batch_id = %(batch)s AND c.request_key = a.key AND c.output IS NULL "
                "AND c.error IS NULL AND c.responded_at IS NULL RETURNING c.usage->>'via' AS via, "
                f"a.replied {replied} AS replied, c.responded_at, c.error), {_REPLIED} "
                "SELECT via, error FROM c WHERE error LIKE 'account:%%' LIMIT 1",
                {"batch": batch_id, "settled": _settled(answers.items(), "key")},
            )
            if (account := await cur.fetchone()) and self.observes:
                await unit.execute(
                    _ACCOUNT_ERROR.format(source=""),
                    {"provider": account["via"], "account": account["error"]},
                )
            if stops := [(k, o) for k, o in answers.items() if _stop(o.error)]:
                await unit.execute(
                    f"WITH a AS (SELECT * FROM {_SETTLED.format(of='key text')}) "
                    "UPDATE inference_calls c SET error = a.error, "
                    "reply = coalesce(a.reply, c.reply) FROM a "
                    "WHERE c.batch_id = %(batch)s AND c.request_key = a.key "
                    "AND c.output IS NULL AND c.error IS NULL AND c.responded_at IS NOT NULL",
                    {"batch": batch_id, "settled": _settled(stops, "key")},
                )
            if rest is not None:
                await unit.execute(
                    "UPDATE inference_calls SET error = %s, responded_at = clock_timestamp() "
                    "WHERE batch_id = %s AND output IS NULL AND error IS NULL "
                    "AND responded_at IS NULL AND request_key <> ALL(%s::text[])",
                    (stored(rest), batch_id, list(answers)),
                )

    async def unsent(
        self, call_ids: list[int], outcome: CallOutcome, *, account: str | None = None
    ) -> None:
        """The calls' batch was not made, or may have been and was not found: their rows settled
        with `outcome` (no charge for a batch not made, an unknown one for a batch that may have
        been), each call asked again on a row of its own, in one unit with their runs' totals;
        with `account`, that provider refused the batch for the account, observed with them."""
        observed = account is not None and self.observes
        async with self._settling("unsent", "u.id = ANY(%s)", (call_ids,)) as unit:
            cur = await unit.execute(
                f"WITH a AS (SELECT * FROM {_SETTLED.format(of='id bigint')}) "
                f"UPDATE inference_calls c SET usage = {_MERGED}, error = a.error, "
                "responded_at = clock_timestamp() FROM a WHERE c.id = a.id "
                "AND c.output IS NULL AND c.error IS NULL RETURNING c.id",
                {"settled": _settled(((i, outcome) for i in call_ids), "id")},
            )
            if await cur.fetchall() and observed and outcome.error:
                await unit.execute(
                    _ACCOUNT_ERROR.format(source=""),
                    {"provider": account, "account": stored(outcome.error)},
                )

    async def record(self, call_id: int, usage: Usage) -> None:
        """A normal call's reply came: its accounting, whether or not the answer is usable, and
        that the provider replied, unless the reply is shared from another call's. A failure's
        charge is its `reject`'s."""
        replied = self.observes and not usage.reused
        await self._write(
            "record",
            "WITH c AS (UPDATE inference_calls SET usage = %(usage)s, "
            "responded_at = clock_timestamp() WHERE id = %(id)s "
            "RETURNING usage->>'via' AS via, %(replied)s AS replied, responded_at), "
            f"{_REPLIED} SELECT 1",
            {"usage": Jsonb(usage.model_dump(mode="json")), "id": call_id, "replied": replied},
        )

    async def account_error(self, provider: str, error: str) -> None:
        """The provider refused a batch's creation, status or results read for the account
        (models.md, the gateway), seen by its batcher whether or not a call waits on it. A
        normal call's is its `reject`; a request's in a batch, its batch's settlement's."""
        if not self.observes:
            return
        await self._write(
            "account error",
            _ACCOUNT_ERROR.format(source=""),
            {"provider": provider, "account": stored(error)},
        )

    async def accept(self, call_id: int, output: dict[str, Any]) -> None:
        """The call's validated output, on its row unless that is settled already: a batched
        call's row is saved by the first of the calls sharing it to validate its reply."""
        await self._write(
            "accept",
            "UPDATE inference_calls SET output = %s "
            "WHERE id = %s AND output IS NULL AND error IS NULL",
            (Jsonb(output), call_id),
        )

    async def reject(
        self,
        call_id: int,
        error: str,
        reply: str | None = None,
        *,
        account: str | None = None,
        usage: Usage | None = None,
    ) -> None:
        """The call got no usable answer, on its row unless that is settled already; with
        `usage`, what the failure was charged, accounted for in the same write and not a reply
        (`record`); with `account`, that provider refused it for the account, which is observed
        with it (`observes`)."""
        account = account if self.observes else None
        charged = ", usage = %(usage)s, responded_at = clock_timestamp()" if usage else ""
        update = (
            f"UPDATE inference_calls SET error = %(error)s, reply = %(reply)s{charged} "
            "WHERE id = %(id)s AND output IS NULL AND error IS NULL"
        )
        observed = _ACCOUNT_ERROR.format(source="FROM c")
        await self._write(
            "reject",
            f"WITH c AS ({update} RETURNING id), o AS ({observed}) SELECT 1" if account else update,
            {
                "error": stored(error),
                "reply": reply and stored(reply, None),
                "id": call_id,
                "provider": account,
                "account": stored(error),
                "usage": Jsonb(usage.model_dump(mode="json")) if usage else None,
            },
        )

    async def refused(self, key: str, paper_id: str | None) -> bool:
        """Whether a call of this identical request about the paper was refused, in any run
        this journal reads (`cached`)."""
        if not self.reuses:
            return False
        row = await self._one(
            "refused",
            "SELECT 1 FROM inference_calls WHERE paper_id IS NOT DISTINCT FROM %(paper)s "
            f"AND request_key = %(key)s AND error LIKE 'refused%%' AND {_READ} LIMIT 1",
            {"paper": paper_id, "key": key, "any": not self.observes},
        )
        return row is not None


def _stop(error: str | None) -> bool:
    """Whether a settlement's error is a refusal or a truncation (`_STOPPED`)."""
    return error is not None and (error.startswith("refused") or error == "truncated")


def _opened(call: CallStart) -> Usage:
    """A row's usage before any reply: its configured model, provider and effort."""
    return Usage(model=call.model, via=call.via, effort=call.effort)


# A call's row that counts as a call: answered, failed, or out in a provider's batch. A row
# opened and never sent (its batch only staged) nor answered, which an attempt killed meanwhile
# leaves, costs nothing and counts nothing; the attempt tried again asks on rows of its own. Nor
# does one settled as its staged batch was not made, before anything was sent (`NOT_MADE`): its
# call asks again on a row of its own. A submission whose outcome is unknown counts.
_SENT = (
    "((responded_at IS NOT NULL OR error IS NOT NULL "
    "OR (batch_id IS NOT NULL AND batch_id NOT LIKE 'staged:%%'))"  # `llm.batches.STAGED`
    " AND (error IS NULL OR error NOT IN ("
    "'provider: the batch was not made: its deadline passed', "
    "'provider: the batch was not made: no call waits on it')))"
)
assert all(f"'{e}'" in _SENT for e in NOT_MADE)


async def tally(unit: WriteUnit, run_id: int) -> None:
    """Set the run's cost, and its calls and cost by role, from its calls' rows as they stand
    (those sent, `_SENT`): under the run's `retally` lock, which the unit holds, so a tally that
    waited for another sees what that one saw and more."""
    await unit.execute(
        "UPDATE runs SET cost = t.cost, counts = jsonb_set(counts, '{calls}', t.calls) "
        "FROM (SELECT round(coalesce(sum(cost), 0)::numeric, 4) AS cost, "
        "coalesce(jsonb_object_agg(operation, jsonb_build_object('calls', calls, "
        "'cost', cost)), '{}') AS calls FROM (SELECT operation, count(*) AS calls, "
        "coalesce(sum((usage->>'cost')::numeric), 0)::float AS cost FROM inference_calls "
        f"WHERE run_id = %(run)s AND {_SENT} GROUP BY operation) roles) t "
        "WHERE runs.id = %(run)s",
        {"run": run_id},
    )


async def spent_since(unit: ReadUnit, since: datetime) -> dict[str, float]:
    """What every run's calls started since `since` cost, per provider account (`usage.via`).
    A reused reply costs nothing; a call of unknown cost counts nothing."""
    rows = await (
        await unit.execute(
            "SELECT usage->>'via' AS via, sum((usage->>'cost')::numeric) AS cost "
            "FROM inference_calls WHERE started_at >= %s AND usage->>'via' IS NOT NULL "
            "AND usage->>'cost' IS NOT NULL GROUP BY 1",
            (since,),
        )
    ).fetchall()
    return {r["via"]: float(r["cost"]) for r in rows}


async def mean_cost(
    unit: ReadUnit,
    role: str,
    provider: str,
    model: str,
    effort: str | None,
    last: int = 200,
    *,
    evaluations: bool = False,
) -> float | None:
    """What a call of `role` on `provider`, `model` and `effort` alike cost on average over
    its latest `last` billed calls (reused replies and requests rejected unbilled, free and of no
    tokens, left out), or None when it has none: what an estimate goes by. Calls under another
    provider or effort, or answered in a batch, are left out, as they cost differently (an
    estimate is of normal calls), and so are an evaluation run's, but for an evaluation's own
    estimate (`evaluations`)."""
    row = await (
        await unit.execute(
            "SELECT avg(cost) AS cost FROM (SELECT (usage->>'cost')::float AS cost "
            "FROM inference_calls WHERE operation = %s AND usage->>'model' = %s "
            "AND usage->>'via' = %s AND usage->>'effort' IS NOT DISTINCT FROM %s "
            "AND usage->>'cost' IS NOT NULL AND NOT coalesce((usage->>'reused')::boolean, false) "
            "AND usage->>'service_tier' IS DISTINCT FROM 'batch' "
            f"AND (%s OR {_NOT_EVAL}) "
            "AND NOT ((usage->>'cost')::float = 0 "
            "AND coalesce((usage->>'prompt_tokens')::int, 0) = 0) "
            "ORDER BY id DESC LIMIT %s) recent",
            (role, model, provider, effort, evaluations, last),
        )
    ).fetchone()
    return row["cost"]


async def charged_prices(
    unit: ReadUnit, provider: str, model: str, last: int = 200
) -> tuple[float | None, float | None]:
    """The highest price per input token and per output token the model's latest `last` billed
    calls on `provider` were charged, in USD, or None where none tells. A call's charge bounds
    each price it paid (charge / input tokens bounds the input price, charge / output tokens
    the output price), the tightest such bound per serving provider holds for it, and the
    highest across the serving providers holds for the model. A call with cached input left out
    of the input price, as caching discounts it, and an evaluation run's calls left out."""
    row = await (
        await unit.execute(
            f"""
            WITH recent AS (
                SELECT (usage->>'cost')::float AS cost,
                       (usage->>'prompt_tokens')::float AS tokens_in,
                       (usage->>'completion_tokens')::float AS tokens_out,
                       coalesce((usage->>'cached_tokens')::int, 0) AS cached,
                       coalesce(usage->>'provider', '') AS served_by
                FROM inference_calls
                WHERE usage->>'model' = %s AND usage->>'via' = %s
                  AND usage->>'cost' IS NOT NULL
                  AND NOT coalesce((usage->>'reused')::boolean, false)
                  AND usage->>'service_tier' IS DISTINCT FROM 'batch'
                  AND {_NOT_EVAL_ALL}
                ORDER BY id DESC LIMIT %s
            ), per AS (
                SELECT min(cost / tokens_in) FILTER (WHERE tokens_in > 0 AND cached = 0) AS p_in,
                       min(cost / tokens_out) FILTER (WHERE tokens_out > 0) AS p_out
                FROM recent GROUP BY served_by
            )
            SELECT max(p_in) AS p_in, max(p_out) AS p_out FROM per
            """,
            (model, provider, last),
        )
    ).fetchone()
    return row["p_in"], row["p_out"]


async def observations(unit: ReadUnit) -> dict[str, dict[str, Any]]:
    """Each provider's latest account error and latest reply, by provider."""
    rows = await (await unit.execute("SELECT * FROM provider_observations")).fetchall()
    return {r["provider"]: r for r in rows}


async def outcomes(unit: ReadUnit, run: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Per provider, the run's calls that failed without an answer (provider errors and
    timeouts), and the replies it sent while the run went on, whichever run's calls they
    settled (a dead run's batch, read in this one; reused replies, errors the provider billed or
    rejected unbilled, and evaluation runs' calls, a replay job's included, left out)."""
    rows = await (
        await unit.execute(
            "SELECT provider, sum(failed)::int AS failed, sum(replied)::int AS replied FROM ("
            "SELECT usage->>'via' AS provider, 1 AS failed, 0 AS replied FROM inference_calls "
            "WHERE run_id = %(run)s AND (error LIKE 'provider%%' OR error LIKE 'timeout%%') "
            "UNION ALL SELECT usage->>'via', 0, 1 FROM inference_calls "
            "WHERE responded_at BETWEEN %(since)s AND %(until)s "
            "AND NOT coalesce((usage->>'reused')::boolean, false) "
            "AND NOT coalesce(error LIKE 'provider%%' OR error LIKE 'account%%', false) "
            "AND run_id NOT IN (SELECT id FROM runs WHERE kind = %(eval)s)) seen "
            "WHERE provider IS NOT NULL GROUP BY provider",
            {
                "run": run["id"],
                "since": run["started_at"],
                "until": run["finished_at"],
                "eval": EVAL,
            },
        )
    ).fetchall()
    return {r["provider"]: {"failed": r["failed"], "replied": r["replied"]} for r in rows}
