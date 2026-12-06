# A3: Lanes and the Orchestrator

Approved by the owner on 2026-12-04, and amended on 2026-12-05 after P3's review rounds kept finding work that
raced the night (declared work and three priority levels: P7, D5–D7, R6–R8, V9). The build plan for milestone A3 of
[`docs/specs/architecture.md`](../specs/architecture.md), shaped in
[`docs/specs/architecture/a3-lanes.md`](../specs/architecture/a3-lanes.md); its folded items were listed under "A3"
in [`docs/backlog.md`](../backlog.md). Where this plan and the spec differ, the spec wins and this plan is corrected.

## Goal and approach

The run lock goes. The Work gate admits work by lane, with capacities kept in Postgres. Items get parents, and an
Orchestrator runs in short turns replayed from its children's records, woken by fan-in in the unit that ends its last
child. The nightly becomes six steps. A taxonomy edit commits at once and leaves its papers to a settle queue. The
taxonomy write API comes last.

Work shares the machine by two rules (amended):
- **Scheduling.** Three priority levels: the owner's work, then the nightly's, then background work. Each lane's
  capacity is its class's floor, and the level orders a lane's items, so background work runs during the night,
  behind it, instead of waiting for it.
- **Synchronization.** Each class of work declares, in one map, what it holds while it runs (each resource, shared
  or exclusive) and the conditions it needs. The Work gate admits an item only when no running item holds anything
  that conflicts and its needs hold, and the item takes all its holds at once. Locks inside a unit (taxonomy, papers)
  stay the Database gate's.

Seven stages:
- **P1** gives the gate lanes and the pool its reserves.
- **P2** builds turns, without using them yet.
- **P7** declares each class of work's lane, level, holds and needs in one map, and the Work gate admits by it
  (added by the amendment; IDs stay stable, so it runs between P2 and P3).
- **P3** makes the nightly an Orchestrator of steps and removes the run lock.
- **P4** makes taxonomy edits commit, then settle.
- **P5** builds the taxonomy write API.
- **P6** cleans up.

Stages merge and deploy back to back, with no night between them. One weekday night after the last deploy checks
the whole milestone (V7). A3's first deploy waits for the model-gate flights' own weekday-night check
([`plans/model-gate-one-owner.md`](model-gate-one-owner.md)).

## Envelope

[`docs/agents/envelope.md`](../agents/envelope.md), with no narrowing:

- **Users:** the owner, research agents over MCP, the PI through the Notion export.
- **Deployment:** one host, one `serve` that serves work, CLI commands beside it.
- **Load:** one nightly of 400 to 2,500 papers, a few owner jobs a day, taxonomy edits reaching up to about 7,000 papers.
- **Failures:** `serve` crashing at any point, mid-turn and mid-settle included; a lost database; provider outages;
  rolling back to the previous image. An extra run or a wait is fine; lost or corrupted data is not.
- **Security:** private network and bearer tokens.
- **Beyond:** more than one writer. A3's admission, barriers and settle queue live in Postgres, so they add nothing
  to the backlog's "Work with more than one writer".

## Facts the plan rests on

Found in a survey of the code at 3a68a63e:

- **Capacity is exactly one per admission:** a unique index on running items' `admission` (migration 0047).
  - "Four text passes at once" is four fixed slots, `fulltext:{pass_id % 4}` (`store/fulltext.py`), so two passes in
    one slot queue while the other slots idle.
  - Every job chunk, of whatever subtype, is kind `job` under one shared admission; Deep passes share one `deep`
    admission whatever their purpose.
  - There is no lane or capacity table.
  - `take` (`store/work.py`) orders pending items by `priority, not_before, id`, `FOR UPDATE SKIP LOCKED`.
- **`work_items.parent_id` already exists** (0047), with no index, and nothing reads or writes it.
- **Only the run lock keeps one nightly at a time.** A CLI `litwatch nightly` is a `command:nightly` item whose
  admission is its uuid key, so without the lock it could run beside a scheduled fire.
- **The nightly batches its text passes by working them inline.**
  - When batching, it claims every due automatic pass with a lease to the night's deadline plus a drain
    (`fulltext/__init__.py`), so all their calls share the night's batches.
  - As standalone items, four at a time, a batch would hold four requests and wait hours.
  - `wait_for_texts` polls every 30 s over `digests_store.waiting_passes`.
- **Run liveness assumes one long lease per nightly** (`runs.ALIVE`, `store.jobs.nightly_waits`).
  - `tonight` jobs are released in the unit that closes the nightly's run (`store.jobs.release`).
  - The nightly's text-pass take-back assumes only one nightly runs at a time.
- **The run lock's other users:**
  - every job chunk (`jobs/worker.py`);
  - `jobs/intake.py` and `jobs/digests.py` (`window`);
  - the full-text worker's owner-only rule while a nightly batches (`held_elsewhere("run")`).
  - Chunks also check `nightly_waits` and `scheduler.unpublished` under the `fire` lock, and the nightly brings held
    chunks forward when it ends (`jobs.wake`).
- **A re-run does not use `nightly.grade`.** It grades through `grading.grade` with its own ladder and ceiling. A
  Process chunk calls `nightly.classify/analyse/grade` on `CHUNK = 50` ids. Job priority: `FIRST = ("process",
  "digest")`, `OPEN_MOST = 4` runs kept open per process.
- **Write again relies on the run lock** to avoid writing a digest beside the nightly's digests.
- **The pool is 10 connections**, 30 s timeout.
  - The Model gate's journal units are bounded to 5 (`bounded=True`).
  - Lease heartbeats, the Work gate's takes and ends, and requests share the rest, with no reserve.
  - LISTEN and session locks use connections outside the pool.
