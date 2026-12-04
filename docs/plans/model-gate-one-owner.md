# Model gate: one owner per request

Status (2026-12-03): approved by the owner; driven at land, each stage deployed, then one weekday night checked.
It builds the last items of `docs/backlog.md`'s "Model gate hardening": "The cleanup that removes this class" and
"One lookup for a step's calls", and with them "A batch registered during the lookup is missed", "A found batch's
reply is skipped on rows settled as may-have-been-made" and most of "Cancelling the only waiter during upload".

Redesigned 2026-12-03. The first build (branch `refactor/model-gate-one-owner`, kept for its tests) let every call
read the journal at once and then checked its read against an in-memory registry of keys after each await. Each
await was a window, so each fix moved the race to the next await (S1 review rounds 1–3, the same cause each time),
and the registry repeated the journal's reuse rules in memory. This plan coordinates before the first read instead.
Revised 2026-12-04: a flight first ran in its caller's coroutine, so a caller cancelled while its request was in a
batch had to hand the request to the next caller, and that handoff kept growing cases (S1 review rounds 1–2, the
same cause). A flight is now a task of the gate's, which outlives its callers once it has paid.

## Goal and approach

Several places decide whether a request's answer is already known, in flight or paid for: `CallJournal.cached` and
`in_batch` (`store/calls.py`), `Gateway._batched` and its cache recheck in `_ask` (`llm/gateway.py`),
`Batcher.attach`, `_followed` and `_taken`, and each Batcher's own `_futures` (`llm/batches.py`). Each reads the
journal, awaits, then decides on that read, checking it against in-memory records that are dropped the moment a
batch settles (`_let_go`). So:

- **R1.** `Gateway._batched` takes `gate.owned()` before `in_batch` awaits; a batch another item registers meanwhile
  is missed, and a call with no deadline pays for a normal call. The same when the key is held only in another
  Batcher (`_futures` is per Batcher).
- **R2.** `_adopt` settles rows as "the batch may have been made" and lets the record go; a caller paused on the
  staged row then attaches, `_taken` finds the batch, and `settle_batch` skips the errored rows: the reply's charge
  and output are lost.
- **R6.** Item A's batch settles and is let go; before A accepts, item B asks the same key: `in_batch` excludes the
  row (A's claim is live), `cached` has no output yet, and B pays again.

**One flight per request key.** The Model gate keeps `flights: dict[key, Flight]`. A call to one model starts the
key's flight synchronously, before any read, or waits on the flight already there. A flight is a task of its own,
run in a copy of its starter's context (its work item, run, deadline and ceiling): it alone reads the journal,
decides (cache, batch, normal call), sends, validates and saves, and it ends once its output is saved or rejected and
its journal writes have committed. Its callers only wait on it. In this process only one task per key ever reads,
decides and acts, so nothing registered meanwhile can be missed and there is nothing to recheck against.

**A flight outlives its callers once it has paid.** A flight with no caller starts nothing new: no reservation
against the ceiling, no row, no send, no retry, no request handed to a batch, no normal call after a batch answered
none; it checks before each. What it already started runs to its end and is saved: a normal call's attempt sent, or
its request in a batch (from the moment the batch's contents are fixed) or in a batch found by its row; a later call
joins it or finds the answer saved. When the last caller leaves while the request is still held, it takes the
request out at once (never sent) and the flight is cancelled; the pre-create check counts a request as waited on only
while its flight has a caller. Nothing hands a request from one caller to another. A charge the flight writes after
its starter stopped waiting is on that starter's run and row, and its run is retallied in the same unit, under the
`retally` lock as `settle_batch` takes it, whether the run is closed, open or left by a fenced close; the starter's
cancellation first waits for a write already under way. Closing the gate cancels its flights.

**The journal is the only record of answers.** A flight shares only a validated answer, as a cache hit would, sooner.
The caller that started the flight gets its outcome as the flight had it (an answer at its cost, or its error, raised
as today); every other caller gets only a validated answer, at no cost on the flight's row. Anything else (a
refusal, a truncation, an invalid reply, an account error) ends the flight, and the next waiter starts a new flight,
which reads the journal: it has the first flight's outcome by then and applies its own rules (a batch's refusal or
truncation to its item only, an invalid reply to no one).

**Batches by identity.** One map, `ModelGate.batches: dict[identity, _Batch]`, shared by every Batcher, holds each
batch followed here, from its rows' opening (or its adoption) to its end, and each of its requests' futures. A call
that finds a batch row looks its identity up synchronously after the read: followed here, it waits on the request's
future; not here and sent by another live claim, it leaves it; else it adopts it, registered in the map at once.
Adoption reads the batch's rows first (`batch_rows`): rows settled as may have been made are never followed again
(R2). A batch leaves the map as it ends; nothing of it is kept.

## Shape

