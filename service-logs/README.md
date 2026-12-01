# Mission Control service logs

[Open the log viewer](https://service-logs.braingeneers.gi.ucsc.edu/) with your
Braingeneers sign-in. Operators grant access to specific readers and services.
Search the latest snapshot by literal text, time window, and Docker stream.
The [agent reference](../skills/mission-control-services-management/references/service-logs.md)
covers the read-only HTTP API.

## Collection and access

An offline collector queries the local Docker Engine for containers bearing
the active Compose project's label and a selected service's label. It includes
stopped containers still present in Docker and skips Compose one-off jobs.
Every 30 seconds it tries to refresh the latest 1,000 entries per service
from up to four containers, newest first. Docker's logging driver and rotation
policy determine the available history. Recreating a source container can
remove its earlier history from the next snapshot. TTY streams are marked
`combined`. Long messages and byte-heavy snapshots are bounded, and snapshots
older than three minutes are withheld. The viewer reports incomplete or
unavailable collection.

Only the collector mounts the Docker socket. A read-only socket bind still
confers Docker daemon privileges, so the collector runs without a network or
listener and accepts no user input. It writes each snapshot atomically to a
dedicated, bounded tmpfs volume. The unprivileged web container mounts it
read-only. The viewer has a separate internal network shared only with
`service-proxy`. It checks the source address of the proxy connection before
accepting the identity headers set by the shared OAuth route. The web container
has no Docker socket, credentials, or published port.

Treat console output as sensitive even after masking common credential
formats. Review each service's log content before enabling it and grant access
only to intended readers. Credentials and private data in arbitrary formats
can still appear in logs. Searches are GET requests, so the shared proxy can
record search terms in its access log.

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

The `service-logs` Compose profile is opt-in. In the operator-managed Compose
environment (for example, the server's local `.env`), set the following.

| Variable | Value |
| --- | --- |
| `SERVICE_LOGS_SERVICES` | Comma-separated Compose service keys, up to 12. Start with one reviewed source such as `workflows-backend`. |
| `SERVICE_LOGS_READER_EMAILS` | Comma-separated exact institutional email addresses of approved browser users, matched case-insensitively. |
| `SERVICE_LOGS_READER_SUBJECTS` | Comma-separated exact opaque IDs from the proxy's `X-User` for approved service accounts. OAuth2 Proxy uses the token's subject for the standard client-credentials JWT. Approve a shared subject only if every holder should have the same log access. |

Empty source and reader lists enable no collection and grant no access.
Every approved reader can access all configured sources. Keep credentials
out of these settings. Configure opaque principal IDs only, without pasting
any token into configuration or chat.

```bash
git pull --ff-only
docker compose --profile service-logs pull service-logs service-logs-collector
docker compose up -d --no-deps --pull never service-proxy
docker compose --profile service-logs up -d --no-deps service-logs-collector service-logs
```

The first rollout recreates the shared proxy to attach it to the isolated
ingress network. This can briefly interrupt hosted ingress. For later
application-only updates, pull and recreate just the two log components.
Restarting either log component alone leaves source containers running.
Use the same Compose project name as the source services.

Verify HTTPS after certificate issuance. Check that an anonymous request is
redirected to sign-in, an authenticated unlisted identity gets HTTP 403, and
an approved browser and approved service-account JWT can list and search an
enabled service. Compare a recent harmless line with `docker compose logs`
on the host. The viewer container's health check covers HTTP availability.
Use the per-service snapshot timestamp and status to verify collection.
Stop both log components to disable the service. The snapshots are discarded
when their tmpfs volume is unmounted.