- **Taxonomy:**
  - `PUT /settings/topics/{slug}` binds the topic to the URL's class and returns the `Topic`, not what changed;
    reorder and the CLI import also write under the exclusive lock and settle inline (`word.save_taxonomy`,
    `word.reorder`).
  - There is no class edit or YAML import endpoint. The Taxonomy page is read-only: the class panel shows static
    fields and Import YAML is disabled.
  - No classification re-run exists: re-runs only grade, and are keyed to a topic.
  - `settle_many` settles inside its caller's unit, reading in batches of 500; `word._settled` is the chunked form,
    one unit per 500 papers under the shared taxonomy lock and their paper locks.
  - The CLI import works without `serve`, settling inline in its own unit.
  - The closest status chip is `.st` with its tones (`components/RunStatus.tsx`).

## Choices made without asking

- **Turns on the existing rows.**
  - `parent_id` gets an index, and a parent turn is an item run by an `OrchestratorWorker`.
  - `step(name, scope, deadline=None)` looks for the child by its key `(parent, step)`: it returns the child's
    `result` if the child ended, submits it if absent, or raises `Wait` if it is open.
  - `Wait` ends the turn: the parent goes back to pending with no lease, its `not_before` the earliest deadline it
    waits on, or never.
  - A wait is the set of children a turn waits on. Ending a child and deciding the parent's wake are serialized on
    the parent's row; the end unit makes the parent due when no child of its current wait is still open.
  - Each wait records how it was released, `children` or `deadline`, so replay reads the same answer. Children a
    released wait left open do not hold up later waits.
  - A turn's submissions commit with its end.
- **One run record per nightly, owned by the parent.**
  - Its counts are the sum of its steps' results, so the Runs page reads as today.
  - Each step's counts and timings are in its item's `result`, for A4.
  - The run is alive while its parent item has not ended, which replaces the lease test for parents.
  - `tonight` jobs are released in the unit that ends the parent.
- **Step scopes carry the night's batch deadline,** and each step item sets `spending(deadline=…)` from it. Batchers
  are already kept per provider and deadline across items, so the steps' calls share batches as today.
- **The digest cutoff stays distinct from the batch deadline,** as digests.md's "Timing" and today's nightly keep
  them: at the cutoff, passes not yet started stop being waited for, and passes already under way finish within the
  existing drain; a night that does not batch keeps `[digests] wait_minutes` as its bound.
- **Write again, `litwatch digests write` and the night's digests step share one admission** (`digests`), so they
  never run at once. A Write again during the digests step waits minutes. Amended: the nightly parent holds
  `digests` to its end (below), so a Write again or `digests write` sent during a started night waits for the
  night to end, as the run lock kept it out. The intake commands hold `nightly`, as the parent does.
