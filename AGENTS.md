# litwatch

litwatch reads every new arXiv paper in its categories, sorts and judges each against the owner's topics, and serves
the results through its own web app. It is single-user and self-hosted. v1, on `main`, runs in
production since 2026-10-17, in place of release 0.14.

## Where things are

- `GLOSSARY.md`: the domain terms. Code, docs and generated prose use them as defined there.
- `docs/specs/v1/`: what v1 does and why, one file per subject, indexed by its `README.md`. `milestones.md` there
  says what is built and what comes next; `DESIGN.md` there is the web app.
- `docs/specs/architecture.md`: the backend's roles and gates, and the rework's milestones (A0–A7) that bring the
  code to them.
- `docs/backlog.md`: everything specified or agreed but not built yet, in the order it should be picked up.
- `docs/plans/`: approved build plans; `v1-build.md` is the order of work for v1, its PRs and their evidence.
- `docs/install.md`: installing a fresh litwatch with the stack in `deploy/`; keep it in step with `deploy/`.
- `docs/agents/workflow.md`: how changes ship here. `docs/agents/verification.md`: how a change is shown to work.
- `src/litwatch/`: the Python service (CLI, nightly jobs, API). Each package's `__init__.py` docstring states its job.
- `web/`: the web app (React, Vite, pnpm). `pnpm build` writes into `src/litwatch/api/web/`, which the service serves.
- `deep/`: the deep-card service (Node, TypeScript), a separate package with its own image.
- `archive/`: the archive (Python, its own package and tests); the store of arXiv papers litwatch ships with.
- `evals/`: evaluation reports, their configs and the labelled sets.

## Rules the code keeps

- `core` is pure: domain types and rules, no I/O, no imports from the rest of litwatch.
- `store` is the only package with SQL; its functions take a unit and return `core` types: a `ReadUnit` where they
  only read, a `WriteUnit` where they write. Schema changes are migrations in `store/migrations/`.
- Pipeline code names an `llm` role, never a model; models are configuration (`litwatch.toml`).
- Evaluation runs are dry runs: they write to the evaluation tables only, never to verdicts or the outbox.
- A pipeline step writes its event to the outbox in the same transaction as its data. Integrations react to events
  and are off unless configured.
- A write that can move a paper is a change (`feedback.word.change`): a write unit that takes the locks, taxonomy
  then papers in id order, checks and writes under them, and settles each paper once before commit
  (`settle_many`). What runs inside takes its unit; a change never opens inside another. A request that may only
  answer opens the same unit itself and calls `settle_many` when it wrote. Taxonomy edits keep their own flow: a
  unit with the taxonomy lock taken exclusively, which queues the papers the edit reaches (`word.queue`) and
  commits; the `settle` item then settles them in chunks (`feedback.resort`), each a unit holding the taxonomy lock
  shared and the chunk's paper locks. Settling takes its `Rules` from the configuration (`word.rules(config)`), never
  from module state.
- The Database gate (`gates/database.py`) owns the pool, the units and every advisory lock. A function that takes
  `db` opens its own units; one that takes a unit runs inside it and never commits; units do not nest, and no
  model call runs inside one (tests raise on it, `LITWATCH_STRICT_GATES=1`). No advisory-lock SQL outside the
  gate and no `AsyncConnection` outside `gates/` and `store/` (`tests/test_database_home.py`); only tests hold a
  connection of their own (`tests/sessions.py`), and they too hand `store` a unit (`in_read`, `in_write`): a
  session is typed so `ty` sees it (`tests/test_database_home.py`), and a store function handed one raises.
- Which role may import which, and no cycle between Services, is checked (`lint-imports`, `tests/test_roles.py`)
  against the roles in `docs/specs/architecture.md`. Their lists of today's violations only shrink.

## Checks

CI (`.github/workflows/ci.yaml`) runs all of these; run the ones your change touches before committing.

- `uv run ruff check src tests`, `uv run ruff format --check src tests`
- `uv run ty check`, on `src` and `tests` against `ty-baseline.json` (`[tool.ty]` in `pyproject.toml`): a diagnostic
  the baseline does not match fails it, so new code adds none. The baseline matches by file, rule and position, so a
  new diagnostic at a baselined one's columns can slip through. When a change clears a baselined one, run `uv run ty check --update-baseline` and commit the smaller
  baseline.
- `uv run lint-imports` (contracts in `pyproject.toml`) and `uv run pytest tests/test_roles.py`
- `uv run deptry src`: every package `src` imports is declared directly in `pyproject.toml` (`[tool.deptry]`)
- `uv run pytest --strict-markers`. Tests that need PostgreSQL share one migrated schema, emptied before each test and rebuilt after a test changes it, in
  `TEST_DATABASE_URL`, which must be a disposable database, and skip without it. Run one suite at a time per database
  cluster: the outbox reads the cluster-wide snapshot, so another run's open transactions hide fresh events.
- In `deep/`: `npm run typecheck`, `npm test`. In `web/`: `pnpm typecheck`, `pnpm test`. In `archive/`:
  `.venv/bin/python -m unittest discover -s tests` (setup in its README).

After an API change, regenerate the client types: `uv run litwatch openapi web/openapi.json`, then `pnpm generate` in
`web/`. After a change to the Deep read's schema (`deep/src/read.ts`) or to a contract litwatch shares with deep
(`deep/src/contracts.ts`): `scripts/contracts.sh`, which runs `npm run read-schema` and `npm run contracts` in `deep/`
and `pnpm generate:read` in `web/`, generates litwatch's models (`src/litwatch/core/contracts/`), and regenerates the
API's schema and client as above, `litwatch openapi` run in an empty directory and environment. A new contract is one
schema added to `CONTRACTS` there, then this. CI fails on a generated file that is not current. After a change to the
LaTeX parser (`core/outline.py`) or to what litwatch sends deep: `uv run python -m tests.deep_fixtures --rewrite`,
which rewrites the submissions deep's tests read of it (`deep/tests/fixtures/job-*.json`).

## Development and production hosts

Develop in the current checkout on the dev VM or zombi. Dell holds production and the arXiv archive.
Read `docs/agents/dev-host.md` before database commands, server changes or accessing Dell. Use local Postgres
for tests and sandbox writes. Read archive metadata over SSH or refresh a local sandbox for real data.
Every litwatch command loads `.env`, which points at production on Dell. Keep credentials and host settings local.
