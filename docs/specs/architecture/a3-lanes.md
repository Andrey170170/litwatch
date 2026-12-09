# A3. Lanes and the Orchestrator

Status (2026-12-08): **built, deployed and checked**: its seven stages merged by 2026-12-07 and deployed together that evening; the night of 2026-12-08 checked them (V7). The build plan, with its evidence, is [`plans/a3-lanes.md`](../../plans/a3-lanes.md). This is milestone A3 of [the architecture](../architecture.md):
the run lock goes, the Work gate admits work by lane, the nightly becomes an Orchestrator of steps, and a taxonomy
edit commits at once and settles its papers again as work. Decisions from the shaping talk of 2026-11-28 to
2026-12-04 (Q1–Q14).

## Why

- **The run lock decides who may work, not what is safe.** Since A1, concurrent writes are safe through the
  per-paper locks a change takes. The run lock only orders work: the nightly holds it for its whole length (median
  42 minutes, p95 5.5 hours), almost all of it waiting on arXiv and on batches, and no job chunk starts meanwhile.
  Only one chunk of any job runs at a time, so a Process job waits behind a re-run's chunk of 50 papers.
- **The nightly is one item that does everything inside itself.** Its stages leave no record of their own, and it
  works its text passes inline, looking every 30 seconds until the digests' deadline.
- **A taxonomy edit settles every paper it reaches in one transaction** under the exclusive taxonomy lock: up to
  6,777 for a Field, with every other write that takes the taxonomy lock waiting behind it.
