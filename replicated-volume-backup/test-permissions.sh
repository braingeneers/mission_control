#!/bin/sh
# Run inside the isolated image. Start with the previous sync's state directory.
set -eu
state=/local/replicated-volume-backup
install -d -m 0755 -o 1000 -g 1000 "$state"
install -m 0600 -o 1000 -g 1000 /dev/null "$state/sync.lock"
cd /replicated
mkdir -p uploader-dev/whats-new sql-db/postgres
install -m 0600 /dev/null uploader-dev/whats-new/state.json
install -m 0600 /dev/null sql-db/postgres/historical.dump
install -m 0640 -g 1000 /dev/null sql-db/postgres/services-rotation-00.dump
install -d -m 2750 -o 10001 -g 1000 accounts-console
install -m 0640 -o 10001 -g 1000 /dev/null accounts-console/audit-rotation-00.sqlite
install -m 0600 -o 10001 -g 10001 /dev/null /local/private

export AWS_CLI=/tmp/check-read
cat > "$AWS_CLI" <<'CHECK'
#!/bin/sh
set -eu
test "$(grep -Ec '^Cap(Eff|Bnd):[[:space:]]+0+$' /proc/self/status)" = 2
if cat /local/private >/dev/null 2>&1; then
    echo "sync could read an unrelated private file" >&2
    exit 1
fi
cd /replicated
cat uploader-dev/whats-new/state.json sql-db/postgres/*.dump accounts-console/*.sqlite >/dev/null
CHECK
chmod +x "$AWS_CLI"
replicated-volume-backup sync
replicated-volume-backup healthcheck
