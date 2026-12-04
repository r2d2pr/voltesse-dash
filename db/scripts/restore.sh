#!/usr/bin/env bash
# Restores a backup (.dump from the Technician GUI / pg_dump --format=custom) into a NEW or EMPTY database.
#   db/scripts/restore.sh <backup.dump> <target_db>
# Refuses the live database, the configured database and any database that already has tables,
# so a restore can never overwrite or mix into existing data. Compare afterwards with compare.sh.
set -euo pipefail
source "$(dirname "$0")/_url.sh"

[[ $# -eq 2 ]] || { echo "Usage: $0 <backup.dump> <target_db>" >&2; exit 2; }
FILE="$1"; TARGET="$2"
check_name "$TARGET"

if [[ "$TARGET" == "voltesse_dash" || "$TARGET" == "$CONFIGURED_DB" ]]; then
    echo "Refusing to restore into '$TARGET': it is the live/configured database. Pick a new name, e.g. voltesse_restore_test." >&2
    exit 1
fi

# 1. Check the file before touching any database: pg_restore must be able to read its table of contents.
if [[ ! -s "$FILE" ]] || ! pg_restore --list "$FILE" >/dev/null 2>&1; then
    echo "Not a readable backup file: $FILE (missing, empty, corrupted or not a pg_dump custom-format file)." >&2
    exit 1
fi

# 2. Create the target if missing; refuse it if it already has tables.
exists="$(psql -X -At -d "$(url_for postgres)" -c "SELECT 1 FROM pg_database WHERE datname='$TARGET'")"
if [[ -z "$exists" ]]; then
    if ! psql -X -q -d "$(url_for postgres)" -c "CREATE DATABASE $TARGET" ; then
        echo "Could not create '$TARGET'. If this account lacks CREATEDB, create it as the postgres user:" >&2
        echo "  sudo -u postgres createdb -O <app user> $TARGET" >&2
        exit 1
    fi
    echo "Created database $TARGET."
fi
tables="$(psql -X -At -d "$(url_for "$TARGET")" -c "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')")"
if [[ "$tables" != "0" ]]; then
    echo "Refusing: '$TARGET' already has $tables table(s). Restore into a new or empty database." >&2
    exit 1
fi

# 3. All or nothing: any error rolls the whole restore back.
pg_restore --no-owner --no-privileges --exit-on-error --single-transaction -d "$(url_for "$TARGET")" "$FILE"
echo "Restored $(basename "$FILE") into $TARGET."
