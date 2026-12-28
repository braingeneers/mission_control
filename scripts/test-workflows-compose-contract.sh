#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
compose_file="${repo_dir}/docker-compose.yaml"
compose_json="$(WORKFLOWS_HEARTBEAT_START_EPOCH= docker compose -f "${compose_file}" config --format json)"

fail() {
    echo "$1" >&2
    exit 1
}

service_value() {
    local service="$1"
    local expression="$2"
    jq -r --arg service "${service}" ".services[\$service]${expression}" \
        <<<"${compose_json}"
}

assert_equal() {
    local actual="$1"
    local expected="$2"
    local message="$3"
    if [[ "${actual}" != "${expected}" ]]; then
        fail "${message}: expected ${expected}, got ${actual}"
    fi
}

backend_image="$(service_value workflows-backend '.image')"
frontend_image="$(service_value workflows '.image')"
# Temporary maintainer release: only the exact reviewed pair may use this registry.
if [[ "$backend_image" == hschweiger15/* || "$frontend_image" == hschweiger15/* ]]; then
    assert_equal "$backend_image" "hschweiger15/workflows-backend:20261218-b57b5ab7a824@sha256:a1eed76bdd1b41f34007cb3c88c6c2322088f36986a716d9e0f240418eb725b5" "Workflows backend release"
    assert_equal "$frontend_image" "hschweiger15/workflows-frontend:20261218-b57b5ab7a824@sha256:b40bcdb1b2bd7438033cddc1a32756cf7a5208e0d9c2e7ea5f9639ccc7cf14ac" "Workflows frontend release"
else
    backend_tagged="${backend_image%%@*}"
    frontend_tagged="${frontend_image%%@*}"
    backend_tag="${backend_tagged##*:}"
    frontend_tag="${frontend_tagged##*:}"

    if [[ ! "${backend_image}" =~ ^braingeneers/workflows-backend:[0-9]{8}-[0-9a-f]{12}@sha256:[0-9a-f]{64}$ ]]; then
        fail "workflows-backend must use an immutable date/SHA image and digest"
    fi
    if [[ ! "${frontend_image}" =~ ^braingeneers/workflows-frontend:[0-9]{8}-[0-9a-f]{12}@sha256:[0-9a-f]{64}$ ]]; then
        fail "workflows must use an immutable date/SHA image and digest"
    fi
    assert_equal "${backend_tag}" "${frontend_tag}" "Workflows backend/frontend image tags"
fi

fetcher_image="$(service_value workflows-backend '.environment.LAUNCH_BUNDLE_FETCHER_IMAGE // empty')"
if [[ ! "${fetcher_image}" =~ ^braingeneers/workflows-launch-bundle-fetcher@sha256:[0-9a-f]{64}$ ]]; then
    fail "Workflows launch bundle fetcher must be pinned by digest"
fi
assert_equal \
    "$(service_value workflows-backend '.command | index("/secrets/prp-s3-credentials/credentials:/root/.aws/credentials") != null')" \
    "true" \
    "Workflows shared AWS credentials file"

heartbeat_image="$(service_value workflows-backend '.environment.HEARTBEAT_IMAGE // empty')"
if [[ ! "${heartbeat_image}" =~ ^braingeneers/workflows-heartbeat@sha256:[0-9a-f]{64}$ ]]; then
    fail "Workflows heartbeat image must be pinned by digest"
fi
assert_equal \
    "$(service_value workflows-backend '.environment.HEARTBEAT_REDIS_PASSWORD_FILE')" \
    "/secrets/prp-redis-credentials/credentials" \
    "Workflows shared Redis password file"
assert_equal \
    "$(service_value workflows-backend '.environment.HEARTBEAT_GRACE_SECONDS')" \
    "3600" \
    "Workflows heartbeat grace"
case "$(service_value workflows-backend '.environment.HEARTBEAT_MODE')" in
    off|observe|guard) ;;
    *) fail "Workflows heartbeat mode is invalid" ;;
esac
assert_equal \
    "$(service_value workflows-backend '.environment.HEARTBEAT_START_EPOCH')" \
    "" \
    "Workflows worker start authorization is disabled by default"

test_epoch="78ed88e9-b49f-4303-8ab3-574aaf69b5dc"
enabled_json="$(WORKFLOWS_HEARTBEAT_START_EPOCH="${test_epoch}" docker compose -f "${compose_file}" config --format json)"
assert_equal \
    "$(jq -r '.services["workflows-backend"].environment.HEARTBEAT_START_EPOCH' <<<"${enabled_json}")" \
    "${test_epoch}" \
    "Workflows worker start epoch override"
assert_equal \
    "$(jq -r '.services | to_entries[] | select(.value.environment.HEARTBEAT_START_EPOCH != null) | .key' <<<"${enabled_json}")" \
    "workflows-backend" \
    "Workflows worker start epoch is passed only to the backend"

workflows_vhost="workflows.braingeneers.gi.ucsc.edu"
assert_equal "$(service_value workflows '.environment.VIRTUAL_HOST')" "${workflows_vhost}" "Workflows frontend vhost"
assert_equal \
    "$(service_value service-proxy '.volumes[] | select(.target == "/etc/nginx/vhost.d/workflows.braingeneers.gi.ucsc.edu") | [.source, .read_only] | @tsv')" \
    "${repo_dir}/service-proxy/${workflows_vhost}"$'\ttrue' \
    "Workflows proxy override bind mount"
for service in service-proxy workflows-backend; do
    assert_equal \
        "$(service_value "${service}" '.networks | has("braingeneers-net")')" \
        "true" \
        "${service} is on the shared network"
done

assert_equal \
    "$(service_value workflows-backend '.environment.WORKSPACE_PVC_CLAIM')" \
    "flowforge-nextflow-work-west" \
    "Workflows west workspace claim"
assert_equal \
    "$(service_value workflows-backend '.environment.LAUNCHER_MOUNT_TIMEOUT_SECONDS')" \
    "1800" \
    "Workflows launcher mount timeout"
assert_equal \
    "$(service_value workflows-backend '.environment.COLLECTED_RUNS_ROOT')" \
    "/local/workflows/runs" \
    "Collected run root"
assert_equal \
    "$(service_value workflows-backend '.volumes[] | select(.target == "/local") | .source')" \
    "local" \
    "Workflows local volume source"
assert_equal \
    "$(service_value workflows-backend '.volumes | map(select(.source == "replicated")) | length')" \
    "0" \
    "Workflows replicated volume mount count"
assert_equal \
    "$(service_value workflows-backend '.depends_on["mqtt"] // empty')" \
    "" \
    "Workflows optional MQTT startup dependency"
assert_equal \
    "$(service_value workflows-backend '.depends_on["notification-service"] // empty')" \
    "" \
    "Workflows optional notification startup dependency"
assert_equal \
    "$(service_value workflows-backend '.environment.NOTIFICATION_SERVICE_URL')" \
    "http://notification-service:8000" \
    "Workflows notification service URL"

echo "Workflows Compose contracts are valid."
