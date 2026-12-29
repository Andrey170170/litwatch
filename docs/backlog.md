# Backlog

Everything specified or agreed but not built yet, in the order it should be picked up. An item leaves this list
when it is merged; one that needs shaping first says so. Add to this list rather than leaving a gap only in a spec, a
plan's notes or a `Later` placeholder in the web app.

v1's unbuilt parts (from an audit of `6ace837` on 2026-10-22, checked against the code) and the codebase review of
2026-10-21 ([`notes/codebase-review-2026-10-21.md`](notes/codebase-review-2026-10-21.md), "review" below) are folded
into the rework's milestones, each into the one that rebuilds its area. A milestone is done only once the items under
it are merged. A note leaves `docs/notes/` once every item it holds is merged.

## Now

The rework's A2 is built and checked ([`plans/a2-work-gate.md`](plans/a2-work-gate.md)): V9 failed on its first
night, 2026-11-30, when the analyse step's journal lookups exhausted the pool
(`notes/v9-pool-exhaustion-2026-11-30.md`), and passed on its second, 2026-12-01, with the fixes deployed. A3 is
built, deployed on 2026-12-07 and checked on the night of 2026-12-08 ([`plans/a3-lanes.md`](plans/a3-lanes.md)).
A4 is underway. [P1](plans/a4-telemetry.md#p1-handover) shipped in #221 on 2026-12-14.
[P2](plans/a4-telemetry.md#p2-handover) shipped in #222 on 2026-12-15. "Live updates in the web app" follows the rework.

## The rework

The backend brought to the roles and gates of [`specs/architecture.md`](specs/architecture.md), one milestone at a
time. A0, the role checks and the baseline, was merged on 2026-11-10
([`plans/a0-rules-baseline.md`](plans/a0-rules-baseline.md)). A1, the Database gate, was built and deployed by
2026-11-21 ([`plans/a1-database-gate.md`](plans/a1-database-gate.md)). A2, the Work gate, was built by 2026-11-28
and checked on 2026-12-01 ([`plans/a2-work-gate.md`](plans/a2-work-gate.md)); what it deferred is below, under
"Model gate hardening", "Work with more than one writer" and A4. A3, lanes and the Orchestrator, was built and deployed by
2026-12-07 and checked on 2026-12-08 ([`plans/a3-lanes.md`](plans/a3-lanes.md)); the edges it accepted are under "Outside the rework". Each milestone's shape goes in
`specs/architecture/`, its plan in `plans/`.

### Model gate hardening

Found in A2 P4's last review round and fix checks, and in P5's review, each reachable only in unusual cases, and deferred once its review cap was reached.

- **Shutdown waits on a blocked journal write.** `Gateway._journalled` (`llm/gateway.py`) waits through every
  cancellation with no bound, so a write blocked inside Postgres (on a lock another transaction holds) holds up
  `serve`'s shutdown until that lock is released. Bound each attempt and the whole drain, then log any write left
  unfinished. Since the bookkeeping bound (2026-11-30), a database lost just after a wide batch settles makes it
  worse: its ~1,100 settling writes go through 5 connections at a time, each waiting the 30 s pool timeout, so a
  shutdown can wait about two hours instead of one. Fail the queued writes together once every admitted one has
  timed out with no progress.
- **A batch's provider id can go unwritten at shutdown.** The provider accepts a batch, the first write of its id
  (`Batcher._sent`, `CallJournal.batched`, `llm/batches.py`) fails, and the gate closes during the retry backoff: the
  row keeps a null batch id and cost, startup recovers nothing (`ModelGate.recover`), and the same request is sent and
  paid for again. Let post-send batch writes finish within the bounded drain above, while provider polling stays
  cancellable (`Batcher.close`).
- **A reservation outlives a cancelled call.** A call cancelled after its row commits and before it is sent
  (`Gateway._complete`, `opened`) leaves that row's reservation (`inference_calls.reserved`) counted, so the job's
  ceiling is overcounted by that one reservation: a conservative error.
- **A normal call cut off in flight leaves its row open.** A call already sent when `serve` stops (the Model gate's
  close cancels its flight, as its starter's cancellation does) is cancelled inside
  `Gateway._complete` (`llm/gateway.py`); `_asked` settles its row only on a `CallError`, so the row `opened` started
  keeps no output, no error and no cost, and the next item asks the same request again. The
  provider may have billed the first. P5's sandbox left 11 such rows (up to about $0.003). Settle such a row, through
  `_journalled`, as an unknown charge at its reservation, as a timeout is.
- **A failed tally undoes a failed job's close.** P4 tallies a run in its close unit (`jobs/context.py`, `_finish`),
  so a tally that fails once the job has failed rolls back `runs.finish`: the run keeps no finish time and no error,
  and the nightly retries its fire through `UnclosedError`. Close again without the tally in a fresh unit,
  and retally later.
- **A nightly's call can be released past its drain** (`Batcher._follow`, `llm/batches.py`), by up to one poll
  interval plus the status and results reads' budgets (`POLL_SECONDS`, `OPERATION_SECONDS`).
- **A replay can spend past its confirmed estimate.** A replay run by `serve` (`jobs/commands.py`) regrades papers
  whose text changed after its estimate was confirmed, without asking again (found in #190's review).
- **One lookup for a step's calls.** Each call's flight reads the journal once (`CallJournal.lookup`, stage S2 of
  [`plans/model-gate-one-owner.md`](plans/model-gate-one-owner.md)), by indexes and behind the bookkeeping bound, so
  a step of ~1,100 calls still costs ~1,100 short units. The query takes an array of keys; merging a whole step's
  lookups into one waits until that volume shows (the slow-unit warning, A4's pool telemetry).

### A4. Telemetry and the activity log

[Spec](specs/architecture/a4-telemetry.md) and [approved build plan](plans/a4-telemetry.md). Still to build or verify:

- Jobs links to model and HTTP evidence, targeted debug capture, and step-by-step CLI diagnosis.
  Record release-link waits and host requests alongside the first HTTP clients.
- Per-integration event history linked to delivery work, with Retry and Skip on the current blocker.
- Misses with frozen diagnoses, a current comparison and the owner's independent Resolved mark.
- Account for billed errors across retries, monthly spend and a job's runs. Verify A2's per-send accounting on
  OpenRouter's no-choices case. Estimate normal prices when comparable history is all batched.
- Separate maintained evaluation inputs and benchmarks from archived reports. Add the CI performance evaluation
  and verify the existing interrupted-record recovery in the evaluation harnesses.

### A5. Fetch, Compute and Files gates

Blueprint each; shape for Files.

- **Complete HTTP telemetry** as clients move behind Fetch, using [A4's recording rules](specs/architecture/a4-telemetry.md#what-gets-recorded).
- **A pass awaiting text the archive keeps failing for is asked again without end.** Full-text pass 841
  (2610.36449) waited for its text from 2026-11-24 while the archive answered HTTP 500, tried every `TEXT_WAIT`
  about 60,500 times. The 500 was an archive bug, an empty `\input{}` in the paper's LaTeX, fixed by #224; the
  pass got its text on 2026-12-16. The retry policy is unchanged: the Fetch gate's retries should back off on a
  failing source and say so, and a source failing for days should end the wait as a failure the owner sees.
- **Zotero's five GETs per unchanged item** go, with its client moving onto the Fetch gate (review, project 8),
  unless "Save to Zotero" (below) replaces the integration first.

### A6. The archive folded in

Shape, blueprint, drive, with a switch plan. Everything in
[`notes/archive-fold-and-search.md`](notes/archive-fold-and-search.md), Project 1, including:

- **old-style ids with uppercase letters** (`math.AG/0601001`) fail on PDF, text and source today;
- `docs/ARCHIVE-INTEGRATION.md` and `docs/ARCHIVE-STAGE2.md` removed;
- release CI checking what PR CI checks (review, project 8).

### A7. Search rebuilt

Its own project on top of A6: the labelled query set and goals first, then work until they are met
([`notes/archive-fold-and-search.md`](notes/archive-fold-and-search.md), Project 2;
[`notes/pg-search-spike.md`](notes/pg-search-spike.md)).

### After the fold

- **Work with more than one writer.** A2 is built for one `serve` ([`plans/a2-work-gate.md`](plans/a2-work-gate.md),
  D4). Before a second process serves work, close the races it leaves, found in A2's reviews:
  - a nightly being taken back by one gate loses its place to a job chunk another gate admits (`SKIP LOCKED`);
  - a replay or a re-run's text passes count from where the chunk began (`ModelRun.chunk_began`).
    Retrying a progress write after losing its commit acknowledgement can count the same papers twice.
    Even with one writer, a restart after a result commits but before the progress write can leave it
    out of the job's counts. Derive these counts from committed results, as A4 P3 does for Process.
  - a normal call's `record` (`store/calls.py`) tried again after its commit acknowledgement was lost stamps a new
    `responded_at`, and can move the provider's `replied_at` past another call's account error;
  - two commands following one evaluation's item at once (`litwatch work follow` beside the command, or twice)
    can each append a line after reading the same file, so it is written twice, and `work follow` of a ladders
    run does not take its directory's lock (`quality.ladders.locked`): one follower per output, and the lock,
    for each;
  - a submission whose commit acknowledgement is lost leaves its item committed and running while the command
    exits without its id: its output's `.item` names it, so a rerun finds it, but a command with no output
    (`nightly`, `fulltext`) has nothing to find it by but `work_items`;
  - overlapping `serve` processes can delete each other's live `workers` row (a registration supersedes every row);
  - a `serve` ends the delivery turns of every integration it does not deliver to (`store.work.UNSERVED`), another
    `serve`'s included, and an event wakes the cursors any `workers` row lists, a dead one's until it is replaced;
  - two `serve`s on cloned databases sharing one deep can reuse each other's release-link find on deep where a paper
    and an item id coincide (the find's key, `links:<item>:<paper>`).

- **N9, the release** ([milestones.md](specs/v1/milestones.md)): `v1.0.0`, install docs, repository clean-up
  and homelab specifics out of the repository. Keep A4's evaluation inputs, benchmarks and archived reports in
  the repository. The image still ships the labels for Run replay. After A6, which rewrites the install docs and
  `deploy/`.
- **Backfill** of the archive's older papers (milestones.md): a local decision-style model over several nights, then
  the stronger graders on what it surfaces. Needs A3's lanes and A6's catalog in Postgres.

## After the rework

### Live updates in the web app

Next once the rework is done, after A7 (the owner, 2026-12-09; first set for right after A3 on 2026-12-07); needs
shaping first. The web app shows what it last read: data that changes under it (the nightly, re-runs, Process jobs,
Deep reads, a taxonomy edit's settling) shows only once a page is read again, often after a reload. Each save keeps
its own list of reads to refresh, and a few pages poll for particular changes (the Digest while the nightly runs);
there is no general way for the app to learn what changed. Make the app update itself as data changes:

- **The backend says what changed.** Pipeline steps already write their events to the outbox in the same
  transaction as their data. Serve them to the web app as a stream (server-sent events). Shaping lists the writes
  each read depends on and adds an event where one is missing (a settle chunk, a failed digest).
- **The front decides how to show it.** One map from each kind of event to the reads it affects, replacing the
  per-save lists, the polling and P5's stopgap (`taxonomyWritten`, `useResortWatch`). It keeps unsaved drafts, the
  in-visit "settled" marks in Needs you, a save's own follow-up read, and the visible paper in place when rows
  move.
- **Found in A3 P5's review**, deferred here: the Taxonomy page reads the re-sorting status under its own key, so
  the shell's watch misses a re-sort seen there after a reload; an import while the tree's first read is in flight
  leaves the old tree on screen; Needs you keeps a retired topic's split, whose label then answers 404; an import
  that retires the only class the queue names leaves a failing re-sort shown nowhere; the scroll anchor is lost
  when a shelf empties for a moment; and refreshing every read at once would drop a Calibrate save's follow-up
  read and Needs you's in-visit marks.

### Execution Inspector

Give this a separate design and architecture pass. A4 records enough operational history to
diagnose failures. The inspector should also answer "Why did this paper count as central that
night?" and "Why was it picked for the digest?" even after a revision, a new rubric or a regrade.

The owner's two sketches from 2026-12-15, redrawn with illustrative data, start with the paper
page. The wide blue area holds the result at the time. The narrow red area holds its timeline.

```text
Paper title · revision 1 · Grade · December 15
┌─ Historical result ────────────────────┬─ Execution ──────────────┐
│ Topic and rubric in force             │ 02:31  Attempt 1         │
│ Individual judgments and disagreement │ 02:32  Timeout ›         │
│ Final verdict and reasons             │ 02:35  Attempt 2         │
│ Why the digest picked it ›            │ 02:36  Verdict saved     │
│ Open current paper ›                  │ Model · usage · spend ›  │
└───────────────────────────────────────┴──────────────────────────┘
```

The second sketch adds navigation on the left. Explore replacing the Settings rail while
inspecting work. Let the owner enter from either a run or a paper.

```text
Nightly · December 25       Selected result          Execution
└─ Intake                   Paper as fetched         Timing and cost
   └─ Attempt 1             Source and revision      Events and errors
      ├─ Paper 13 ›
      └─ More papers…
```

Open one level at a time and page large sets, including successful papers. Keep failures and
subsequent attempts in order. Design how to link a paper across attempts, preserve decisions
and compare them over time. Set storage, privacy and expiry rules before capturing more.
Mark missing evidence explicitly. Earlier runs may never have enough to reconstruct a result.

### Privacy and security audit

Review the completed architecture against the
[deployment envelope](agents/envelope.md). Trace realistic exposures through storage, external services,
logs, research readers and exports. Include two accepted limitations from [#221](https://github.com/Andrey170170/litwatch/pull/221).
A wrapper can repeat a credential without its label after a private cause, exposing the value in
either log format. Carry the privacy decision through explicit causes and implicit contexts.
Plain-text redaction can also discard the timestamp, severity and provider label. Format trusted
log metadata separately. Both cases were reproduced with synthetic inputs.

## Outside the rework

Built between milestones, on whatever structure exists then.

- **Correcting a classified paper:** Calibrate's "Classes right?" and adding or removing a paper's class membership
  (feedback.md). Owner memberships are stored already, but classify-by-hand only accepts papers awaiting
  classification. Placeholder: `web/src/routes/settings/calibrate.tsx`. The paper page's class and text correction
  forms get Needs you's safeguards with it (review, project 8). Moved out of A3 (A3's spec, Q1): product work right
  after A3.
- **Ratings on the generated text:** ✓/✗ on a Gist and a Brief, from Calibrate and from the paper's ladder, stored
  against the exact text rated (feedback.md, data.md's `text_ratings`). No table, endpoint or control yet;
  the control needs a UI decision. Moved here from A1 (2026-11-17), beside Calibrate's corrections, then out of A3
  with them (A3's spec, Q1).

- **The re-run offer's keyword scan is slow, and polled.** An offer for a topic with keywords (a topic's, or a
  followed class's) counts its keyword scope by running each keyword's regex over 90 days of titles and abstracts in
  Python (`store/quality.py` `_keyword_hits`): about 3.6 s of a ~4 s offer on a production copy, and the editor
  reads the offer again every 2 s while papers re-sort. Keep the scope's count and estimate, which DESIGN.md shows
  before anything is ticked, but have the poll read only the `resorting` flag until it clears, and work the scan
  out once after (A3 P5's V6, 2026-12-07; `main`'s since the offer was built).
- **A small ceiling stops a re-run early.** A call reserves its route's bound against what is left of the job's
  ceiling before it is sent (a route with no bound is not sent). On 2026-12-07 a judge attempt on the Opus route
  reserved about $0.35, varying with the request, so under $0.50 one judging fits at a time and under about $0.35
  none, and a class re-run stopped at its ceiling having spent $0.15 of $0.50 (A3 P5's V6). Calls a stop cuts off
  with an unknown charge keep counting at what they reserved. Tighten the bounds (from recent spend per route, say)
  while keeping the ceiling a hard limit.

- **Edges A3 accepted**, each rare, with its clean fix (the owner, 2026-12-06 and 2026-12-07):
  - **Weekly recap anchored on the daily's date.** A paper first shown two or more weeks late, in a week whose
    weekly was skipped or failed, can miss every weekly. Choose a weekly's recap papers by the day of the daily that
    showed them (within 21 days of its Sunday) rather than by announcement, so a skipped or failed weekly loses no
    late paper (P3's review).
  - **A queued paper's other change takes the edit's attribution.** A change to a paper a taxonomy edit left in the
    settle queue (the owner's word, a re-run's verdict, intake, Process) settles the edit's transition with its own,
    under its own cause and job, so a Focus Brief the edit wanted can be a re-run's background pass. The papers end
    settled as they would have. Settle a paper's queued row first, under the taxonomy's cause, at the start of every
    change that reaches it (P4's review).
  - **A class re-run's kept papers once the night judged them.** A paper a class re-run kept for after the night
    counts as judging left until its next chunk takes it, so a retirement or taxonomy edit in between fails the job
    as stale and its queued passes run as ordinary work, outside its ceiling and its job. Keep each kept paper's
    obligations under the pin, and the move to the text passes, in the database (P5's review).

- **Which roles move to OpenAI:** an evaluation, now that A2's OpenAI adapter is in, of which roles to run on the
  owner's OpenAI credit (A2's spec, "Not in A2").
- **Automated model quality regression checks.** Compare pipeline versions on the same maintained evaluation
  inputs, reporting quality, cost and latency by role. Decide how much variation between runs is acceptable,
  when to run paid inference and what should block a change. A4 keeps the harnesses reproducible and checks
  application performance. *Needs shaping.*

- **`litwatch ping` fails on a decisions role.** `_ping` (`src/litwatch/jobs/commands.py`) asks every role through
  `ask`, OpenRouter's chat-completions endpoint, so `litwatch ping classify` fails: OpenRouter rejects the
  classifier's decisions model (`typesafe/jev-1.13`) there. Classification itself goes through `decide`
  (`OpenRouterProvider.decide`, `DECISIONS_URL`), so only the check is wrong. Found on P5's sandbox (2026-11-27);
  `main`'s `ping` built the same request before. Ping a role with `decisions` set through `decide`.

- **Deep reads back on**, once models write well enough without the agent's heavy tooling. The Deep read
  ([`specs/deep-read.md`](specs/deep-read.md)) is built (P1 to P6) and off since 2026-11-15: the owner's read of P6
  found it still not well written. Needs shaping first: what to try (a newer model, a lighter setup) and how to
  judge it before switching on. To switch on: build the deep image from litwatch's commit, then enable the `deep`
  service and `[integrations.deep]`; settling queues automatic reads only while that is configured.
  Since A2, the deep service also runs the release-link finder, and automatic reads have a switch of their own
  (`[integrations.deep] automatic`, `false` in production; A2's spec, "Release links"), which switching on sets too. Then: a Deep quality harness (`litwatch eval deep`, a judge from another lab), and the
  prose rules shared between `writing.py` and the deep prompt instead of copied.

- **Deep's small follow-ups from A2's T1** (V8's real read, and CodeRabbit on #185); each predates A2:
  - **A Deep read's effort is not recorded.** A job's `model` is `openai/<model>` (`processPaper`,
    `deep/src/agent.ts`); the effort lives only in the service's configuration (`DEEP_EFFORT`), which `/healthz`
    reports for the running service (`model@effort`, `deep/src/main.ts`). So a past read's effort cannot be recovered
    from what litwatch stores. Put the effort in the job's `model` string or a field of its own, and have
    `litwatch deep trace` print it.
  - **`refs()` drops each entry's bibkey.** It splits the bibliography on `\bibitem{key}` and discards the key
    (`deep/src/prelude.js`), so a writer filtering `refs()` by citation key gets nothing: in V8's read it spent three
    cells regexing `\bibitem` out of `paper` instead. Return each entry with its key. Unchanged since 17fea26e; T1
    only moved where the bibliography is found.
  - **An error with an empty message ends a job `done`.** `processPaper`'s catch keeps `e.message` as the failure,
    and an empty string passes the `failure ?? …` that would name one, so the outcome has no result and an empty
    error; `JobQueue.run` (`deep/src/jobs.ts`) sets `status` by the error's truthiness, so the job reads `done`.
    litwatch counts a `done` job with no result as a failed attempt, never a stored read, so only deep's own record
    is wrong. Test the error against `undefined`, or give an empty message a name.
  - **`NOTHING_RAN` lists the contract's usage fields by hand.** `src/litwatch/fulltext/deep.py` writes a submission
    deep rejected with zero usage, naming the eight fields of deep's `Stats` (`deep/src/contracts.ts`, generated as
    `core/contracts/deep.py`). A field added to the contract would be missing from it. Derive it from the generated
    `Stats` (its `model_fields`), or build it as a `Stats` of zeros.

- **Release links in the digests and the Notion export,** once A2's finder has run long enough to show how often
  links are found (A2's spec, "Not in A2"). The Notion export's contract changes with it, so the PI's view is
  checked first.

- **The release-link finder's judgement,** once the finder has run long enough to show where it goes wrong. A2
  handles the finder's data; how well it judges a link is this. From P6's round-3 review:
  - a candidate it could not confirm is dropped, so the answer turns into "none found" and replaces stored links;
  - a GitHub repository with a README and `assets/` counts as code: PMS-SR (2611.03390), a README and a folder of
    PNG figures, is stored as public; so does a root listing with any other folder beside the filler (`docs/`);
  - a GitHub repository's releases are read from their first page only (100);
  - on other hosts, the evidence for a state, and a redirect's final URL standing for the link;
  - provenance: a URL the paper never gave, accepted on a host's 404 or on an unrelated repository;
  - a GitHub API check that says nothing (a 403) falls back to the model's state, and a license the API did not
    give is kept;
  - the newest observation of a resource should win over an older one in the same find;
  - deep caps an answer at 12 links: LoopTitan's (2611.34821) 18 weight repositories became 12. The finder's note
    naming the rest stays in deep's job, and nothing in litwatch shows that more exist;
  - Hugging Face datasets are stored as kind "code" (AliceAI, 2611.34529): the contract has only code and weights.
  - a find that failed on a passing provider error (OpenAI 503 `subscription_sharing_user_unavailable`, three on
    2026-11-30) is not asked again until the next trigger (a new version, the owner's action); two of that night's
    were found later only because the nightly analysed their papers again. A transient failure could be asked
    again once, later.

  *Needs shaping.*

- **Frontend polish and speed** (review, project 2): elements jumping when a topic tab or paper loads the first
  time; windowed rendering with scroll restoration and paper order kept; lean shelf pages; mutations with their own
  effects; integration Retry's stacked refreshes; Settings split out of the main chunk.
- **Needs you keeps splits until they are labelled.** Splits are listed only from last night's run
  (`store/quality.py`, `splits_window`), so about 30 a night leave the list unlabelled after one day, their more
  inclusive Fit standing. Agreed direction (2026-10-23): splits out of the count, waiting until labelled, and asked
  on the paper's page and in Calibrate. *Needs shaping.*
- **Save to Zotero and bring Paperflow's manual intake into Litwatch.** When the owner shares a paper, look for
  an existing copy, offer to process it, then let the owner decide whether to save it. Keep reporting a miss
  explicit. A shared paper graded low everywhere can still suggest a likely miss. Explore filing saved papers
  with full metadata, notes and tags in the owner's own Zotero collections in place of syncing grades to collections.
  Consider the owner's existing personal Notion Papers database as a reading queue for saved papers, separate
  from the PI's Notion export. Preserve existing pages, reading status and personal notes, and avoid duplicates
  with the Zotero → Notion workflow. *Needs shaping* (non-arXiv PDFs, WebDAV, Zotero Inbox intake, destination
  choices and how to hand over existing Paperflow and n8n mappings).
- **Removing 0.14 and the first v1 deployment** (their stacks and containers; the dumps in `~/backups/` stay). Needs
  the owner's go-ahead.
- **A Calibrate session whose drawn topic left Focus:** answering it is a 422 now. *Needs a decision* on what an
  answer there means.
- **The Deep read's writer corrects a PDF's parts.** A PDF's bibliography and appendix are found from its headings
  (`pdfParts`), which odd naming or layout defeats: a contents list whose entries sit at the paper's own heading level
  still starts the cuts, losing the main text from the first message (P5, #164). A missed cut costs only tokens and
  makes the length check lax, since the rest stays readable in the session. Idea (2026-11-10): the writer may move a
  part's border when the parsing is wrong, and the length check stays measured on code's cuts, or on the reviewer's,
  so the writer does not set its own bar. Wait for a PDF-only read whose parts came out wrong. *Needs shaping.*
- **A cleared publication record reaches the exports.** Clearing a paper's record emits no event, so Notion's Venue
  and Zotero's "Published" line keep the old record until the paper's next event or Notion's reconcile. A write that
  lands while an export reads the paper is missed the same way (A1 P5's review). An event on clearing closes both.
- **The Python suite's time in CI.** CI's pytest step ran 1,051 tests in 14 min before A2 (17fea26e) and 1,460 in
  21 min 43 s at e2a6cd56, against the test job's 30-minute limit (raised from 15 in A2's T2, when a run went past
  it). Runners differ by about twice in speed (1,092 tests took 7 min 19 s at P1's merge), but some files slowed far
  more than that (`test_calibrate.py`'s 17 tests: 22 s before A2, 86 s at e2a6cd56), so look at the cost every test
  shares (schema setup, the gates' start and stop) before single tests (`pytest --durations`).
- **A0's small fixes left three follow-ups:**
  - `mcp_types`, `starlette` and `pymupdf` are imported but not declared; they arrive through other packages;
  - two more tests in `tests/test_batches.py` share the race #154 fixed (the batched night, the digest batch count):
    each call's journal rows can outlast the batcher's quiet, so the calls split into two batches;
  - `web/src/deepread/DeepRead.test.tsx`, "shows a table cell's note on hover…", fails now and then under the full
    suite and passes alone.

Smaller deferred follow-ups, each owned by its note: [`notes/deep-session-end.md`](notes/deep-session-end.md),
[`notes/updated-papers-follow-ups.md`](notes/updated-papers-follow-ups.md).
