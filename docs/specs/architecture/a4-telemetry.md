# A4. Telemetry and the activity log

Status (2026-12-14) — **[build plan approved](../../plans/a4-telemetry.md), implementation next.**
A4 of the [architecture](../architecture.md).
The [operating conditions](../../agents/envelope.md) stand. The [two sketch rounds](a4-telemetry/sketches/index.html)
show the alternatives we tried. The decisions below govern the build.

## What the owner should be able to tell

On [November 30](../../notes/v9-pool-exhaustion-2026-11-30.md), about 1,100 journal lookups queued for ten
connections. The slow-unit warning started timing only once a connection was in hand. Analyse timed out again
and again. The nightly eventually succeeded on attempt 293, after the batch deadline, at a cost of $12.47.

Before the digests are late, Jobs and Vergil should tell the owner which work has stopped making progress.
After it recovers, Jobs should still explain where the time went, what failed, how many times, how it ended
and what it cost. An ordinary failure should be diagnosable without rerunning the work with debug on.
Months later the owner should still be able to ask whether a provider has slowed down or a role refuses more
often. This takes both a record of individual work and statistics that outlive the details.

## Jobs

**Jobs has its own entry in Settings → System**, beside Runs and cost, on desktop and phone. The horizontal
switch in the sketches only stood in for navigation. Keep the [Settings design](../v1/DESIGN.md), including
both themes. Runs and cost keeps the schedule, provider budgets, projections, Deep subscription estimates,
table of nights, latest three jobs and All jobs link. Each night opens its work in Jobs.

- **Needs attention comes first.** Show blockers, repeated failures, suspected stalls and decisions waiting on the
  owner, including deferred re-run offers and jobs stopped at their ceiling. A red count beside Jobs calls out
  what needs attention. A single background failure that blocks nothing stays in history. A recovered problem
  leaves the top automatically and keeps a **Recovered** mark and its history. Needs you still owns paper-level
  decisions and failures. Link to the existing action when the same problem is visible in both places.
- **All work** follows, most recent first, with My jobs, Nights and Background filters. Include every kind of
  work the Work gate serves, including commands, settling, scheduled work, passes and deliveries. A job is what
  the owner asked for. Its offers, progress and actions survive even when it has no work item yet. Keep a job's
  chunks together and a nightly on one row with its six steps inside. Group repetitive background work by kind,
  showing failures and counts on the group. Every individual item is reachable.
- **Open small groups in place.** The nightly and long groups open on a page of their own, linkable, with a way
  back to the same list, filter and position. A group with failures opens on Failed with All one tap away.
  A successful group opens on All. In a nightly keep the sequence of steps visible around the problem, including
  waits, steps still to come, steps intentionally omitted and why digests were withheld when they were.
- **Full-text passes have their own group.** Link to the relevant work from the nightly's Text passes step.
  Dispatching passes, waiting for the ones the digests need and actually working them are different activities.
  A pass can predate the nightly or outlast its wait. On [December 8](../../plans/a3-lanes.md) the run cost
  $2.87 and full-text runs cost another $6.23. Show each where it was incurred. Runs and cost keeps its broader
  measure of the day's spend outside jobs, with the split visible. Never add the same charge twice.
- **Inspect any item.** Show what it serves, progress, queue and execution times, what it waits for, attempts,
  errors, outcome, spend and the relevant gate events. Distinguish unknown cost from zero. The owner can follow
  a problem to a specific call and use its identifier to inspect the captured content through the CLI.
  Keep raw content out of the web app.
- **Actions belong to the service that owns the work.** Preserve existing job actions, including resuming under
  a new ceiling. Offer Retry, Cancel and Run now only where that service can safely do so under its ordinary
  rules, including admission and holds. An alert by itself never cancels, suspends or retries work.

## What gets recorded

Use the existing attribution. Work events follow the item through its attempts and link to the run, job,
parent, children and calls where applicable. A run can span several items. Keep those meanings independent of
how the records are stored. API requests keep their own attribution, including reads. Collect request statistics
and make slow requests and failures inspectable by CLI. Only work they submit appears in Jobs. Keep named
system activity such as startup recovery distinguishable too. Diagnostic records are separate from the
integration outbox.

**Normal**, always on, supports analysis and failure triage.