- **Record once, as a P3 requirement.** Each step's write rechecks, under the paper's lock, that the paper is still
  due for that step (a re-run's version eligibility kept) before recording a result; otherwise the result is dropped.
  A failure leaves the paper due, as today.
- **The CLI's nightly keeps working.** A `serve` with scheduling off still runs `litwatch nightly`, its flags and its
  cancel, with the step and pass Workers it needs. A command nightly interrupted by a restart resumes its own parent
  and children rather than being retired as other commands are.
- **One nightly at a time, across its turns.** A scheduled or CLI nightly, once started, holds nightly admission
  until its parent ends: pending turns and restart recovery included, not only while a turn or step runs. A second
  nightly waits for it.
- **Fires are submitted ahead of time.** The scheduler submits each enabled fire ahead of time, with `not_before`
  its fire time, so a due fire is always a row, which the night's rules read with no unpublished gap. With
  background work no longer held back (amended, below), this replaces `nightly_waits`, `scheduler.unpublished`, the
  `fire` lock's role for chunks, and `jobs.wake`. A fire not started within today's catch-up window (six hours past
  its time) ends unrun, as the scheduler drops one now; a started night runs to its end across restarts.
- **Lanes route by what work is for, not only its kind.** Job chunks by subtype: Process and Write again in the
  owner lane, re-runs and replays in background, each with its own admission so one never holds the other's share.
  Deep passes by purpose: the owner's requests in the owner lane, automatic ones in passes, a re-run's in
  background.
- **Declared work** (amended 2026-12-05):
  - **One map in `core.work`,** keyed by work class: a kind, or a kind with its job subtype, Deep purpose or who
    asked (an owner's or an automatic link find). Each
    class declares its lane, its priority level, its holds (each resource it holds while it runs, shared or
    exclusive) and its needs. Submitters read them from it, not from the eight places that choose admissions today
    (the CLI, `commands.ADMISSIONS`, the Orchestrator, the nightly, the scheduler, full-text, jobs, the outbox), and a
    test fails on a class submitted without a declaration.
  - **Three levels on what exists.** Each lane keeps its capacity, which is its class's floor; the `priority`
    column, set from the declaration (owner 0, nightly 1, background 2), orders every candidate first, across
    lanes, as `take` orders them today. So a freed hold that classes in different lanes share goes to the highest
    level waiting: `deep`, since the deep service runs one read at a time, whatever its purpose; a read already
    running finishes. Within a level, a secondary order from the declaration keeps today's (owner before automatic
    link finds).
  - **Background work is not held back by the night.** It runs in its lane, 2 chunks at once (a row of `lanes`), at
    the lowest level, during the night too: the night spends hours waiting on its batches. pipeline.md section 10
    and the spec's background row are amended to match.
  - **Holds live in a `work_holds` table** (D6): one row per item and resource, with its mode. An exclusive hold
    conflicts with any hold on its resource, a shared one only with an exclusive one. A running item holds its rows.
    A started parent holds its rows from its first claim to its terminal end, through waits, take-back and
    restarts; its own rows never block its resumed claims, and its children declare no resource it holds
    exclusive. Pending items and successors hold nothing until claimed.
  - **An item with no `work_holds` rows holds its `admission` exclusive:** the rows written before P7, and those
    the previous image writes after a rollback, so neither the upgrade nor a re-upgrade needs a conversion. A class
    with no exclusive hold writes a unique `admission`.
  - **A resubmission that changes an item's class** (the owner asking for an automatic Deep read already queued)
    updates its lane, level and holds in the same unit; an attempt already running keeps what it holds until it
    ends.
  - **Claims run one at a time.** Each claim takes one global claim lock (a row lock on a one-row table, held to its
    commit), then checks lanes, holds and needs in a statement of its own, and claims. Nothing claims between that
    check and the commit, so a conflicting hold is never won twice. The lock replaces P1's lane-row lock; a claim
    takes a few milliseconds, far below what one `serve` and its 8 Workers ask for. Submitting and ending take no
    claim lock: an end only frees holds, and a claim that missed it takes the item on its next try.
  - **Needs are named SQL predicates** that `take` reads for the classes declaring them, so admission stays decided
    in Postgres. An item is admitted only once its needs hold, then takes all its holds at once, and holds nothing
    while it waits (no hold-and-wait, so holds cannot deadlock). P7 builds and tests the mechanism with a test
    need; P3 declares the needs its rules call for.
  - **Digest writers wait for the night through a hold.** The nightly parent holds `digests` exclusive from its
    first claim to its end, a night that writes no digests too; Write again and `digests write` hold `digests`
    exclusive; the night's digests step declares none, running under its parent's. So a digest writer running
    when a fire comes due finishes before the night starts, and one sent during a night waits until it ends, as
    the run lock kept it out: hours for a Write again of an older digest, a wait the envelope accepts. It replaces
    P3's `NIGHTLY_DIGESTS`.
  - **The intake commands hold `nightly` exclusive,** as the parent does (`intake`, `intake --catalog-from`, a
    served `intake archive`), so none revises a paper while a night runs; the parent's intake step holds its own
    step.
  - **A re-run leaves alone the papers the open night is still due to grade:** the night grades them under the
    current topics, so the passes its grading queues are the night's, outside any re-run's ceiling.
  - **`admission` stays, still written, until P6:** the item's first exclusive hold, so the image before P7 runs on a
    rollback as it does now. P6 drops it with the other columns kept for rollback.
  - **Owner Deep requests need nothing at the Model gate:** their model calls are made by the deep service, and they
    already run in the owner lane.
  - **No job run is evicted while one of its chunks is active** (`OPEN_MOST`), so a failing chunk's run stays open
    to record its failure; the job Worker's registry of open runs changes under one short lock, so concurrent
    chunks never scan it while another changes it.
- **The pool grows from 10 to 14, with three reserves:**
  - a pool of 2 of the Work gate's own (heartbeats, takes, ends, fan-in);
  - Worker units capped at 8, the Model gate's journal within that;
  - 4 left for requests.

  V3 checks the numbers.
- **A settle queue for taxonomy edits.**
  - A table `settle_queue(paper_id primary key, classes text[], queued_at)`. The edit's unit inserts its papers,
    merging the classes of a paper already queued, and submits one `settle` item in the owner lane, keyed so only
    one is open at a time.
  - The item settles up to 500 queued papers per unit, deletes their rows, and resubmits itself while rows remain.
  - No queued row is left without an open item: the edit's insert and the item's end serialize on one lock. The item
    ends only in a unit that holds it and finds the queue empty; an edit that commits after sees no open item and
    submits one.
  - A failing item retries with backoff whatever the error; after 5 failures it is shown to the owner.
  - A class is re-sorting while any queued row names it.
- **A class re-run is a new re-run scope kind.**
  - It re-classifies the chosen papers against the whole tree, then grades them for the topics their memberships
    reach, under one ceiling.
  - Its scopes are labels and misses, members, the followed topic's keyword matches, and a date range.
- **Save answers with what changed** (`Saved`, plus how many papers were queued), so the offer can say "Re-sorting
  N papers". P4 changes that contract and regenerates the client, keeping today's topic editor working.
- **The CLI import drains the queue itself** after it commits, in `_settled`'s chunks, so it settles a database no
  `serve` works from.
- **Moving a topic** is a `class` field on the topic save. It re-points the following and settles both classes'
  papers, as following a different class does today.

## Structure

A night, in turns:

```text
fire → nightly turn ─submits→ intake ─ends→ fan-in → turn → classify → … → grade
     → turn → text passes (reconcile, retry; dispatch the due automatic passes on the night's run, D2)
     → wait: the night's tries ended, then the digests' passes read live, or the cutoff (released and recorded)
     → turn → digests → last turn: run closed, tonight jobs released
```

The owner and background lanes are open throughout the night (amended): background work runs in its own lane,
behind the night at the lowest level. Digest writers other than the night's own wait for the night to end, since
the parent holds `digests`; the intake commands wait for it on `nightly`.

The declared map as P3 leaves it, sketched. P7 declares today's routing (P1's lanes, today's admissions and
priorities); P3 changes the routing to this.

