#!/bin/sh
# ClinicCare PostgreSQL backups: backup, restore and restore drill.
#
#   backup.sh backup                 pg_dump (custom format) -> $BACKUP_DIR/portal-<UTC time>.dump + .sha256,
#                                    checks the archive is readable, deletes dumps older than $RETENTION_DAYS
#   backup.sh restore <file>         restores <file> into $RESTORE_DB (default: the live $PGDATABASE).
#                                    Restoring over the live database needs CONFIRM=yes.
#   backup.sh drill [file]           restores <file> (default: the newest dump) into a scratch database
#                                    ($DRILL_DB, default portal_restore_drill), compares it with the live database
#                                    (migrations must match, every table must exist, row counts are reported),
#                                    then drops the scratch database (KEEP_DRILL=yes keeps it). Exit 1 on failure.
#   backup.sh list                   the dumps on disk, newest first
#
# Connection: the usual libpq variables PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE.
# Run through Docker Compose (same pg16 client as the server):
#   docker compose -f deployment/docker-compose.yml --profile ops run --rm backup backup
#   docker compose -f deployment/docker-compose.yml --profile ops run --rm backup drill
# Dumps contain patient data: keep ./backups out of git (see .gitignore), encrypt off-site copies, and restrict access.
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
DRILL_DB="${DRILL_DB:-portal_restore_drill}"
: "${PGDATABASE:?set PGDATABASE (the live database)}"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
fail() { log "ERROR: $*" >&2; exit 1; }

newest_dump() {
    ls -1t "$BACKUP_DIR"/portal-*.dump 2>/dev/null | head -n 1
}

verify_checksum() {
    file="$1"
    if [ -f "$file.sha256" ]; then
        expected=$(cut -d ' ' -f 1 "$file.sha256")
        actual=$(sha256sum "$file" | cut -d ' ' -f 1)
        [ "$expected" = "$actual" ] || fail "checksum mismatch for $file"
        log "checksum ok $(basename "$file")"
    else
        log "warning: no checksum file for $(basename "$file")"
    fi
}

do_backup() {
    mkdir -p "$BACKUP_DIR"
    umask 077
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    file="$BACKUP_DIR/portal-$stamp.dump"
    log "backup start database=$PGDATABASE file=$(basename "$file")"
    pg_dump --format=custom --compress=6 --no-owner --no-privileges --file="$file.partial" "$PGDATABASE"
    pg_restore --list "$file.partial" > /dev/null || fail "the new dump is not readable"
    mv "$file.partial" "$file"
    (cd "$BACKUP_DIR" && sha256sum "$(basename "$file")" > "$(basename "$file").sha256")
    log "backup done size=$(wc -c < "$file") bytes"
    find "$BACKUP_DIR" -name 'portal-*.dump*' -type f -mtime +"$RETENTION_DAYS" -print -delete | while read -r old; do
        log "deleted old backup $(basename "$old")"
    done
}

do_restore() {
    file="${1:-}"
    [ -n "$file" ] || fail "usage: backup.sh restore <file>"
    [ -f "$file" ] || file="$BACKUP_DIR/$file"
    [ -f "$file" ] || fail "no such dump: $1"
    target="${RESTORE_DB:-$PGDATABASE}"
    if [ "$target" = "$PGDATABASE" ] && [ "${CONFIRM:-}" != "yes" ]; then
        fail "this replaces the LIVE database '$target'. Stop the app and worker first, then run again with CONFIRM=yes"
    fi
    verify_checksum "$file"
    if ! psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$target'" | grep -q 1; then
        createdb "$target"
    fi
    log "restore start file=$(basename "$file") database=$target"
    pg_restore --clean --if-exists --no-owner --no-privileges --exit-on-error --single-transaction \
        --dbname="$target" "$file"
    log "restore done database=$target"
}

count_rows() {
    database="$1"
    psql -d "$database" -tA -F ' ' -c "
        SELECT c.relname, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM public.%I',
               c.relname), false, true, '')))[1]::text::bigint
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY c.relname"
}

do_drill() {
    file="${1:-$(newest_dump)}"
    [ -n "$file" ] || fail "no dump in $BACKUP_DIR: run 'backup.sh backup' first"
    [ -f "$file" ] || file="$BACKUP_DIR/$file"
    [ -f "$file" ] || fail "no such dump: $1"
    [ "$DRILL_DB" != "$PGDATABASE" ] || fail "DRILL_DB must differ from the live database"
    verify_checksum "$file"
    log "drill start file=$(basename "$file") scratch=$DRILL_DB"
    dropdb --if-exists "$DRILL_DB"
    createdb "$DRILL_DB"
    pg_restore --no-owner --no-privileges --exit-on-error --single-transaction --dbname="$DRILL_DB" "$file"

    live_migrations=$(psql -d "$PGDATABASE" -tAc "SELECT string_agg(version, ',' ORDER BY version) FROM schema_migrations")
    drill_migrations=$(psql -d "$DRILL_DB" -tAc "SELECT string_agg(version, ',' ORDER BY version) FROM schema_migrations")
    log "migrations live=[$live_migrations] restored=[$drill_migrations]"
    status=0
    [ -n "$drill_migrations" ] || { log "FAIL: the restored database has no schema_migrations rows"; status=1; }
    [ "$live_migrations" = "$drill_migrations" ] || log "warning: the dump is older than the live schema"
    psql -d "$DRILL_DB" -tAc "SELECT extname FROM pg_extension WHERE extname = 'vector'" | grep -q vector \
        || { log "FAIL: pgvector extension missing in the restore"; status=1; }

    count_rows "$PGDATABASE" > /tmp/drill_live.txt
    count_rows "$DRILL_DB" > /tmp/drill_restored.txt
    while read -r table live_count; do
        restored_count=$(awk -v t="$table" '$1 == t { print $2 }' /tmp/drill_restored.txt)
        if [ -z "$restored_count" ]; then
            log "FAIL: table $table is missing in the restore"; status=1
        else
            log "table $table live=$live_count restored=$restored_count"
        fi
    done < /tmp/drill_live.txt

    if [ "${KEEP_DRILL:-}" = "yes" ]; then
        log "scratch database $DRILL_DB kept (KEEP_DRILL=yes)"
    else
        dropdb --if-exists "$DRILL_DB"
    fi
    [ "$status" -eq 0 ] || fail "restore drill FAILED"
    log "restore drill PASSED"
}

case "${1:-}" in
    backup) do_backup ;;
    restore) shift; do_restore "${1:-}" ;;
    drill) shift; do_drill "${1:-}" ;;
    list) ls -1t "$BACKUP_DIR"/portal-*.dump 2>/dev/null || log "no dumps in $BACKUP_DIR" ;;
    *) sed -n '2,20p' "$0"; exit 2 ;;
esac
