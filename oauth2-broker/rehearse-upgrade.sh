#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 || ! -f "$1" || ! -s "$1" || ! -r "$1" ]]; then
    echo "Usage: $0 KEYCLOAK_PG_DUMP PREVIOUS_BROKER_IMAGE" >&2
    exit 2
fi

archive=$1
previous_image=$2
target_image='quay.io/keycloak/keycloak:26.8.2-3@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3'
postgres_image='postgres:16-alpine'
realm='braingeneers'
network=
database=
broker=

cleanup() {
    set +e
    [[ -z "$broker" ]] || docker stop "$broker" >/dev/null
    [[ -z "$database" ]] || docker stop "$database" >/dev/null
    [[ -z "$network" ]] || docker network rm "$network" >/dev/null
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

probe_until_ready() {
    local description=$1 container=$2
    shift 2
    local deadline=$((SECONDS + 420))
    until "$@" >/dev/null 2>&1; do
        if [[ "$(docker inspect --format='{{.State.Running}}' "$container" 2>/dev/null || true)" != true ]]; then
            echo "$description exited before readiness." >&2
            return 1
        fi
        if (( SECONDS >= deadline )); then
            echo "Timed out waiting for $description." >&2
            return 1
        fi
        sleep 2
    done
}

# Use locally available images. This creates no production mounts or routes.
for image in "$previous_image" "$target_image" "$postgres_image"; do
    image_id=$(docker image inspect --format='{{.Id}}' "$image")
    printf '%s %s\n' "$image" "$image_id"
done
command -v python3 >/dev/null
password=$(openssl rand -hex 24)
network=$(docker network create --internal "keycloak-rehearsal-$(openssl rand -hex 8)")
database=$(docker run -d --rm --pull never --network "$network" --network-alias db \
    -e POSTGRES_USER=keycloak -e POSTGRES_DB=keycloak -e "POSTGRES_PASSWORD=$password" \
    "$postgres_image")
# TCP readiness excludes the temporary Unix-socket server used by initdb.
probe_until_ready PostgreSQL "$database" docker exec "$database" pg_isready -h 127.0.0.1 -U keycloak -d keycloak

archive_digest=$(sha256sum < "$archive")
printf 'Archive SHA-256 %s\n' "${archive_digest%% *}"
if ! docker exec -i "$database" pg_restore --single-transaction --exit-on-error \
    --no-owner --no-privileges -U keycloak -d keycloak < "$archive" >/dev/null 2>&1; then
    echo "The isolated PostgreSQL restore failed." >&2
    exit 1
fi
echo "Isolated PostgreSQL restore passed."

issuer="http://broker:8080/realms/$realm"

check_broker() {
    local image=$1 description=$2 observed_issuer
    broker=$(docker run -d --rm --pull never --network "$network" --network-alias broker \
        -e KC_DB=postgres -e KC_DB_URL=jdbc:postgresql://db:5432/keycloak \
        -e KC_DB_USERNAME=keycloak -e "KC_DB_PASSWORD=$password" "$image" \
        start --hostname=http://broker:8080 --http-enabled=true --health-enabled=true --metrics-enabled=true)
    probe_until_ready "$description" "$broker" \
        docker exec "$database" wget -T 3 -q -O - http://broker:9000/health/ready
    observed_issuer=$(docker exec "$database" wget -T 3 -q -O - "$issuer/.well-known/openid-configuration" |
        python3 -c 'import json, sys; print(json.load(sys.stdin)["issuer"])')
    if [[ "$observed_issuer" != "$issuer" ]]; then
        echo "Unexpected realm issuer on $description." >&2
        return 1
    fi
    echo "$description readiness and issuer passed." >&2
}

key_set() {
    docker exec "$database" wget -T 3 -q -O - "$issuer/protocol/openid-connect/certs" |
        python3 -c '
import json
import sys
from operator import itemgetter

keys = json.load(sys.stdin)["keys"]
if not keys:
    raise SystemExit("No signing keys returned for the rehearsal realm.")
print(json.dumps(sorted(keys, key=itemgetter("kid")), sort_keys=True))
'
}

check_broker "$previous_image" "Previous broker"
previous_keys=$(key_set)
docker stop "$broker" >/dev/null
broker=
check_broker "$target_image" "Target broker"
target_keys=$(key_set)
if [[ "$previous_keys" != "$target_keys" ]]; then
    echo "Realm signing keys changed across the rehearsal upgrade." >&2
    exit 1
fi
echo "Realm signing keys match. Isolated upgrade rehearsal passed."
