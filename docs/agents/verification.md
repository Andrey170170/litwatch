# Verification method

Three layers. **Checks** run in CI on every PR and prove the code holds together. **End-to-end runs** are done by
the agent on each change: the real app, on real data, driven the way the owner uses it. **The quality harness**
measures what the models write and decide against the owner's recorded judgments. What only weeks of use can show
(an interaction that works but doesn't feel right) is left to the owner's use and is not chased here.

Use the current dev host and its local databases as described in [dev-host.md](dev-host.md).
Off Dell, every `--production` step below requires the owner's explicit request for a full local copy on
that host. Otherwise run the independent checks and report which evidence still needs a snapshot.
A metadata window alone cannot demonstrate an owner action or a migration of existing verdicts.

## Kinds of change

### Pipeline and core logic (store, jobs, classification and grading flow, digest assembly)
- Works means: the step does what the spec says, on real Postgres, and leaves the records the spec names.
- Evidence: a pytest that fails before the change and passes after; for a change to what a night produces, an
  end-to-end run of the affected step on the sandbox over a stated set of papers, with the run record.
- How: `uv run pytest --strict-markers tests/<file>`; on the sandbox, `litwatch <job> …` with the papers or window
  named in the claim, then the result read back through the API or the run record.

### Hot paths (per-call, per-paper and per-item queries; a step's fan-out; gate bookkeeping)
- Works means: what runs once per call, paper or item stays fast on production's tables, and a step's widest fan-out
  (a batching nightly sends all of a step's calls at once) leaves the Database gate's pool for everything else.
- Evidence: for a new or changed query on such a path, its `EXPLAIN (ANALYZE)` on a copy of production, with the
  change's migrations applied, in the PR; and a test that plans it with sequential scans off and names the index it
  reads (`test_the_batch_lookup_reads_by_its_index`). For a change to the Model gate's call path, a step's width or
  the pool: one batching nightly on the sandbox with no `--limit`, over a weekday's papers, its run record read back
  and the logs searched for pool timeouts. `--limit 25` on a small sandbox hides both the table size and the
  fan-out: that is how 2026-11-30's night failed after every sandbox run passed. The two stand for production
  together, size by the copy and width by the nightly: a copy of production cannot run a fresh night, its papers
  already done.
- How: `scripts/refresh-sandbox.sh --production --db <scratch>` and `psql` on it (drop it after the merge); the
  nightly on a sandbox built with `--since D --until D` from the archive, under a strict `serve` whose `litwatch.toml`
  sets a batch
  `deadline` (about $3 to $8 by the week's nights, nothing caps it; and the batch's hours).

### What the models write or decide (prompts, request shapes, roles, models, thresholds)
- Works means: quality holds or improves on the gold set at a known cost.
- Evidence: the quality harness before and after on the same gold set; for classification,
  `litwatch eval classify` and `litwatch eval classify-report` against the evaluation labels (recall per Focus class,
  cost per call), and for grading the replay (`litwatch eval replay`, then `litwatch eval report`: recall per Focus
  topic and cohort). A report in `evals/` is committed when it sets a default or records a milestone check.
- How: the harness command for the artifact (built with the milestone that introduces it, see Known gaps).

### Model providers (`llm/`)
- Works means: real replies still parse into the request shape, and cost lands in the journal.
- Evidence: tests against faked SDK objects (`tests/fakes.py`), plus one real call per changed provider.
- How: `uv run pytest tests/test_llm.py`; `litwatch ping <role>`.

### API
- Works means: endpoints answer as specified, and the web client's types match.
- Evidence: pytest through the app; the regenerated `web/openapi.json` and a passing web type check.
- How: `uv run pytest tests/test_api*.py`; `uv run litwatch openapi web/openapi.json`, `pnpm generate`,
  `pnpm typecheck` in `web/`.

### Web app
- Works means: the affected flow does what `docs/specs/v1/DESIGN.md` says, on both widths, on every surface it
  reaches.
- Evidence: logic in vitest; the flow walked in the real app on the sandbox through T3's browser panel
  (`preview_*` tools), with before and after screenshots at phone (390 px) and desktop (1440 px) widths, and a short
  recording where motion or timing is the point. Walk every surface that applies and say which did:
  - every page that shows the thing: digest, topic page, paper page, search, Settings;
  - the way back from every new action: save and unsave, a reaction and its undo;
  - empty and quiet states: a quiet day, a topic with nothing new, no search results;
  - dark and light;
  - integrations the action triggers.
- How: a sandbox copied from production (`scripts/refresh-sandbox.sh --production`), `litwatch serve --port 8766`
  on it and `pnpm dev` in `web/`; open with `preview_open` and drive with the preview tools. If T3's browser panel
  is unavailable, report that and stop the visual check.

### Schema and data migrations
- Works means: a fresh database migrates, and existing data comes through intact.
- Evidence: pytest migrating a fresh schema; a data migration also runs on a sandbox copied from production, with
  counts before and after and a check that nothing the owner touched (labels, reactions, saved papers, Zotero items,
  Deep cards) is lost.
- How: build the sandbox from production at the base branch's schema (`scripts/refresh-sandbox.sh --production`,
  see [dev-host.md](dev-host.md); run it from the base branch), count with SQL, `litwatch db migrate` from the
  change's checkout, count again.

### Integrations (Zotero, WebDAV, deep, archive, webhook)
- Works means: an event produces the right external effect, and a failure is retried and visible.
- Evidence: tests against faked HTTP (`tests/fakes_http.py`); a real run against a test target: Zotero against
  the test account, never the owner's library; deep against a dev instance of `deep/` started for the run on its
  own port (a card request is a real, paid job); the archive's search against the live archive with
  `register = false`. Registration and PDF fetches write to the archive (a fetch queues a job), so they run only
  against a disposable archive.
- How: integration configured in a dev `litwatch.toml` on the sandbox; `litwatch serve` run, whose Work gate runs the
  integration's deliveries (`events/worker.py`); the target inspected.
  A disposable archive: `scripts/disposable-archive.sh start <port>` (this checkout's `archive/`, its API and its
  worker over a scratch directory; it prints the URL and token to export) and `stop <dir>` when done. Its worker
  downloads from arXiv, so ask it for a handful of papers.

### Deep service (`deep/`)
- Works means: a paper submitted gets a Deep read back: valid against the schema, through the code checks, reviewed,
  with the figures it shows.
- Evidence: `npm test` and `npm run typecheck`, the model a fake one; for a change to the agent, its prompt or its
  reviewer, the owner's read of real reads with each run's reviews, until the Deep quality harness exists (Known
  gaps). The tests of the browser and poppler (`tests/imaging.test.ts`) skip where those are not installed, and the
  one through the web app's own render page where `web/` is not built: for a change to `src/imaging.ts`, the render
  page or the Dockerfile, install both (`deep/README.md`), build `web/`, and see them run; then build the image and
  start its browser once, as CI's container job does.
- How: in `deep/`, `npm test && npm run typecheck`.

### Stack and container
- Works means: the image builds and runs, and a fresh stack starts and serves.
- Evidence: CI's container smoke test and the stack smoke test (`tests/stack/smoke.sh`): a fresh stack from
  `deploy/compose.yaml` under its own project name, an empty archive seeded with real papers
  (`tests/stack/papers.json`) and their text, the day read into litwatch from the archive, a Deep read with its
  figures from a fake deep service that searched litwatch with the read token and answers as the service's contract
  says (it builds its answers from litwatch's models of it), a second paper's Deep card in the format from before
  seeded into the database, then headless Playwright visiting every page at both widths, the paper page of each
  among them, failing on console errors, uncaught exceptions, an answer of 400 or more or an empty page. Screenshots
  and the stack's logs are CI artifacts.
- How: CI; locally `tests/stack/smoke.sh OUT` (needs Playwright's Chromium:
  `uv run --no-project --with playwright==1.64.0 playwright install chromium`). It removes only its own project's
  containers and volumes.

### Specs and docs
- Works means: an implementer reading it would build the intended thing.
- Evidence: one spec review round, as `git-workflow` says. No runtime evidence.

## Acceptable evidence

- **Real Postgres, always.** SQL is never mocked; tests use `TEST_DATABASE_URL`.
- **Tests see only their own environment.** Run them under `env -i` with `PATH`, `HOME` and `TEST_DATABASE_URL`,
  plus any variable the test needs, so the shell's exports (`ANTHROPIC_BASE_URL`, the archive's settings) don't
  reach them. Every litwatch command also loads `./.env` (production on Dell) from the working
  directory and fills in whatever is unset, so a test that drives the CLI first changes to a temporary directory
  (`monkeypatch.chdir(tmp_path)`). A delegated implementer or reviewer is told where the URL comes from
  (`TEST_DATABASE_URL` in `.env.v1`, [dev-host.md](dev-host.md)), not handed `.env`; without it, a reviewer stalls.
- **Fakes stand in for model providers and HTTP services in tests.** A claim about what a model writes or decides
  is shown by the quality harness or an evaluation, never by a fake.
- **End-to-end runs use the sandbox**, a development database of real papers with the scheduler and integrations
  off: a copy of production, with the owner's word, verdicts and cards, or an empty schema plus a window of papers
  read from the archive and run through the pipeline, as the restart does. An empty database is a bad test;
  hand-written rows are for visual states (long titles, odd counts) only, never to claim that behavior works.
- **The quality harness** scores an artifact (Gist, Brief, digest, Deep card, classification) on a gold set:
  papers with the owner's recorded judgments, the **preference set**. Each entry holds the key facts that must
  survive, the claims that must not appear, and ratings of earlier outputs. Scoring is rule checks (length,
  objective voice, the overstatement line), a judge model from a different lab than the writer (GPT-6.1-Sol for an
  Anthropic writer) checking coverage and faithfulness against the full text, and a pairwise comparison with the
  last approved output. Every hand check the owner does in a milestone is added to the preference set.
- **Owner checks.** A claim only the owner can judge (a milestone check that says "read by the owner") is
  prepared by the agent and listed in the PR as pending; the PR does not merge until the owner has done it.
- **Spending.** Model calls for evidence may cost up to $5 per change without asking; above that, ask first.
- **Production is only read**, by `scripts/refresh-sandbox.sh --production`.
- **Never touched**: production 0.14, the first v1's stopped deployment (its containers and database) and its deep
  service, and the owner's Zotero library. The live archive is only read (metadata, search).

## Runtime evidence

Screenshots, recordings and command output go in the final report in the T3 thread; the PR body lists each claim
and how it was shown. Committed: `evals/` reports that set a default or record a milestone check, and the
preference set.

## Known gaps

- **The quality harness and the preference set** are partial. Classification has its harness (`litwatch eval
  classify`) and Briefs theirs (`litwatch eval briefs`, `eval briefs-report`, over `evals/preferences/briefs.yaml`):
  rule checks and the owner's read so far; the judge model and the comparison with the last approved output join
  once the preference set holds approved outputs. Digests have rule checks (`litwatch eval digests`: the voice
  rules and the picks each depth allows) and the owner's read. Deep reads have none: a Deep quality
  harness (`litwatch eval deep`, with a judge from another lab) is a backlog item (`docs/backlog.md`). Until it is
  built, a change to the Deep agent, its prompt or its reviewer is shown by the owner's read of real reads and the
  run's own record of them, the reviews and code checks each attempt keeps (`litwatch deep trace`), as
  `docs/plans/deep-read.md` (D3) sets out for the Deep read's own build.
- **The stack smoke test's page list** (`pages()` in `tests/stack/pages.py`) holds every page in
  `web/src/router.tsx`, and a new page joins it; a digest's own page and a Calibrate session are visited only when
  the API has one, which the smoke stack has not.
