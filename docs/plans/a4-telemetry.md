# A4. Telemetry and the activity log

Approved by the owner on 2026-12-14, based on `main` at `210235a1`. This is the build plan for
[A4](../specs/architecture/a4-telemetry.md) of the [architecture](../specs/architecture.md).
The [backlog](../backlog.md) tracks work until it ships. If the plan and spec disagree, correct the plan.
Approval covers the plan alone. Implementation, paid checks and deployment belong to a separate drive.

## Goal and approach

On [November 30](../notes/v9-pool-exhaustion-2026-11-30.md), the nightly waited for database connections,
tried again 292 times and finally ran past the batch deadline. The owner should see the stall while there
is still time to investigate. After recovery they should be able to explain the delay and spend without
rerunning the night.

Establish a baseline and close disclosure paths first. Make the stall visible through the Work and Database
gates, then through Jobs. Add model and HTTP evidence, targeted debug and individual steps on that foundation.
Complete the two histories in Settings and make the performance checks repeatable in CI.

## E. Envelope

The [repo envelope](../agents/envelope.md) applies without narrowing.

- One owner on desktop and phone. Research agents use their MCP token. The PI reads only the Notion export.
  Private network or SSH tunnel, existing token boundaries. Only the owner can inspect diagnostics.
- One host under Compose with one `litwatch serve`, Postgres and Deep. CLI commands submit work to the
  service. The archive stays separate until A6.
- One nightly of 400–2,500 papers, a few owner jobs per day and several simultaneous page loads.
  The archive holds about 3.2 million records.
- Survive restarts, lost connections, provider and archive outages, rate limits and rollback with the service
  stopped. Preserve work and accounting. Make any missing diagnostic evidence apparent.
- Public access, more users, multiple serving writers, racing CLI submissions and lost commit acknowledgements
  remain outside scope. Keep admission and holds in Postgres.

## M. Existing records and responsibilities

- **Keep work items, runs and jobs separate.** A job can be offered before any item exists. Several items
  can share a run. Extend `work_items` with progress, wait reason, consecutive operational failures and
  recovery. Key each attempt by item and claim number. The lifetime claim count includes healthy turns.
  Keep the [A3](a3-lanes.md) rules for leases, parent liveness, holds and admission.
- **Postgres stays the only store.** Join items, waits and model calls by ID. Keep expiring events and
  sanitized bodies in separate tables. Prometheus covers live metrics but cannot commit an outcome with
  a cursor. Use the existing Work gate, monitoring endpoints and JSON logs.
- **One incident policy** drives Jobs, its red sidebar count and `/status`. Vergil sees operational
  degradation. Decisions awaiting the owner count in Jobs. Paper failures belong in Needs you. A late
  success clears the live warning and leaves a Recovered mark. Detection never intervenes in execution.
- **Historical statistics** use hourly UTC counts, sums and fixed latency buckets. Keep separate series by
  stable operation, route template, role, provider, model and host as applicable. Preserve the denominators
  for failure, retry, refusal, validation and fallback rates, unknown charges, queue depth and loss counts.
  Keep IDs and free text out of metric labels. Derive spend from the call journal, including late corrections.
  Expose time ranges and grouping through the CLI and database.
- **Read-only inspection** under `litwatch work` covers history, statistics and explicit capture reads by ID.
  Default to summaries. Include slow and failed API requests here. Only work a request submits appears in Jobs.
  Manage targeted debug through the CLI, including listing and clearing scopes. Keep global configuration.
- **HTTP coverage** starts with release-link waits and host checks, archive reads including binary responses,
  and DBLP retries. Observe the existing transfer once. A5 moves the recorder into Fetch.

## F. What commits together

```text
Work transition, delivery result or charge → existing write unit → durable facts
Gate timing or diagnostic detail           → bounded buffer      → short batch write
```

