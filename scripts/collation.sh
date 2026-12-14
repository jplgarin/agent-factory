#!/usr/bin/env bash
# How the database sorts text, after the Postgres image changed (docs/RUNBOOK.md).
#
#   scripts/collation.sh check   name the databases that were created under a different
#                                version of the system's sorting library. Changes nothing
#   scripts/collation.sh fix     rebuild their indexes and record the new version
#
# Postgres records which version of the C library's sorting rules a database was created
# with. A new image can bring a new one, and then the order of text may have changed:
# an index built under the old rules can be in an order the new rules do not agree with,
# and Postgres refuses to create a database from a template in that state. Rebuilding the
# indexes is the remedy, and `fix` is the remedy, not a way to silence the warning: it
# never records the new version without rebuilding first.
#
# It runs on the owner's machine, next to Docker, as the Postgres superuser, which no
# container of the app is given.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

APP_SERVICES=(gateway worker-personal worker-synaption retention)

# A database whose recorded version is not the one the library now provides. One that
# records no version (the C locale) cannot drift and is left out.
MISMATCHED="SELECT datname FROM pg_database WHERE datcollversion IS NOT NULL
  AND datcollversion IS DISTINCT FROM pg_database_collation_actual_version(oid)
  ORDER BY datname"

die() {
  echo "collation: $*" >&2
  exit 1
}

[ -f .env ] || die "there is no .env here. Run: make env"

in_postgres() {
  docker compose exec -T postgres sh -c "$1"
}

# Given no input, so that it cannot swallow what a loop around it is reading.
query() {
  in_postgres "psql -X -q -At -v ON_ERROR_STOP=1 -U \"\$POSTGRES_USER\" -d postgres -c \"$1\"" \
    </dev/null
}

mismatched() {
  query "$MISMATCHED"
}

check() {
  local names
  names="$(mismatched)"
  if [ -z "$names" ]; then
    echo "collation: every database sorts text the way it was built to"
    return 0
  fi
  echo "collation: built under a different version of the sorting library:"
  echo "$names" | sed 's/^/  /'
  echo "Their indexes on text have to be rebuilt. Run: make collation-fix"
  return 1
}

fix() {
  local names database
  names="$(mismatched)"
  if [ -z "$names" ]; then
    echo "collation: nothing to do"
    return 0
  fi
  echo "collation: stopping the app, then rebuilding indexes in:"
  echo "$names" | sed 's/^/  /'
  docker compose stop "${APP_SERVICES[@]}"
  while IFS= read -r database; do
    [ -n "$database" ] || continue
    # The rebuild and the new version together: the version is recorded only for a
    # database whose indexes have just been rebuilt.
    in_postgres "psql -X -q -v ON_ERROR_STOP=1 -U \"\$POSTGRES_USER\" -d \"$database\" \
      -c 'REINDEX DATABASE \"$database\"' \
      -c 'ALTER DATABASE \"$database\" REFRESH COLLATION VERSION'" </dev/null
    echo "  $database rebuilt"
  done <<<"$names"
  docker compose start "${APP_SERVICES[@]}"
  [ -z "$(mismatched)" ] || die "some databases still do not agree. Look above for why"
  echo "collation: done. Prove a backup still restores with: make backup-drill"
}

case "${1:-}" in
  check) check ;;
  fix) fix ;;
  *) die "usage: scripts/collation.sh check | fix" ;;
esac