| Work class | Lane | Level | Holds | Needs |
|---|---|---|---|---|
| nightly (a fire or the CLI's) | nightly | nightly | `nightly` and `digests` exclusive, to its end | – |
| intake commands | nightly | nightly | `nightly` exclusive | – |
| a nightly step | nightly | nightly | its step, exclusive | – |
| digests step | nightly | nightly | none (runs under its parent's `digests`) | – |
| Write again · `digests write` | owner | owner | `digests` exclusive | – |
| Process chunk | owner | owner | as today | – |
| re-run · replay chunk | background | background | as today | – |
| text pass | passes | by who asked | its pass, exclusive | automatic: no started night, or its dispatch open (`routed`, D2) |
| Deep pass | by purpose | by purpose | `deep` exclusive | – |
| delivery | deliveries | nightly | its integration, exclusive | – |

Today's holds are all exclusive, as admissions are; shared holds are there for the first class that needs one.

## Decisions

- **D1. Lanes hold their capacity in a table.** `lanes(name, capacity)`, each kind mapped to a lane in code. `take`
  locks the lane's row, counts the lane's running items and admits under it; per-kind limits inside a lane stay as
  admissions. So four passes means any four. Chosen over more
  admission slots per lane (as text passes have now), which collide and spread capacity through key arithmetic.
  (Amended: from P7 one global claim lock replaces the lane's row lock; see "Declared work".)
- **D2. The night dispatches its text passes, each try is billed to whoever dispatched it, and the digests read
  the queue** (amended 2026-12-06, the owner's choice after the rework's first review round; it replaces one record
  per pass the night takes on). The base nightly answers three questions apart, and P3 keeps them apart:
  - **Which passes get a try tonight.** The text-passes step reconciles, and runs the base's retry sweep once (Deep
    included), its count committed so replay keeps it. Then the night's dispatch opens: due automatic Briefs and
    Weight re-checks of the regular queue, revision Briefs included, are claimed on the night's account, in the
    base's order and within `--limit` as the base spends it: the first sweep claims at most `--limit` distinct
    passes, none twice, across replay too; after it, the night's tries in flight and those written or failed (a permanent archive failure
    included) stay within it, so a try that found no text frees its place; the counts are kept across replay. The
    step waits for the tries of this first sweep to end. With `--no-digests` dispatch closes there; otherwise it
    stays open while the digests' wait is, a pass being claimed as it comes due (its next try time, its text
    arriving). Before the cutoff, the wait is released only when no night try is in flight or due to be claimed
    and the predicate, read again, is empty, as the base reads it after each sweep returns; dispatch closes then.
    At the cutoff it closes at once. While a night is started, a
    fresh claim of an automatic Brief or Weight re-check, one queued before the night included, is made only by the
    night's open dispatch (the `routed` need), in the Worker and in `litwatch fulltext` alike; a try already
    claimed (a standalone one started before the night, or the night's own reclaimed after a restart) keeps its
    account and admission. The owner's passes are claimed at once wherever their Worker runs, as today. Deep keeps
    its own Worker.
  - **Who pays for a try.** A queued pass is only eligible; its try is stamped with the claimer's account when it is
    claimed, and nothing re-decides it. A try reclaimed after a lost claim keeps its stamp; a try given back (its
    text not there yet) ends, and the pass's next claim is stamped afresh. The night's tries put their outcome and
    cost on the night's run, and run as wide as the batch while its deadline holds and at the base's wave width
    otherwise, archive reads bounded as today. Like the base's inline waves, they take none of the ordinary
    Worker's room, a wide try keeping its admission through its drain. Every other try is billed as today: a standalone Brief or Weight re-check
    on a `fulltext` run once it reaches a model call, a re-run's on its job's run and ceiling, a Deep read on its
    Deep attempt. Each try's outcome is recorded once with its pass write, under the base's rules for
    `failed_runs`, `unusable_runs` and refusals.
  - **What the digests wait for.** `store.digests.waiting_passes` unchanged, read live, with the base's `since` (the
    first nightly run's start in the scheduled window, this run's outside it) fixed for replay: the pass's reason,
    state, revision, queue time and job, and its paper's dropped flag, decide, whoever queued it. The wait is
    released when it reads none, or at the cutoff; with no archive configured no pass can run, so it is released
    at once with no members, as today's nightly skips the wait. A change that can make it read none (a pass ending, withdrawn,
    relabelled or dropped, its paper dropped) makes the waiting parent due in the same transaction, serialized with
    the parent's check on its row; the parent reads the predicate again under its row lock before it records the
    release, so replay reads the same answer.
  - **At the cutoff** no night try starts; those under way finish through the batch drain and normal-call fallback
    as today, before the digests are written, and before the night ends with `--no-digests`. `digest_wait_ended`
    is counted once, only on a night that ran the digests' wait, if the cutoff passed and the predicate still
    matches after that drain.
  - The inline wave and the 30-second loop go, as the spec says.
  - Chosen over one durable record per pass the night takes on (2026-12-05; two builds, nine review rounds): one
    record answered all three questions and had to agree with every route that changes a pass, and adoption, the
    cutoff, the first-try drain, the night's retry, record once and the rollback tallies kept reopening. Chosen over
    the night owning only the passes its own steps create, which is smaller but changes digests: a Focus Brief a
    label queues during grading could miss that morning's digest. Chosen over working passes inside the step, which
    keeps the inline path and its polling against the spec.
- **D3. Jobs run steps as the same step Services, inline.**
  - Each step is one Service with one result shape (counts and timings). The nightly runs it as a child item; a job
    chunk calls the same Service on its ids.
  - A chunk keeps its machinery (`arrange`, the ceiling, `OPEN_MOST`). The re-run's grading merges into the grade
    Service, which gains an optional topic and ladder.
  - The spec is amended to match. Chosen over each chunk as an Orchestrator with child items, which costs three to
    four times the items and re-threads the chunk, job and ceiling machinery through parents.
- **D4. The restart mid-night is checked on the sandbox.** `serve` is killed during a batching sandbox nightly, once
  mid-turn and once while a step runs (V3). The production night is only observed, with the owner-lane and taxonomy
  checks done live (V7). Chosen over restarting production's `serve` during a night, which risks the night the owner
  reads in the morning. The spec's "done when" is amended to say so.
- **D5. The declared map gets its own stage, P7, before P3** (amendment). P7 builds the map, the three levels, holds
  and needs as mechanisms, tested with test classes, and moves every submitter onto it while the run lock still
  stands, so behaviour does not change, as in P2. P3 then rebases onto it and swaps its barriers for declarations.
  Chosen over building it inside P3's rework, which keeps P3 at its size (72 files, +5.6k/−2.3k) with the map
  reviewed tangled up with the steps. Its cost is a stage and a rebase of P3's branch over `store/work.py`.
