# A3: Lanes and the Orchestrator

Approved by the owner on 2026-12-04. The build plan for milestone A3 of
[`docs/specs/architecture.md`](../specs/architecture.md), shaped in
[`docs/specs/architecture/a3-lanes.md`](../specs/architecture/a3-lanes.md); its folded items were listed under "A3"
in [`docs/backlog.md`](../backlog.md). Where this plan and the spec differ, the spec wins and this plan is corrected.

## Goal and approach

The run lock goes. The Work gate admits work by lane, with capacities kept in Postgres. Items get parents, and an
Orchestrator runs in short turns replayed from its children's records, woken by fan-in in the unit that ends its last
child. The nightly becomes six steps. A taxonomy edit commits at once and leaves its papers to a settle queue. The
taxonomy write API comes last.

Six stages:
- **P1** gives the gate lanes and the pool its reserves.
- **P2** builds turns, without using them yet.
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
  - "Four text passes at once" is four fixed slots, `text:{pass_id % 4}` (`store/fulltext.py`), so two passes in one
    slot queue while the other slots idle.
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
  - `settle_many` already works in chunks of 500 under shared taxonomy and paper locks (`word._settled`).
  - The closest status chip is `.st` with its tones (`components/RunStatus.tsx`).

## Choices made without asking

- **Turns on the existing rows.**
  - `parent_id` gets an index, and a parent turn is an item run by an `OrchestratorWorker`.
  - `step(name, scope, deadline=None)` looks for the child by its key `(parent, step)`: it returns the child's
    `result` if the child ended, submits it if absent, or raises `Wait` if it is open.
  - `Wait` ends the turn: the parent goes back to pending with no lease, its `not_before` the earliest deadline it
    waits on, or never.
  - The gate's end unit for a child makes the parent due when no sibling is still open.
  - A turn past a wait's deadline writes `released: deadline` into that wait's record, so replay reads the same
    answer.
  - A turn's submissions commit with its end.
- **One run record per nightly, owned by the parent.**
  - Its counts are the sum of its steps' results, so the Runs page reads as today.
  - Each step's counts and timings are in its item's `result`, for A4.
  - The run is alive while its parent item has not ended, which replaces the lease test for parents.
  - `tonight` jobs are released in the unit that ends the parent.
- **Step scopes carry the night's deadline,** and each step item sets `spending(deadline=…)` from it. Batchers are
  already kept per provider and deadline across items, so the steps' calls share batches as today.
- **Write again and the night's digests step share one admission** (`digests`), so they never run at once. A Write
  again during the digests step waits minutes.
- **The nightly lane counts scheduled fires and CLI nightlies alike,** capacity one.
- **The background rule is one SQL predicate,** read in `take`: a nightly is due, or one has not yet released its
  digest wait or ended. It replaces `nightly_waits`, `scheduler.unpublished`, the `fire` lock's role for chunks, and
  `jobs.wake`.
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
  - A failing item retries with backoff whatever the error; after 5 failures it is shown to the owner.
  - A class is re-sorting while any queued row names it.
- **A class re-run is a new re-run scope kind.**
  - It re-classifies the chosen papers against the whole tree, then grades them for the topics their memberships
    reach, under one ceiling.
  - Its scopes are labels and misses, members, the followed topic's keyword matches, and a date range.
- **Save answers with what changed** (`Saved`, plus how many papers were queued), so the offer can say "Re-sorting
  N papers".
- **Moving a topic** is a `class` field on the topic save. It re-points the following and settles both classes'
  papers, as following a different class does today.

## Structure

A night, in turns:

```text
fire → nightly turn ─submits→ intake ─ends→ fan-in → turn → classify → … → grade
     → turn → text passes (reconcile, retry, adopt the night's Focus Briefs and Area re-checks as children)
     → wait: all children ended, or the deadline (released and recorded)
     → turn → digests → last turn: run closed, tonight jobs released
```

The background lane is closed from the moment a nightly is due until its digest wait is released, or it ends. The
owner lane is open throughout.