| Source | Evidence |
|---|---|
| Work | Submission, admission, queueing and waits with their reasons, execution, retries, interruptions and how each attempt and the item ended. Distinguish a parent's normal turns from failures. |
| Database | Waiters and time waiting at each queue for a connection, including the bounds and shares before pool checkout, timeouts, slow units and lock waits. Log pool pressure while it is happening, even before a waiting unit gets a connection. |
| Model | Role, provider, model, paper where applicable, timing, tokens, charge, batching, reuse, retries and fallback. Record why a call missed batching, such as a passed deadline. Link a shared answer to its original send. For a failed call retain the request, raw reply if any, and error, including validation details. This covers unusable answers and failed attempts even when a later attempt succeeds. |
| HTTP | Host, operation, duration, status or transport failure, retries and, on failure, a response excerpt when available. Record a release-link find's wait for archive text as well as a re-check's requests to the host. |

A4 defines how to record HTTP activity and exercises it on release links and a small representative set of
existing clients. **A5 completes coverage** as clients move behind Fetch. Its pacing, deadlines and recovery
policies stay there. Provider transports remain the Model gate's. The separate archive and Deep service keep
their own internals.

**Debug** adds finer execution and database timings, successful model requests and replies, and HTTP requests
and responses including successes. Keep complete textual HTTP bodies up to a limit. For large or binary bodies
keep metadata, size and content hash where obtainable from the transfer. Make omissions and partial captures
apparent. Never fetch again to fill a diagnostic gap.

Enable debug for the whole service, one CLI invocation, the next nightly, or a specific paper across steps.
Follow the requested scope through work executed by `serve`, including restarts and child work. Targeted debug
needs no service restart. A shared batch must not turn on debug for unrelated papers. Make it clear which
scopes are active and how to end them. A paper's debug scope lasts 24 hours and can be renewed.

**Privacy applies before logging, storing or displaying anything**, at either level. Exclude credentials,
authentication headers, signed URLs and provider account metadata, including when embedded in an error or
body. This includes free-text messages, nested exceptions and raw refusals. Remove OpenRouter's account
`user_id` from new and already stored errors and raw refusal bodies, including work records, the call
journal and provider observations. Apply the same display rules to older records. Keep the paper content, prompts and
replies needed for diagnosis subject to those exclusions. Only the owner can inspect diagnostics. No new
access for research MCP, Deep's read token or exports. Logs, metrics and Vergil get safe operational information,
never raw captures.

## Health and history

- Flag an item on its **third consecutive failed attempt**. Count operational errors such as a pool timeout
  or lost database connection even when the Work gate gives the item back to try again. Keep the streak on
  the work record across restarts. Taking a new lease alone proves no progress.
- A paper's own failed grading stays under the [paper failure rules](../v1/pipeline.md). Separately flag an
  unusually long lack of progress by kind of work and reason for the wait. A healthy batch poll, a parent's
  next turn and an expected hold are ordinary waits. Repeated checks of a persistently failing text source
  must still show up. Show the evidence when the cause is uncertain.
- Surface operational problems in Jobs and report degradation through `/status` for Vergil, including looping
  work and connection pressure. Keep the existing JSON logs and Prometheus metrics. Recovery clears the live
  warning on evidence of progress or resolution. A failed outcome remains in history.
- Work state, outcomes and financial accounting stay durable. Bound the cost of recording diagnostics.
  Under exceptional pressure, shed diagnostic detail with a visible warning and count of lost events.
  A telemetry failure must neither stall the pipeline nor make incomplete evidence look complete.

| Keep | For how long |
|---|---|
| Work summaries, outcomes including per-integration event results, costs and compact historical statistics | Indefinitely |
| Detailed gate events and attempts including delivery attempts, failed requests and replies | 30 days |
| Extra debug captures | 7 days |

A failure captured during debug still gets the normal failure window. Preserve existing records needed for
execution, recovery, accounting, model reuse and historical evaluations. Expiring details leaves summaries
readable and distinguishes expired evidence from an event that never happened.

Make historical statistics available through the CLI and database. Keep latency, throughput, failures and
retries by operation (including API routes), usage and spend by role and model, refusal, validation and fallback
rates, HTTP performance and failures by host, database waits and contention, queue depth and waiting versus
execution time. Preserve the counts behind rates and distinguish actual sends from reuse. A dashboard can wait.

## Running one step

The owner can run one step from the CLI through the ordinary Work and Model gates, inspect the result and
choose another step. Classify, analyse and grade take selected papers. Intake takes a harvest window, the
nightly's Text passes step reconciles the queue, and digests cover the full due set for the requested period
under the [publication rules](../v1/digests.md). Reject unsupported selections explicitly. A paper selection
must never silently start a queue sweep or publish a partial digest.

