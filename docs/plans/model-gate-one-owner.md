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
same cause). A flight is now a task of the gate's. Narrowed 2026-12-04: letting a normal call outlive its caller
needed a check before each wait and a late retally of its charge, and both kept growing cases (S1 review rounds 3–4,
the same causes). Only a batch's request outlives its starter now.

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

**A flight lasts as long as its starter waits, unless a batch owns its request.** A batch owns it from the moment
the batch's contents are fixed (`_take`), or once the flight waits on a batch found by its row. When the starter
stops waiting:

- its request still held: the request is taken out at once (never sent) and the flight is cancelled;
- a batch owns it: the flight lives on to the batch's outcome. Given an answer, it saves it (a later call joins it or
  finds the answer saved); given none, it ends there, with no normal call. Without a deadline it waits for the
  batch's end, not one look, since no caller is left to pay for a normal call;
- otherwise (reading the journal, making a normal call, waiting for the ceiling or a provider's slot): the flight is
  cancelled with it, as a call is on main, and the starter waits for the cancelled flight to end, so the journal
  writes under way commit before its run closes.

A charge is therefore written while its starter waits, or by a batch's settlement, which tallies the runs it reaches;
nothing retallies a run late. A normal call cancelled mid-send leaves its row open and its charge unknown, as on main
(backlog, "Model gate hardening"). The other callers of a flight cancelled with its starter are not given its outcome
and start the next flight, in their own context. Nothing hands a request from one caller to another. The pre-create
check counts a request as wanted while its flight has a caller, the starter or another. Closing the gate cancels its
flights, and their callers' waits raise.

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
                                              # lookup → attach / batch / normal → validate → save
      return or raise its outcome
    answer = await flight                    # with no deadline: as below
    if answer: return it, at no cost, on the flight's row (reused, as a cache hit)
    # not shared (refused, truncated, invalid, account, cancelled): loop, maybe starting the next

the starter stops waiting: a held request is taken out and the flight cancelled; a flight a batch owns lives to
  the batch's outcome and saves it (none: it ends, no normal call); any other flight is cancelled with its starter
other callers stop waiting: nothing changes; a flight cancelled with its starter: they loop

the owner's path, batched:
  found = await journal.lookup([key, *reuse keys], item)   # S2: one read, every candidate row
  found.stop (this item's) → that refusal or truncation
  a candidate's batch in gate.batches → wait on its request's future (a call with no deadline: one look)
  else a candidate's batch no live claim sent → adopt it (registered at once), then as above
  a live claim's batch not followed here → skipped, the next candidate looked at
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

The pre-create check (Decision 3): a flight whose starter stopped waiting while its request is held is cancelled,
which takes the request out (never sent); at `staged`, a batch none of whose requests' flights still has a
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
8. A flight is a task of the gate's, rather than a handoff of the request from a cancelled caller to the next
   (2026-12-04). It suits A3, whose child items lose leases and are retried, and whose owner's work may ask what the
   nightly asks. Narrowed the same day: only a request a batch owns outlives its starter (a batch waits hours, a
   normal call seconds); a normal call is cancelled with its starter, as on main.

## Stages

| | What | Done when |
|---|---|---|
| **S1** | Flights in the gate, tasks that live as long as their starter waits, or to their batch's outcome once a batch owns their request; batches by identity in one map, adopted in one path that reads `batch_rows` first; the pre-create check; `owned()`/`owner()`/`_taken`/per-Batcher `_futures` gone. | Tests for R1 (a call with no deadline), R2, R6, two items' normal calls paying once, a lost lease's retry joining the flight with no provider read, a cancelled starter's batched request saved, a cancelled starter's normal call cancelled with it, a waiter with no deadline looking once, and the pre-create check, each red before; the existing batch tests hold; a batching sandbox nightly with no `--limit`; merged and deployed. |
| **S2** | `CallJournal.lookup(keys, me)`: one query for a call's cached output, its stop and every candidate batch row per key, so the owner decides among them (S1 review, first build, finding 3): a stop of its item's, then a batch followed here, then one no live claim sent, adopted; a live claim's batch not followed here is skipped for the next. It replaces `in_batch`, and `cached` on every call path (the batched one, the fallback models' reads, the rechecks before a normal call); only `refused_throughout` keeps `cached`. A flight reads the journal once: the saved answers of its own and its fallbacks' keys, and batch rows for its own key only (`batched`); a call that cannot batch asks no batch rows. `_FIRST`'s correlated `min(id)` walks `inference_calls_pkey` from the table's start (~50 ms per lookup on a production copy with an open batch, against 0.1 ms standalone through `inference_calls_batch_idx`): an index on `(batch_id, id)` replaces `inference_calls_batch_idx` (0056), and `_FIRST` reads the batch's first entry in that index's order, its `batch_id` bounded on both sides, since with an equality the planner drops `batch_id` from the order and can still prefer the walk. | Its `EXPLAIN (ANALYZE)` on a copy of production naming its indexes, on an open batch for the `(batch_id, id)` index, a planning test like `test_the_batch_lookup_reads_by_its_index`; a batching sandbox nightly with no `--limit`; merged and deployed. |

Then one weekday night (V): one run, the batched steps batched, the cost in the week's range, no pool timeout, no
slow `journal:` unit, no call paid twice (no two calls with one key answered on one night).

## Envelope

A2's: one `serve` with concurrent Workers, CLI commands beside it, crashes and restarts, rollback to the image before.
Beyond it, deferred under "Work with more than one writer": a second process asking the same keys.

## Risks

- A flight must end on every path (return, raise, cancellation), or its key waits for good: its task ends it in a
  `finally`.
- A flight whose starter left must not pay: it is cancelled, unless a batch owns its request, and then it makes no
  normal call after the batch.
- A waiter must never take an answer the journal would not give it: a flight shares a validated answer only.
- A waiter with no deadline must not wait out a nightly's batch.
- The hot path (#194, #195): flights add no database work; stage 2's query reads by indexes, under the bookkeeping
  bound.

## Evidence

Filled in as stages land.

- **S1** (branch `refactor/model-gate-flights`, 2026-12-04). Five review rounds and a fix check, the last converged.
  Tests red before: R1 (red on main), R2, R6, two items' normal calls paying once, a lost lease's retry joining the
  flight, a starter's normal call cancelled with it, a held request taken out with its starter, a batch-owned flight
  making no normal call after its batch gave none, a flight without a deadline whose starter left waiting for its
  batch's end, calls without a deadline on a cancelled held request paying once. The full suite passes (1479).
  Batching sandbox nightly with no `--limit` (archive day 2026-11-26, 369 papers): one run, $1.39, the run's tally
  equal to its calls' sum; 803 batched calls in 3 batches (analyse, judge, field_grade, brief), 483 normal; no error,
  no open row, no key answered or paid twice; no pool timeout, no slow `journal:` unit, no gate warning.
- **S2** (branch `refactor/model-gate-lookup`, 2026-12-04). One review round and a fix check, converged. Tests red on
  main: an item's truncation hidden by a crashed process's newer row; an older batch, followed or adoptable, behind a
  live claim's newer one; one journal read per flight (main: two cache reads and a batch lookup); no extra read per
  refusal. Its `EXPLAIN (ANALYZE)` on a production copy (106k calls, 0056 applied, the newest batch reopened in a
  rolled-back transaction, jit off), three of the open batch's keys and a missing one in one lookup: 0.37–0.56 ms,
  through `inference_calls_cache_idx`, `inference_calls_unanswered_idx` and an index-only scan on
  `inference_calls_batch_first_idx`, no walk of the primary key (S1's `in_batch`: 52–80 ms a key). The full suite
  passes (1485). Batching sandbox nightly with no `--limit` (2026-11-26, 369 papers): one run, $1.58, its tally equal
  to its calls' sum; 812 batched calls in 3 batches, 488 normal; no error, no open row, no key answered or paid twice;
  no pool timeout, no slow `journal:` unit, no gate warning.
