#!/usr/bin/env bash
# Backups of Agent Factory (docs/BACKUP.md).
#
#   scripts/backup.sh run       seal a dump of the database, and .env with the private
#                               configuration, into the backup folder
#   scripts/backup.sh list      the backups in the folder
#   scripts/backup.sh drill     restore the latest dump into a scratch database, check it
#                               and drop it again. Changes nothing of the system
#   scripts/backup.sh restore FILE --replace-the-database
#                               put a dump back in place of the database
#   scripts/backup.sh anchors   check that every end of the audit log that was written
#                               down outside the database is still in the log
#
# It runs on the owner's machine, next to Docker, and not in a container: what makes a
# dump is the Postgres superuser, and no container of the app is given that.
# Nothing is ever written unsealed: the dump goes from Postgres through the sealing
# command into the file. That command runs in a container with no network.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

IMAGE="agent-factory:dev"
# The database of the system. A test points this at one of its own.
DATABASE="${AF_BACKUP_DATABASE:-agent_factory}"
DRILL_DATABASE="af_restore_drill"
# The same 30 days as retention (docs/RETENTION.md): a backup must not keep what the
# database has cleared for long.
KEEP_DAYS=30
APP_SERVICES=(gateway worker-personal worker-synaption retention)
# Where the ends of the audit log are written down, outside the database (docs/AUDIT.md).
ANCHORS="audit-anchors.log"

die() {
  echo "backup: $*" >&2
  exit 1
}

# The value of one key of .env. The file is not sourced: a value may hold anything.
value_of() {
  { grep -E "^$1=" .env || true; } | head -n 1 | cut -d= -f2-
}

[ -f .env ] || die "there is no .env here. Run: make env"

# The environment wins over .env, so that a check can point somewhere else.
AF_BACKUP_PASSWORD="${AF_BACKUP_PASSWORD:-$(value_of AF_BACKUP_PASSWORD)}"
[ -n "$AF_BACKUP_PASSWORD" ] || die "AF_BACKUP_PASSWORD is empty in .env. Run: make env"
export AF_BACKUP_PASSWORD
BACKUP_DIR="${AF_BACKUP_DIR_HOST:-$(value_of AF_BACKUP_DIR_HOST)}"
[ -n "$BACKUP_DIR" ] || die "AF_BACKUP_DIR_HOST is empty in .env. Set it to a folder of yours"
[ -d "$BACKUP_DIR" ] || die "the backup folder does not exist: $BACKUP_DIR"

# Seal, open or verify what comes in. No network, nothing mounted, nothing writable.
tool() {
  docker run --rm -i --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges -e AF_BACKUP_PASSWORD "$IMAGE" python -m apps.backup "$1"
}

# A command inside the Postgres container, as the superuser it was created with.
in_postgres() {
  docker compose exec -T postgres sh -c "$1"
}

# The answer of a query, in the database named. It is given no input, so that it cannot
# swallow what a loop around it is reading.
query() {
  in_postgres "psql -X -q -At -v ON_ERROR_STOP=1 -U \"\$POSTGRES_USER\" -d $1 -c \"$2\"" \
    </dev/null
}

latest_dump() {
  find "$BACKUP_DIR" -maxdepth 1 -type f -name 'agent-factory-*-db.afbk' | sort | tail -n 1
}

# A file that was not finished is not a backup: whatever this run left half written is
# removed when it ends, however it ends.
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
drilling=""
cleanup() {
  rm -f "$BACKUP_DIR"/agent-factory-"$stamp"-*.afbk.part
  # A drill that failed leaves no scratch database behind either.
  if [ -n "$drilling" ]; then
    in_postgres "dropdb -U \"\$POSTGRES_USER\" --if-exists $DRILL_DATABASE" </dev/null || true
  fi
}
trap cleanup EXIT

# Read a sealed file back whole, and only then give it its name.
keep() {
  tool verify <"$1.part"
  mv "$1.part" "$1"
}

run() {
  umask 077
  local config_dir dump config
  dump="$BACKUP_DIR/agent-factory-$stamp-db.afbk"
  config="$BACKUP_DIR/agent-factory-$stamp-config.afbk"

  # If the dump fails, the line fails and nothing is kept (pipefail).
  in_postgres "pg_dump -U \"\$POSTGRES_USER\" --format=custom --compress=0 $DATABASE" |
    tool seal >"$dump.part"
  keep "$dump"

  # The keys that open the stored mailbox tokens are in .env. Without them a restored
  # database cannot read a mailbox again.
  config_dir="$(value_of AF_CONFIG_DIR_HOST)"
  config_dir="$(cd "${config_dir:-./config.example}" && pwd)"
  tar -cf - --exclude=.git -C "$ROOT" .env \
    -C "$(dirname "$config_dir")" "$(basename "$config_dir")" |
    tool seal >"$config.part"
  keep "$config"

  anchor
  find "$BACKUP_DIR" -maxdepth 1 -type f -name 'agent-factory-*.afbk' -mtime "+$KEEP_DAYS" -delete
  find "$BACKUP_DIR" -maxdepth 1 -type f -name 'agent-factory-*.afbk.part' -mtime +1 -delete
  echo "backup written: agent-factory-$stamp-db.afbk and agent-factory-$stamp-config.afbk"
}