```
_ask(role, request):                         # one model; ask() reads each model's cache first, as now
  if the journal does not reuse (an evaluation, none): today's path, no flight
  loop:
    flight = gate.flights.get(key)
    if flight is None:                       # synchronous: no await between the get and the set
      start it: a task, in a copy of this context, running today's path alone
                                              # cache → in_batch → attach / batch / normal → validate → save
      return or raise its outcome
    answer = await flight                    # with no deadline: as below
    if answer: return it, at no cost, on the flight's row (reused, as a cache hit)
    # not shared (refused, truncated, invalid, account, cancelled): loop, maybe starting the next

a caller that stops waiting: the last of a flight's callers takes a held request out and cancels it;
  a flight with no caller starts nothing new, and finishes what it started

the owner's path, batched:
  found = await journal.in_batch(key, item)
  found.stop (this item's) → that refusal or truncation
  found.batch in gate.batches → wait on its request's future (a call with no deadline: one look)
  found.batch live elsewhere → as if not found
  found.batch → adopt it (registered at once), then as above
  until → Batcher.ask;  else → normal call (after the cache recheck: the one look before paying)

a waiter with no deadline:
  owner in a normal call → wait for it
  owner's request held, not yet sent → no look can end it: recheck the cache, then a normal call
  owner's request in a batch → that batch's next look; not answered: recheck the cache, then a normal call
  (that normal call is the owner's accepted overcharge; it takes no flight)
```

What goes: `ModelGate.owned()`, `owner()`, `holds`/`followed`, `in_batch`'s `owned` parameter (a `live` flag
instead), per-Batcher `_futures` (each batch holds its requests' futures), `_taken` (adoption reads `batch_rows`),
and any handoff of a request between callers.

The pre-create check (Decision 3): a flight whose callers all stopped waiting while its request is held is
cancelled, which takes the request out (never sent); at `staged`, a batch none of whose requests' flights still has a
caller is not created, and rows already opened for one are settled unbilled. An upload already started still
finishes.

## Decisions (owner)

1. Flights, then the merged lookup, as two stages; coalescing a whole step's lookups into one query stays in the
   backlog until its volume shows (the slow-unit warning, A4's pool telemetry), but stage 2's query takes an array
   of keys so that step is small.
2. Every call with a reusing journal takes a flight, normal calls included: two items asking one question at once
   pay once (2026-12-03). An evaluation's journal (`reuses=False`, or not `observes`) takes none.
3. Folded in: a staged batch is not created once none of its requests still has a waiter. The per-waiter drain ("A
   nightly's call can be released past its drain") waits for A3.
4. No replies kept in memory past a batch's end (2026-12-03, reversing the first build's Decision 2): a call that
   finds an ended batch's row adopts it again, one provider read per batch.
5. A call with no deadline that meets a batch in flight looks once, rechecks the cache, then pays: the overcharge
   rule. A race around that look only decides which side of it a call lands on, and is not a defect (2026-12-03).
6. No deadline extension across deadlines: a batch keeps its sender's deadline (only the nightly sets one;
   2026-12-03).
7. Built to land: each stage merged and deployed, then one weekday night checked.
8. A flight is a task of the gate's that outlives its callers once it has paid, rather than a handoff of the
   request from a cancelled caller to the next (2026-12-04). It suits A3, whose child items lose leases and are
   retried, and whose owner's work may ask what the nightly asks.

## Stages

| | What | Done when |
|---|---|---|
| **S1** | Flights in the gate, tasks that outlive their callers once paid; batches by identity in one map, adopted in one path that reads `batch_rows` first; the pre-create check; `owned()`/`owner()`/`_taken`/per-Batcher `_futures` gone. | Tests for R1 (a call with no deadline), R2, R6, two items' normal calls paying once, a lost lease's retry joining the flight with no provider read, a cancelled caller's paid call saved, a waiter with no deadline looking once, and the pre-create check, each red before; the existing batch tests hold; a batching sandbox nightly with no `--limit`; merged and deployed. |
| **S2** | `CallJournal.lookup(keys, me)`: one query for a call's cached output, its stop and its batch, replacing `cached` and `in_batch` on the batched path and the fallback models' `cached` reads. It returns every candidate row per key, so the owner decides among them (S1 review, first build, finding 3). `_FIRST`'s correlated `min(id)` walks `inference_calls_pkey` from the table's start (~50 ms per lookup on a production copy with an open batch, against 0.1 ms standalone through `inference_calls_batch_idx`): an index on `(batch_id, id)` replaces `inference_calls_batch_idx`. | Its `EXPLAIN (ANALYZE)` on a copy of production naming its indexes, on an open batch for the `(batch_id, id)` index, a planning test like `test_the_batch_lookup_reads_by_its_index`; a batching sandbox nightly with no `--limit`; merged and deployed. |

Then one weekday night (V): one run, the batched steps batched, the cost in the week's range, no pool timeout, no
slow `journal:` unit, no call paid twice (no two calls with one key answered on one night).

## Envelope

A2's: one `serve` with concurrent Workers, CLI commands beside it, crashes and restarts, rollback to the image before.
Beyond it, deferred under "Work with more than one writer": a second process asking the same keys.

## Risks

- A flight must end on every path (return, raise, cancellation), or its key waits for good: its task ends it in a
  `finally`.
- A flight with no caller must not pay: it looks before each reservation, row, send, retry or hand-over.
- A waiter must never take an answer the journal would not give it: a flight shares a validated answer only.
- A waiter with no deadline must not wait out a nightly's batch.
- The hot path (#194, #195): flights add no database work; stage 2's query reads by indexes, under the bookkeeping
  bound.

## Evidence

Filled in as stages land.
