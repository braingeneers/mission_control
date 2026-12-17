#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
compose_json="$(docker compose -f "${repo_dir}/docker-compose.yaml" config --format json)"

fail() {
    echo "$1" >&2
    exit 1
}

service_value() {
    local expression="$1"
    jq -r ".services[\"data-explorer\"]${expression}" <<<"${compose_json}"
}

image="$(service_value '.image')"
[[ "${image}" =~ ^braingeneers/data-explorer:[0-9]{8}-[0-9a-f]{12}$ ||
   "${image}" == "hschweiger15/data-explorer:20261217-ee51040885e9@sha256:40d2803173f61dfa7b699d82984506cdcb929662a33a28889fe64c2c06641bbb" ]] \
    || fail "data-explorer must use an immutable date/SHA image, got ${image}"
[[ "$(service_value '.volumes[] | select(.target == "/local") | .source')" == "local" ]] \
    || fail "data-explorer must persist its disposable indexes on the local volume"
[[ "$(service_value '.environment.DATA_EXPLORER_LIFECYCLE_INDEX_PATH')" == "/local/data-explorer/lifecycle-index.sqlite3" ]] \
    || fail "data-explorer lifecycle index path must use the local volume"
[[ "$(service_value '.environment.DATA_EXPLORER_LIFECYCLE_MANIFEST_URI')" == "s3://braingeneers/services/data-lifecycle/latest-backup-state.json" ]] \
    || fail "data-explorer must use the completed backup-state pointer"
[[ "$(service_value '.environment.DATA_EXPLORER_LIFECYCLE_REPORT_POINTER_URI')" == "s3://braingeneers/services/data-lifecycle/latest-cleanup-report.json" ]] \
    || fail "data-explorer must validate report deep links against the completed report pointer"
[[ "$(service_value '.environment.DATA_EXPLORER_DATABASE_SCHEMA')" == "data_explorer" ]] \
    || fail "data-explorer must own the data_explorer PostgreSQL schema"
[[ "$(service_value '.environment.DATA_EXPLORER_AUTO_CREATE_TABLES')" == "false" ]] \
    || fail "hosted data-explorer must use Alembic rather than SQLAlchemy table auto-create"
[[ "$(service_value '.environment.DATA_EXPLORER_DATABASE_URL')" == *"@sql-db:5432/services"* ]] \
    || fail "data-explorer publication state must use the shared sql-db service"
[[ "$(service_value '.command | join(" ")')" == *"alembic upgrade head && uvicorn"* ]] \
    || fail "data-explorer must apply Alembic migrations before application startup"
[[ "$(service_value '.healthcheck.test | join(" ")')" == *"/api/config"* ]] \
    || fail "data-explorer process health must not depend on live S3 availability"
[[ "$(service_value '.environment.DATA_EXPLORER_DANDI_DEFAULT_INSTANCE')" == "production" ]] \
    || fail "hosted data-explorer must default to Production while retaining explicit Sandbox selection"
[[ "$(service_value '.environment.DATA_EXPLORER_DANDI_MATERIALIZATION_CACHE_PREFIX')" == "s3://braingeneerscache/data-explorer/dandi/materialized/v1/" ]] \
    || fail "data-explorer NWB materializations must use the approved temporary cache namespace"
for obsolete in DATA_EXPLORER_DANDI_INSTANCE DATA_EXPLORER_DANDI_API_URL DATA_EXPLORER_DANDI_WEB_URL DATA_EXPLORER_DANDI_MANIFEST_PREFIX DATA_EXPLORER_DANDI_WORKFLOW_ID; do
    [[ "$(service_value ".environment.${obsolete} // empty")" == "" ]] \
        || fail "${obsolete} must not override server-owned environment routing"
done
[[ "$(service_value '.environment.DATA_EXPLORER_UPLOADER_URL')" == "https://uploader.braingeneers.gi.ucsc.edu" ]] \
    || fail "data-explorer metadata-repair links must use the promoted uploader hostname"
[[ "$(service_value '.environment.DATA_EXPLORER_UPLOADER_API_URL')" == "http://uploader:8000" ]] \
    || fail "collection revisions must use the trusted internal Uploader API"
[[ "$(service_value '.depends_on["uploader"] // empty')" == "" ]] \
    || fail "collection authoring must not create a reciprocal startup dependency"
[[ "$(service_value '.environment.DATA_EXPLORER_MQTT_TOPIC')" == "workflows/launch" ]] \
    || fail "data-explorer must use the generic Workflows MQTT launch ingress"
[[ "$(service_value '.environment.DATA_EXPLORER_DANDI_DISPATCH_GRACE_SECONDS')" == "300" ]] \
    || fail "data-explorer must reconcile ambiguous MQTT acknowledgement before retry"
[[ "$(service_value '.depends_on["sql-db"].condition')" == "service_healthy" ]] \
    || fail "data-explorer must wait for shared sql-db health"
[[ "$(service_value '.depends_on["mqtt"] // empty')" == "" ]] \
    || fail "data-explorer must remain startable while the optional MQTT integration is unavailable"
[[ "$(service_value '.depends_on["workflows-backend"] // empty')" == "" ]] \
    || fail "data-explorer must not use Workflows status integration as a startup dependency"
[[ "$(service_value '.depends_on["data-lifecycle"] // empty')" == "" ]] \
    || fail "data-explorer must not depend on the retired lifecycle website"

if jq -e '.services["data-lifecycle"]' <<<"${compose_json}" >/dev/null; then
    fail "retired data-lifecycle web service must be absent"
fi

[[ "$(service_value '.environment.DATA_EXPLORER_PUBLIC_URL')" == "https://data-explorer.braingeneers.gi.ucsc.edu" ]] \
    || fail "Campaign review links must use the hosted Data Explorer origin."
[[ "$(service_value '.environment.DATA_EXPLORER_NOTIFICATION_SERVICE_URL')" == "http://notification-service:8000" ]] \
    || fail "Campaign milestones must use the internal Notification Service."
[[ "$(service_value '.depends_on["notification-service"] // empty')" == "" ]] \
    || fail "Notification outages must not prevent Data Explorer startup."

echo "Data Explorer Compose contracts are valid."
[[ "$(service_value '.environment.DATA_EXPLORER_DANDI_BATCH_SAFETY_ENABLED')" == "true" ]] || fail "DANDI batch safety must be enabled."
[[ "$(service_value '.environment.DATA_EXPLORER_WORKFLOWS_QUIESCENCE_TIMEOUT_SECONDS')" == "30" ]] || fail "Writer evidence requires a separate 30 second deadline."
worker="$(service_value '.environment.DATA_EXPLORER_DANDI_GUARDED_WORKER_IMAGE')"
[[ "${worker}" == braingeneers/dandi-publication:* ||
   "${worker}" == "hschweiger15/dandi-publication:0.6.13@sha256:309d5b6f97e82bd08b442833f288827420effb187a68cb580f284e1d075ab8ea" ]] || fail "Pin the guarded DANDI worker."
[[ "$(jq -r '.services["workflows-backend"].environment.DATA_EXPLORER_INTERNAL_URL' <<<"${compose_json}")" == "http://data-explorer:8000" ]] || fail "Workflows must use internal DANDI admission."
jq -e '.services["service-proxy"].volumes[] | select(.target == "/etc/nginx/vhost.d/data-explorer.braingeneers.gi.ucsc.edu" and .read_only == true)' <<<"${compose_json}" >/dev/null || fail "Mount the Data Explorer internal-route edge denial."
