# Development hosts and data

Check `hostname -s` first. Keep edits, builds, tests and sandbox writes on the current development host.
The dev VM is the primary development and research machine. Zombi is a separate laptop for lighter work.
Leave room for T3 and local Postgres within its WSL memory budget.
Dell (`dell-server`) runs production and the authoritative arXiv archive.

## Local setup

Use each host's own gitignored `.env.v1`. Source it from the checkout root in the shell that runs the commands.

```sh
set -a; . ./.env.v1; set +a
env -i HOME="$HOME" PATH="$PATH" TEST_DATABASE_URL="$TEST_DATABASE_URL" uv run pytest --strict-markers tests/test_sandbox_refresh.py
```

- Check that `LITWATCH_DATABASE_URL` selects `litwatch` on `127.0.0.1:55432` and `TEST_DATABASE_URL` selects
  the disposable `test` database there. Keep `LITWATCH_API_TOKEN` local. Never print secrets or copy Dell's
  environment files into a development checkout. The CLI fills unset variables from `./.env`, which selects
  **production on Dell**. On Dell source its `.env.v1` first even for a quick development command.
- On zombi, `systemctl --user status litwatch-postgres` checks the user service. The local cluster uses UTC.
  Sourcing `.env.v1` also selects Deep's Node 24 toolchain. Local database and test work needs no Docker or SSH.
- For sandbox refreshes use a dedicated local development cluster. For native PostgreSQL set
  `LITWATCH_DEV_PG_SOCKET` in `.env.v1` to its absolute Unix socket directory. The cluster must listen on
  `127.0.0.1:55432`, with peer administration as the local user and `psql` and `pg_restore` on PATH.
  Zombi uses `$HOME/.local/share/litwatch`. For Docker leave the variable unset and use the
  `litwatch-v1-dev` container publishing that same loopback port. Verify which is provisioned on a new host.
- From a development host check `ssh -oBatchMode=yes -oStrictHostKeyChecking=yes homelab_dell hostname`
  before using real data. Expect `dell-server`. If unavailable, continue local tests and report the missing
  real-data check. Production stays on Dell.

## Real data for development

Start with a small window of public metadata. This example rebuilds the local `sandbox` with one weekday
in the configured categories, then serves that database with the scheduler and integrations off by default.

```sh
scripts/refresh-sandbox.sh --since 2026-12-21 --until 2026-12-21
LITWATCH_DATABASE_URL="${LITWATCH_DATABASE_URL%/*}/sandbox" LITWATCH_STRICT_GATES=1 \
  env -u ANTHROPIC_BASE_URL uv run litwatch serve --port 8766
```

- The default window is 14 days. Use `--days N` or inclusive `--since` and `--until`. Intake runs
  `intake archive --here` without a model call. The result has paper metadata. Judgments, saved papers,
  Deep cards and digests need a production snapshot.