Write progress, retry streaks and outcomes with the state they explain. Carry the originating work item,
request or named system activity as a pure record through the existing context. Pass IDs into shared
bookkeeping explicitly. The gate still uses its own attribution and never inherits a caller's lease for
bookkeeping. Keep SQL in `store` and inject a nonblocking recorder into the gates. Diagnostic events stay
out of the integration outbox.

One writer owned by the service lifespan flushes every second, at 256 entries or at 1 MiB, whichever comes
first. Write a larger capture alone. Bound the queue at 8,192 entries or 32 MiB, whichever comes first.
Use at most one connection from the existing workers' share at a time, under the Database gate's
bounded admission. Leave the Work gate and request reserves alone. Exclude recorder writes from recording. Bound retries,
deduplicate flushes by ID and commit diagnostic counters with their batch. Refresh summaries from durable
facts. No dropped diagnostic can undo work or alter a charge.

Under pressure shed debug detail first. Count drops, warn outside the failing writer and mark missing
captures. Flag gaps after unclean shutdown even when the exact loss count is unknown. Cap the final drain at
two seconds. Work gate upkeep schedules a deduplicated hourly expiry item. Delete indexed chunks in short
transactions and suppress self-recording.

| Evidence | Lifetime |
|---|---|
| Work summaries, outcomes including per-integration results, costs and aggregates | Indefinitely |
| Gate events, detailed attempts including deliveries, failed requests and replies | 30 days, even under debug |
| Additional debug captures | 7 days |

Mark expired detail distinctly from evidence never collected. Leave records needed for execution, recovery,
accounting, validated answer reuse and evaluation intact. D1 governs temporary staging.

## Decisions

### D1. Stage pending batch requests

A batch may answer hours after a restart. A key cannot reconstruct a prompt, and the paper may have changed.
Stage the exact sanitized inputs durably by call ID before provider submission, outside the recorder buffer.
If staging fails, mark a capture gap and let the work proceed. Tie staged inputs to the journal's per-send
identity through submission, adoption and settlement. Separate batch settlement from the waiting caller's
validation. Drop ordinary successes upon validation, retain
failures and debug successes for their respective windows and expire unresolved staging at the end of the
existing batch recovery window (`store.calls.RESULTS_KEPT`, currently 28 days). Keep inputs for short
synchronous calls in memory until the outcome is known.

### D2. Renewable 24-hour paper debug

A day usually covers the next night and its follow-up. Extend it for delayed text or stop it early. Match
the normalized arXiv ID at the call site, including work in another task. Expiry stops new capture.
Captured material keeps its own lifetime.

The next-nightly switch binds exactly once to the next **scheduled nightly that actually starts**.
Skipped fires and manual runs leave it armed. Follow the bound run across restarts, including its steps
and attributable pass attempts. Freeze a CLI invocation's choice at submission and carry it across
resubmissions. Scope each batch line individually so other papers sharing the batch do not inherit debug.
Targeted controls need no service restart.

### D3. Up to 256 KiB per textual HTTP body

In debug keep complete sanitized textual requests and responses through 256 KiB each. This covers ordinary
API replies and many paper sources while bounding global capture. For larger text and binary transfers keep
type, size and hash where obtainable. At normal level keep host, operation, duration, status or transport
failure, retries and a sanitized response excerpt up to 4 KiB on failure. Never download again to fill a gap.

HTTP limits do not truncate the model evidence. Keep the full sanitized model request and any raw reply
on failure, including validation failures and attempts followed by success. Debug adds successful model
captures and finer execution and database timings. Mark omitted, incomplete and expired evidence.

### D4. Group background work by local calendar day

Use submission date in the schedule's time zone and kind, splitting delivery work by integration too. This
gives a stable day to browse without fragmenting long nights by hour. Owner jobs and nightlies have individual
identities. Group chunks under their job. Use stable group IDs and cursor paging.

