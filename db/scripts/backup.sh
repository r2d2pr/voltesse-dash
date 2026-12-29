#!/usr/bin/env bash
# The one backup for everything: run by hand, by the API and by the 5-day timer (Fix 4).
#   db/scripts/backup.sh [MANUAL|SCHEDULED]          (default MANUAL)
#
# Connection: only the standard PostgreSQL variables (PGHOST, PGPORT, PGDATABASE, PGUSER,
# PGPASSWORD or ~/.pgpass), never arguments, so the password never shows in `ps`.
# Settings:
#   BACKUP_DIR   folder for the files (default figma-gui/backups, the API's default)
#   BACKUP_KEEP  how many backup files to keep (default 10, about 50 days at one per 5 days)
#
# Writes a pg_dump custom-format file (the format restore.sh reads), logs it in backup_log
# (STARTED, then SUCCESS with file name and size, or FAILED), then deletes all but the newest
# BACKUP_KEEP files. Their backup_log rows stay as history. Prints the backup_id.
# The API passes BACKUP_ID, a backup_log row it has already created.
# ponytail: only API backups are serialized (advisory lock in app.py run_backup); a timer run at
# the same moment just makes two dumps. Take the same lock here if that ever matters.
set -Eeuo pipefail

TYPE="${1:-MANUAL}"
[[ "$TYPE" == MANUAL || "$TYPE" == SCHEDULED ]] || { echo "Usage: $0 [MANUAL|SCHEDULED]" >&2; exit 2; }
DIR="${BACKUP_DIR:-$(cd "$(dirname "$0")/../.." && pwd)/figma-gui/backups}"
KEEP="${BACKUP_KEEP:-10}"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || { echo "BACKUP_KEEP must be a whole number, at least 1." >&2; exit 2; }
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-5}"

sql() { psql -X -q -At -v ON_ERROR_STOP=1 "$@"; }

ID="${BACKUP_ID:-}"
if [[ -z "$ID" ]]; then
    ID="$(sql -v type="$TYPE" <<'SQL'
INSERT INTO backup_log (backup_type) VALUES (:'type') RETURNING backup_id;
SQL
)"
fi
[[ "$ID" =~ ^[0-9]+$ ]] || { echo "Invalid backup id: $ID" >&2; exit 1; }

FILE=""
failed() {
    [[ -n "$FILE" ]] && rm -f -- "$FILE"
    sql -v id="$ID" <<'SQL' || true
UPDATE backup_log SET backup_status = 'FAILED' WHERE backup_id = :'id';
SQL
    echo "Backup $ID FAILED." >&2
}
trap failed ERR

umask 077   # backups hold every reading and password hash: owner-only files and folder
mkdir -p "$DIR"
FILE="$DIR/voltesse_${ID}_$(date -u +%Y%m%dT%H%M%SZ).dump"
pg_dump --format=custom --no-owner --file "$FILE"
SIZE="$(wc -c < "$FILE" | tr -d ' ')"
sql -v id="$ID" -v name="$(basename "$FILE")" -v size="$SIZE" <<'SQL'
UPDATE backup_log SET backup_status = 'SUCCESS', file_reference = :'name', file_size_bytes = :'size'
WHERE backup_id = :'id';
SQL
trap - ERR
echo "Backup $ID saved: $FILE ($SIZE bytes)" >&2

# Keep the newest $KEEP files (by modification time). The backup itself already succeeded.
ls -1t "$DIR"/voltesse_*.dump | tail -n +"$((KEEP + 1))" | while read -r old; do
    rm -f -- "$old" && echo "Removed old backup $(basename "$old")" >&2
done
echo "$ID"