- **D6. Holds are a `work_holds` table now** (amendment): several holds per item, each shared or exclusive, taken all
  at once. The owner's choice, so the Work gate is built general for what comes later. Chosen over one exclusive
  hold per item (today's admission, from the declaration), which covered every kind the survey found but would need
  the table the first time a class holds two resources.
- **D7. Model calls get no priority now; V4 measures** (amendment). The Model gate allows 16 normal calls per
  provider, first come first served; a batching night's calls go into batches, which don't count against that
  limit, and background's normal calls are bounded by its 2 chunks. If V4 shows the night's normal calls stalling,
  the fix is the Model gate's own (such as R4's per-lane share), designed then and kept separate from the Work gate's
  levels. Chosen over a priority-ordered call limit now, which may be unneeded and would put priority in one
  process's memory, which the envelope rules out.

## Risks

- **R1. Wide fan-out exhausts the pool again** (V9's first night). Steps and the night's passes widen what is open at
  once. Handled by:
  - the pool's reserves;
  - pass attempts holding no connection while they wait on a batch;
  - verification.md's hot-path evidence: a batching sandbox nightly with no `--limit` over a weekday, its logs
    searched for pool timeouts (V3).
- **R2. A replay submits a step twice, or skips one.** Children are keyed by parent and step under the unique index
  on open or lasting keys; a turn's submissions commit with its end; a deadline release is recorded. Tests cover each
  turn boundary with a kill between submit and end (V2).
- **R3. Rolling back strands the night's items.** The previous image knows no parent turns, lanes or settle queue.
  - Migrations stay additive until P6.
  - Each stage that changes durable work writes a rollback step (stack README) that hands work over in a form the
    previous image runs, and rehearses rollback and re-upgrade with unfinished work on the sandbox:
    - P3: an unfinished night's parent and steps are ended and its fire handed back to the old scheduler, whose
      lasting key would otherwise make it skip that occurrence; an unfinished CLI nightly is ended and run again on
      the old image with the same flags, its steps picking only what is still due; the night's committed try
      outcomes and journal charges are tallied into their runs once, and its open passes handed back in the
      queue's form; on upgrade, the old image's long batching leases are taken back and counted, as its nightly
      did;
    - P7: nothing to hand over; `admission` is still written, so the previous image admits as before, and an item
      it writes with no hold rows holds its `admission` on re-upgrade;
    - P4: the settle queue is drained before switching;
    - P5: pending class re-runs are kept from the old topic-only Worker.
- **R4. Owner work beside the night slows the night.** Owner calls are normal calls that share provider limits with
  the night's normal calls; only its batches don't compete. V4 times a Process job during the sandbox nightly. If the
  night's normal calls stall, the fix is a per-lane share of provider concurrency, recorded in the backlog and not
  built.
- **R5. The settle queue's results differ from today's inline settle.** V5 runs the same edit both ways on two copies
  of production and diffs every paper's standing, library place and queued passes.
- **R6. Background work beside the night pushes it past its deadline,** through pool units, normal calls and archive
  reads (amendment). Background is capped at its lane's 2 chunks, and a batching night's calls are batched. V4
  compares the night's step timings with a re-run beside it against the base night's. If they slip, the fixes are
  the Model gate's own (D7) or a smaller background capacity, a row of `lanes`.
- **R7. Holds and needs slow `take`, which is on the hot path** (amendment). Every item has at least one hold, so the
  conflict check runs on every claim, against held rows only, indexed by resource. Claims also queue on one lock, a
  few milliseconds each. A need is checked only for the classes that declare it, which are few and rarely
  submitted. V9 times a burst of claims and plans the query with sequential scans off, naming its index, as V1 does.
- **R8. Rebasing P3 loses a fix or brings back an old finding** (amendment). The rework keeps P3's tests; the fresh
  review cap's reviewers get P3's ledger of findings in the reveal phase, as before; V3 runs again on the reworked
  head.

## Stages

| | Stage | Shows before the next starts |
|---|---|---|
| **P1** | **Lanes and pool reserves.** The `lanes` table and the kind→lane map (D1). `take` admits by lane, with per-kind admissions inside. Text passes go from slots to a capacity of 4. The pool goes to 14, with its reserves. The run lock stays: behaviour is unchanged except that passes no longer collide. | V1, V8; CI; merge and deploy. |
| **P2** | **Turns.** The `parent_id` index, `OrchestratorWorker`, `step` and `Wait`, fan-in in the end unit, recorded deadline releases, a parent-owned run with liveness from the parent. Built and tested with a test Orchestrator; nothing uses it yet. | V2; CI; merge (no behaviour change). |
| **P7** | **Declared work** (amendment). <ul><li>The map in `core.work`: lane, level, holds and needs per work class; every submitter reads them from it, and a class without a declaration can't be submitted.</li><li>A `work_holds` table, shared and exclusive; holds taken all at once under one global claim lock, which replaces P1's lane-row lock; `admission` still written for the previous image.</li><li>`take` reads needs as named SQL predicates and orders a lane by the levels set from the map.</li><li>Built and tested with test classes and a test need. The run lock stays, so behaviour is unchanged.</li></ul> | V9; CI; merge (no behaviour change). |
| **P3** | **The nightly as steps; the run lock goes.** <ul><li>The six step Services and the nightly Orchestrator.</li><li>The night's passes dispatched on its run, each try billed to whoever dispatched it, and the digests' wait reading the queue (D2).</li><li>Background work during the night in its lane, with no barrier; the parent holding `nightly` and `digests` to its end, so other digest writers and the intake commands wait for it; the nightly lane over fires and CLI nightlies; a re-run leaving alone the papers the night is still due to grade.</li><li>Job chunks on the step Services, the re-run's grading merged into grade (D3); no job run evicted while a chunk is active.</li><li>Lanes routed by job subtype and Deep purpose; fires submitted ahead of time; record once; the CLI nightly with scheduling off; `digests write` and intake under their holds; every class declared.</li><li>Removed: the run lock, `nightly_waits`, `unpublished`, `wake`, the full-text owner-only rule; the held-across-calls list is empty.</li><li>The rollback step is written.</li></ul> | V3, V4; the rollback rehearsal; merge and deploy. |
| **P4** | **Taxonomy edits commit, then settle.** The settle queue and its `settle` kind. `save_taxonomy`, reorder and the CLI import queue papers instead of settling inline. Save returns `Saved` and the count, and the API reports which classes are re-sorting; the client is regenerated and today's topic editor still works. The CLI import drains the queue itself. | V5; the rollback rehearsal; merge and deploy. |
| **P5** | **The taxonomy write API.** <ul><li>Backend: class edit, YAML import, moving a topic, the class re-run.</li><li>Web: the class editor in place, Import YAML, the topic's Class field, the "Re-sorting N papers" line, the `.st` chip on the Taxonomy row and topic page, and the topic editor's "re-run not run ›".</li><li>The OpenAPI client regenerated.</li></ul> | V6; the rollback rehearsal; merge and deploy. |
| **P6** | **Cleanup.** Columns and code kept for rollback dropped (`admission` among them, once holds replace it), with a rollback step that adds back what the previous image reads; the spec's status, the backlog, and pitfalls if any recurred. | CI; merge and deploy; then the night (V7). |

## Verification

| | Claim | Evidence |
|---|---|---|
| **V1** | A lane admits up to its capacity and no more, per-kind limits hold inside it, four passes run whenever four are due, With the Worker units saturated, the Work gate's bookkeeping and a request still get connections. | pytest on real Postgres (`tests/test_work_gate.py`), two takers racing under a timeout; a test that saturates Worker units and acquires the reserves. The take query's `EXPLAIN (ANALYZE)` on a production copy in the PR, and a test that plans it with sequential scans off and names its index. |
| **V2** | A turn submits each child once. Fan-in wakes the parent in the unit that ends the last child of its current wait, with two children ending at once included, and a child a released wait left open holds up no later wait. Each release is recorded and replayed. A failed child lets the parent go on. A kill at any turn boundary loses or repeats nothing. A parent's run reads alive between turns. | pytest with a test Orchestrator, one test per sentence, kills simulated between submit and end, concurrent ends on two connections. |
| **V3** | The nightly produces what it did before, as six steps, within the pool. A restart mid-night resumes without redoing ended steps (D4). A second nightly queued while the first waits between turns does not start. An automatic pass queued during grading waits for the passes step and runs on the night's run; the owner's runs at once on its own, and the digests wait for it as the base's do. Process and the nightly on the same due paper record one result and one event. | pytest for the second nightly, `done_elsewhere` and record once, and a mixed night: an older Brief awaiting its text, an automatic Focus Brief a label queues during grading, an owner's Run now on another paper, and a standalone try started before the night that fails before the retry sweep; its digest wait, first tries, retry count and each run's tallies at the cutoff are the base's, and again with `--no-digests`, and with `--limit=1` and a first read that finds no text. On two sandboxes from one snapshot of a weekday built from the archive, under a strict `serve` with a batch deadline and no `--limit`: <ul><li>the base's run and P3's run compared, the base's aggregate counts and outputs against P3's outputs and six step records;</li><li>the logs searched for pool timeouts and gate errors;</li><li>`serve` killed once mid-turn and once mid-step, and the resumed night's work records read back.</li></ul> About $3 to $8 a night, twice. |
| **V4** | The owner's work runs beside a nightly. Background work makes progress during it without pushing it past its deadline, and every other digest writer waits for it to end (amended). A job subtype or Deep purpose never takes another lane's share, and a freed Deep read goes to the highest level waiting. | pytest at P3 for the routing by subtype and purpose, and for each digest writer and intake command waiting on the parent's holds. During V3's P3 night, with the job Workers on: <ul><li>a few one-paper Process jobs submitted through the API finish while the nightly runs;</li><li>a Write again of a digest made to fail beforehand, sent during grading, waits for the night to end, then writes the whole digest;</li><li>a re-run of about 200 papers under a $0.50 ceiling, queued at the night's start, runs during the night: its chunks' timings overlap the night's steps, and the night's step timings match the base night's within variance.</li></ul> Their timings read back. An interval where the night's normal calls and two background chunks on the same provider overlap is recorded with queue and completion timings; if the batching night gives none, a controlled normal-call case covers it. Under $1.50 beyond V3. |
| **V5** | A Field-sized edit returns in under a second, and its papers then settle exactly as the inline settle did; a second edit and a failing chunk behave as the spec says. | Two copies of production given the same edit to the largest Field, one through the base image's inline path and one through P4: <ul><li>Save's time recorded;</li><li>the queue drained;</li><li>every paper's standing, library place and queued passes diffed, with zero differences.</li></ul> pytest for merged classes, retries, the failure after 5, and the chip state. |
| **V6** | The taxonomy write API works as DESIGN.md says. | API tests; the regenerated client, `pnpm typecheck` and `pnpm test`. On a production copy, walked in the preview at 390 and 1440 px, dark and light: <ul><li>a class edit with Save and the class re-run offer, run under a $0.50 ceiling;</li><li>an import;</li><li>a topic moved;</li><li>the chip appearing and clearing;</li><li>"re-run not run ›" linking to the offer.</li></ul> |
| **V7** | Production holds. | The first weekday night after P6: <ul><li>its run and per-step records against the week's;</li><li>logs clean of pool, fence, lease and attribution errors;</li><li>no stuck items.</li></ul> During it, live: a Process job finishes, a Write again sent during it waits and finishes once the night ends, and the edit V5 used, to the largest Field, returns in under a second with its chip clearing. |
| **V8** | P1's pool and lanes hold a night's widest fan-out. | Before P1 deploys: one batching nightly on an archive-built sandbox of a weekday, no `--limit`, under a strict `serve`; its run record read back and the logs searched for pool timeouts. About $3 to $8. |
| **V9** | Every work class's lane, level, holds and needs come from one declared map, and a class without a declaration can't be submitted. `take` admits by level within a lane; it keeps back an item whose needs don't hold or whose holds conflict, which holds nothing while it waits, and once admitted it has all its holds (amendment, P7). | pytest on real Postgres with test classes: level order in a shared lane; exclusive against shared and exclusive, shared beside shared; two takers in different lanes racing for one resource under a timeout, one winning; a burst of 100 claims by 8 takers, its time recorded; a need that holds back and then releases; its holds left free for others while an item waits on a need. A test that every submit path names a declared class. `take`'s plan with a need, sequential scans off, naming its index, and its `EXPLAIN (ANALYZE)` on a migrated production copy. |

## Scope

**In:** the spec, and everything under A3 in the backlog: lanes in the pool, background Deep work beside a due
nightly, the taxonomy write API, the topic editor's note. From the amendment: the declared map, the `work_holds`
table and the three levels (P7), background work during the night, digest writers waiting on the parent's hold,
and P3 reworked onto them.

**Out,** each to where it belongs:
- a per-lane share of provider concurrency: R4, recorded in the backlog if V4 shows the need;
- the Jobs page showing steps and work records: A4;
- a second `serve`: the envelope, and the backlog's "Work with more than one writer";
- correcting a classified paper, and ratings on the generated text: outside the rework;
- the Model gate's hardening items: their own backlog section.
- priority among model calls: D7, kept apart from the Work gate's levels; measured in V4, and R4's fix recorded in the
  backlog if it shows the need.

## Notes for later stages

(Deferred findings from the build go here, each under the stage that owns it.)

D2 as amended on 2026-12-06 wins over every P3 note below that speaks of adopting, enrolling or following a
night's passes: the night dispatches tries and stamps them, and the digests read the queue. Superseded so: the
first digest wait naming the night's passes, adopting a pass already pending, a resubmission as a continuation,
and a pass withdrawn while adopted (the live read stops counting it at once); and, in the note on releasing a
wait, the nightly writing on without the tries in flight at the cutoff (they finish first). The notes on the drain, the batch
deadline, `--limit` and the run's counts stand, read as of the tries the night dispatched.
P3 also brings the v1 specs' run-lock passages up to date (models.md, "A run started again"; pipeline.md,
section 6's leases).

**P3**, from P2's turns (`jobs/orchestrator.py`, `store/work.py`):
- The nightly's items are submitted with `turns`; its steps need admissions of their own, not the nightly's, which
  the parent holds from its first take to its end. A parent between turns takes no room in its lane, so the steps can
  run in the nightly lane (capacity 1) while a second nightly waits.
- A parent waiting with no deadline is pending with `not_before` at `core.work.NEVER`; anything that lists pending
  items by when they are due (the Jobs page in A4, a health check of overdue work) reads that as waiting, not due.
- A wait is released as a snapshot under the parent's row lock (`store.work.release_wait`), and replay reads that
  record alone. By `children` when every child has ended, whether or not its deadline has passed, in whichever unit
  finds that (a child's end, or a turn). By `deadline` only in the parent's own turn, due at the deadline: the
  children not ended then are `left_open`, and those of them running then are `in_flight`, on the replayed answer as
  `Child.in_flight`. A pass running at the cutoff can still finish; the nightly can wait on those `in_flight`
  children in a second wait with a short deadline of its own before it writes on without them.
- A wait's children are those it was first reached with; a child resubmitted while it runs has its successor take its
  place in the current wait (`end`), when it is one of that wait's children, so the wait follows the pass, not its
  item (D2). A released wait's record is never rewritten. An item adopted after the wait was first reached is in no
  wait: adopt before the wait.
- The first digest wait names the night's passes by their latest adopted items, resolved from the pass keys under the
  parent's lock in the turn that first records it: an adopted item may have handed off to a successor before the wait
  exists, and `_follow` only updates a wait that exists.
- Adopting a pass already pending is an explicit update of that row under its lock, its parent and batch routing set
  together and its retry timing (`not_before`) kept: `submit(parent=…)` on an existing pending item leaves its parent
  and scope as they were.
- With scheduling off, `serve` still serves the scheduled nightly parents already started (their kind registered),
  while fires not yet started stay off: a started parent holds its admission (`work_items_turns`), which would
  otherwise be stranded.
- A turn that fails for good ends the parent failed in a unit of its own, opened with the Orchestrator's `locks`, after
  its `finish` (`OrchestratorWorker(…, finish=)`): the nightly's closes its run with the error and releases the
  `tonight` jobs there. A retryable failure gives the turn back for replay.
- The run a parent owns is opened by `Turn.run(kind, window)` on its first turn (replay finds the record) and closed
  in its last turn, in the unit that ends the parent (`Turn.unit`), with what else must commit with that end (the
  `tonight` jobs' release, under the `tonight` lock the nightly's `OrchestratorWorker` declares, `locks=`).
- A CLI nightly (`command:nightly`) is tried once (`store.work.once`): a turn given back as `serve` stops
  (`WorkGate._give_back`), or one stopped by a lost database (`WorkGate._settle`), ends it failed, and one whose lease
  expired is ended failed by `store.work._retire_commands`, each without the Orchestrator's `finish`. Its resume
  rule needs a retry policy that spares a parent, kept apart from command cancellation: `once` also has the supervisor
  install the running command's cancel listener (`WorkGate._run`, `_stop_when`), and `again` end a command whose
  owner asked to cancel it, so Ctrl-C on a CLI nightly must keep cancelling it during a turn and between turns.

**P3**, deferred from P2's last review round (each reproduced on Postgres; P3 builds the code that reaches it):
- A `finish` that fails is retried, not dropped: the parent stays open and its finalization is tried again with
  backoff under the declared locks (as the scheduler retries a close that fails today), so a one-off error closing the
  run or releasing the `tonight` jobs never leaves the run open and the jobs held. Test a `finish` failing once with a
  `tonight` job waiting.
- Nightly rows written before P3 (an open scheduled fire or CLI nightly with `turns = false`, on upgrade or after a
  rollback and re-upgrade) are converted to the turn, lane and admission rules before they are served; publishing a
  lasting key with `turns=True` returns an existing row unchanged.
- Cancelling a CLI nightly between turns is a durable request the parent acts on: it stops or retires the step that is
  running and lets the parent close the run and release the `tonight` jobs in the unit of its terminal end, rather
  than the parent being ended directly with a step still leased.
- A supervisor's cancel-listener cleanup checks which claim registered the listener: an older turn's supervisor still
  exiting must not remove the listener a newer turn of the same item installed. Test the overlap.
- A resubmission is a continuation only while the pass is still the night's obligation (a pass relabelled to await its
  text); once the pass has finished, failed for the night or gone terminal, later work on it (an owner's Run now)
  takes no place in the digest wait.
- (Superseded by the amendment: there is no background barrier. "Night graded" counts started nightly parents
  only.) A nightly with no archive (no text Worker) records its digest wait released with no
  members before it submits digests, as today's nightly skips the text wait.

**P3**, from P2's PR review (#205):
- The drain after a `deadline` release follows the attempts in flight at the cutoff, not the pass: a pass that goes
  back to the queue (`Later`, its text not there yet) or is resubmitted during the drain stays open, so a P2 wait on
  it holds (an item given back is still open; `_follow` swaps a successor in). That drain runs to its bound, an extra
  wait the envelope accepts; its bound is today's drain. No mechanism releases it as those items stop running.
- A pass withdrawn while adopted (dropped by a settle, or made stale by a new revision, while it awaits its text with
  its next try in the future) stops counting in the digest wait at once, as today's digest query stops counting it:
  the unit that drops or disqualifies it ends or retires its adopted item, which runs fan-in.
- Adopted passes are uncapped only while their batch deadline holds: the claim decides by the batch deadline in
  Postgres, so a pass or successor still pending after it takes the passes lane's ordinary capacity; passes already
  running finish.
- `nightly --limit` still bounds the nightly's pass work: adoption and admission apply the budget before a pass can
  start, across replay, and passes beyond it stay ordinary queue work.
- The nightly's run counts the outcomes and costs of the passes it adopted, each once across retries and replay, and
  says where they are recorded (a standalone pass's Worker opens a full-text run of its own today). V3 compares
  aggregate counts, so the text-passes figures (written, failed, retried, reconciled) come out as today's.
- A non-batching night's `[digests] wait_minutes` cutoff runs from the grade step's recorded end (a failed grade step
  included), capped by the night's deadline when there is one, and is carried through replay; not from when the
  parent first records the digest wait.

**P3**, from P7's build (`core.work`, `store.work`):
- `store.work.submit` and `ensure` take a `WorkClass` and nothing about admission or priority; `Turn.submit` and
  `Turn.step` take `work=`. Each of P3's classes (the nightly parent, each step) is a row of
  `core.work.DECLARED`, and the CLI nightly and intake commands' rows change there. Tests declare test classes with
  `tests.working.declared`.
- P7 keeps today's order: every class's level is its priority's alone (`core.work.by_priority`: -1 and 0 the
  owner's, 1 the nightly's, 2 background), so the levels differ from the Structure table (the nightly and deliveries
  at the owner's level, automatic finds, re-runs and replays and automatic Deep reads at the nightly's). P3 sets
  them as its table says.
- A need changes with no notification of its own: the Work gate looks again on any notification or its poll
  (30 s). What makes one of P3's needs hold (a nightly parent's end, a step's) ends or submits an item, which
  notifies.
- A child declaring a resource its parent holds in a conflicting mode is refused at submission (`ValueError`), so
  the digests step declares no `digests` hold.
- Rows written by the image before P7 (a rollback) have no class and level 0, and that image changes priorities
  without levels; their admission is their exclusive hold. `serve` gives every open item its priority's level as it
  starts (`store.work.relevel`, before its sweeps). Once P3's levels are no longer a function of priority, that
  step derives a row's level from its kind and its effective priority, not from `work_class` alone: that image
  raises a P7 row's priority and leaves its class (a `deep/automatic` row it made the owner's keeps that class),
  so a P7 Deep row is converted by its priority, and a classless row by its kind and priority.
- Admission reads what is held from the items holding now (`_ACTIVE`: running items and started parents, by their
  partial indexes, their holds by item), never the history of `work_holds`; a claim decides again on its candidate
  once it has locked it.
- A started parent keeps its holds to its end: a resubmission, running or between turns, asks for a fresh item once
  it ends, as the class asked for, and keeps that through its turns, retries and take-backs; it never moves the
  parent's next turn. A resumed turn needs room in its lane alone: needs gate its first claim only, as its holds
  keep out whatever a need would.
- P2 turns, when turns gain production callers (no P7 submitter reaches these):
  - a pending parent made more urgent before its first claim takes its new holds unchecked against children
    already attached to it; validate them as a new child's are checked against its parent;
  - a parent's successor is due once the parent ends: a resubmission's later `not_before` is not kept, since the
    parent's `not_before` is its next turn's; store it apart from turn timing;
  - the child-vs-parent check compares the child's declared holds only: a child with none holds its `kind:key`
    admission at claim, unchecked against the parent; compare its effective holds, as admission reads them.
