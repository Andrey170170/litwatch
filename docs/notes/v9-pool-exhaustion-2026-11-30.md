# V9's first night: the pool exhausted (2026-11-30)

A2's V9 ([`plans/a2-work-gate.md`](../plans/a2-work-gate.md)) checked Monday 2026-11-30's nightly, the first weekday
night after A2's last deploy and the first with papers since P4 (Friday's was arXiv's Thanksgiving break, then the
weekend). It failed. Read from production's database and `serve`'s logs; nothing was changed while diagnosing.

## What happened

- 02:00 MST: the scheduler submitted the nightly (item 4873). Run 137 fetched 1,272 papers and classified 1,128.
- 02:03: the analyse step failed: `PoolTimeoutError: unit 'journal: in batch' waited 30s for a connection from
  the pool of 10 and got none`. The Work gate counts a pool timeout as a lost database, so it gave the item back at
  once, and each attempt failed the same way about 70 s later: 292 attempts, runs 138 to 428, each a run record with
  the error.
- 07:30: the batch deadline passed. With no deadline ahead the step's calls are bounded per provider instead of all
  in flight, and attempt 293 (run 429) ran through: 1,201 graded, 62 Briefs, 14 digests, done 08:01.
- Cost: $12.47 for the night, against $3 to $6 on the week's weekdays: every call went at the normal price, none in
  a batch. The digests came 5.5 hours late.

## Why

- **The lookup walked the table.** Before each batched call the Model gate asks `CallJournal.in_batch` whether the
  same request already waits in a batch. P4 added a branch to it (a refused or truncated call the same item sent),
  joined by `OR`; the partial index `inference_calls_batched_idx` (`error IS NULL`) no longer covered it, so the
  planner walked all 59,201 batched rows, with a subquery each, and its cost estimate (~11 million) turned JIT on.
  On production: 570 ms a lookup, ~500 ms of it compiling. On a copy with the index the fix adds: 0.15 ms.
- **The step's fan-out had no bound.** While batching, `ModelGateway.width()` is `MAX_REQUESTS`: a step's calls are
  all in flight to form one batch. Each opens its journal units first, so ~1,128 lookups queued for 10 connections,
  past the 30 s pool timeout. Before P4 the lookup was a plain indexed read, fast enough that the queue drained.
- **The retry had no delay and no alarm.** The gate tried the item again at once, 292 times, at `warning`.
- **Verification could not see it.** V3 and the stage sandboxes ran `--limit 25` on small tables: 25 fast lookups.

## The rest of V9 that night

- Logs: no attribution, nesting, fence, lease-lost or take-back errors; the pool errors are the above, plus one
  connection rolled back on return at 09:54 UTC.
- No stuck items from the night. Full-text pass 841 has waited for its text since 2026-11-24 while the archive
  answers HTTP 500 (15,857 attempts): older, and in the backlog under A5.
- Integrations: archive and notion at the newest outbox event; zotero, webdav and deep are not delivered by
  production's `serve`, as P7 intends.
- Release-link finds: 165 ended with an outcome ("none found" included) and 5 failed (3 OpenAI 503s, 2 with no
  answer from the finder); two of the 503s were found later in the night when their papers were analysed again.

## Fixes

- An index the lookup reads by (migration 0055, replacing `inference_calls_batched_idx`), and JIT off on every
  connection of the Database gate.
- The Model gate's journal bookkeeping held to a share of the pool, however wide a step fans out.
- An item given back after a lost database or a pool timeout tried again with a growing delay, logged as an error
  once it keeps failing.
- How such a change is shown to work: `docs/agents/verification.md`, "Hot paths"; the pitfall P26.

Then V9 again on the next weekday night. For later, in [`backlog.md`](../backlog.md): lanes in the pool (A3), pool
waits and looping items visible (A4), a failing text source backed off (A5), one lookup for a step's calls (Model
gate hardening), a transient finder failure asked again (the release-link finder's judgement).
