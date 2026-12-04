# Shared by restore.sh and compare.sh (sourced, not run).
# Connection comes from DATABASE_URL, else VOLTESSE_DB_URL, else DATABASE_URL in figma-gui/.env.
# The URL (and its password) is never printed.
DB_URL="${DATABASE_URL:-${VOLTESSE_DB_URL:-}}"
ENV_FILE="$(dirname "${BASH_SOURCE[0]}")/../../figma-gui/.env"
if [[ -z "$DB_URL" && -f "$ENV_FILE" ]]; then
    DB_URL="$(sed -n 's/^DATABASE_URL=//p' "$ENV_FILE" | tail -1 | tr -d "\"'")"
fi
[[ -n "$DB_URL" ]] || { echo "Set DATABASE_URL (or VOLTESSE_DB_URL), or create figma-gui/.env." >&2; exit 2; }

# The same server and credentials, pointed at another database.
url_for() {
    local base="${DB_URL%%\?*}" query=""
    [[ "$DB_URL" == *\?* ]] && query="?${DB_URL#*\?}"
    echo "${base%/*}/$1$query"
}
CONFIGURED_DB="$(basename "${DB_URL%%\?*}")"

check_name() {
    [[ "$1" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || { echo "Invalid database name: $1 (use lowercase letters, digits, _)." >&2; exit 2; }
}
