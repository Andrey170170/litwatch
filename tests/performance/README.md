# A4 performance checks

Run these opt-in checks from the repository root with the locked dev dependencies and a
**disposable** Postgres 17 `TEST_DATABASE_URL`. Use the [host setup](../../docs/agents/dev-host.md)
and one suite at a time per cluster. The test fixtures create and remove their own schemas.
Check that the benchmarks ran. Without a database, ordinary pytest skips database tests.

```sh
env -i HOME="$HOME" PATH="$PATH" TMPDIR="$TMPDIR" TEST_DATABASE_URL="$TEST_DATABASE_URL" \
    .venv/bin/python -m pytest -qs tests/performance/api.py
env -i HOME="$HOME" PATH="$PATH" TMPDIR="$TMPDIR" TEST_DATABASE_URL="$TEST_DATABASE_URL" \
    .venv/bin/python -m pytest -qs tests/performance/nightly.py
(cd web && env -i HOME="$HOME" PATH="$PATH" TMPDIR="$TMPDIR" pnpm perf)
```

## Reading the results

- [API](api.py) seeds 50,000 papers across 30 nights and the projections the routes read.
  Each of 20 pairs makes a first request on a new application and pool, then repeats it there.
  Cold refers to the application. PostgreSQL and OS caches stay in place. The clock measures
  the in-process HTTP request through serialization. Each JSON record reports median and p95
  milliseconds and the number of statements through `ReadUnit.execute`, including the replay
  offer's locks and excluding transaction setup and the independent telemetry writer.
  The routes include Jobs (2,500 pass links), the shared summary and Settings overview reads.
  Schedule reads configuration only. Each flow checks its returned content before accepting the
  measurement. The `configured` field marks Jobs samples taken with a test integration and a
  healthy cursor.
- [Web](../../web/README.md#performance-budgets) uses separate scripted responses to isolate
  the bundle size and React commits from server and network timing.
- [Nightly](nightly.py) starts with a fresh schema. The Monday listing has 2,500 distinct
  papers, fixed provider responses and two full batches. All six steps run through the Work
  gate. The Field grades need no daily writer and the digests are empty. There is no archive,
  external download or paid inference. The candidate must record the work and database activity
  and drain without loss. Elapsed time includes the final drain. Retained storage
  measures the change in allocated bytes of the schema's tables, indexes and TOAST, including
  reusable space. Set `NIGHTLY_PAPERS=64` inside the clean environment for a smoke run.

The pre-A4 reference is `954d7892`. For [V10](../../docs/plans/a4-telemetry.md#v10-cost-of-observing-a-night),
export that revision with `git archive` into an empty scratch directory and copy `tests/performance/` from P1
(`e362aff3`) into its `tests/`. Later versions check telemetry tables absent at the baseline. Run there with that revision's sources on `PYTHONPATH` and its locked
dependencies. Alternate base and candidate on the same host and database settings for five pairs,
using a fresh pytest process each time. Compare median elapsed time and allocated growth per 1,000
papers. Use production-like storage and keep `fsync`, `full_page_writes` and `synchronous_commit` on
for V10. With these settings on local Postgres 17 the pre-A4 reference trial took 147.42 seconds
and retained 28,475,392 bytes (10.86 MiB per 1,000 papers). Remeasure the base with each
comparison. The CI cluster with durability disabled only measures changes under CI conditions.

The pre-A4 routes keep their original query ceilings and [web budgets](../../web/bench/flows.ts).
P3 adds Jobs reads with their own ceilings. The pressure signal runs entirely in the process.
The badge reads incidents and counts affected groups. A list including owner jobs also reads
the selected jobs and taxonomy. Item pages read the summary, retained attempts, warnings,
context, spend and events. A nightly parent or digest step also counts its distinct linked passes
so the wait history can open the right records, bringing that page to seven statements before
the integration lookup. The Jobs render check follows the new canonical URL with the same
five-commit budget.

With an integration configured, the badge, group list, group detail and item detail each run one
additional statement to find open deliveries whose cursor is blocked. The configured ceilings are
3, 6, 6 and 8 statements, respectively. The delivery warning tests exercise an actual blocked
cursor and check the indexes used by the lookup with sequential scans disabled.
[Delivery warning tests](../test_activity_warnings.py)

A change to a ceiling needs its own explanation and evidence in the diff. Timings are reports.
