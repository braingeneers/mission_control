# Mission Control service logs

[Open the log viewer](https://service-logs.braingeneers.gi.ucsc.edu/) with your
Braingeneers sign-in. A standard service-account JWT also works with the API.
Search by literal text, time window, and Docker stream. The console displays
logs in chronological order, with highlights and optional surrounding lines
for search matches. Use **Wrap lines** for long output. Copy the page URL to
share the selected service, applied filters, and console display settings.
Shared URLs include any applied search text.
The [agent reference](../skills/mission-control-services-management/references/service-logs.md)
covers the read-only HTTP API.

## Collection and access

An offline collector discovers services from the active Compose project's
Docker container labels. It includes stopped containers still present in
Docker and skips Compose one-off jobs and other projects. New services appear
after the next collection. **Refresh** updates both the service list and the
current log view.
Every 30 seconds it tries to refresh the latest 1,000 entries per service
from up to four containers per service. Docker's logging driver and rotation
policy determine the available history. Recreating a source container can
remove its earlier history from the next snapshot. TTY streams are marked
`combined`. Services share a bounded snapshot budget. Large messages and
busy services can have less retained history, and snapshots older than three
minutes are withheld. The viewer reports incomplete or unavailable collection.

Only the collector mounts the Docker socket. A read-only socket bind still
confers Docker daemon privileges, so the collector runs without a network or
listener and accepts no user input. The unprivileged viewer reads snapshots
from a dedicated read-only tmpfs mount. The viewer shares its internal network
with `service-proxy` and checks that incoming UI and API requests come from
that proxy. The standard CILogon/Auth0 proxy authentication grants access
to the UI and API.

The collector masks common credential formats and query strings on OAuth2
Proxy callbacks, Keycloak broker callbacks, and Keycloak login actions.
Masking applies to snapshots, while Docker retains the original logs according
to its logging policy. Use diagnostic search terms because the proxy can
record searches in its access log.

## Build and test

```bash
make test
make service-logs-build
make service-logs-push
```

Build from a clean commit. Use a new version tag for each release and update
the shared Compose pin with the published digest. Both processes run from the
same image.

## Enable or update on the server

The `service-logs` Compose profile is opt-in.

For first-time setup, attach the running proxy to the isolated ingress network
before starting the viewer. The new container's start event triggers normal
nginx-proxy discovery.

```bash
git pull --ff-only
docker compose --profile service-logs pull service-logs service-logs-collector
docker compose --profile service-logs up --no-start --no-deps service-logs
logs_container=$(docker compose --profile service-logs ps --all --quiet service-logs)
logs_network=$(docker inspect \
  --format '{{range $name, $_ := .NetworkSettings.Networks}}{{println $name}}{{end}}' \
  "$logs_container")
if [ "$(docker network inspect \
  --format '{{range .Containers}}{{if eq .Name "service-proxy"}}attached{{end}}{{end}}' \
  "$logs_network")" != attached ]; then
  docker network connect --alias service-proxy "$logs_network" service-proxy
fi
docker compose --profile service-logs up -d --no-deps service-logs-collector service-logs
```

Compose declares the network for future proxy recreations. The live attachment
preserves the current proxy container. A later `docker compose up` targeting
the proxy can recreate it to adopt the updated Compose definition. A fresh
stack started with the profile attaches the proxy through Compose. For later
log service updates, pull and recreate the two log components. Use the same
Compose project name as the source services. Both containers print a startup
message to their Docker console logs.

Verify HTTPS after certificate issuance. Check that an anonymous request is
redirected to sign-in and that a signed-in browser and a standard service-account
JWT can list services and search a known service such as `workflows-backend`.
Compare a recent harmless line with `docker compose logs` on the host. The viewer health check covers HTTP
availability. Use the per-service snapshot timestamp and status to verify
collection.
Stop both log components to disable the service. The snapshots are discarded
when their tmpfs volume is unmounted.