# Write down where the audit log of each space ends now: a line is added, and no line is
# ever changed. Whoever rewrites the log in the database afterwards cannot make it end,
# at that entry, with the hash that stands here.
anchor() {
  local heads
  heads="$(query "$DATABASE" \
    "SELECT space, seq, encode(hash, 'hex') FROM audit_chain_heads ORDER BY space")"
  while IFS='|' read -r space seq hash; do
    [ -n "$space" ] || continue
    echo "$stamp $space $seq $hash" >>"$BACKUP_DIR/$ANCHORS"
  done <<<"$heads"
}

anchors() {
  local file="$BACKUP_DIR/$ANCHORS" checked=0 at space seq hash live
  [ -f "$file" ] || die "no anchor was written yet. Run: make backup"
  while read -r at space seq hash; do
    [ -n "$at" ] || continue
    [[ "$space" =~ ^[a-z]+$ && "$seq" =~ ^[0-9]+$ && "$hash" =~ ^[0-9a-f]{64}$ ]] ||
      die "the anchor file has a line that is not an anchor: it was changed"
    checked=$((checked + 1))
    [ "$seq" = "0" ] && continue
    live="$(query "$DATABASE" \
      "SELECT encode(hash, 'hex') FROM audit_events WHERE space = '$space' AND seq = $seq")"
    [ "$live" = "$hash" ] ||
      die "THE AUDIT LOG WAS CHANGED: entry $seq of $space is not what was written down on $at"
  done <"$file"
  echo "anchors: $checked written down, and the audit log still holds every one of them"
}

list() {
  find "$BACKUP_DIR" -maxdepth 1 -type f -name 'agent-factory-*.afbk' -printf '%f  %s bytes\n' | sort
}

drop_drill() {
  in_postgres "dropdb -U \"\$POSTGRES_USER\" --if-exists $DRILL_DATABASE"
}

drill() {
  local file restored live space seq hash
  file="${1:-$(latest_dump)}"
  [ -n "$file" ] && [ -f "$file" ] || die "there is no dump in $BACKUP_DIR. Run: make backup"
  echo "drill: $(basename "$file")"
  # All of it has to open before a byte of it is handed to Postgres.
  tool verify <"$file"

  # A database built under a different version of the sorting library cannot be used as
  # a template, so the scratch database cannot be made until that is put right.
  bash "$ROOT/scripts/collation.sh" check ||
    die "the drill needs a database that can be copied. Run: make collation-fix"

  drop_drill
  drilling="yes"
  in_postgres "createdb -U \"\$POSTGRES_USER\" $DRILL_DATABASE"
  tool open <"$file" |
    in_postgres "pg_restore -U \"\$POSTGRES_USER\" --exit-on-error -d $DRILL_DATABASE"

  # The same migrations as the system that is running.
  restored="$(query "$DRILL_DATABASE" "SELECT version_num FROM alembic_version")"
  live="$(query "$DATABASE" "SELECT version_num FROM alembic_version")"
  [ "$restored" = "$live" ] || die "drill failed: migration $restored restored, $live running"

  # The audit log only grows. So the last entry of each space in the restored database
  # has to be an entry of the running one, with the same hash.
  while IFS='|' read -r space seq hash; do
    [ -n "$space" ] || continue
    if [ "$seq" = "0" ]; then
      echo "drill: the audit log of $space has no entry yet"
      continue
    fi
    live="$(query "$DATABASE" \
      "SELECT encode(hash, 'hex') FROM audit_events WHERE space = '$space' AND seq = $seq")"
    [ "$live" = "$hash" ] || die "drill failed: the audit log of $space does not match"
    echo "drill: audit log of $space matches up to entry $seq"
  done < <(query "$DRILL_DATABASE" \
    "SELECT space, seq, encode(hash, 'hex') FROM audit_chain_heads ORDER BY space")

  echo "drill: rows restored"
  for table in tasks runs audit_events mail_messages mail_triage job_mail mailbox_credentials; do
    echo "  $table $(query "$DRILL_DATABASE" "SELECT count(*) FROM $table")"
  done

  drop_drill
  drilling=""
  echo "drill passed"
}

restore() {
  local file="${1:-}"
  [ "${2:-}" = "--replace-the-database" ] ||
    die "usage: scripts/backup.sh restore FILE --replace-the-database"
  [ -f "$file" ] || die "no such file: $file"
  tool verify <"$file"
  echo "restore: stopping the app, then replacing the database with $(basename "$file")"
  docker compose stop "${APP_SERVICES[@]}"
  # One transaction: a restore that fails leaves the database as it was.
  tool open <"$file" |
    in_postgres "pg_restore -U \"\$POSTGRES_USER\" --clean --if-exists --exit-on-error \
      --single-transaction -d $DATABASE"
  echo "restore done. Start the system again with: make up"
}

case "${1:-}" in
  run) run ;;
  list) list ;;
  drill) drill "${2:-}" ;;
  restore) restore "${2:-}" "${3:-}" ;;
  anchors) anchors ;;
  *) die "usage: scripts/backup.sh run | list | drill [FILE] | anchors | restore FILE --replace-the-database" ;;
esac