Expand groups of up to five items in place. Larger groups and every nightly open on linkable pages. Groups
with failures open on Failed with All one tap away. Successful groups open on All. Preserve the list filter
and position when returning.

Link the nightly's Text passes step to the actual pass IDs observed at dispatch and during digest waits,
including work submitted elsewhere and across dates. Preserve those associations when the underlying queue
changes. Use the digest wait selection itself, which today returns a count in `store.digests.waiting_passes`.
In P3, show the digest wait and cutoff in item history alongside those pass links. P2 records the
parent turn and the next check while the nightly retains the cutoff in its scope.
Keep full-text work in its own group. Distinguish dispatch, waiting and execution. Count each send only at its
source. Runs and cost keeps the broader spend outside jobs, with the split.

### D5. Explain eligibility and preview the judgment

A completed grade is often the one the owner wants to investigate. A dry step explains why ordinary execution
would skip the paper and offers explicit CLI inspection of the current question and result (R3). Say whether
apply would write and whether a model was called. Reuse production-eligible answers by default. A cache
miss can cost money.

Each invocation reads persisted inputs. To feed classification into grading, apply classification first.
`--apply` uses current inputs and ordinary eligibility, locks and write rules. It can cost another call and
produce a different answer. In either mode `--fresh` bypasses saved answers, shared flights and prior
batch results, stops and adoption. Leave existing sends alone. Neither flag forces a verdict overwrite.

### D6. Standard warnings

Warn early enough to investigate before morning. Use elapsed time on the condition itself.

| Observed condition | Warn at |
|---|---|
| One database request continuously waiting for a connection | 5 seconds |
| Unexplained queue delay while eligible | 5 minutes |
| Running without progress or a justified wait | 15 minutes |
| Repeated unsuccessful archive checks | 30 minutes |
| Consecutive operational failures of the same item | Immediately on the third failed attempt |

Exclude future schedules, ordinary backoff, valid holds, healthy polls and declared waits within their
deadlines. Allow a declared drain before warning about a deadline overrun. An expected wait cannot mask
repeated operational failures. A heartbeat or fresh claim alone proves no progress. The separate five-second
warning for a slow database unit still starts after checkout.

## Risks and controls

### R1. The monitor queues behind the outage

Time the Model journal bound, pool share and checkout separately, plus lock acquisition and total unit time.
Sample live waiters every second. A queue before pool checkout can be invisible to pool statistics.
Give the monitoring database read a short deadline within Vergil's ten-second window, allowing for probes.
If the database cannot answer, report local pressure and unavailable facts without claiming health.

### R2. A restart or ordinary wait looks like failure

Record reasons at claim, give-back, take-back and completion under the existing claim checks. Persist observed
retryable failures, including pool timeouts, with the give-back when the database is reachable. Preserve
the streak across leases and restarts. After a hard loss mark an abandoned claim interrupted and leave its
cause unknown. Distinguish parent turns and child waits, holds, lane capacity, retry times and provider
deadlines. Surface persistent archive errors even when a worker returns `Later`. Record the progress or
resolution that clears the alarm. A single background failure that blocks nothing stays in history.

### R3. Content leaks through another field

Build safe records before any sink. Allow approved provider fields and route names. Remove credentials,
authentication headers, signed URLs and account metadata even in free text. Withhold material that cannot
be sanitized safely. Cover exception causes, OpenRouter's stored errors and raw refusal replies, CLI result
rows and projections of older records. Keep status, metrics, logs and exports safe.

Only an explicit local owner CLI read retrieves diagnostic bodies. The activity API returns safe fields only.
Never return raw scope, payloads, work results or lease tokens through it. Keep diagnostic access out of
research MCP, Deep's read token and integrations.

Keep preview questions and replies for inspection in expiring captures only (7 days for success, 30 for
failure). Put only safe summaries and capture IDs in `work_results.body` and `work_items.result` so
`work follow` cannot replay the bodies.

