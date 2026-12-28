#!/bin/sh
set -eu

if [ "${1:-}" = "postgres" ]; then
  # Keep cron's inherited log streams when the upstream entrypoint switches to postgres.
  TZ=UTC crond -f -d 8 &
fi

exec /usr/local/bin/docker-entrypoint.sh "$@"
