#!/usr/bin/env bash
# Compares every table in two databases on the same server: row count and a checksum of all rows.
#   db/scripts/compare.sh <source_db> <target_db>
# Exit 0 when every table matches, 1 otherwise. Equal checksums mean identical data, not just equal counts.
set -euo pipefail
source "$(dirname "$0")/_url.sh"

[[ $# -eq 2 ]] || { echo "Usage: $0 <source_db> <target_db>" >&2; exit 2; }
check_name "$1"; check_name "$2"

# One line per table: schema.table|rows|md5 of all rows (sorted, so physical order doesn't matter).
summary() {
    psql -X -At -v ON_ERROR_STOP=1 -d "$(url_for "$1")" -c "
        SELECT format('SELECT %L, count(*), md5(coalesce(string_agg(x::text, E''\n'' ORDER BY x::text), '''')) FROM %I.%I x;',
                      schemaname || '.' || tablename, schemaname, tablename)
        FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 1" \
    | psql -X -At -v ON_ERROR_STOP=1 -d "$(url_for "$1")" | sort
}

a="$(mktemp)"; b="$(mktemp)"; trap 'rm -f "$a" "$b"' EXIT
summary "$1" >"$a"
summary "$2" >"$b"

# backup_log is the one expected difference: a backup is taken while its own row still says STARTED,
# and the source marks it SUCCESS afterwards. Same row count there = expected, not a failure.
# ponytail: skips a data check on backup_log when counts match; compare rows by id if that ever matters.
join -t'|' -a1 -a2 -e MISSING -o 0,1.2,1.3,2.2,2.3 "$a" "$b" | awk -F'|' -v s="$1" -v t="$2" '
    BEGIN { printf "%-34s %12s %12s  %s\n", "TABLE", s, t, "RESULT" }
    { ok = ($2 == $4 && $3 == $5)
      own = (!ok && $2 == $4 && $1 ~ /\.backup_log$/)
      bad += !ok && !own; note += own
      printf "%-34s %12s %12s  %s\n", $1, $2, $4, ok ? "match" : own ? "expected *" : ($2 == $4 ? "DIFFERENT DATA" : "DIFFERENT") }
    END { if (note) print "* backup_log: the backup was taken while its own row still said STARTED; the source now says SUCCESS."
          print (bad ? bad " table(s) differ." : "All " NR " tables match."); exit (bad > 0) }'
