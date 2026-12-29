#!/usr/bin/env bash
# Rebuild the sandbox database for end-to-end runs (docs/agents/verification.md): a fresh
# schema (the migrations) plus the papers of a window read from the archive, as the restart
# builds one; or, with --production, a copy of production's database brought to this
# checkout's schema. Run from the repository root (docs/agents/dev-host.md).
#
# The new database is built as `<db>_next` and replaces `<db>` only once it is complete, so a
# failed refresh leaves the previous sandbox as it was. Everything it writes is on
# the local dev Postgres (127.0.0.1:55432), never `litwatch` or `test`;
# production is only read, by --production's pg_dump.
#
#   --days N        the N days ending today (UTC); the default, with N = 14
#   --since DATE    the window's first day instead (YYYY-MM-DD)
#   --until DATE    its last day; default today (UTC)
#   --db NAME       build NAME instead of `sandbox`, e.g. a scratch database
#   --env FILE      where the dev DSN is; default ./.env.v1 (a worktree names the main checkout's)
#   --production    copy production's database instead of reading a window from the archive
#
# Production is only read: one pg_dump on Dell in container litwatch-db, a single consistent snapshot.
# The copy carries the owner's word, verdicts, Deep cards and digests, so it is the one to use
# for web checks and data migrations; integrations stay off unless a dev litwatch.toml names them.
#
# On development machines, read the archive through with-dell-archive.py. On Dell use
# the host archive and the existing development container.
set -euo pipefail

readonly CONTAINER=litwatch-v1-dev SERVER=127.0.0.1:55432

here=$(cd "$(dirname "$0")" && pwd)
host=$(hostname -s)

db=sandbox days=14 since="" until="" env_file=.env.v1 production="" window_given=""
while (( $# )); do
  case "$1" in
    --days) days=$2; window_given=1; shift 2 ;;
    --since) since=$2; window_given=1; shift 2 ;;
    --until) until=$2; window_given=1; shift 2 ;;
    --db) db=$2; shift 2 ;;
    --env) env_file=$2; shift 2 ;;
    --production) production=1; shift ;;
    *) echo "usage: $0 [--days N | --since DATE] [--until DATE] [--production] [--db NAME] [--env FILE]" >&2
       exit 2 ;;
  esac
done
if [[ -n "$production" && -n "$window_given" ]]; then
  echo "--production copies the whole database; it takes no window" >&2
  exit 2