**Dry run by default.** Read the stored collection. Show what would be done without changing it, writing
verdicts, submitting downstream work or emitting events. Use available text and report missing inputs without
requesting archive downloads. A preview can read eligible cached answers. Its own answers and refusals stay
out of production decisions, including reuse, concurrent calls, fallback choices and provider health.

Journal calls and account for real spend in either mode. `--apply` runs the step against current inputs and
writes under the ordinary rules. To feed classification into grading, apply classification first. Applying
can cost another call and produce a different answer. In either mode the owner can bypass cached answers
to ask the model afresh. Debug capture alone changes neither writes nor reuse. No paused interactive pipeline.

## Two histories in Settings

**Integrations → All events** shows one integration's events, newest first. Give the time, event, paper when
applicable, result (delivered, failed, waiting, skipped or ignored), attempts, last error and next retry. Filter
by All, Failed, Waiting or Skipped. Link events and the delivery work items that handled them in both directions.
Keep the outcome when the cursor moves on. Only the currently blocking event can be retried or skipped.
Setup failure keeps Retry alone. No replay of past events. Keep ignored stretches with the identities of
the events they cover. Start history where reliable evidence begins for each integration, preserving existing
blockers. A cursor alone cannot say which older events were delivered, skipped, ignored or never considered.

**Misses** keeps the report's diagnosis. Preserve the paper revision, relevant taxonomy and thresholds, the
owner's assessment and what each stage had concluded at report time. For a pending stage, fill its cell once
with the first subsequent result for that report's paper revision and applicable rules. Keep pending or
unavailable evidence explicit. A later revision, re-grade or taxonomy edit cannot rewrite the diagnosis.
For pre-A4 reports without a snapshot, show the original as unavailable.

Show the original alongside how the pipeline would treat the paper now, independently of the owner's override
and membership from reporting it. Use evidence compatible with the current revision and rules. A verdict
under an older rubric can still stand for reading while the comparison reads stale or unavailable.
**Resolved** records the owner's decision that the miss has been dealt with.
A fix can precede review, and the owner can accept a known limitation. Neither fact implies the other.

## Accounting and evaluations

- Verify that a charge reported on an error, including an OpenRouter completion with no choices, reaches the
  journal, monthly spend and a re-run's spend across runs exactly once, even on retry. Build on A2's per-send
  accounting. When the only comparable billed calls for a role were batched, estimate the normal price from
  the batch mean adjusted for the applicable discount. Label estimates as such.
- Keep maintained evaluation inputs and benchmarks in the repository, apart from archived historical reports.
  Keep default inputs usable and ship the labels for Run replay. New raw outputs go to untracked locations
  shared by the corresponding run and report commands. Historical runs remain readable separately and never
  seed a new run's progress or spend. Verify resume past an interrupted record using the existing JSON-lines recovery.
- Run a reproducible performance evaluation in CI on generated data at realistic collection size, without
  production access or paid inference. Measure median and p95 API latency and query counts for Digest, Topics,
  Papers, paper detail, Jobs, Settings and representative searches. Measure initial and per-route bundle sizes,
  render counts and telemetry's runtime and storage overhead. Enforce deterministic budgets for bundle size,
  query counts and renders. Report timing changes without blocking on them.

## Done when

The above and the [A4 backlog](../../backlog.md) are covered. In addition to the ordinary
[verification](../../agents/verification.md), include the following checks.

- A sandbox reproducing the November 30 pattern at realistic fan-out exposes the queue and flags the third
  failed attempt in Jobs and `/status` before digests are late. Restarting `serve` preserves the warning.
  Normal evidence explains the eventual recovery and cost.
- Compare runtime and storage overhead at nightly volume with the baseline and budgets in the build plan.
- Check targeted debug, expiry, dry-run isolation and diagnostic loss under pressure. Verify redaction from
  refusal bodies, exception chains and older stored errors through to CLI output, Jobs, logs and `/status`.
- After deployment, a **read-only** check of a real weekday nightly reconciles the activity log with actual
  steps, waits, outcomes and spend. Inject failures only in a sandbox.

The [build plan](../../plans/a4-telemetry.md) settles storage, how the existing tables relate, aggregation,
grouping, scope controls, capture limits, thresholds, performance budgets, stages and rollback. General live
updates follow the rework. Search relevance belongs to A7. Automated model quality regression checks are
[separate work](../../backlog.md).
