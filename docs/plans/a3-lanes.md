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

**What the rework keeps** (amended 2026-12-06, the owner's rule for the whole rewrite): the outcomes the owner sees,
not how the system reaches them.
- **The morning.** By digest time every paper of the night's intake is classified, analysed and graded and the
  digests are written; each digest's Focus papers have their Briefs, unless a Brief failed or its text never
  arrived. A night whose judging went wrong writes no digests rather than misleading ones (D8).
- **The owner's requests.** A paper the owner adds or asks for again (Process, Run now, a retry after a night's
  failure) starts at once and finishes about as fast as its model calls allow, night or day.
- **Large background work.** A big re-run or regrade may take days; it never delays or interrupts the nightly
  (amended 2026-12-06). A re-run's verdict on a paper the night's digests take may appear in them: it is the newer
  judgement the owner asked for.

Order, timing, batching and which run counts what are internal, free to change wherever that makes the code
simpler. A review finding about internal timing that leaves these outcomes intact is a nit.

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
    current topics, so the passes its grading queues are the night's, outside any re-run's ceiling. The re-run keeps
    them and grades them once the night's grade step has ended, unless the night gave them a verdict under the
    topic's version. It may grade a paper the night's digests take; their newer verdict is the owner's to see.
  - **`admission` stays, still written, until P6:** the item's first exclusive hold, so the image before P7 runs on a
    rollback as it does now. P6 drops it with the other columns kept for rollback (migration 0063; "P6, as built").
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
     → turn → text passes (reconcile, retry once; the passes themselves are queue work, D2)
     → wait: the digests' passes, checked on a timer, or the cutoff (released and recorded)
     → digests, if the night's judging held (D8)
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
| text pass | passes | by who asked | its pass, exclusive | – |
| Deep pass | by purpose | by purpose | `deep` exclusive | – |
| delivery | deliveries | nightly | its integration, exclusive | – |

Today's holds are all exclusive, as admissions are; shared holds are there for the first class that needs one.

## Decisions