fi
# PostgreSQL cuts names to 63 bytes: a longer base would make `<db>_next` the target itself.
if (( ${#db} > 58 )); then
  echo "the database name '$db' is longer than 58 characters" >&2
  exit 1
fi
readonly NEXT=${db}_next OLD=${db}_old
if [[ "$db" == "$NEXT" || "$db" == "$OLD" || "$NEXT" == "$OLD" ]]; then
  echo "the database names '$db', '$NEXT' and '$OLD' are not distinct" >&2
  exit 1
fi
for name in "$db" "$NEXT" "$OLD"; do
  if [[ ! "$name" =~ ^[a-z][a-z0-9_]*$ ]] || [[ "$name" =~ ^(litwatch|test|postgres|template[0-9]*)$ ]]
  then
    echo "refusing to build or replace the database '$name'" >&2
    exit 1
  fi
done

# Admin commands use only a local socket or the named development container. The CLI
# connects over TCP, so check both ends before creating or dropping any database.
unset LITWATCH_DATABASE_URL LITWATCH_DEV_PG_SOCKET
set -a; . "$env_file"; set +a
unset PGHOSTADDR PGSERVICE PGOPTIONS
dsn=$LITWATCH_DATABASE_URL
if [[ ! "$dsn" =~ ^postgres(ql)?://([a-z_][a-z0-9_]*)(:[^@/?#]*)?@127\.0\.0\.1:55432/litwatch$ ]]; then
  echo "expected the local dev database ($SERVER/litwatch) in $env_file" >&2
  exit 1
fi
dsn_user=${BASH_REMATCH[2]}
next_dsn="${dsn%/*}/$NEXT"
if [[ -n "${LITWATCH_DEV_PG_SOCKET:-}" ]]; then
  socket=$LITWATCH_DEV_PG_SOCKET
  [[ "$socket" == /* && -S "$socket/.s.PGSQL.55432" ]] || { echo "no dev PostgreSQL socket" >&2; exit 1; }
  pg=(env PGHOST="$socket" PGPORT=55432 PGUSER="$(id -un)")
  if [[ "$("${pg[@]}" psql -XAt -d postgres -c 'SHOW listen_addresses')" != 127.0.0.1 ]]; then
    echo "expected a loopback-only development cluster" >&2
    exit 1
  fi
else
  if [[ "$(docker port "$CONTAINER" 5432/tcp | head -1)" != "$SERVER" ]]; then
    echo "expected $CONTAINER on $SERVER" >&2
    exit 1
  fi
  pg=(docker exec -i -e PGUSER=postgres "$CONTAINER")
fi

sql() { "${pg[@]}" psql -X -v ON_ERROR_STOP=1 -q "$@"; }
admin() { sql -d postgres "$@"; }

dump_production() {
  local dump=(docker exec litwatch-db pg_dump -U litwatch -d litwatch -Fc --no-owner --no-privileges)
  if [[ "$host" == dell-server ]]; then
    "${dump[@]}"
  else
    ssh -T -oBatchMode=yes -oStrictHostKeyChecking=yes -oConnectTimeout=8 homelab_dell "${dump[@]}"
  fi
}

locked=""
cleanup() {
  if [[ -n "$locked" ]]; then admin -c "ALTER DATABASE $db ALLOW_CONNECTIONS true"; fi
  admin -c "DROP DATABASE IF EXISTS $NEXT WITH (FORCE)"
}

window=(--days "$days")
[[ -n "$since" ]] && window=(--since "$since")
[[ -n "$until" ]] && window+=(--until "$until")

# Never take another refresh's staging database or discard a backup from an interrupted swap.
existing=$(admin -Atc "SELECT datname FROM pg_database WHERE datname IN ('$NEXT', '$OLD')
  OR (datname = '$db' AND pg_get_userbyid(datdba) <> '$dsn_user')")
if [[ -n "$existing" ]]; then
  echo "refusing to overwrite an existing staging database or another owner's database: $existing" >&2
  exit 1
fi
echo "building $NEXT on $SERVER"
admin -c "CREATE DATABASE $NEXT OWNER \"$dsn_user\""
trap cleanup EXIT
admin -c "REVOKE CONNECT ON DATABASE $NEXT FROM PUBLIC"
if [[ -n "$production" ]]; then
  echo "streaming a production snapshot from Dell"
  dump_production | "${pg[@]}" pg_restore --role "$dsn_user" --no-owner --no-privileges \
    --exit-on-error -d "$NEXT"
fi
# Production may be behind this checkout: a branch's new migrations apply to the copy too.
LITWATCH_DATABASE_URL=$next_dsn uv run litwatch db migrate
if [[ -n "$production" ]]; then
  # What only means something to production is cut loose, in one transaction:
  # - its open model batches and Deep jobs, settled here as not followed, so a sandbox run
  #   never waits on, reads or cancels production's work with the shared credentials;
  # - its outbox positions, production's transaction ids, which this cluster's snapshots
  #   cannot compare: every copied event moves to the first normal id, settled for any
  #   snapshot here, and every cursor to the end of the copy, its failures cleared, so a
  #   sandbox integration handles only the sandbox's own events, never production's again;
  # - its live command state. A started nightly and its steps resume even with scheduling off.
  sql -1 -d "$NEXT" <<'SQL'
UPDATE inference_calls SET error = 'sandbox: copied from production, not followed'
    WHERE batch_id IS NOT NULL AND output IS NULL AND error IS NULL;
UPDATE deep_attempts SET ended_at = now(), error = 'sandbox: copied from production, not followed'
    WHERE ended_at IS NULL;
UPDATE outbox SET xid = '3';
UPDATE integration_cursors SET position_xid = '3', position = (SELECT coalesce(max(id), 0) FROM outbox),
    failing = NULL, failures = 0, retry_at = NULL, last_error = NULL, failed_at = NULL, skipped = 0;
DELETE FROM workers;
UPDATE runs SET finished_at = now(), error = 'sandbox: copied from production, not resumed'
    WHERE kind = 'nightly' AND finished_at IS NULL;
UPDATE work_items SET state = 'ended', outcome = 'failed', ended_at = now(),
    error = 'sandbox: copied from production, not run', lease_token = NULL, lease_until = NULL,
    resubmitted = false
    WHERE (kind LIKE 'command:%' OR kind = 'nightly' OR kind LIKE 'nightly:%') AND state <> 'ended';
SQL
else
  # No `serve` works from the new database: the window is read in this process (`--here`).
  reader=()
  if [[ "$host" != dell-server ]]; then reader=("$here/with-dell-archive.py"); fi
  LITWATCH_DATABASE_URL=$next_dsn "${reader[@]}" uv run litwatch intake archive --here "${window[@]}"
fi

# Swap the two in one transaction, so `$db` is always either the old sandbox or the new one.
replacing=$(admin -Atc "SELECT 1 FROM pg_database WHERE datname = '$db'")
if [[ -n "$replacing" ]]; then
  # No new sessions between disconnecting the old ones and the rename.
  locked=1
  admin -c "ALTER DATABASE $db ALLOW_CONNECTIONS false"
  admin -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$db'" >/dev/null
  # Termination is asynchronous: wait (up to 10 s) for the sessions to go.
  for _ in {1..20}; do
    [[ "$(admin -Atc "SELECT count(*) FROM pg_stat_activity WHERE datname = '$db'")" == 0 ]] && break
    sleep 0.5
  done
  admin -1 -c "ALTER DATABASE $db RENAME TO $OLD" -c "ALTER DATABASE $NEXT RENAME TO $db"
else
  admin -c "ALTER DATABASE $NEXT RENAME TO $db"
fi
trap - EXIT
if [[ -n "$replacing" ]]; then admin -c "DROP DATABASE $OLD"; fi

sql -d "$db" -Atc "SELECT 'papers: ' || count(*) FROM papers"
echo "done: point LITWATCH_DATABASE_URL at the database '$db'"
