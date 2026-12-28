#!/bin/sh
set -eu

db_host="${POSTGRES_HOST:-localhost}"
db_name="${POSTGRES_DB:-services}"
db_user="${POSTGRES_USER:-services}"
export PGPASSWORD="${POSTGRES_PASSWORD:-services}"

local_dir="${SQL_DB_BACKUP_LOCAL_DIR:-/local/sql-db/backups}"
replicated_dir="${SQL_DB_BACKUP_REPLICATED_DIR:-/replicated/sql-db/postgres}"
rotation_days="${SQL_DB_BACKUP_ROTATION_DAYS:-30}"

# Keep shared-volume parent directories traversable when first created.
umask 022
install -d -m 0700 "$local_dir"
# Match the group used by the existing read-only replicated volume sync.
install -d -o 0 -g 1000 -m 0750 "$replicated_dir"
umask 077

exec 9>"${local_dir}/.backup.lock"
if ! flock -n 9; then
  echo "sql-db backup: another backup is already running" >&2
  exit 1
fi

attempts=0
until pg_isready -h "$db_host" -U "$db_user" -d "$db_name" >/dev/null 2>&1; do
  attempts=$((attempts + 1))
  if [ "$attempts" -ge 60 ]; then
    echo "sql-db backup: database did not become ready at ${db_host}" >&2
    exit 1
  fi
  sleep 2
done

epoch_day="$(($(date -u +%s) / 86400))"
slot="$(printf '%02d' "$((epoch_day % rotation_days))")"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
basename="services-rotation-${slot}"

tmp_dump="${local_dir}/${basename}.dump.tmp"
local_dump="${local_dir}/${basename}.dump"
tmp_meta="${local_dir}/${basename}.json.tmp"
local_meta="${local_dir}/${basename}.json"
final_dump="${replicated_dir}/${basename}.dump"
final_meta="${replicated_dir}/${basename}.json"
replicated_tmp_dump="${replicated_dir}/.${basename}.dump.tmp"
replicated_tmp_meta="${replicated_dir}/.${basename}.json.tmp"

echo "[${stamp}] backing up ${db_name} database to ${final_dump}"

pg_dump -h "$db_host" -U "$db_user" -d "$db_name" -Fc -f "$tmp_dump"
mv "$tmp_dump" "$local_dump"

printf '{"created_at":"%s","database":"%s","source_service":"sql-db","rotation_slot":"%s"}\n' \
  "$stamp" "$db_name" "$slot" > "$tmp_meta"
mv "$tmp_meta" "$local_meta"

install -o 0 -g 1000 -m 0640 "$local_dump" "$replicated_tmp_dump"
install -o 0 -g 1000 -m 0640 "$local_meta" "$replicated_tmp_meta"
mv "$replicated_tmp_dump" "$final_dump"
mv "$replicated_tmp_meta" "$final_meta"

echo "[${stamp}] completed ${db_name} database backup slot ${slot}"