For the rest of A4, fix realistic credential exposures, external disclosures, data corruption and
billing errors in the stage that finds them. Record narrow redaction edge cases for the
[post-rework security review](../backlog.md#privacy-and-security-audit). The owner accepted the two logging
limitations recorded there when P1 shipped.

### R4. A preview changes production

Use the same Model gate and provider limits. Select production-eligible answers and refusals independently
of journal writes and provider observations. Setting `observes=False` alone admits evaluation history.
Exclude evaluation and preview records from those reads. Isolate preview writes like evaluations and disable
provider observations. Keep preview sends out of production flights, batch adoption, refusal history, price
estimates, health and all later production choices. Account for real sends exactly once, including preview spend.

Separate deciding from saving in the step services. Use `archive.text.stored_text` to read available text
and report missing inputs. Dry runs leave domain records, verdicts, downstream work and the integration
outbox untouched. A transaction rollback cannot undo an archive request or an external write.

### R5. Current state rewrites history

- **Deliveries.** Record per-integration outcomes in the unit advancing or updating the cursor, including
  partial advances on failure or conflict. Store ignored stretches compactly with their actual settled event
  identities and delivery item. Derive waiting from settled events beyond the cursor. Retry and Skip must
  identify the expected blocker and recheck it under the cursor lock. An interrupted external delivery
  has unknown effect until confirmed. Keep counts and final outcomes after detailed attempts expire.
  Start history where evidence begins, preserving existing blockers. Never infer past delivery from a cursor alone.
- **Misses.** Under the taxonomy and paper locks, snapshot the report's revision, relevant rules and thresholds,
  owner's assessment and existing stage evidence before adding the owner's override. Fill pending cells once
  in the matching classification or grading write. For both pending cells and current comparisons, check
  the actual question inputs, including revision, rules and the class name shown to the grader. A rename
  can leave the topic version unchanged. Leave incompatible cells unfilled and mark stale or unverifiable
  evidence unavailable. Compare against current evidence independent of the owner's word and membership
  from reporting. Store the owner's resolution independently.

### R6. Rollback resumes the wrong work

Prefer additive migrations and tolerant readers. Keep a sanitized rollback image available before expanding
capture. Stop `serve` first. Before starting the previous image, drain or explicitly retire unsupported
commands and record any interrupted output. Preserve evaluation isolation, claims, costs and cursor positions.
Never undo redaction. Mark gaps during older writers' operation and check their writes on upgrade. Each stage
changing durable state documents the handover and rehearses rollback and re-upgrade with unfinished work.

## P. Stages

One PR per stage, in order. Pass CI and the listed evidence, then merge and deploy each runtime change
before the next stage starts. Apply each verification claim to the behavior introduced so far. Repeat it as later stages
extend that behavior. The [verification method](../agents/verification.md) applies throughout, including
the hot-path, API, migration and integration checks wherever triggered.

| Stage | Build | Evidence before proceeding |
|---|---|---|
| **P1** | **Baseline and privacy.** Build the V9 generator and benchmark runner. Measure the pre-A4 app, freeze initial budgets and retain the V10 baseline. Close the disclosure paths in R3 with safe error and capture records. Redact account metadata from historical errors and raw refusals, including `inference_calls.reply`. | V1, V2 on current paths, V9 baseline. Establish a safe rollback image before expanding capture. |
| **P2** | **Work, Database and API requests.** Durable progress, attempts and wait causes, bounded recorder, expiry, hourly summaries and shared health rules. Record statistics by route and expose slow and failed requests through the CLI. Publish logs, metrics and `/status`. | V1, V3 through the monitor, V4, V10 comparison. Check CLI history and route counts with fast, slow and failed requests. Show pressure before timeout and the alarm across restart. |
| **P3** | **Jobs.** Paginated activity and item endpoints, attention count and actions. Add Jobs to Settings → System beside Runs and cost. Redirect `/settings/runs/jobs`. Show All work, My jobs, Nights and Background, six steps and linked passes. | V3 through Jobs, V5. Follow a stalled night to recovery without raw content. |
| **P4** | **Model evidence.** Capture failures for normal, batched and decision calls. Give `litwatch ping` a fresh, journalled diagnostic run. Link each send, recovered batch line, retry, shared result and fallback. Verify billed errors and implement batch-only estimates. | V1, V2, V3 recovery and cost, V4, V6, V10 comparison. Explain the missed batch deadline and reconcile costs through retries, restarts and resumed jobs. |
| **P5** | **Targeted debug and HTTP.** Add scope controls, successful captures, release-link waits and host checks, archive and DBLP evidence, CLI inspection and references from Jobs. Apply retention across capture paths. | V2, V4, V6, V10 comparison. Show separate scopes within a batch and unchanged fetch behavior. |
| **P6** | **Individual paper steps.** Submit classify, analyse and grade through `serve`. Factor out previews and reuse ordinary writes, locks and due checks for apply. | V4, V6, V7. Demonstrate isolation on a selected paper before broadening scope. |
| **P7** | **Other steps.** Intake by harvest window, Text passes by queue and digests by complete period. Preview acquisition needs, reconciliation and digest output. Apply with the corresponding holds and eligibility checks. | V7. Reject paper selections here. No partial publication or download from preview. |
| **P8** | **Delivery history.** Link All events and Jobs both ways. Keep All, Failed, Waiting and Skipped filters. Retry and Skip only for the current blocker, setup retry alone. | V1, V5, V8 deliveries. Inspect the external test target and the cursor. |
| **P9** | **Misses.** Freeze the diagnosis, show the independent current comparison and add Resolved. Preserve the owner's word and Save behavior. | V1, V5, V8 misses. Show edits and regrading leave the original intact. |
| **P10** | **Evaluation and closeout.** Separate maintained inputs, archived reports and new untracked outputs. Wire the performance suite into CI, reconcile docs and close backlog items only with evidence. | V9 and V10 comparisons before merge. One read-only weekday production check after the final deployment completes A4. |

### Across the stages

- **Jobs** follows the [Settings design](../specs/v1/DESIGN.md) and the [A4 spec](../specs/architecture/a4-telemetry.md#jobs).
  Keep deferred offers, progress, ceilings and existing actions. Show blockers, suspected stalls, repeated
  failures and pending decisions first, then recent activity. Keep polling visible active work every ten
  seconds. Recheck eligibility in the owning service before Retry, Cancel or Run now. Show omitted steps,
  withheld digests and waits distinctly. Keep inspection available even without an action.
  In P3, reconcile Process job counts across interrupted chunks. A classification or analysis can
  commit before the chunk reports totals. Check that a restart counts it once even when the
  resumed chunk skips that paper's completed steps.
- **Model evidence** records role, provider, model, paper when applicable, timing, tokens, charge and the
  reason a call missed batching. Follow a reused answer to its original send. An unknown charge remains
  unknown. Count `ping` charges in actual spend and exclude them from role-cost estimates. If a role has
  only comparable batch history, convert its mean to normal prices with the applicable provider discount.
  Keep the estimate distinct from a hard ceiling. In P4, separate request and reply content from transport
  metadata before redaction. Test that paper prose about tokens survives alongside a removed credential.
  P1's fallback for a truncated error string can discard the rest of a prompt.
  In P4, surface persistent failures to read a batch's status separately from a healthy batch wait.
  A failed poll alone leaves the batch running and the Work attempt open. Keep the provider deadline
  and drain intact and test recovery after polling resumes.
- **Evaluation files** retain usable default inputs and the labels shipped for Run replay. Keep historical
  runs separately readable. Point each run and report pair at the same untracked output location, including
  ladders. A fresh run must never inherit archived progress or spending.

## V. Verification and budgets

Run the repo checks for each touched package. Show backend behavior with failing-then-passing tests using
real disposable Postgres, one suite per cluster and a clean environment. Follow the [host guide](../agents/dev-host.md)
and [verification method](../agents/verification.md). Use strict gates in sandboxes and fake providers for
fault injection. Inject failures only in a sandbox.

### V1. Data survives upgrades

Migrate a fresh schema and a copy made at the base schema. Reconcile counts, costs, labels, saves, cards and
cursor positions. Rehearse R6 with unfinished work. For each new or changed hot query, record
`EXPLAIN (ANALYZE)` on the migrated production copy and add an index-naming planning test with sequential
scans off.

### V2. Capture stays private

Seed synthetic secrets in nested errors, 403 replies, URLs and old rows. Inspect storage, CLI, API, exception
logs, metrics, `/status`, MCP, Deep and exports. Exercise mixed targeted and unrelated calls in one batch,
scope expiry and clearing, restart and the 7- and 30-day boundaries. Restart after batch submission before
the first buffer flush. Check staged inputs through recovery, validation, late failure and expiry. Verify
omissions are visible and expired preview bodies cannot be recovered from command results.

### V3. The November 30 incident is visible

Replay about 1,100 concurrent lookups in a sandbox. Delay connection acquisition, cause three operational
failures that give the same item back, and restart. See the queue before checkout times out, the warning
by the next read after failure three, and the same warning after restart. Show recovery, cost and the missed
batch deadline from normal evidence as those surfaces land. Check that healthy holds, scheduled fires
and batch polls stay quiet, and that repeated unsuccessful archive checks still surface.

In P2, interrupt analysis after some results commit and resume the same nightly. Reconcile progress
and the final run counts with the stored analyses and judgments. Check that no paid request repeats.
The P1 sandbox retained all 434 analyses after a restart, but the run counted only the 247 recorded
after restart. The earlier attempt's in-memory count was lost.

### V4. Telemetry cannot starve work

Block the recorder, fill the buffer, interrupt database access and shut down. Check drop warnings, gaps,
bounded drain and monitor response. Under sustained load verify lease renewals and intact accounting. For
each change to the pool, step width or Model call path, run a weekday batching nightly **without a paper
limit** on a fresh archive-built sandbox. Read its record and search the logs for timeouts. The migrated
copy in V1 tests table size, the fresh nightly tests width.

### V5. Navigation and actions

For every API change regenerate OpenAPI and the client types. Extend mounted tests and the stack smoke
routes. Walk the sandbox at 390 and 1440 px in both themes. Capture before and after evidence. Check
direct links, the old Jobs URL, filter and position on return, keyboard focus, partial failures, empty
states and action eligibility after a stale read.

### V6. Calls and charges reconcile

Exercise normal and batched calls, retries, fallback, reuse, adoption, unknown charges and a billed
OpenRouter completion with no choices. Run `ping` for a role with only batch history. Follow a billed
failure with a successful retry and verify separate send IDs and charges. The estimate must still use
the batch mean adjusted for the actual discount while spend rises by both charges. Compare journal, run,
job spend across runs, ceiling and monthly totals. Make one real call per changed provider. Exercise
changed HTTP clients with fakes and test targets, using a disposable archive for writes.

### V7. Preview is isolated

Use a fixed sandbox set. Compare domain rows, outbox, downloads, provider health and subsequent
production-style calls before and after each dry step. Seed an evaluation-only answer and refusal and
verify neither affects preview. Race identical preview and live calls. With a matching batch open, run
`--fresh` and `--fresh --apply` on eligible work. Verify a distinct send and charge record for each. Check reuse,
`work follow` after expiry and apply after changing inputs. Verify eligibility, admission and publication
guards still hold.

### V8. History stays truthful

Race Retry and Skip against delivery. Crash after handling, change subscriptions and test late commits
against the outbox snapshot. Verify the cursor and evidence agree. Race a miss report against regrading,
revise the paper, change a rubric and resolve before and after recovery. Rename a class before the first
grade and verify it cannot fill the original pending cell. Rename it after grading and verify the old
grade is stale for comparison. Check stale, pending and missing evidence separately.

### V9. Regressions are measurable

In P1 generate a deterministic collection of 50,000 papers and 30 nights, including a 2,500-paper night.
Keep the generator, fixed responses and runner reproducible. Through P9 run the affected benchmarks and
check their budgets locally as stage evidence, including new Jobs routes in P3. P10 runs the suite in CI.
Before closing P10, measure All work, Background and Needs attention with several months
of work at weekday volume. The current list groups historical items before paging. Check
the plan and latency as the table grows and bound the scan if necessary, preserving the
order of recent activity and the complete membership of groups that cross day boundaries.
Use no production access or paid inference in CI. Measure cold and warm API median and p95 latency,
query counts, initial and per-route gzip bytes and render counts across Digest, Topics, Papers, paper detail,
Jobs, Settings and representative search. Include recorder runtime and storage measurements.

Freeze query and render budgets at reviewed per-flow counts and each bundle at baseline bytes plus 5%.
Set reviewed ceilings for new routes when introduced. Require a justified diff for any increase. Show a
deliberate breach of each deterministic budget fails CI. Report timing changes without blocking on them.
Start a new evaluation with empty output and verify resume past a torn UTF-8 record.

### V10. Cost of observing a night

At P2, P4, P5 and P10 compare five paired runs against the pre-A4 baseline preserved in P1.
Use the same host, fixed responses and generated 2,500-paper night from V9 for both sides of each pair.
Target at most **5% added median elapsed time** and **25 MiB of additional retained database and index
space per 1,000 papers** in normal mode on a healthy night. Report peak batch staging space and growth
from failures and debug separately. Investigate missed targets before shipping.

After the final deployment, reconcile a real weekday nightly read-only across Jobs, logs, the call journal
and Vergil. Check the steps, waits, outcomes and spend.

Real batching evidence typically costs $3–8 a night and can exceed that. The existing $5 per-change
allowance stands. Ask separately before uncapped paid checks or activity beyond authorized access.

## S. Scope

A4 covers Work and Database evidence, Jobs, Model and sampled HTTP recording, CLI diagnostics and step
execution, delivery and miss histories, accounting and performance checks. It adds no dashboard, scheduler
or historical event replay.

A5 completes HTTP coverage and owns retry policy. A6 folds in the archive. A7 owns search relevance.
General live updates follow the rework. Automated model quality regression checks remain
[separate work](../backlog.md).

## P1 handover

Use the [benchmark instructions](../../tests/performance/README.md) to reproduce the pre-A4
measurements. CI enforcement follows in P10.

Migration 0065 removes private detail from earlier errors, failed captures, command output,
intake reports and Deep diagnostics. It preserves the schema, unsettled work, charges,
validated evaluation outputs, card content and the refusal markers used
by recovery. Deep review failures keep the outcome and the draft it applies to. The underlying
exception is omitted from service notes and trace events. Model notes retain their prose.
Private links are removed from either kind of note. Redaction is permanent in the database.
Earlier backups are unchanged. Stop `serve` before switching images. Keep the verified P1
image as the rollback target for later stages.

For an emergency rollback across P1 itself, leave `serve` stopped. The older image can inspect
the schema offline with database access alone. Supply no provider credentials, integrations,
debug setting or working-directory `.env`. Starting its workers can resume unfinished nightlies
and recover batches even with scheduling off. Leave that work untouched until a sanitized
image is available. If an older writer ran, stop it, remove **only** version 65 from
`schema_migrations` and run `litwatch db migrate` with P1 to scrub intervening writes.
Before starting `serve`, check open work, charges, delivery cursors and access to diagnostics.

Migration 0065 cannot change files already exported by an older CLI, including during rollback.
`work follow` skips results already in a file. Check the JSONL outputs from `eval classify`,
`eval briefs` and `eval ladders`, including custom `--out` paths and packed `.jsonl.gz` copies.
Before restarting, isolate affected files from reporting and resume. Remove private detail from
their `error` and `detail` fields before reuse. Preserve `work_result` IDs, answers, charges and
the `.item` sidecars (or `item.json` for ladders) so recovery can recognize paid work.

## P2 handover

Stop `serve` before switching images. Leave migrations 0066 and 0067 installed for rollback to P1
and for re-upgrade. They add columns, tables, indexes and a trigger on Work transitions. The older
writer can resume unfinished work with the same keys, leases and saved charges. It can leave hourly
expiry pending until P2 resumes. Check open work, batches, costs and delivery cursors on each switch.

After a hard stop, P1 cannot take back a running P2 expiry item. With both images stopped,
wait for that lease to expire. Run the following on the service database before starting P1.
The final query must return no rows. Otherwise keep both images stopped until the lease
expires and repeat. P1 can recover its own supported classes normally.

```sql
UPDATE work_items SET state='pending', lease_token=NULL, lease_until=NULL,
    attempt_outcome='interrupted', wait_reason='lease_expired'
WHERE kind='telemetry' AND state='running' AND lease_until <= now();
SELECT id, lease_until FROM work_items WHERE kind='telemetry' AND state='running';
```

A P1 writer releasing a recorded P2 claim without classifying it leaves an interruption marked
`older_writer`. Use `work gaps` to see the time between recording sessions. An interval can
include a clean shutdown, a service outage or a period of P1 operation.

Use `litwatch work history ID` after re-upgrade. Claims by an older writer count as missing.
Expired details count separately. A P1 claim has no attempt record to date a lane release.
A queue warning immediately after re-upgrade can include time spent waiting for that lane.
A claim recovered after a hard stop is interrupted at the time
the service detected it. Its cause and the exact extent of any gap in buffered detail can be unknown.
For an interrupted P1 nightly, P2 can recover at least the judging successes proved by stored
judgments. P1 left insufficient evidence to restore every lost failure, harvest or digest count.
P2 commits these counts with the corresponding writes. The parent's final tally still includes
deferred counters from earlier steps exactly once.

## P3 handover

Stop `serve` before switching. Leave migrations 0068 and 0069 installed when switching back
to P2 and when upgrading again. The additional pass associations and indexes do not affect
admission. Check the open night, pass items, owner jobs, batches, charges and delivery cursors
before restarting. On re-upgrade, check the same IDs in Jobs and compare the retained attempts.

P2 can finish a night without recording the passes it checked. P3 shows only observed links.
A missing association cannot prove a pass did not run. A pass can have different work items
at dispatch and at the digest check. Keep both links and count that pass once. P2 also lacks the item-level
service error P3 retains for a failed pass, delivery or job chunk. Each claim keeps its
sanitized failure for 30 days. The item keeps its latest result and recovery summary.
A P2 worker cannot update this evidence. If it handled a retry during rollback, compare
the pass, job or cursor with Jobs. An older Done outcome only establishes that the
worker completed its turn.

The nightly Digests step and inline full-text commands can each produce many results.
Jobs shows the execution outcome alongside recorded errors. A failed publication followed
by a successful one counts both attempts, even if they concern the same digest. The step
can finish with errors in its history. Neither the counts nor a later successful turn
establish which individual failures remain open. Needs you still owns outstanding paper
and digest decisions. The [Execution Inspector](../backlog.md#execution-inspector) will
need its own design for browsing historical results.

P3 records Process counts in the transaction that writes each judgment. P2 can still lose
a partial chunk's counts on restart. A chunk that straddles the switch can have incomplete
counts for the results a P2 worker committed. Do not replay paid work to reconstruct them.