- **D1. Lanes hold their capacity in a table.** `lanes(name, capacity)`, each kind mapped to a lane in code. `take`
  locks the lane's row, counts the lane's running items and admits under it; per-kind limits inside a lane stay as
  admissions. So four passes means any four. Chosen over more
  admission slots per lane (as text passes have now), which collide and spread capacity through key arithmetic.
  (Amended: from P7 one global claim lock replaces the lane's row lock; see "Declared work".)
- **D2. The night's text passes are ordinary queue work; the digests check the queue on a timer** (amended
  2026-12-06 under "What the rework keeps"; it replaces the night's dispatch and its accounts, and before them one
  record per pass).
  - **The passes step** reconciles the queue and runs the retry sweep once, its counts committed so replay keeps
    them. Every text pass, automatic or the owner's, queued before the night or during it, is an ordinary item of
    the passes lane, worked by the Worker, with no night account, stamp or need.
  - **Batching comes from the clock.** The take of an automatic pass while a batching night is open admits it
    batched: it is sent in the night's batch, to the night's batch deadline, and takes no slot of the passes lane
    (a try waits on a batch for hours, so four slots would let only four Briefs into the night's batch and keep
    the owner's passes out). The take decides it once, under the claim lock, and the item's lease carries it; the
    Worker reads the lease, not the night, and a reclaim keeps it. Archive reads stay bounded as today. Any other
    try is a normal call in one of the lane's four slots, the owner's passes included, as today. Each try is billed to a
    `fulltext` run of its own, as a standalone pass is today; the nightly's run counts its steps.
  - **The digests step waits on a timer.** Before submitting digests, the parent checks the open Focus Briefs and
    Area re-checks of the papers the digests it writes would take, whenever they were queued
    (`digests.waiting`, which reads the writer's own selection), every couple of minutes, a turn with a short
    deadline, until it reads none or the cutoff comes. After the cutoff it waits only for the matching passes
    already running at it, at most the batch drain (30 minutes). With no archive configured, it does not wait.
    How long it waits is recorded on the step's result.
  - `--limit` no longer bounds text passes. The inline wave and the 30-second loop go.
  - Chosen over the night dispatching its passes on its own account (2026-12-06, two review rounds): rebuilding
    the base's claim-and-wait loop as a protocol across transactions kept producing timing findings, and the
    owner's rule makes that timing internal. Chosen over one durable record per pass (2026-12-05; two builds, nine
    rounds), and over working passes inside the step.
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

- **D8. Digests are written unless the night's judging failed** (amended 2026-12-06). A failed step does not stop
  the night, but the digests step runs only when intake, classify, analyse and grade each ended done, intake may
  have missed no category's listing of the night's day, and none failed for more than 10% of the papers it first
  took on that night, each paper once (a provider outage that fails every call is a failed step; a paper an earlier
  night failed on, tried again, counts neither way, so a quiet night retrying one stuck paper still writes its
  digests). Otherwise
  the night writes no digests and records none, and ends done with failures naming the step and the share. Its
  papers stay due, so the next night's dailies carry them; and the nightly writes the last full week's weekly
  whenever it does not exist yet, not only on a Monday, so a withheld weekly is written by the next night whose
  judging holds. Written for the first time, a weekly follows that night's daily and recaps the dailies up to it; a
  failed one is written again before that night's daily, its recap also running to that night. A topic's weekly
  waits while a re-run of that topic runs: the nightly skips it, read again just before it writes each weekly, and
  a later night whose judging holds and on which no re-run of the topic runs writes it, as a missing weekly. A paper first shown two or more weeks late, in
  a week whose weekly was skipped or failed, can miss every weekly: an accepted edge (backlog). A withheld night records no failed digest, so it adds nothing for the failed-digest retry to take. `litwatch digests write` is
  the owner's explicit request and writes from what exists, as today, whatever the last night's judging did. Failures under the bar show in the run's counts and on the status
  line. Chosen over writing digests from whatever exists, which can highlight papers wrongly when judging is
  incomplete.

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
      the old image with the same flags, its steps picking only what is still due; on upgrade, the old image's
      long batching leases are taken back and counted, as its nightly did;
    - P7: nothing to hand over; `admission` is still written, so the previous image admits as before, and an item
      it writes with no hold rows holds its `admission` on re-upgrade;
    - P4: the settle queue is drained before switching;
    - P5: pending class re-runs are kept from the old topic-only Worker;
    - P6: `admission` and its indexes are added back and migration 0063 forgotten, so the upgrade again drops them;
      the whole chain back to the image before A3 is "Rolling back A3 to the image before".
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
| **P3** | **The nightly as steps; the run lock goes.** <ul><li>The six step Services and the nightly Orchestrator.</li><li>The night's text passes as ordinary queue work, batched while the night batches, and the digests' wait checking the queue on a timer (D2); digests withheld when the night's judging failed (D8).</li><li>Background work during the night in its lane, with no barrier; the parent holding `nightly` and `digests` to its end, so other digest writers and the intake commands wait for it; the nightly lane over fires and CLI nightlies; a re-run leaving alone the papers the night is still due to grade.</li><li>Job chunks on the step Services, the re-run's grading merged into grade (D3); no job run evicted while a chunk is active.</li><li>Lanes routed by job subtype and Deep purpose; fires submitted ahead of time; record once; the CLI nightly with scheduling off; `digests write` and intake under their holds; every class declared.</li><li>Removed: the run lock, `nightly_waits`, `unpublished`, `wake`, the full-text owner-only rule; the held-across-calls list is empty.</li><li>The rollback step is written.</li></ul> | V3, V4; the rollback rehearsal; merge and deploy. |
| **P4** | **Taxonomy edits commit, then settle.** The settle queue and its `settle` kind. `save_taxonomy`, reorder and the CLI import queue papers instead of settling inline. Save returns `Saved` and the count, and the API reports which classes are re-sorting; the client is regenerated and today's topic editor still works. The CLI import drains the queue itself. | V5; the rollback rehearsal; merge and deploy. |
| **P5** | **The taxonomy write API.** <ul><li>Backend: class edit, YAML import, moving a topic, the class re-run.</li><li>Web: the class editor in place, Import YAML, the topic's Class field, the "Re-sorting N papers" line, the `.st` chip on the Taxonomy row and topic page, and the topic editor's "re-run not run ›".</li><li>The OpenAPI client regenerated.</li></ul> | V6; the rollback rehearsal; merge and deploy. |
| **P6** | **Cleanup.** Columns and code kept for rollback dropped (`admission` among them, once holds replace it), with a rollback step that adds back what the previous image reads; the spec's status, the backlog, and pitfalls if any recurred. | CI; merge and deploy; then the night (V7). |

## Verification

| | Claim | Evidence |
|---|---|---|
| **V1** | A lane admits up to its capacity and no more, per-kind limits hold inside it, four passes run whenever four are due, With the Worker units saturated, the Work gate's bookkeeping and a request still get connections. | pytest on real Postgres (`tests/test_work_gate.py`), two takers racing under a timeout; a test that saturates Worker units and acquires the reserves. The take query's `EXPLAIN (ANALYZE)` on a production copy in the PR, and a test that plans it with sequential scans off and names its index. |
| **V2** | A turn submits each child once. Fan-in wakes the parent in the unit that ends the last child of its current wait, with two children ending at once included, and a child a released wait left open holds up no later wait. Each release is recorded and replayed. A failed child lets the parent go on. A kill at any turn boundary loses or repeats nothing. A parent's run reads alive between turns. | pytest with a test Orchestrator, one test per sentence, kills simulated between submit and end, concurrent ends on two connections. |
| **V3** | The nightly keeps the morning's outcomes ("What the rework keeps"), as six steps, within the pool. A restart mid-night resumes without redoing ended steps (D4). A second nightly queued while the first waits between turns does not start. A pass queued during the night runs as queue work, batched while the night batches; the digests wait for the matching passes until the cutoff. A night whose judging failed writes no digests (D8). Process and the nightly on the same due paper record one result and one event. | pytest for the second nightly, `done_elsewhere` and record once, the digests' wait (released when the matching passes end, at the cutoff, and after it only for passes running), batching by the open night, and D8's bar (a grade step failing outright, and one failing more than 10% of its papers, write no digests; one under the bar does). On two sandboxes from one snapshot of a weekday built from the archive, under a strict `serve` with a batch deadline and no `--limit`: <ul><li>the base's night and P3's compared by outcome: every paper of the intake classified, analysed and graded, digests written with the same papers but for timing, and each digest's Focus papers with their Briefs; counts compared where they still mean the same thing;</li><li>the logs searched for pool timeouts and gate errors;</li><li>`serve` killed once mid-turn and once mid-step, and the resumed night's work records read back.</li></ul> About $3 to $8 a night, twice. |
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

D2 and D8 as amended on 2026-12-06 win over every P3 note below about the night's text passes: adopting,
enrolling, following, routing or counting them, `--limit` over them, the drain after a release, and the digests' wait
as a fan-in. The passes are queue work and the digests check the queue on a timer.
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

**P3, as built** (on P7's declared work; where it differs from the notes above or adds to them):
- Every P3 class is a row of `core.work.DECLARED`, and its level is the Structure table's: the nightly parents (the
  fire, `nightly`, and the CLI's, `command:nightly`) in the nightly lane, holding `nightly` and `digests` exclusive
  to their end; each step (`nightly:<step>`, `core.work.step`) holding a resource of its own, the digests step none
  (its parent holds `digests`); job chunks by subtype (`job/process` and
  `job/digest` the owner's, `job/digest` holding `digests`; `job/rerun` and `job/replay` background, each subtype
  holding its own `job:<kind>`, a deviation from the table's "as today" (`job`): V4 needs a re-run's chunks and a
  replay's to overlap, and Process to finish during a re-run's chunk; and as the nightly holds no `job`, a shared
  hold would not keep a re-run off a verdict written beside it anyway, so a re-run's write checks instead, under
  the taxonomy's and its paper's locks, that the topic's live version is still the one it graded under, else
  drops the result, counted `stale`, not failed (`jobs.steps._held_back`)); Deep passes by
  purpose (`deep/request` owner, `deep/automatic` passes lane, `deep/background` background); `command:digests`
  holding `digests`, the intake commands holding `nightly`. Background work has no barrier: it runs during a
  night at the lowest level, in its own lane. `store.work.relevel` gives every open row the level of its kind and
  effective priority (`core.work.level_of`), so a classless row and a P7 Deep row the image before made the owner's
  are levelled by priority; a declared class by its declaration.
- Holds replace every per-route exclusion: a Write again or `litwatch digests write` sent during a started night,
  and an intake command, wait for the parent's end ([digests-window] closed by `digests`); gone are
  `NIGHTLY_DIGESTS`, the background barrier and its `passes` gate, the digest-writer special cases, the admission
  routes (`store.jobs._ROUTES`, `jobs.commands.ADMISSIONS`), the run lock, `nightly_waits`, `unpublished`, `wake`
  and the full-text owner-only rule.
- The night's passes are queue work (D2, as amended 2026-12-06): no dispatch, reservation or stamp. The passes step
  takes back the long claims an image before's batching nightly left, which no item of theirs runs
  (`store.fulltext.take_back`, its leases still in force, counted `fulltext_taken_back` on the night's run in that
  unit, their retry data kept; each pass's item submitted to take it over), reconciles, gives every open pass an item, and then, once under the nightly's row lock
  (`store.fulltext.night_swept`, `scope.swept`), runs the base's retry sweep and adds `fulltext_reconciled` and
  `fulltext_retried` to the night's run in that unit, so a step tried again counts neither twice (review round 2,
  item 9) and retries no pass the night has failed since. Every text pass is claimed by its item's Worker; with the
  schedule off (`nights_only`) a fresh one not the owner's only while a nightly runs, the owner's at once, and a
  started try resumes whenever. Each try bills a `fulltext` run of its own.
- Batched admission (D2's batching bullet): the take of a text pass's item not the owner's while a started nightly
  batches its passes (`inputs.passes_batch_until`: its batch deadline when the Brief's route batches, ahead, its
  cancel not asked) admits it batched (`store.work._batched`, read once per
  statement as `night`), decided again with the rest of the admission once the row is locked, under the claim lock.
  The lease carries it (`work_items.batch_until`): a batched item takes no slot of the passes lane and is counted in
  none (`_admitted`); the gate's taking back a lapsed lease keeps it, as does giving the item back as `serve` stops
  (`again` without `live`); its Worker's own try again (`again`) clears it, so a next try decides afresh, and so
  does a promotion to the owner's while it is pending (`_declare`). A batched item whose pass the owner asked for
  before its try started goes back for a normal slot (`store.fulltext.decide`'s `again`).
  The Worker reads the lease, never the night: it claims the pass as wide as the deadline, a lease and the drain
  (`fulltext.worker._wide`), and tries it under that deadline (`llm.context.spending`), its archive reads under one
  allowance per archive shared by every batched try (`fulltext._batched_reads`, `CONCURRENCY`). A claim taking over
  such a pass (its process gone) is the pass's one item's, `store.fulltext.decide`'s `_TAKEABLE`.
- The digests' wait is a timer (D2): before the digests step the parent reads `digests.waiting`: the open Focus
  Briefs and Area re-checks (`store.digests.waiting_passes`, whenever queued) of the papers each digest the night
  writes (`digests.tonight`: failed ones again, the daily, a missing weekly, none of a topic a re-run of it is
  running, `store.jobs.rerunning`) would take (`digests.selection`, the
  writer's own, an Area's papers whose re-check is pending included), each look a turn raising `Wait` for
  `WAIT_TICK` (two minutes) on, never past the cutoff; past it, only those running under a claim made by the cutoff
  (`running_by`), up to the cutoff plus `DRAIN`. The parent's turns take the taxonomy lock shared, as the wait reads
  the topics. With no archive (`archived`, fixed in the inputs from what `serve` or the CLI was given) it waits for
  none. The outcome is fixed in the parent's scope (`waited`: `seconds` from its first look, `left`) and recorded
  on the digests step's result; when some were left, `digest_wait_ended` is counted on the run in the turn that fixes
  it, so a close by cancel, failure or rollback keeps it. `--no-digests` waits for nothing.
- D8: once the passes step has ended, the parent fixes in its scope whether the digests are withheld
  (`jobs.nightly._withheld`): intake, classify, analyse or grade ended failed; intake may have missed a category's
  listing of the night's day (its result's `coverage`, `intake.collect.missed`: not harvested in full, and no feed
  it holds, live or cached, lists that day; a Saturday, a Sunday, or a day whose live feed lists nothing is a quiet
  day, with no listing to miss); or a step failed on more than 10% of the papers it first took on that night, each
  paper once, as its latest try there ended (`judged`, a row per run, step, paper and topic the nightly's steps
  write in the unit that records the result, a failure another try recorded first included, so a lost connection,
  a race or a try again changes nothing; a paper graded on several topics failed when any did; one an earlier
  night's failure stood on as the night took it on, `retried`, counts neither way; `store.runs.judged_shares`). The run's counts keep their per-topic tallies for Runs, and the
  status line names the last run's papers judging failed on (`judging_failed`). Withheld, the night runs no digests step and neither waits nor writes nor records a digest; the run's
  error names each step and its share and "no digests written". The papers stay due for the next night's dailies,
  and `digests.nightly` writes the last full week's weekly of every topic that has none yet on any day, not only a
  Monday, so a withheld weekly is written by the next night whose judging holds; every weekly it writes, a failed
  one written again before the daily included, recaps the dailies up to the night's day (`through`); it reads
  `store.jobs.rerunning` again just before writing each weekly (a retry's before the daily, a first write's after
  it) and skips one a re-run of the topic began meanwhile; `digests write` and Write again are unchanged.
- Re-runs leave alone the papers the open night is still due to grade: while a started nightly's grade step has
  not ended (`store.work.night_grading`), a re-run's grading leaves the papers `grading.due` gives the night for its
  topic (`night`) and those the night has yet to classify (`pending`, `store.classifications.unclassified`).
  Decided as it reads them and again under each paper's lock before it records (`jobs.steps._held_back`). They are
  kept on the job (`jobs.deferred`) while its cursor moves on, so the rest of its scope goes on beside the night,
  a paper it tried and failed on failing for Try again; once the night's grade step has ended, its next chunk
  takes them again: one the night gave a verdict under the topic's version is done, the others graded, a failure
  failing the job for Try again. A scope otherwise graded waits for them; a topic edited meanwhile fails the job,
  as one edited before its cursor reached the end (`jobs.reruns.edited_since`); the stale ones count `stale`
  and stay on the job (`jobs.deferred`), so the edit fails it, or, the topic edited back, its next chunk grades
  them (`jobs.reruns`). A re-run may grade a paper the night's digests take; a topic's weekly waits while a re-run of
  it runs (D8).
- A text pass's try sent in a night's batches makes no normal call outside the lane's capacity: one that would (a
  fallback rung whose provider does not batch, a batch that would not take its request, the deadline past) raises
  `llm.context.NeedsAdmission` before it is sent; the Worker gives the pass back and puts its item back marked
  (`store.work.NORMAL_CALLS`), so its next take is the lane's ordinary admission.
- A fire the image before P3 had taken (`EARLIER_ATTEMPT`) goes on with the schedule off: neither the startup sweep
  (`store.work.end_unstarted`) nor its first claim's check (`jobs.scheduler.unserved`) ends it unrun.
- A failed grading or analysis is recorded only while its ladder is as the try read it (`store.failures.moved`,
  under the paper's lock): two tries begun on one rung record one failure, so no fallback is skipped.
- The passes step's retry sweep is the base's (`store.fulltext.retry_failed`), on the regular queue's passes only (a
  re-run's failed ones come to it as the re-run ends), run once: a standalone failure
  during the night, a Brief begun before it and failing as it grades, is retried, as the base retried every failure
  from before its wave.
- Job chunks run on the step Services (D3). The jobs Worker's registry (`open`, `starting`, `active`) changes
  under one short lock (`JobWorker.registry`); `_evict` and `_close(only=)` never take a run whose job has a chunk
  running here (`active`), so a chunk never records on a closed run.
- The passes step counts `fulltext_retried` on the run in the unit that made those passes ready, so only once it
  commits ([retry-count]).
- The run's close sums the `result.counts` of the parent's steps in the unit that closes the run, the passes step's
  sweep already on it; a step that raises adds what it counted itself (`jobs.nightly.StepWorker._kept`). The
  rollback step folds the same sums into the runs it closes, retallies their calls with the sent-call predicate
  ([rollback-tally]), and clears `batch_until` from every open item, which the image before does not read.
- An open fire the image before had attempted keeps that in its scope as it becomes a parent
  (`store.work.EARLIER_ATTEMPT`), and the scheduler's catch-up does not end it as too late (review round 2, item
  10). A parent keeps alive only the run it owns now (`runs.ALIVE`, `p.run_id = r.id`; item 12).
- P3 notes kept as requirements: a parent's `finish` that fails is retried (`gates.work.TryAgain`); the image
  before's open nightly rows become parents as `serve` starts, before anything is taken
  (`store.work.earlier_nightlies`, with their declared holds), each back to pending with no turn, claim or run, so
  two a hard stop left claimed never hold `nightly` at once; cancel is durable between turns (`store.work.cancel`,
  `cancellable`, `tried_once`, `retire_steps`; the turn after a cancel closes the run, `jobs.nightly.cancelled`); a
  supervisor removes only the cancel listener its own claim registered (`gates.work`).
- The P2-turns notes: a pending parent made more urgent before its first claim has its new holds checked against
  its attached children (`store.work._check_children`); a started parent's resubmission keeps its own `not_before`
  apart from turn timing (`wanted_at`, which `store.work.end` gives the successor); a child is checked against its
  parent by its effective holds, a child with none by its `kind:key` admission (`store.work._check_parent`).
- Superseded P3 notes: "A pending fire counts as a nightly that waits" and the barrier's index
  (`work_items_open_parents`) went with the barrier (holds make them moot).
- Migration 0060 adds `wanted_at` and `batch_until`, and routes the open job chunks, Deep passes, text passes'
  attempts and CLI intake and digests commands by their declared classes (lane, admission, holds, needs).
  Nightly rows and levels are left to `serve`'s startup (`earlier_nightlies`, `relevel`), which an upgrade after a
  rollback reaches too.

**P4, as built** (where it differs from the choices above or adds to them):
- `settle_queue(paper_id, classes, queued_at)` (migration 0061); a row's `classes` are the changed topics and classes
  the edit reached the paper through (a topic's papers under each changed topic or class it is at or under), a tie
  a new order decides by its tied topics; a second edit merges its classes in (`store.settle.queue`).
- `word.save_taxonomy` and `word.reorder` queue and submit in the edit's unit (`word.queue`), and settle nothing;
  `save_taxonomy` returns the store's `Saved` with the count queued. The `settle` class (`core.work.SETTLE`, one
  key) is the owner lane's, holding `settle`; `serve` runs its Worker whatever the schedule.
- The edit's insert and the item's end serialize on the item's row: an edit's `submit` locks it, so one committing
  while the item runs marks it resubmitted (it runs again, or a fresh item takes the key as it ends), and one
  committing after the end submits a fresh item. No lock of its own.
- A try settles one chunk (`word.settle_queued`, `CHUNK` = 500, in a unit holding the taxonomy lock shared and the
  chunk's paper locks, its rows deleted in it), and asks to run again at once (`Later`) while the chunk was full,
  so other owner work takes its turn between chunks.
- A failing chunk, whatever the error, is tried again after `gates.work.backoff` of its failures in a row (2 s
  doubling, at most 5 minutes), and is never ended failed, so its papers stay queued and re-sorting; the count, the
  error and when are kept on the item's `scope`, so they outlast a restart, and a chunk that settles clears them.
  From the fifth, it is shown: `GET /settings/taxonomy/stats` gains `resort_failing` (and the log an error); the
  web shows it with the chip, in P5.
- The API: `PUT /settings/topics/{slug}` answers `Saved` (`topic`, `resorting`: the papers queued);
  `GET /settings/taxonomy/stats` gains `resorting` (each class a queued row names, with its count). The reorder
  still answers 204.
- `litwatch taxonomy settle` drains the queue in the command (`word.drain`), as the import does after it commits:
  for V5's copy, and for the rollback below.
- Round 1 of review: a failure's error is kept as a text column takes it (`store.text.stored`), and a failure that
  cannot be recorded gives the item back (`TryAgain`); as it starts, `serve` makes sure an item is open while papers
  are queued (`SettleWorker.sweep`, through `ensure`, so an open item keeps its backoff); a chunk clears the
  failures in the unit that settles it, and the stats report them only while papers are queued.
- A paper still queued is no candidate for a digest written meanwhile, daily or weekly
  (`store.digests._RESORTING`, in the candidates' statement): it stays due, and the next digest takes it once
  settled, within the digests' usual date window.
- The re-run offer says when papers of the topic's subtree are still queued (`resorting`, read in the scopes'
  snapshot), and the re-run's POST is refused then (409); today's editor shows it, even with no paper counted yet,
  holds Run, turns Not now into Close (it keeps no re-run then), and reads the offer again every two seconds until
  it clears; a depth edit's save line says topic pages and rarity follow the new depth as its papers re-sort.
- A pass's preflight settle (`fulltext.judged`) of a paper still queued records its changes as the taxonomy's.
  Any other change of a paper still queued (the owner's word, a re-run's verdict, intake, Process) settles the
  edit's transition with its own, under its own cause and job, so a Focus Brief the edit wanted can be a re-run's
  background pass. The papers end settled as they would have; only attribution differs, in the seconds before
  their chunk. The owner accepted this (2026-12-07) over consuming the queue at every change's start.
- Gone with the inline settle: `word.settle_ties`, `word.settle_topic` and `store.word.topic_papers` (unused).

**P5, as built** (where it differs from the choices above or adds to them):
- The API, each a taxonomy edit under P4's flow (the taxonomy lock exclusive, its papers queued, `resorting` the
  count): `PUT /settings/classes/{slug}` takes a class's name, description and threshold (`ClassIn`) and answers
  `ClassSaved`; `POST /settings/taxonomy/import` takes the file as JSON (`{text}`), queues and answers `Imported` (what
  changed, by slug, and whether the classes or the topics are in another order), leaving the settling to the
  `settle` item, where the CLI's import still drains it; a problem with the file is a 422 with it. Both read the
  file through `seeds.taxonomy_from_text`, which refuses a key given twice in one mapping, or in a mapping merged
  into one, naming it (YAML would keep the last: a second `topics` would unfollow the first's); merge keys
  (`<<: *defaults`) load as before, the keys beside them overriding the merged ones. `PUT /settings/topics/{slug}` with a `class` other than the slug moves the topic
  (`Taxonomy.moving`): its place in the owner's order kept, the new class described by its subject, the old one
  keeping its description and left unfollowed; 404 for a class not in the tree, 409 unless the topic is followed and
  the new class followed by no other.
- A followed class's description is its topic's subject, one text: a new description revises the topic too, the
  class and the topic each validated as they are (a description too short for a subject is a 422); a rename or a
  new threshold leaves the topic and its version as they were (`Taxonomy.editing`). A move builds the destination
  class through the class's validation, its description the subject with whitespace collapsed, and the topic keeps
  its subject as written (`Taxonomy.moving`).
- The class re-run is a `rerun` job whose scope names a `class` in place of a topic, with what it judges under
  (`jobs.steps.Pin`): the tree's `classes_version` (`taxonomy`), the rules memberships are derived under (`rules`,
  `core.classification.rules_version`: the Focus topics whatever their status, their keywords, the configured
  thresholds) and one fingerprint over every input of what it owes (`pin`, `core.taxonomy.judging_version`: those
  two and every topic's slug, version and status, draft and paused included). It holds no weekly: only a topic
  re-run keeps its topic's weekly waiting (`store.jobs.rerunning`, digests.md), so the weeklies of the topics under
  the class are written as planned while it runs. Offered by `GET /jobs/reruns/offer?class=` and made by
  `POST /jobs/reruns` with `class`; asked for again with the same pin, scopes and range, it is the one still open
  (`open_rerun`, under the class's re-run lock), as a topic's is with its version. It waits (409) while its subtree
  re-sorts. Its scopes: the labels and misses of the topics under it, the members of its subtree, the keyword
  matches of the topic following it (none when none does), a date range.
- What it still owes a paper is one rule (`steps.owed`, the owner's decision of 2026-12-07, option A of P5's second
  review), which selects a chunk's work, counts its coverage and its progress (`graded`), and is checked again under
  the paper's lock before each result is written. A paper, not dismissed, is owed while either holds: its current
  text's newest classification is not under `taxonomy` (classified again against the whole tree,
  `steps.reclassify`: one classified under it, then under another tree, then the tree back, is classified again),
  or is and its memberships were not derived under `rules` (derived again from the stored answer, no call,
  `classification.rederive`; one by hand, with no answer, has its keyword check alone redone), the rules each
  classification's memberships came from recorded on it (`classifications.rules`, migration 0062); or a topic its
  memberships reach (an active topic they lead to, or one a miss names, the class's own or any other; one held from
  an earlier text only until it has a verdict on the current one, as the nightly's first pass takes it) has no
  verdict on its current text under the topic's current version (`grading.reached`). Results are recorded once: a
  classification once per tree (`classification.record(versioned=True)`), a derivation only while still owed, a
  verdict once per topic version (`grading.record(versioned=True)`); a chunk tried again after its progress was lost
  writes nothing twice. A failed call records nothing and is the job's (`classification_failed`,
  `grading_failed`); each grading is a rung of its own, under the one ceiling. The offer's estimate is of the
  classifications alone, and says the gradings share the ceiling.
- Like a topic re-run under D3, it judges under one snapshot: while its judging remains, once the live fingerprint
  moves from `pin` (a class edited, a topic edited, paused, made draft or active, a keyword added, the thresholds
  configured otherwise), a paper is held back as stale as its results are recorded, the chunk's coverage counts its
  papers stale, and the job fails before its next chunk (`reruns.STALE`, "the taxonomy was edited since; re-run it
  from there"), so no two snapshots' results mix; a save after its judging is done lets it finish its text passes.
  It ends failed, with Try again, when a classification or grading failed, as a topic re-run does. Try again on a
  failed class re-run whose pin is no longer the tree's is not a move: its row's action is `offer`, which opens the
  class's offer afresh under the row on Jobs, ticked with its scopes and dates, the owner seeing the new count and
  ceiling (`POST /jobs/{id}/again` answers 409 for one, as it would fail at once); one whose class is gone offers
  nothing and says so (`reruns.RETIRED`). A class retired while the judging remains fails the job so; once the
  judging is done, the job finishes the text passes it queued, under its ceiling. A paper kept for after the
  night still counts as judging left once the night has judged it, until the job's next chunk takes it: a
  retirement or edit in between fails the job, and its passes run as ordinary work outside its ceiling. The owner
  accepted this (2026-12-07): the same Briefs at the same cost, a small leak in the ceiling's bookkeeping. The night's deferral, D3's step Services and resume are as for a topic
  re-run.
- The Jobs listing gains `of` ("topic" or "class"), and a re-run's date range (`since`, `until`); a class re-run's
  `topic` names its class, and the page calls it a Class re-run.
- A class re-run prices `classify`'s routes too, whose calls are many: the price bound's statement
  (`store.calls.charged_prices`) reads the evaluation runs once (an InitPlan) rather than once per call, which the
  planner's guess of one call made a nested loop over `runs` (~2 s on production's data, V6; the class offer 6.5 s
  to 4.3 s).
- The web: a Taxonomy row is, beside its caret, one button that opens the class's editor in place under it (Save
  once something changed and the API would take it, then the class's offer in Save's place, `RerunOffer` with
  `of`); Import YAML as a file picked in the head, its result in the
  toast; the topic editor's Class field, a choice of its own class and every class no topic follows, whose Save
  takes no input while it is saved and then opens the new class's editor on the move's offer, from the topic the
  API saved (history state `moved`); the first line "Saved. Re-sorting N
  papers; …" after a move or a class's Save that queued papers; the re-sorting chip on a Taxonomy row whose class a
  queued row names and on a topic's page when its class, one above it or one under it (whose standing it shows) is
  named, red while `resort_failing`, the stats read every two seconds while anything re-sorts (the chip on a topic's
  page from the status the app shares, `resortingQuery`); every taxonomy write (a class's or topic's Save, a move,
  an import, the topics' order) goes through one helper (`taxonomyWritten`) that reads again at once everything a
  paper's standing or rarity shows (Papers, topic pages, the topic list, a paper's page, the summary, the Digest's
  views; reads in flight cancelled first, views shown refetched) and arms one watch mounted in the shell
  (`useResortWatch`), so it outlives Settings: it reads the shared status every two seconds until a read begun
  after the write finds the queue empty, then reads that set again, once even when the first read finds it empty
  (a read that finds papers re-sorting arms it too, a topic page after a reload); where rows move, the paper in
  view stays where it is (`Shelves`' anchor); a topic page whose topic is gone (moved, unfollowed) says so;
  "re-run not run ›" in the topic editor's Save row while Jobs' Not run holds an offered re-run of the topic's
  current version, linking to Jobs.
- Views the app already loaded are refreshed by `taxonomyWritten` and the shell's watch as a stopgap; their
  freshness while data changes underneath (a page's own status read, an import while the tree loads, Needs you after
  a topic is retired, the failing chip on a former parent, the scroll anchor through an emptied shelf) is not A3's,
  by the owner's decision of 2026-12-07, and goes to the backlog's "Live updates in the web app".

**P6, as built:**
- Holds alone admit work. Migration 0063 drops `work_items.admission`, and with it `work_items_admitted` (one running
  item per admission) and `work_items_turns`; the started parents, whose holds every claim reads, are found by a
  plain partial index, `work_items_started`. Before the drop, 0063 gives each open item with no hold rows its
  admission as its hold, exclusive, which is what admission read for such an item until then (`_holds_of`'s
  fallback). An item now holds its `work_holds` rows and nothing else: a class declaring no hold (a CLI command's,
  the digests step) holds nothing, where it held its `kind:key`, which no other item could hold. Gone with it:
  `Declaration.admission`, `WorkItem.admission`, the fallback in `store.work._holds_of` and in the check of a child
  against its parent, and the Work gate's catch of a unique violation on a claim (`gates.work`). The holds of each
  holder are read item by item (`_ACTIVE`, an `OFFSET 0` fence): without the fallback's `UNION ALL` the planner
  flattened the lookup into a hash join over every hold ever written (P26; `test_a_claim_walks_…`).
- Kept, as the first upgrade from the image before A3 and every upgrade again after a rollback read them:
  `store.work.earlier_nightlies` and `EARLIER_ATTEMPT`, `relevel` and `core.work.level_of`'s classless rows,
  `store.fulltext.take_back` of an image before's batching claims, `attempt_at`'s claims without one,
  `store.jobs.unhold`, `lane` defaulting to `owner` and `level` to 0, migration 0060 run again. None can go while
  the rollback to the image before A3 is kept, and 0063's conversion leans on the column the rollback adds back.
- The rollback: "Rolling back from P6" and "Rolling back A3 to the image before", below, which also carries P1's
  statements, kept until now with the drive's notes.

## Rolling back from P3

The image before P3 runs no parent turns: its nightly is one item under the run lock, its job chunks one admission
(`job`) in the owner lane, its Deep passes in the owner lane, each class keeping its P7 name (`job/rerun`, say). `serve` is stopped first and no CLI command runs (as for A2's P3). Before the image before starts,
in one transaction, in the stack's terms:

```sh
dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
-- The nightlies P3 started: their runs closed with an error, so the image before counts them unserved and its
-- `tonight` jobs runnable, with what their steps counted, summed as the nightly's close sums them (each step's
-- result); the passes step's sweep added its counts to the run as it committed, once.
UPDATE runs r SET finished_at = now(), error = 'rolled back to the image before P3',
  counts = coalesce(r.counts, '{}') || coalesce((
    SELECT jsonb_object_agg(c.key, coalesce((r.counts ->> c.key)::bigint, 0) + c.n)
    FROM (SELECT k.key, sum((k.value #>> '{}')::bigint) AS n
          FROM work_items n JOIN work_items x ON x.parent_id = n.id
          CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(x.result -> 'counts') = 'object'
                                             THEN x.result -> 'counts' ELSE '{}' END) k
          WHERE n.run_id = r.id AND n.turns AND jsonb_typeof(k.value) = 'number'
          GROUP BY k.key) c), '{}')
WHERE r.finished_at IS NULL
  AND r.id IN (SELECT run_id FROM work_items WHERE turns AND state <> 'ended' AND run_id IS NOT NULL);
-- Their calls and cost retallied from the calls sent (the journal's charges), as a run's close tallies them
-- (`store.calls.tally`): a try that ended after the night's last turn counted its calls on no tally. A row
-- settled as its staged batch was not made, before anything was sent, is no call.
UPDATE runs r SET cost = t.cost, counts = jsonb_set(r.counts, '{calls}', t.calls)
FROM runs x CROSS JOIN LATERAL (
  SELECT round(coalesce(sum(q.cost), 0)::numeric, 4) AS cost,
    coalesce(jsonb_object_agg(q.operation, jsonb_build_object('calls', q.calls, 'cost', q.cost)), '{}') AS calls
  FROM (SELECT operation, count(*) AS calls, coalesce(sum((usage ->> 'cost')::numeric), 0)::float AS cost
        FROM inference_calls WHERE run_id = x.id AND (responded_at IS NOT NULL OR error IS NOT NULL
          OR (batch_id IS NOT NULL AND batch_id NOT LIKE 'staged:%'))
          AND (error IS NULL OR error NOT IN ('provider: the batch was not made: its deadline passed',
                                              'provider: the batch was not made: no call waits on it'))
        GROUP BY operation) q) t
WHERE r.id = x.id AND x.error = 'rolled back to the image before P3' AND x.finished_at = now();
-- The batch deadline a try P3 sent in a night's batches carries on its item (`batch_until`), which the image
-- before does not read: cleared from every open item, so after an upgrade again each try is decided afresh. Such a
-- try's pass, running with a lease past its batch deadline, the image before's nightly takes back, as it takes back
-- its own.
UPDATE work_items SET batch_until = NULL WHERE state <> 'ended' AND batch_until IS NOT NULL;
-- Their steps, and every open command item (the CLI's nightly among them: run it again by hand, with its flags).
UPDATE work_items SET state = 'ended', outcome = 'failed', error = 'rolled back to the image before P3',
  ended_at = now(), lease_token = NULL, lease_until = NULL, resubmitted = false
WHERE state <> 'ended' AND (kind LIKE 'nightly:%' OR kind LIKE 'command:%');
-- A fire P3 started, and one submitted ahead for a later time: ended, its lasting key freed (by the item's own
-- id, so a second rollback frees it too). One submitted ahead the image before's scheduler submits again at its
-- time. One started is submitted again here, under its own key, due now, as the image before's plain item (its
-- class, lane and admission `nightly`, its hold that admission): its run closed unserved above, the image
-- before's fire runs it, whose scheduler would not, its catch-up (six hours) over. Its scope says it was attempted
-- (`earlier_attempt`, which the image before ignores), so an upgrade again before the image before takes it still
-- runs it past the catch-up.
WITH ended AS (
  UPDATE work_items SET state = 'ended', outcome = 'failed', error = 'rolled back to the image before P3',
    ended_at = now(), lease_token = NULL, lease_until = NULL, resubmitted = false,
    key = key || ' (P3 ' || id || ')'
  WHERE kind = 'nightly' AND state <> 'ended' AND (attempts > 0 OR not_before > now())
  RETURNING id, kind, key, work_class, lane, priority, level, lasting, attempts),
again AS (
  INSERT INTO work_items (kind, key, scope, work_class, admission, lane, not_before, priority, level, lasting,
                          turns)
  SELECT kind, left(key, length(key) - length(' (P3 ' || id || ')')), '{"earlier_attempt": true}', work_class,
    'nightly', lane, now(),
    priority, level, lasting, false
  FROM ended WHERE attempts > 0
  RETURNING id)
INSERT INTO work_holds (item_id, resource, exclusive) SELECT id, 'nightly', true FROM again;
-- A fire due already and never taken: a plain item, which the image before runs now, holding `nightly` alone.
UPDATE work_items SET turns = false WHERE kind = 'nightly' AND state = 'pending';
DELETE FROM work_holds h USING work_items w
WHERE h.item_id = w.id AND w.kind = 'nightly' AND w.state = 'pending' AND h.resource = 'digests';
-- Job chunks and Deep passes a hard stop left running, given back first: two running chunks of P3's admissions
-- would share the image before's one (`work_items_admitted`). Then in its lanes, admission and holds (a Deep pass
-- holds `deep` in both images).
UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL,
  not_before = LEAST(not_before, now()), resubmitted = false
WHERE kind IN ('job', 'deep') AND state = 'running';
UPDATE work_items SET lane = 'owner', admission = 'job' WHERE kind = 'job' AND state <> 'ended';
UPDATE work_items SET lane = 'owner' WHERE kind = 'deep' AND state <> 'ended';
DELETE FROM work_holds h USING work_items w WHERE h.item_id = w.id AND w.kind = 'job' AND w.state <> 'ended';
INSERT INTO work_holds (item_id, resource, exclusive)
SELECT id, 'job', true FROM work_items WHERE kind = 'job' AND state <> 'ended';
-- A re-run with papers P3 left to a night or found stale (`jobs.deferred`), which the image before does not read: its cursor goes
-- back to the start of its scope and the list and its failure total are cleared, so its re-run grades again what has
-- no verdict under the topic's version (one graded since skipped), a failure among them counted afresh. A topic re-run
-- only: a class re-run is held from the image before ("Rolling back from P5") and keeps its place for the upgrade again.
UPDATE jobs SET done = 0, deferred = '[]', counts = counts - 'grading_failed'
WHERE deferred <> '[]' AND NOT scope ? 'class';
COMMIT;
SQL
```

The P7 image re-levels every open row by its priority as it starts (`store.work.relevel`), so levels need no
statement here. Migration 0060 (its column and index kept, the rest data) stays recorded, so upgrading again does
not apply it. Before the P3 image's `serve` starts again, with `serve` stopped, run its statements again (they are
idempotent): they give back the job chunks a stop left running and put every open job chunk, Deep pass, text
pass's attempt (an automatic one needing its night's routing again) and CLI intake or digests command where P3
submits it, which `store.work.ensure` and a successor would otherwise keep as
the image before left it:

```sh
dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 -1 \
  < src/litwatch/store/migrations/0060_nightly_steps.sql
```

As `serve` starts, it also makes the image before's open nightly items parents, with their declared holds, before
anything is taken (`store.work.earlier_nightlies`), and re-levels every open row (`store.work.relevel`). The
rehearsal (V3's sandbox) runs a P3 night killed mid-step, this rollback, the image before's night for the same fire,
and the upgrade again with a re-run queued.

## Rolling back from P4

The image before P4 has no settle queue and does not serve `settle` items: its taxonomy edits settle inline. Papers
P4 left queued would stay unsettled, so the queue is drained before switching. With P4's `serve` stopped (so no
edit commits after), drain it with a one-off container of P4's image, which settles what is left and prints how
many it re-sorted; then end the open `settle` item, only once the queue is empty, so the image before does not
count it against the owner lane (it neither runs nor takes back a kind it does not know); the second command says
how many it ended:

```sh
dc run --rm --no-deps litwatch taxonomy settle
dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 -c "UPDATE work_items SET state = 'ended', outcome = 'done', ended_at = now(), lease_token = NULL, lease_until = NULL, resubmitted = false WHERE kind = 'settle' AND state <> 'ended' AND NOT EXISTS (SELECT 1 FROM settle_queue)"
dc exec -T litwatch-db psql -U litwatch -d litwatch -Atc "SELECT count(*) FROM settle_queue"
```

The last must print 0; otherwise run the three again. The table and migration 0061 stay; on an upgrade again,
`serve` submits a `settle` item as it starts if anything is queued. The rehearsal (on a sandbox) queues a
Field-sized edit under P4, stops `serve` mid-drain, runs the three commands, starts the image before, and upgrades
again.

## Rolling back from P5

The image before P5 knows only topic re-runs: its jobs Worker reads a re-run's topic, so it would fail a class re-run
at its first chunk, and its Jobs page could not list one (a re-run row without a topic). Every class re-run not
discarded, whatever its state, is held out of its sight: discarded, the state it had kept in its scope (`held`), and
the open item of its chunk ended. Its text passes stay its own, which the image before's full-text worker leaves
alone, so they wait. With `serve` stopped, in one transaction:

```sh
dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
UPDATE work_items SET state = 'ended', outcome = 'failed', error = 'rolled back to the image before P5',
  ended_at = now(), lease_token = NULL, lease_until = NULL, resubmitted = false
WHERE kind = 'job' AND state <> 'ended' AND key IN (
  SELECT id::text FROM jobs WHERE kind = 'rerun' AND scope ? 'class' AND state <> 'discarded');
UPDATE jobs SET scope = scope || jsonb_build_object('held', state), state = 'discarded', changed_at = now()
WHERE kind = 'rerun' AND scope ? 'class' AND state <> 'discarded';
COMMIT;
SQL
```

No migration needs undoing: P5's one, `0062_classification_rules`, adds a nullable column (`classifications.rules`)
that the image before neither writes nor reads; its classifications leave it null, which a class re-run derives
again once, no call. On an upgrade again, `serve` gives each held class re-run back as it starts,
before its sweeps (`store.jobs.unhold`): to the state it had, one running to the queue, whose chunk the jobs Worker's
sweep submits; it goes on from what it recorded. The rehearsal (on a sandbox) makes a class re-run and runs a chunk of
it, stops `serve`, runs the statement, starts the image before and opens Jobs, then upgrades again and sees the re-run
go on.

## Rolling back from P6

The image before P6 writes and reads `work_items.admission` (an item's first exclusive hold, or its kind and key
when it holds none), and its two unique indexes, which migration 0063 dropped. With `serve` stopped, and no
`litwatch` command run with P6's image afterward (each applies the migrations, which would drop the column again),
in one transaction: the column back, filled as that image fills it, its indexes, and 0063 forgotten, so the upgrade
again applies it:

```sh
dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
ALTER TABLE work_items ADD COLUMN admission text;
-- Each item's first exclusive hold, as declared (a nightly's `nightly` before its `digests`), or its kind and key.
UPDATE work_items w SET admission = coalesce(
  (SELECT h.resource FROM work_holds h WHERE h.item_id = w.id AND h.exclusive
   ORDER BY h.resource = 'digests', h.resource LIMIT 1),
  w.kind || ':' || w.key);
ALTER TABLE work_items ALTER COLUMN admission SET NOT NULL;
CREATE UNIQUE INDEX work_items_admitted ON work_items (admission) WHERE state = 'running';
CREATE UNIQUE INDEX work_items_turns ON work_items (admission) WHERE turns AND state <> 'ended' AND attempts > 0;
DELETE FROM schema_migrations WHERE version = 63;
COMMIT;
SQL
```

`work_items_started` stays; older images do not read it, and 0063 makes it only if it is missing. On the upgrade
again, 0063 gives every open item that has no hold rows (the image before P7 writes none) its admission as its
hold, exclusive, as the image before P6 read such an item, then drops the column.

## Rolling back A3 to the image before

A3's stages deploy together onto the image before A3 (1ee61c2c), so rolling back A3 returns to that image. With
`serve` stopped and no CLI command running, in this order:

1. **P4's three commands** ("Rolling back from P4"), the drain with the stack's current image: before P6's
   statement, since `taxonomy settle` applies the migrations.
2. **P6's statement**: `admission` and its indexes back, 0063 forgotten.
3. **P5's statement**: the class re-runs held.
4. **P3's statement**, which writes `admission` and so comes after P6's: the night's items handed over, job chunks
   and Deep passes in the owner lane.
5. **P1's statement**: the text passes' items back on the image before's four slots, the running ones given back
   first, as two running in one slot would break its one running item per admission:

   ```sh
   dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 -1 <<'SQL'
   UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL,
     not_before = LEAST(not_before, now()), resubmitted = false
   WHERE kind = 'fulltext' AND state = 'running';
   UPDATE work_items SET admission = 'fulltext:' || (key::bigint % 4) WHERE kind = 'fulltext' AND state <> 'ended';
   SQL
   ```

P2 and P7 need nothing: P2's parents are P3's nightlies, which P3's statement ends; the image before ignores P7's
holds, levels and needs, and P6's statement gave every item its admission back. Then start the image before.

Upgrading again, with its `serve` stopped:

1. P1's statement for the upgrade: open items back in their lanes, and each text pass's item admitted by its pass:

   ```sh
   dc exec -T litwatch-db psql -U litwatch -d litwatch -v ON_ERROR_STOP=1 -1 <<'SQL'
   UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL,
     not_before = LEAST(not_before, now()), resubmitted = false
   WHERE kind = 'fulltext' AND state = 'running';
   UPDATE work_items SET lane = CASE WHEN kind = 'nightly' THEN 'nightly' WHEN kind = 'fulltext' THEN 'passes'
     WHEN kind = 'deliver' THEN 'deliveries' ELSE lane END WHERE state <> 'ended';
   UPDATE work_items SET admission = 'fulltext:' || key WHERE kind = 'fulltext' AND state <> 'ended';
   SQL
   ```

2. Migration 0060 run again ("Rolling back from P3").
3. Start P6's image. It applies 0063 again (the image before's items hold their admission, and the column goes),
   and as it starts makes the image before's nightlies parents, re-levels every open item, gives the held class
   re-runs back, and settles anything queued.

The rehearsal (on a migrated production copy) leaves a settle chunk queued and a class re-run unfinished under P6,
runs this chain, starts the image before and opens its Jobs, Settings and today's run, then upgrades again.

## Evidence

Each stage's PR holds its evidence in full: P1 #204 (V1, V8), P2 #205 (V2), P7 #207 (V9), P3 #210 (V3, V4), P4 #211
(V5), P5 #212 (V6), P6 #213 (the rollback chain to the image before A3, 1ee61c2c, rehearsed on a migrated production
copy, twice). What follows is the deploy and the night.

- **Deploy.** 2026-12-07 21:31 MT, every stage at once at b372c8a1, after a `pg_dump`, inside a maintenance window.
  Migrations 0057–0063 applied with no warning or error; status healthy; the 02:00 fire pending with the nightly's
  and the digests' holds.
- **V7: passed on its night checks; its live writes waived.** Tuesday 2026-12-08, checked read-only. The live
  writes V7 names (a Process job, a Write again sent during the night, the edit to the largest Field) were waived by
  the owner's decision of 2026-12-07, not run: V3 to V5 showed each on production copies, and a live write risks the
  night it checks.
  - Run 445, 02:00 to 02:30 MT: 30 minutes, against 34 to 56 for the week's other nights. 1,497 papers in, 1,593
    analysed, 1,634 graded; $2.87, and the night's text passes $6.23 in 115 full-text runs, 113 of 114 batched at
    last week's cost per call.
  - Steps: intake 3.5 min, classify 1.5, analyse 9.5, grade 5.5; the passes dispatched in a second; the digests'
    wait ended at 02:28, and the 5 dailies were written at 02:30. All 4 picks have Briefs (02:22–02:24).
  - Logs, 11 hours from the deploy: no pool, fence, lease, claim or gate error. Four release-link finds failed (the
    finder's model provider returned 503; the usual rate is 2 to 4 a day) and three calls were refused.
  - No stuck items: no expired lease, no parent without its children, the settle queue empty, no open job, and the
    next 02:00 fire queued.

A3 is done: built by 2026-12-07, deployed that evening, and checked on production's night of 2026-12-08 (V7, its live writes waived).