- **One pool of 10 connections serves everything,** and nothing keeps connections for lease heartbeats or requests
  (V9's first night, `notes/v9-pool-exhaustion-2026-11-30.md`).

## Steps

**A step is one stage of the pipeline run over a scope of papers** (Q3, Q6): intake, classify, analyse, grade, text
passes, digests. Its scope is every paper due for it, or a list of paper ids. A step is one Service with one result
shape, its counts and timings; in the nightly it is one work item with its own record, so each stage of a night can
be read and timed on its own. Today's order holds: a step works all
its papers before the next starts.

- The nightly submits the six steps in that order.
- A job chunk runs the same step Services inline, keeping its chunk machinery (plan, D3): a Process job's chunk
  runs classify, analyse and grade on its papers; a re-run runs grade, then text passes, on its scope under its
  ceiling. The same work is the same step, with the same counts, wherever it runs.
- Steps are defined in code. There is no format for declaring workflows: a new workflow is a new Orchestrator.

This amends architecture.md, which grouped classification, analysis and grading as one step.

## The Orchestrator

**An Orchestrator runs in short turns, replayed from its children's records** (Q7, Q11): the durable-execution
pattern, built on the Work gate's own rows.

- It is written as sequential code. Each step it names either returns that child's outcome, if the child ended;
  submits the child, if there is none; or ends the turn, if the child is still open. The next turn runs the code from
  the top again.
- Between turns nothing runs: no lease, no task, nothing in a process's memory. A restart loses nothing, and any
  process could run the next turn.
- Its children are keyed by parent and step, so a replay submits nothing twice. Its body is deterministic: it decides
  only from its children's outcomes and its inputs, the night's deadline among them, never from the clock mid-way.
- **Fan-in is kept in the database.** Each child records its parent; the unit that ends the last open child of the
  parent's current wait makes the parent due again. A wait with a deadline also sets it as the parent's earliest run
  time, so the parent wakes when its children end or the deadline passes, whichever comes first. The Work gate
  records how the wait was released, by its children ending or by the deadline, and replay goes on from that record:
  past the deadline the parent moves on, and what is still open runs on without it, holding up no later wait.
- **A parent holds what it holds from its first turn to its end,** between turns too, so a second nightly waits for
  the first; a parent between turns takes no room in its lane, and its children hold nothing it holds in a
  conflicting mode (exclusive on either side). Its needs
  are checked before its first turn only, and a resubmission changes none of its holds: it asks for a fresh item
  once the parent ends.
- **The nightly's text passes are ordinary pass items,** worked by the passes lane, not inline, batched while the
  night batches. Its text-passes step reconciles the queue and makes failed passes ready again, as today, and the
  digests then wait as digests.md's "Timing" sets out, checking the queue on a timer: for the Focus Briefs and Area
  Weight re-checks of the papers the digests being written would take, whenever and by whomever they were queued,
  until none is left or the deadline, passes already running at it finishing first. The 30-second polling loop inside the step goes.
- **A failed step does not stop the night** (Q8). A step that ends failed is recorded, the later steps run on what exists, and the
  nightly ends done with failures, naming the step. The digests are written only if the night's judging held:
  intake, classify, analyse and grade each ended done, none failing more than 10% of the papers it first took on
  that night (amended 2026-12-06: a stuck paper an earlier night failed on, tried again, counts neither way), and
  intake missing no category's listing of the night's day (a weekend, or a day arXiv announces nothing, has none
  to miss); otherwise none is written, the papers stay due for the next night's dailies, and a withheld weekly is
  written by the next night whose judging holds while it is still the last full week's, since a digest from
  incomplete judging can mislead. A topic's weekly waits while a re-run of that topic runs, and a later night
  whose judging holds and on which no re-run of it runs writes it, again only while it is the last full week's; a
  failed weekly is written again.
- **No workflow library** (Temporal, DBOS, Hatchet), for A2's D1 reasons: a submission commits in the caller's
  unit, the lease fence runs inside our units, and attribution and A4's records sit on our rows. DBOS also keeps a
  waiting workflow as a live coroutine, closer to the long-held parent rejected here. This is today's preference,
  not a rule: needs that outgrow the turns reopen it.

## Lanes

**The run lock goes, and the Work gate admits work by lane** (Q4). Each lane has its own capacity, and within it
today's per-kind limits hold:

| Lane | What runs in it | Rule |
|---|---|---|
| **nightly** | the nightly Orchestrator and its steps | one nightly at a time |
| **owner** | Process jobs, Write again, find links, the owner's Deep reads, settling after a taxonomy edit | runs as soon as it is submitted, beside a nightly, but for Write again, which waits for a started nightly to end (it holds `digests`, as the nightly does); its calls are normal calls, not in the night's batches |
| **background** | re-runs, replays | runs behind the nightly (pipeline.md, section 10): during a night too, within its own capacity and at the lowest priority, so it uses the hours the night waits on its batches |
| **passes** | full-text and Deep passes | four text passes at once, but for an automatic pass taken while a batching night is open, which waits on the night's batch and takes no slot; the deep service runs one Deep read at a time, and when it ends the next goes to the highest priority waiting |
| **deliveries** | integration deliveries | one per integration |

- Concurrent writes stay safe through the per-paper locks; spend is governed as today (the monthly budgets alert, a
  re-run's ceiling stops it), whichever lanes run at once.
- **Work that overlaps records once.** A Process job's steps and the nightly's can pick the same paper. A result is
  recorded only if the paper is still due for that step when its write unit runs; otherwise it is dropped, its model
  call perhaps paid for twice, which is accepted. A failure leaves the paper due, as today, so a later attempt may
  still record a result.
- **The pool has lanes too.** Lease heartbeats and the Work gate's bookkeeping, and API requests, each keep a share
  of connections, so a wide step cannot make a heartbeat or a page wait toward the pool's timeout.
- **Each class of work declares how it shares the machine:** its lane, its priority (the owner's, the nightly's or
  background), what it holds while it runs (each resource, shared or exclusive: a started nightly holds `digests`
  to its end, so other digest writers wait for it) and the conditions it needs. The Work gate admits an item only
  when nothing running holds a conflicting
  resource and its needs hold, and the item takes all it holds at once (amended 2026-12-05, after P3's review
  rounds; [`plans/a3-lanes.md`](../../plans/a3-lanes.md), "Declared work").
- **Admission is decided in Postgres** (Q12): capacity, priority, holds and needs under row locks, never in one
  process's memory. A3 is built for one `serve` ([`envelope.md`](../../agents/envelope.md)) but adds nothing to the
  backlog's "Work with more than one writer": a second `serve` later means closing that list, not a rewrite.

## Taxonomy edits

**An edit commits at once, and settling its papers again is work** (Q9, Q13):

- The edit's unit saves the tree under the exclusive taxonomy lock and submits the papers it reaches as settling
  work in chunks, in the owner lane. The exclusive lock ends with the Save's unit; each chunk takes the shared taxonomy
  lock and its papers' locks, in the gate's usual order. A Field-sized edit returns in under a second. A chunk that
  fails is tried again, whatever the error, and one that keeps failing is shown to the owner; its papers count as
  still re-sorting until they settle.
- While its chunks run, lists show the papers' old standing, and the class's Taxonomy row and its topic page show a
  "re-sorting" chip, in the current status styling, gone once every paper the edit reached has settled.
- A second edit submits the papers it reaches too. Nothing pending is dropped: a paper already waiting to settle is
  not submitted twice, and settling reads current state, so each paper settles against the newest tree.
- Reordering topics and importing YAML take the same path.
- **Re-sorting is not regrading.** Settling applies the existing standing, library and pass rules and calls no
  model; the passes it queues or withdraws are those it would today. Regrading happens only through the re-run
  offer, which stays deferrable (offered, tonight, dismissed). Save commits with no confirmation step, and the offer's
  first line says how many papers re-sort (DESIGN.md, "The re-run offer": "Saved. Re-sorting 953 papers; papers it
  brings in show ungraded until a re-run grades them.").

## The taxonomy write API

Folded in from the backlog (Q1, Q10). DESIGN.md's "Taxonomy" is its UI spec, in the current styling, with no sketch
rounds:

- a class's name, description and threshold edited in place, with Save and the re-run offer. A class's offer uses
  the topic re-run scopes (labels and misses, members, keyword matches, a date range) and runs classification, then
  grading;
- Import YAML from Settings, not only from the CLI;
- a followed topic moved to another class;
- the topic editor says when a re-run offered for its current version was not run, and links to it.

## Folded in

These were under A3 in [`backlog.md`](../../backlog.md), and are merged with it: lanes in the pool, background Deep
work beside a due nightly, the taxonomy write API and the topic editor's note. Correcting a classified paper
(Calibrate's "Classes right?") and ratings on the generated text move to "Outside the rework", as product work
right after A3 (Q1): neither touches lanes.

## Done when

- no run lock remains, and the list of locks held across calls is empty;
- the nightly is an Orchestrator of six steps, run in turns, each step a work item with its own record; no text pass
  is worked inline;
- lanes admit work in Postgres: the owner's work runs during a nightly, background work runs behind it, and the
  pool keeps its shares;
- a taxonomy edit commits at once and its papers settle as work; the taxonomy write API is built;
- the folded items are merged;
- `serve` restarted mid-night resumes without redoing the steps that ended, shown on a batching sandbox nightly
  (plan, D4);
- one weekday night checks it (Q5): a Process job finishes while that night's nightly runs, a Write again sent
  during it waits for the night and then finishes, and a Field-sized taxonomy edit returns in under a second and its
  re-sorting chip clears.

## Not in A3

- **Gate events on work records, the normal and debug levels, and the Jobs page as the log of all work.** A4. The
  steps' records carry what it needs; the Jobs page stays as it is.
- **A second `serve`.** The envelope's; the backlog's "Work with more than one writer".
- **Correcting a classified paper, and ratings on the generated text.** Outside the rework, after A3.
- **Downloads as work items.** A6.
- **Details for the plan:** lane capacities and pool shares, the settling chunk's size, the keys, how a job's chunks
  map onto steps, how a Write again and the night's digests step keep from writing one digest twice, the stages and
  their order.