- On the VM and zombi the script uses `scripts/with-dell-archive.py`. It provides a temporary authenticated
  loopback endpoint and sends each metadata or search request over SSH. Dell's archive token stays there.
  Keep downloads, registration and other writes on a [disposable archive](verification.md#integrations-zotero-webdav-deep-archive-webhook).
  To search from the app, use a temporary config. Leave `url` unset so the helper supplies it.

  ```sh
  config=$(mktemp -t litwatch-search.XXXXXX)
  printf '[integrations.archive]\nregister = false\n' > "$config"
  LITWATCH_CONFIG="$config" LITWATCH_DATABASE_URL="${LITWATCH_DATABASE_URL%/*}/sandbox" LITWATCH_STRICT_GATES=1 \
    env -u ANTHROPIC_BASE_URL scripts/with-dell-archive.py uv run litwatch serve --port 8766
  ```
- Off Dell, run `scripts/refresh-sandbox.sh --production` only when the owner explicitly requests a
  full local copy on this host. An ordinary verification or shipping request does not authorize that copy.
  Check the host's disk protection first. The script streams one read-only `pg_dump` from Dell's
  `litwatch-db` into local Postgres and leaves the private data on disk. It migrates the copy, disconnects
  open batches and Deep attempts, advances event cursors and ends copied commands and nightlies.
  Keep the schedule and integrations off for web and migration checks.
- Refresh before a run that writes. Stop your sandbox server first. The script replaces the target and
  disconnects its sessions after successfully building the new database. Use `--db NAME` for a separate
  disposable sandbox and `--env /path/to/main/checkout/.env.v1` from a worktree. If `NAME_next` or
  `NAME_old` exists, check for an active or interrupted refresh before doing anything with it.
  Inspect `pg_database` and `pg_stat_activity` on the local development cluster. An interrupted swap
  can leave the previous database closed to connections or under `NAME_old`. Preserve it until you
  identify the usable copy. Only remove staging data you know belongs to your failed run.

## Running litwatch in development

```sh
set -a; . ./.env.v1; set +a
env -u ANTHROPIC_BASE_URL uv run litwatch …
```

- Database commands can apply this checkout's migrations automatically; `serve` does. Read-only evaluation commands
  opt out. Point one only at a database built for this checkout's schema or one behind it: a stale copy can fail
  halfway through and stay half-migrated.
- The agent shell exports `ANTHROPIC_BASE_URL` for the agent's own proxy. The Anthropic SDK picks it up and every
  litwatch call fails with 401, hence `env -u`.
- Dev API: `litwatch serve --port 8766`; the web app's `pnpm dev` (port 5173) proxies `/api` to it.
- Start a dev `serve` with `LITWATCH_STRICT_GATES=1`, as the tests run:

  ```sh
  env -u ANTHROPIC_BASE_URL LITWATCH_STRICT_GATES=1 uv run litwatch serve --port 8766
  ```

  With it, a Database-gate unit opened while another is open on the task, the model gateway called inside
  one, or a Database or Model gate call with no attribution (whom it serves: a work item, a request, or the
  system), raises (`src/litwatch/gates/database.py`). Without it, as in production, the violation is logged as an
  error starting `gate nesting:` or `gate attribution:` and work carries on.
- Commands against a dev `serve`: the commands that call models or run the pipeline (`nightly`, `intake`,
  `digests write`, `fulltext`, `publications`, `ping`, `eval replay`, `eval classify`, `eval briefs`,
  `eval ladders`) write a work item to the database and wait while `serve` runs it, under `serve`'s own
  configuration and models. Start a `serve` on that database first, on a port of your own, with the same
  environment the command gets (`LITWATCH_DATABASE_URL`, `LITWATCH_CONFIG`):

  ```sh
  env -u ANTHROPIC_BASE_URL LITWATCH_STRICT_GATES=1 LITWATCH_API_TOKEN=dev uv run litwatch serve --port 8767 &
  timeout 120 sh -c 'until curl -fsS http://127.0.0.1:8767/healthz >/dev/null; do sleep 1; done' &&
    env -u ANTHROPIC_BASE_URL uv run litwatch nightly --no-fetch --limit 5
  ```

  `/healthz` answers once `serve`'s startup is done, its `workers` row written, so the command is not refused
  while `serve` is still starting; the command runs only once it does, not after the wait timed out.

  With no `serve` on the database, the command refuses and writes nothing. A command's item gets one attempt: a
  `serve` that stops while it runs it ends it failed, `serve stopped while it ran`, and the command says so, waits
  until a `serve` runs that kind again and submits a fresh item with the same arguments, which goes on from what
  committed (the passes, an evaluation's files and records). `--limit` holds per item: a resubmission counts afresh.
  The nightly is the exception: its item is a parent run in turns, which a `serve` stopping leaves waiting between
  turns; the next `serve`, with the schedule on or off, goes on with the same item, its run and its steps that
  ended, and the command keeps following it. One nightly runs at a time, the CLI's or a scheduled one: a second
  waits for the first to end, as do `digests write` and the intake commands. `--limit` caps each of its judging
  steps, not the text passes, which are queue work; a step tried again (its try failed, or `serve` stopped
  during it) counts afresh. A `serve` killed outright leaves its `workers` row until the next `serve` replaces
  every earlier row (D4: one `serve`), or for up to a lease (3 minutes); a one-attempt command's item ends the same way
  once its lease runs out, while a nightly's expired lease lets the next `serve` take it back, and it goes on. Ctrl-C
  asks whether to cancel the item or leave it running: cancelled, `serve` stops it, lets it close its run, and the
  command says how it ended; `litwatch work follow ID` picks one left running back up, its output shown from the
  start and an evaluation's lines written once each. Run again, an evaluation first writes in what
  its last item answered (named beside its output, `<file>.item`), and follows that item to its end first while it
  still runs, then asks what its own arguments still need; `eval replay --resume ID` follows the replay's open item
  first. An evaluation's out paths are read on this host, by the command, not by `serve`. `intake archive --here`
  alone runs in the command, with no item, for a database no `serve` works from (a fresh sandbox's); it calls no
  model.
- Stop only what you started: the PID you captured when starting it, or the owner of your port
  (`ss -H -ltnp 'sport = :8766'`) after checking that `/proc/<pid>/cwd` is your checkout. Never kill by a name or
  path pattern: the production container and other worktrees run `litwatch serve` too.
- On Dell, `litwatch deep trace <paper>` prints the paper's Deep attempts and the latest one's trace and
  review rounds (`--attempt N` another, `--json` the full redacted record), and `litwatch deep notes [--since YYYY-MM-DD]` the
  cards' process notes. Both only read, and never migrate. On production they run inside its container,
  which has its database and configuration:

  ```sh
  docker exec litwatch litwatch deep trace 2610.24495
  docker exec litwatch litwatch deep notes --since 2026-10-20
  ```

- Zotero: the test account's `LITWATCH_ZOTERO_USER_ID` and `ZOTERO_API_KEY` go in `.env.v1`. On Dell, `.env` carries the
  owner's real library ID and key file, and fills them in whenever `.env.v1` doesn't. Before any real Zotero run,
  check that `.env.v1` sets both, and stop if it doesn't.

## Dell only

Dell's development `.env.v1` sets `LITWATCH_ARCHIVE_URL` to `http://127.0.0.1:8787` and
`LITWATCH_ARCHIVE_TOKEN_FILE` to `/srv/arxiv-work/catalog/api-token`. Refreshes there use the
host archive directly. Keep the token file on Dell.

| Name | What | Where |
| --- | --- | --- |
| containers `litwatch`, `litwatch-db`, `litwatch-deep` | v1, in production since 2026-10-17; 0.14 stopped on 2026-10-16, kept until N8's P4 (its database dumped to `~/backups/litwatch-0.14-2026-10-16.dump`) | stack `/opt/homelab-config/stacks/litwatch` (its README) |
| containers `litwatch-v1`, `litwatch-v1-db`, `litwatch-deep-v1` | the first v1's deployment, **stopped** since 2026-10-14 (not removed; its database dumped to `~/backups/litwatch-v1-first-build-2026-10-14.dump`) | stack `/opt/homelab-config/stacks/litwatch-v1` (its README) |
| container `litwatch-v1-dev` | development Postgres | 127.0.0.1:55432; databases `litwatch` (an adopted copy of 0.14's production), `test` (pytest), `sandbox` (end-to-end runs) |
| user unit `litwatch-sketches` | the UI sketches | port 8791, serving `docs/specs/v1/sketches/` |

On Dell, development and production share a Docker daemon. Leave the production and stopped deployments
alone unless the task concerns them. Sandbox refreshes only read production.