## Decisions

- **D1. Lanes hold their capacity in a table.** `lanes(name, capacity)`, each kind mapped to a lane in code. `take`
  locks the lane's row, counts the lane's running items and admits under it; per-kind limits inside a lane stay as
  admissions. So four passes means any four, and the rule works the same with two `serve`s. Chosen over more
  admission slots per lane (as text passes have now), which collide and spread capacity through key arithmetic.
- **D2. The night's text passes are adopted as children.**
  - The text-passes step reconciles and retries as today, then makes the night's Focus Briefs and Area re-checks
    children of the nightly.
  - Each carries the night's deadline and runs in a passes sub-lane with no cap while a batch deadline holds it, so
    their calls share the night's batches.
  - The digest wait is the ordinary fan-in: the inline wave and the 30-second loop go, as the spec says.
  - Chosen over working them inside the step, which keeps the inline path and its polling against the spec. Its
    cost is 60 to 100 items open at once for hours (R1).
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

## Risks

- **R1. Wide fan-out exhausts the pool again** (V9's first night). Steps and adopted passes widen what is open at
  once. Handled by:
  - the pool's reserves;
  - adopted passes holding no connection while they wait on a batch;
  - verification.md's hot-path evidence: a batching sandbox nightly with no `--limit` over a weekday, its logs
    searched for pool timeouts (V3).
- **R2. A replay submits a step twice, or skips one.** Children are keyed by parent and step under the unique index
  on open or lasting keys; a turn's submissions commit with its end; a deadline release is recorded. Tests cover each
  turn boundary with a kill between submit and end (V2).
- **R3. Rolling back strands the night's items.** The previous image knows no parent turns, lanes or settle queue.
  - Migrations stay additive until P6.
  - The rollback step (stack README) ends open nightly parents and steps, and settles what the queue holds through
    the CLI, before starting the old image.
  - It is rehearsed on the sandbox at P3 and P4.
- **R4. Owner work beside the night slows the night.** Owner calls are normal calls that share provider limits with
  the night's normal calls; only its batches don't compete. V4 times a Process job during the sandbox nightly. If the
  night's normal calls stall, the fix is a per-lane share of provider concurrency, recorded in the backlog and not
  built.
- **R5. The settle queue's results differ from today's inline settle.** V5 runs the same edit both ways on two copies
  of production and diffs every paper's standing, library place and queued passes.

## Stages

| | Stage | Shows before the next starts |
|---|---|---|
| **P1** | **Lanes and pool reserves.** The `lanes` table and the kind→lane map (D1). `take` admits by lane, with per-kind admissions inside. Text passes go from slots to a capacity of 4. The pool goes to 14, with its reserves. The run lock stays: behaviour is unchanged except that passes no longer collide. | V1; CI; merge and deploy. |
| **P2** | **Turns.** The `parent_id` index, `OrchestratorWorker`, `step` and `Wait`, fan-in in the end unit, recorded deadline releases, a parent-owned run with liveness from the parent. Built and tested with a test Orchestrator; nothing uses it yet. | V2; CI; merge (no behaviour change). |
| **P3** | **The nightly as steps; the run lock goes.** <ul><li>The six step Services and the nightly Orchestrator.</li><li>Passes adopted as children (D2).</li><li>The background rule in `take`, the nightly lane over fires and CLI nightlies, Write again sharing the `digests` admission.</li><li>Job chunks on the step Services, the re-run's grading merged into grade (D3).</li><li>Removed: the run lock, `nightly_waits`, `unpublished`, `wake`, the full-text owner-only rule; the held-across-calls list is empty.</li><li>The rollback step is written.</li></ul> | V3, V4; the rollback rehearsal; merge and deploy. |
| **P4** | **Taxonomy edits commit, then settle.** The settle queue and its `settle` kind. `save_taxonomy`, reorder and the CLI import queue papers instead of settling inline. Save returns `Saved` and the count, and the API reports which classes are re-sorting. | V5; the rollback rehearsal; merge and deploy. |
| **P5** | **The taxonomy write API.** <ul><li>Backend: class edit, YAML import, moving a topic, the class re-run.</li><li>Web: the class editor in place, Import YAML, the topic's Class field, the "Re-sorting N papers" line, the `.st` chip on the Taxonomy row and topic page, and the topic editor's "re-run not run ›".</li><li>The OpenAPI client regenerated.</li></ul> | V6; merge and deploy. |
| **P6** | **Cleanup.** Columns and code kept for rollback dropped, with a rollback step that adds back what the previous image reads; the spec's status, the backlog, and pitfalls if any recurred. | CI; merge and deploy; then the night (V7). |

## Verification

| | Claim | Evidence |
|---|---|---|
| **V1** | A lane admits up to its capacity and no more, per-kind limits hold inside it, four passes run whenever four are due, and a CLI nightly and a fire never run at once. | pytest on real Postgres (`tests/test_work_gate.py`), with two takers racing under a timeout. The take query's `EXPLAIN (ANALYZE)` on a production copy, in the PR. |
| **V2** | A turn submits each child once. Fan-in wakes the parent in the unit that ends its last child. A deadline release is recorded and replayed. A failed child lets the parent go on. A kill at any turn boundary loses or repeats nothing. A parent's run reads alive between turns. | pytest with a test Orchestrator, one test per sentence, kills simulated between submit and end. |
| **V3** | The nightly produces what it did before, as six steps, within the pool. A restart mid-night resumes without redoing ended steps (D4). | On a sandbox built from one weekday from the archive, under a strict `serve` with a batch deadline and no `--limit`: <ul><li>the night's per-step counts against the base's run on the same sandbox;</li><li>the logs searched for pool timeouts and gate errors;</li><li>`serve` killed once mid-turn and once mid-step, and the resumed night's work records read back.</li></ul> About $3 to $8 a night, twice. |
| **V4** | The owner's work runs beside a nightly, and background work waits for it. | During V3's night: a Process job of 10 papers and a Write again finish while the nightly runs; a re-run queued at its start does not begin until the digest wait is released; their timings read back. Under $1 beyond V3. |
| **V5** | A Field-sized edit returns in under a second, and its papers then settle exactly as the inline settle did; a second edit and a failing chunk behave as the spec says. | Two copies of production given the same edit to the largest Field, one through the base image's inline path and one through P4: <ul><li>Save's time recorded;</li><li>the queue drained;</li><li>every paper's standing, library place and queued passes diffed, with zero differences.</li></ul> pytest for merged classes, retries, the failure after 5, and the chip state. |
| **V6** | The taxonomy write API works as DESIGN.md says. | API tests; the regenerated client, `pnpm typecheck` and `pnpm test`. On a production copy, walked in the preview at 390 and 1440 px, dark and light: <ul><li>a class edit with Save and the class re-run offer, run under a $0.50 ceiling;</li><li>an import;</li><li>a topic moved;</li><li>the chip appearing and clearing;</li><li>"re-run not run ›" linking to the offer.</li></ul> |
| **V7** | Production holds. | The first weekday night after P6: <ul><li>its run and per-step records against the week's;</li><li>logs clean of pool, fence, lease and attribution errors;</li><li>no stuck items.</li></ul> During it, live: a Process job and a Write again finish, and an edit to a Field topic returns in under a second with its chip clearing. |

## Scope

**In:** the spec, and everything under A3 in the backlog: lanes in the pool, background Deep work beside a due
nightly, the taxonomy write API, the topic editor's note.

**Out,** each to where it belongs:
- a per-lane share of provider concurrency: R4, recorded in the backlog if V4 shows the need;
- the Jobs page showing steps and work records: A4;
- a second `serve`: the envelope, and the backlog's "Work with more than one writer";
- correcting a classified paper, and ratings on the generated text: outside the rework;
- the Model gate's hardening items: their own backlog section.

## Notes for later stages

(Deferred findings from the build go here, each under the stage that owns it.)
