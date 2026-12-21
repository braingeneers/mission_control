# Adding and maintaining web (and other) services in `braingeneers` infrastructure

## Basic usage:
Prerequisite: 
1. Log into our server: `braingeneers.gi.ucsc.edu`, see the [permissions page](https://github.com/braingeneers/wiki/blob/main/shared/permissions.md)
for access, then clone the repo into your home directory on `braingeneers` server as shown below.
2. Copy the NRP Kubernetes config file for service accounts to your home directory under `~/.kube/config`. [Download config file here](https://service-accounts.braingeneers.gi.ucsc.edu/static/config). This file allows the services to access our namespace secrets, which is where we store all our credentials files.

```bash
# clone the repo
> git clone git@github.com:braingeneers/mission_control.git
> cd mission_control
```

## Using Codex for service deployment work

When you want Codex to help add, update, deploy, or troubleshoot a lab service in this repo, ask it to use the `mission-control-services-management` skill. The skill is intended for developers working with `mission_control` services on `braingeneers.gi.ucsc.edu`.

Use this skill for work involving:

- private web services behind the default browser authentication
- intentionally public web services with host-specific `service-proxy` overrides
- headless or direct-port services that should not be routed through the web proxy
- MCP services that need bearer-token forwarding and backend token validation
- outbound Slack and email notifications through the shared notification service
- Kubernetes secret wiring through `secret-fetcher` and `/secrets`
- published container image workflows, including service `Makefile` build, push, local-test, and shell targets
- targeted service pull, recreate, log, and status checks for conservative deploys

The skill first selects the required evidence or action surface: protected HTTPS
API, Data Explorer content API, rendered browser UI, operator-run server command,
or implementation change. It then inspects only the matching Compose, proxy,
service, wiki, and focused reference sources under
[`skills/mission-control-services-management/`](skills/mission-control-services-management/).
Developers should have GI server access, Braingeneers GitHub access, NRP
namespace access for secret-related work, and registry credentials when
publishing custom images.

The skill source is [`skills/mission-control-services-management/SKILL.md`](skills/mission-control-services-management/SKILL.md).

Before committing changes to Compose or `service-proxy`, run the complete local
configuration gate:

```bash
make test
```

This validates the Compose model, nginx authentication and identity-header
inheritance, the notification-service routing and outbound-mail contracts,
and the production/development bucket and immutable-image contracts.

## Manage individual services

You can also start and stop a single services, this is the normal case so you don't 
interfere with other running services, it's perfectly safe to do this while other services are running:

The name `my_service` is defined in the `docker-compose.yaml` file under `services:`
for example `mqtt`, `notification-service`, etc. are services in the `docker-compose.yaml` file

```bash
# Restart a service (cleaner than using docker compose restart)
docker compose up -d --force-recreate --pull always my-service

# Stop (remove) a specific service
docker compose rm -sf my-service

# Pull the latest image for a specific service
docker compose pull my-service

# Start a specific service in the background (removed -d, detached, to see logs in the foreground, useful during testing)
docker compose up -d my-service

# See a list of all braingeneers service names (these are defined in the docker-compose.yaml file but can be quickly listed with a double tab)
docker compose up -d <tab><tab>

# See logs for a specific service
docker compose logs my-service

# See process status for all services
docker compose ps
```

## Search service console logs

The opt-in [Service Logs viewer](https://service-logs.braingeneers.gi.ucsc.edu/)
and read-only API let callers authenticated by the shared proxy search recent
console output from services in the Mission Control Compose project.
See [operator setup and API guidance](service-logs/README.md).

## Docker maintenance

The independent `docker-maintenance` service removes unused images created more
than fourteen days ago and checks shared storage every five minutes. Critical
conditions go to `#braingeneers-helpdesk` through notification-service; routine
results stay in container logs. It never prunes containers or volumes. Its Docker
socket mount is a deliberate privileged infrastructure exception; no host cron
or daemon configuration changes are needed. See
[`docker-maintenance/README.md`](docker-maintenance/README.md) for policy, tests,
deployment, and the required filesystem placement verification.

## Scheduled data lifecycle backup

The AWS/Glacier backup pipeline has been onboarded as the
`braingeneers-data-lifecycle-backup` Nextflow workflow in the `workflows`
repository. Workflows launches each pipeline stage as a Kubernetes Job, keeps
at most one backup run active, and publishes durable run artifacts under
`s3://braingeneers/services/data-lifecycle/runs/`.

The intended production schedule is 9:00 PM America/Los_Angeles on Monday,
Tuesday, and Friday with overlap handling set to `skip`. Manage this schedule
from the Workflows **Schedules** page.

Each successful backup advances the small
`s3://braingeneers/services/data-lifecycle/latest-backup-state.json` manifest
only after its immutable run bundle is complete. Data Explorer rebuilds a local
SQLite status projection from that evidence, and the separate monthly Data
Retention Policy Report consumes the same pointer. Neither consumer performs a
live Glacier inventory query.

Data Explorer keeps dataset management subordinate to normal browsing. One
collapsed panel groups backup coverage, the active online cleanup date, and
live DANDI publication state. Plain-language controls can keep an atomic
dataset or individual file online longer with a zero-byte
`DATA_LIFECYCLE_RETENTION` marker and can create or reverse a folder
`NOBACKUP`. The marker's Ceph `LastModified` is authoritative and user data is
never self-copied. Cleanup removes only the active S3 copy after its Glacier
backup is confirmed; the Glacier archive remains restorable, and Data Explorer
does not perform cleanup itself. The `local` volume holds only a disposable,
restart-persistent index; immutable request/result audits remain in S3.

Storage help follows the current selection's available controls. Sources
outside the policy show a coverage message and a link to the policy documentation
without cleanup or action instructions; loading and unavailable states hide that
guidance as well.

Mission Control owns the registry image source and lifecycle policy in
[`data-lifecycle/`](data-lifecycle/). The Nextflow source and catalog
definitions remain in the sibling `workflows` repository. Build, test, and
publish the task image from this repository:

```bash
make data-lifecycle-build
make data-lifecycle-test
make data-lifecycle-push
```

The retired Data Lifecycle review website is not a Compose service. Data
Explorer is the sole user interface for retention renewal and `NOBACKUP`.

## Data Explorer DANDI publication

Bounded agent batches use Data Explorer migration `0007_dandi_batch_safety` and
guarded worker 0.6.5 / workflow 0.7.4. Researchers approve exact additions, source
byte caps and expiry under **Batch approvals & history**; public drafts need an
immediate-exposure acknowledgement. Failure pauses approval even if fresh evidence
proves the worker never started and releases the collection gate. Agents cannot
approve/resume campaigns, clone a privileged DANDI run, or authorize public access
or a DOI. The history and JSON export retain actors, decisions and immutable proof.

This coordinated update needs Data Explorer, Workflows backend and service-proxy
recreation after pulling their pinned images/configuration. Finish active DANDI
work and pause new submissions during cutover; bring up the proxy denial and guarded
Workflows support before the new app accepts requests. `/internal/dandi/` must return
404 at the HTTPS edge, including for authenticated callers. The backend calls
`http://data-explorer:8000/internal/dandi/admit` on `braingeneers-net`; no extra
credential or reciprocal startup dependency is needed. Keep the configured guarded
worker image identical to the server-owned workflow catalog pin. Never downgrade
the database after campaign data exists. Routine operator handoffs belong in chat.

Data Explorer explains publication in two steps: prepare a DANDI draft from an
exact NWB selection, then publish a fixed version with release notes. Users can
choose raw ephys and derived spike/telemetry NWBs, create a public or private
(embargoed) draft, update its files, and review it on DANDI. Public drafts are
visible before publication; **Make draft public** changes private access
irreversibly without publishing a version. Publication requires an OPEN Valid
draft, and the panel explains unmet requirements beside the button. It displays
the Dandiset, validation/access states, workflow outcome, every known DOI, and
the source NWBs represented by each immutable version. The existing Sandbox
badge identifies the current DANDI instance.

The **Publication target** selector has a **?** hover tooltip, also available on
keyboard focus or tap, explaining separate dataset drafts and shared collections.
Raw and sorted targets are separate shared Dandisets for original recording NWBs
versus spike-sorted and other derived NWBs; a dataset can contribute to both.
Selecting a target opens its controls without sorting or uploading files;
uploads, publication, and access changes require separate confirmation.
Collection publication and public-access actions apply to the entire collection.

First-time drafts start with no files selected. When saved metadata supports it,
the picker opens **By experiment**, with Braindance recordings grouped by chip
and experiment or standard ephys recordings/wells grouped by experiment. Each
row offers independent raw and spike/telemetry choices and expands to show exact
files. **All files** preserves the same selection in the raw/derived/other picker;
unknown groupings remain available there or under **Ungrouped files**. A fixed
footer summarizes selected recordings/wells, exact file counts, and source size.
Updates and retries restore the last submitted file selection even after partial
failures; new files remain unchecked. Missing or unmapped prior choices require
acknowledgement before proceeding. These changes need only the pinned Data
Explorer image and no database migration or workflow change.

Active DANDI requests update automatically every 15 seconds for the first two
minutes after submission, then every minute. The UI shows elapsed time, rough
timing guidance, and clear completion or failure messages, with no separate
publication refresh button. Checks pause in hidden
tabs and resume on return; leaving the page does not cancel the workflow. Failed
checks preserve the last state and retry with backoff, while expired authentication
offers sign-in. Terminal immutable results stop polling; pending DANDI validation
is explicitly unconfirmed and linked to DANDI for review. Browser status-check
time is separate from the last DANDI snapshot time.

`DATA_EXPLORER_UPLOADER_URL` points to
`https://uploader.braingeneers.gi.ucsc.edu`. Metadata-repair links open the
selected dataset there and focus an optional authoring `field`. The promoted
uploader uses `PROD=true`, so ephys links address the production bucket.

Shared Dandisets use independent Uploader collection-details workspaces under
`COLLECTION_METADATA_DIR=/replicated/uploader/collection-metadata`. Preserve this
backed-up state and the existing template/announcement paths. Data Explorer reads
saved revisions through `DATA_EXPLORER_UPLOADER_API_URL=http://uploader:8000`;
Uploader imports verified inspection seeds through
`DATA_EXPLORER_INTERNAL_URL=http://data-explorer:8000`. Both integrations are
optional at startup and use the trusted internal network. Saving collection
details does not update DANDI until reviewed in Data Explorer.

The initial general-collection installation requires Data Explorer migration
`0005_general_dandi_collections`, publication worker `0.4.1`, and both DANDI
workflow definitions `0.5.1`. Publish the worker, refresh the paired definitions,
drain publication gates, archive the schema, and recreate Uploader and Data
Explorer outside active uploads. Follow
[the rollout procedure](https://github.com/braingeneers/data-explorer/blob/main/docs/dandi-collections-rollout.md).

Interrupted shared uploads now have human-reviewed recovery in Data Explorer.
The October 9 release pairs Workflows `20261009-0810a9ee6375`, Data Explorer
`20261009-9cba05309fb5`, worker `0.5.0` and workflow `0.6.0`. Install Workflows
support first, then archive the Data Explorer schema and recreate the app for
additive migration `0006_dandi_recovery`. Existing conflict gates are preserved.
Agents prepare a read-only check and share its review link; a signed-in
researcher approves it in Data Explorer. Recovery restores proven provenance
and releases the gate, after which uploads need a fresh reviewed plan. Use the
[staged recovery rollout](docs/dandi-recovery-rollout.md); no manual DANDI login,
SQL gate edits or automatic mutation retries are part of this feature.

The missing-result extension uses worker `0.6.4` and workflow `0.7.3` and keeps
migration `0006_dandi_recovery`. It can reconstruct an upload that never saved
its final report from the immutable request, complete journal and live draft,
with the same researcher approval. Publish the worker and reload the catalog
before updating Data Explorer. Existing recovery installations need only a
targeted Data Explorer pull/recreate; no database migration or Workflows service
restart is added. Verify hosted health and preserve existing gates until each
approved recovery applies. Give routine operator instructions directly in chat.

The service owns a `data_explorer` schema in shared `sql-db`. Its entrypoint
runs Alembic before FastAPI and keeps SQLAlchemy table auto-create disabled.
Unique immutable request and result objects live beneath
`s3://braingeneers/services/data-explorer/dandi/<sandbox|production>/`. Data Explorer sends
schema-v2 launch messages to the optional Workflows MQTT ingress and reconciles
request IDs through the internal Workflows API. It has no Compose dependency on
MQTT or Workflows, so either integration can recover independently.

The credential-bearing `dandi-publication` task runs on NRP from the sibling
`workflows` catalog. Data Explorer itself never receives a DANDI API key. The
workflow expects the existing `s3-credentials` Secret keys `access_key` and
`secret_key`, plus the operator-owned `dandi-api-key` Secret. Its selected target
chooses data key `dandi-sandbox-api-key` or `dandi-api-key` together with fixed
origins and manifest namespace. Secret creation and changes
remain operator-owned.

Worker 0.6.8 / catalog 0.7.8 uses the qualified bulk S3 watchdog while preserving
the scientific materializer. Keep its immutable worker digest synchronized with
`DATA_EXPLORER_DANDI_GUARDED_WORKER_IMAGE`; changing an app default alone does not
replace this environment override. The paired Workflows images retain launcher
evidence and advertise `dandi_failure_evidence: 1`. Data Explorer adds forward-only
migration `0010_dandi_infra_recovery` and an optional, default-off researcher
consent for bounded recovery of proven infrastructure interruptions. Existing
approvals do not inherit it; unknown, resource and scientific failures still need
review.

For this coordinated cutover, verify that future campaign dispatch is paused.
If it is still active, have the researcher pause future batches while allowing an
admitted batch to finish; do not repeat that action for an already-paused failure.
Then activate and verify the matching Workflows catalog/backend capability before
recreating Data Explorer.
The normal entrypoint applies its migration; preserve schema and approval history
rather than downgrading. No Uploader, proxy, notification-service or Secret update
is required. Complete representative Sandbox acceptance and obtain fresh exact
remaining-work consent before resuming with the new option. See the
[worker qualification](https://github.com/braingeneers/workflows/blob/main/workflow-sources/dandi-publication/docs/worker-0.6.8-release.md)
and [owning campaign procedure](https://github.com/braingeneers/data-explorer/blob/main/docs/dandi-campaign-rollout.md).

Uploader metadata is frozen through a revision-scoped exact NWB projection
index. The workflow uploads a source NWB directly when it already matches that
projection; otherwise it writes a self-contained metadata-enriched copy below
`s3://braingeneerscache/data-explorer/dandi/materialized/v1/` and uploads from
there. Canonical NWBs are never rewritten. The cache bucket's 90-day lifecycle
removes temporary copies, while Data Explorer retains source, projection,
validation, materialization, and DOI-content provenance.

After publishing the aligned Data Explorer, Uploader, and worker images, update
the checked-out `workflows` repository and use the Workflows definition refresh;
the workflow services do not need a restart for a local-source definition
change. Recreate only the affected Compose application services:

```bash
docker compose pull uploader data-explorer
docker compose up -d --no-deps --force-recreate --wait uploader data-explorer
docker compose ps uploader data-explorer
docker compose logs --tail=200 uploader data-explorer
make verify-uploader-deployment SERVICE=uploader
```

## Replicated volume backup

`replicated-volume-backup` is a headless Mission Control infrastructure
service. Every day at 2:00 AM America/Los_Angeles it copies new and changed
files from the shared read-only `replicated` volume to
`s3://braingeneersdev/services/replicated/`. It never deletes destination
objects and excludes dot-prefixed and `*.tmp` incomplete files.

The registry-published image and its scripts live in
[`replicated-volume-backup/`](replicated-volume-backup/). It reads the existing
`prp-s3-credentials/credentials` file from `secret-fetcher`; no additional
Kubernetes Secret is required. Lock and status files live under
`local:/local/replicated-volume-backup`, and the service is unhealthy when no
successful sync has been recorded in the last 36 hours.

Build, test, and publish the image from this repository:

```bash
make replicated-volume-backup-test
make replicated-volume-backup-push
```

Run a manual sync when validating or recovering this service:

```bash
docker compose pull replicated-volume-backup
docker compose run --rm replicated-volume-backup sync
docker compose up -d --force-recreate replicated-volume-backup
docker compose ps replicated-volume-backup
docker compose logs --tail=200 replicated-volume-backup
```

Routine updates target only this service:

```bash
docker compose pull replicated-volume-backup
docker compose up -d --force-recreate replicated-volume-backup
docker compose ps replicated-volume-backup
docker compose logs --tail=200 replicated-volume-backup
```

## Shared SQL database service

`sql-db` is the shared internal SQL database service for Mission Control
applications. It is not published outside the Docker network and uses public
default credentials as an internal compatibility guard, not as a security
boundary:

```bash
POSTGRES_DB=services
POSTGRES_USER=services
POSTGRES_PASSWORD=services
```

Clients join `braingeneers-net`, wait for the `sql-db` health check, and own
a normalized application-named schema in the shared `services` database. They must
configure their connection and migration tooling to use that schema instead of
creating tables in `public`.

The sql-db image makes an unconfigured default connection fail closed with no
current schema, while schema-aware client connections override that default.
This guardrail is installed automatically for fresh clusters. It must not be
applied to an existing database until every client selects its owned schema and
`public` contains no application relations; see the sql-db guide for the backup,
verification, rollout, and rollback procedure.

`sql-db` stores active database files under `local:/local/sql-db`. Its image
runs a daily backup at 08:00 UTC and writes one custom-format dump per day to
`replicated:/replicated/sql-db/postgres` using 30 rolling filename slots. Older
slots are overwritten by filename rather than deleted.

See [`sql-db/README.md`](sql-db/README.md) for schema provisioning, connection
URLs, Compose wiring, migrations, backup/restore, and troubleshooting.

Deploy or refresh only the shared database service on
`braingeneers.gi.ucsc.edu`:

```bash
docker compose pull sql-db
docker compose up -d --force-recreate sql-db
docker compose logs -f sql-db
```

## Notification service

`notification-service` is the shared Slack conversation and outbound email API
for services and agents. Compose peers call `http://notification-service:8000` directly.
External callers use `https://notifications.braingeneers.gi.ucsc.edu` through
the normal authenticated proxy, which accepts existing service-account JWTs and
signed-in browser sessions. The application does not implement another bearer
token scheme and does not use PostgreSQL or MQTT.

Agents discover bot-joined conversations with `GET /v1/slack/conversations`,
confirm participants through `/{channel_id}/members`, and read bounded
`/{channel_id}/history` or `/{channel_id}/replies` pages under that same prefix.
Bot membership controls access for all authenticated callers. Slack replies
should stay concise, with detailed results linked when possible.
Slack delivery is synchronous through `POST /v1/slack`, supports channel IDs or
direct delivery to stable user IDs, and exposes `GET /v1/slack/destinations`
for friendly user and joined-channel pickers. Email is accepted with
`POST /v1/email` into the persisted outbound Postfix queue. The email endpoint
supports plain text, an optional HTML alternative, and bounded uploads; all mail
uses `notifications@braingeneers.gi.ucsc.edu`. See the
[service README](https://github.com/braingeneers/notification-service#readme),
[user documentation](https://github.com/braingeneers/wiki/blob/main/api_data/notification-service.md),
and
[`skills/mission-control-services-management/references/notifications.md`](skills/mission-control-services-management/references/notifications.md)
for the complete contracts and examples.

Two operator-owned Kubernetes Secrets provide the notification credentials:

- `slack-token-braingeneersbot-gi`, key
  `slack-token-braingeneersbot-gi`: the `braingeneersbot` token installed in
  the `ucsc-gi` Slack workspace. Mission Control configures the API to read
  `/secrets/slack-token-braingeneersbot-gi/slack-token-braingeneersbot-gi`.
- `notification-service`, key `dkim-private-key`: the private key for selector
  `notifications` and domain `braingeneers.gi.ucsc.edu`.

The Slack endpoint alone returns `503` while its token is absent. The mail relay
waits without sending unsigned mail while its DKIM key is absent; the API and
Slack channel remain independently healthy. Secret creation and replacement
are operator-owned, and secret values must not enter this checkout or logs.

The deployed outbound identity is:

- A and PTR: `braingeneers.gi.ucsc.edu` / `128.114.198.51`
- SPF: `v=spf1 ip4:128.114.198.51 -all`
- DKIM selector: `notifications` at
  `notifications._domainkey.braingeneers.gi.ucsc.edu`
- DMARC: `v=DMARC1; p=none` at `_dmarc.braingeneers.gi.ucsc.edu`

The server must retain outbound TCP 25 access. No inbound SMTP port, inbox, or
MX record is required; delayed bounce processing is out of scope. The DKIM
public record must match the operator-owned private key but is intentionally
not copied into this repository so key rotation does not leave stale docs.

Deploy or refresh only the notification components:

```bash
docker compose pull notification-mail-relay notification-service
docker compose up -d --force-recreate notification-mail-relay notification-service
docker compose ps notification-mail-relay notification-service
docker compose logs --tail=200 notification-mail-relay notification-service
docker compose exec notification-mail-relay postqueue -p
```

Recreate `service-proxy` only when its configuration changes. After initial
deployment or credential/DNS rotation, use `#braingeneers-test` and a controlled
email recipient for acceptance. Slack must return `200 delivered`; email must
return `202 queued`, arrive, and show `spf=pass`, `dkim=pass`, and `dmarc=pass`
in `Authentication-Results`.

The existing MQTT↔Slack `slack-bridge` remains a separate integration for its
current publishers and inbound consumers. It has no scheduled retirement and is
not the default interface for new direct notification callers.

## Workflows web service

The `workflows` service serves https://workflows.braingeneers.gi.ucsc.edu as a
private web app behind the shared browser authentication and SSL proxy. The
frontend and backend images are built and pushed from the `workflows`
repository. The immutable deployed image tags are recorded in
`docker-compose.yaml` rather than duplicated here.

The protected production route has been validated to provide the authenticated
user's usable email in `X-Email`. In the same deployment, `X-User` contains an
opaque CILogon subject and the other configured identity headers are empty.
Workflows therefore uses only `X-Email` for browser action attribution. This is
authoritative only because the private proxy overwrites the header; prod-local
and other no-proxy requests may omit it, in which case Workflows records the
friendly initiator `User`. Do not add identity-header debug logging: these
values are user information and the production behavior is now documented.

The backend uses the shared `secret-fetcher` volume. It expects:

- `/secrets/prp-s3-credentials/credentials` for S3 access.
- `/secrets/kube-config/config` for Kubernetes launch and run monitoring.
- `/secrets/github-readonly/braingeneers-runtime-readonly.private-key.pem` for read-only workflow-definition refreshes from the private Braingeneers GitHub organization. The public App ID is configured directly in Compose as `GITHUB_APP_ID`; the backend exchanges the App ID and secret-mounted PEM for a short-lived installation token and does not store a long-lived Git access token.

The backend uses the shared internal `sql-db` database service and owns the
`workflows` schema. Its production image selects that schema and verifies it
before Alembic migrations or application startup. Ensure `sql-db` is already
running; refresh it separately only when the shared database service changes.

The backend mounts the shared `local` volume at `/local` and stores collected
run diagnostics under `/local/workflows/runs`. These launch-file copies,
Nextflow traces and reports, task logs, resource telemetry, and collection
markers survive backend container recreation but remain disposable. They do
not belong in the backed-up `replicated` volume. Kubernetes continues to use
the PVC-backed `/workspace/runs` path, which can lazily repopulate an older
run's local collected cache while the PVC data remains available.

New workflow drivers and tasks use `flowforge-nextflow-work-west`, a 1Ti
ReadWriteMany NRP west CephFS claim (`rook-cephfs`), selected explicitly by
`WORKSPACE_PVC_CLAIM`. The owning manifest is
`../workflows/web-service/deploy/k8s/pvc.example.yaml`; provision this claim
before recreating the backend with these settings. The old
`flowforge-nextflow-work` claim uses central CephFS and must remain available
for historical run workspaces. When switching claims, existing Jobs keep their
original mounts, so queued runs must be stopped and cloned after that deployment.
Expanding the existing claim preserves its identity and mounts; it does not
require cloning runs. Historical
artifact collectors continue using each run's recorded claim. S3 bucket
endpoints are separate and do not change during this workspace switch.

The backend is also the sole managed MQTT workflow launcher. It subscribes to
the internal `mqtt` service on `workflows/launch` with QoS 1 and applies the
same catalog validation, durable request idempotency, provenance, and
Kubernetes launch path used by the web API. The retired standalone
`nextflow-launcher` service and arbitrary-Git-URL protocol are not deployed.
The retired `mqtt-job-listener`, `job-scanner`, and `maxwell-dashboard`
definitions remain commented in Compose for reference and are not deployed.
MQTT is an optional ingress path, so Workflows has no Compose startup dependency
on the broker; broker availability must not block the web app or API.

Report workflows publish channel-neutral artifacts and do not select Slack
channels, email recipients, or delivery behavior. Workflows schedules own any
number of email and Slack recipients plus per-artifact link or inline delivery.
Those settings are snapshotted when each scheduled run launches and delivered
through the shared `notification-service` after terminal artifact collection.
Workflows intentionally has no Compose startup dependency on it.

The backend also owns the durable schedule runner. Operators can create,
preview, pause, resume, update, and delete schedules at `/schedules`; weekly,
monthly, daily, and five-field cron schedules use explicit IANA time zones.
Each schedule also has shared multiline notes displayed beneath its owner;
existing schedules receive a blank note when the database migration runs.
Missed occurrences are coalesced after downtime, and the configured overlap
policy prevents a scheduled workflow from exceeding its catalog-defined active
run limit. The data-lifecycle workflow is catalog-limited to one active run.

Deploy or refresh the workflows service group on `braingeneers.gi.ucsc.edu`:

```bash
docker compose pull workflows workflows-backend
docker compose up -d --force-recreate workflows-backend workflows
docker compose ps workflows-backend workflows
docker compose logs --tail=200 workflows-backend workflows
```

After deployment, check `/api/admin/system-status` for scheduler health and
confirm the existing Data Lifecycle schedules retain their intended time zone,
overlap policy, and enabled state.

Workflows uses the existing `prp-redis-credentials/credentials` Secret to
enable shared launcher and worker heartbeat protection for qualified new runs.
The deployed default is guard mode, with one hour of renewal grace and a
six-hour quiet observation window. `WORKFLOWS_HEARTBEAT_MODE=observe` enables
observation only and `off` disables new enrollment. The backend status response
reports the actual mode, pinned sidecar image and Redis reachability. See the
[Workflows runtime and recovery contract](https://github.com/braingeneers/workflows/blob/main/web-service/README.md#launch-bundle-storage).

The intended **Data Retention Policy Report** schedule runs on the 15th of each
month at 09:00 in
`America/Los_Angeles`, with overlap set to `skip`. Validate the interactive,
printable, machine-readable, and Slack-ready report artifacts independently of
future notification delivery.

The legacy Data Lifecycle review app is retired. If its stopped container
still exists, remove it before pulling the Compose revision that deletes the
service definition:

```bash
docker compose rm -f data-lifecycle
git pull --ff-only
docker compose pull workflows-backend workflows
docker compose up -d --force-recreate workflows-backend workflows
docker compose ps workflows-backend workflows
docker compose logs --tail=200 workflows-backend workflows
```

The published `braingeneers/data-lifecycle` image remains required by the two
Nextflow workflows even though no long-running Compose service has that name.

The uploader launches saved Recipes through the internal Workflows HTTP API at
`http://workflows-backend:8000`. Recipe visibility and the lab default remain
stored in Workflows and are managed through uploader `/admin`.

The former `uploader-dev` image now runs as `uploader` at
https://uploader.braingeneers.gi.ucsc.edu. Only one uploader service remains;
see [the cutover handoff](docs/uploader-cutover.md) for the one-time stopped-container
cleanup and Data Explorer URL update. Dataset discovery, metadata operations,
and uploads use the production `braingeneers` bucket (`PROD=true`).

Presets and What’s new state retain their existing directories under
`/replicated/uploader-dev/`; the historical path does not imply a second service.
Optional AI metadata prefill reads the NRP LLM key from the shared secret-fetcher
volume at `/secrets/nrp-llm-api-key`. If that secret is unavailable, ordinary
upload and metadata editing remain enabled while only AI prefill is disabled.

Refresh uploader outside active uploads:

```bash
docker compose pull uploader
docker compose up -d --no-deps --force-recreate --wait uploader
docker compose ps uploader
docker compose logs --tail=100 uploader
make verify-uploader-deployment SERVICE=uploader
```

The deployment verifier compares the Compose image reference, the pulled image
ID, the running container image ID, `APP_VERSION`, and `PROD`. It also checks the
selected service's public HTTPS `/api/version` without credentials: the response
must be HTTP 401 JSON with an `authentication_required` code, a request ID, and
no login redirect. Run it after every uploader image or proxy update. A current
app image can still use stale bind-mounted proxy configuration; if the API check
reports a redirect, pull the updated configuration and recreate `service-proxy`
before rerunning the verifier. The check never follows redirects or uses local
curl configuration, and requires `curl` and `jq` on the operator's machine.

If shared Kubernetes secrets such as `prp-s3-credentials` or `kube-config`
were changed, refresh `secret-fetcher` first:

```bash
docker compose up -d --force-recreate secret-fetcher
docker compose logs -f secret-fetcher
```

## Shared local volumes

New services should use the shared Docker volumes `local` and `replicated`
instead of adding service-specific top-level volumes. Each service owns a
directory under the volume root, such as `/local/sql-db` or
`/replicated/sql-db`.

- `local` is restart-persistent local state that may be lost without breaking
  the service permanently. Active file changes belong here.
- `replicated` is for backed-up static files. Services should stage changing
  files in `local` and publish completed artifacts into `replicated`.
- Dot-prefixed temporary publish files in `replicated` should be treated as
  incomplete and ignored by backup tooling.

Uploader stores its versioned template JSON at
`/replicated/uploader-dev/metadata-templates` and announcement content/dismissals
at `/replicated/uploader-dev/whats-new`. Promotion preserves both existing paths
and the shared volume. Atomic renames from dot-prefixed temporary files let the
daily replicated-volume sync copy only complete records.

## Managing all services

This should only be done when the server is rebooted, under normal conditions you will be managing individual services as describe above.

```bash
# Pull latest version of all services
docker compose pull

# Start all services
docker compose up -d

# Stop all services
docker compose down
``` 

## How to Add a New Service

### Step 1: Clone the Repository

Clone the `mission_control` repo where our Docker Compose configuration resides (this command assumes GitHub SSH clone).

```bash
git clone git@github.com:braingeneers/mission_control.git
cd mission_control
```

### Step 2: Edit the Docker Compose File

Open the `docker-compose.yaml` file located in the `mission_control` directory in a text editor.

#### Adding a New Service

Add a new service definition for your container under the `services` section, similar to the existing services. Here is an example service you can start with:

```yaml
  # Describe your service in comments and let other people know who manages it
  your-service:                                                 # give your service a meaningful name, replace "your-service" with something meaningful like "supervisualizer"
    image: jwilder/whoami:latest                                # your docker image name as hosted on Docker Hub (or other image hosting service)
    expose:
      - "8000"                                                  # the port(s) that your service is listening on inside your container
    environment:
      VIRTUAL_HOST: "your-service.braingeneers.gi.ucsc.edu"     # choose an appropriate domain name for your service, for example: your-service.braingeneers.gi.ucsc.edu
      VIRTUAL_PORT: "8000"                                      # same as what you listed in expose
      LETSENCRYPT_HOST: "your-service.braingeneers.gi.ucsc.edu" # same as VIRTUAL_HOST
      LETSENCRYPT_EMAIL: "braingeneers-admins-group@ucsc.edu"   # don't change this
    networks:
      - braingeneers-net                                        # don't change this
```

#### Setting the Virtual Host and LetsEncrypt environment variables

The `VIRTUAL_HOST` & `LETSENCRYPT_HOST` environment variables in your service's definition determine the subdomain your service will be accessible from. For instance, if `VIRTUAL_HOST` is set to `your-service`. Your service will be accessible from `https://your-service.braingeneers.gi.ucsc.edu`. You can choose any valid hostname under the `braingeneers.gi.ucsc.edu domain`. The `VIRTUAL_PORT` defines what port(s) your service listens to. Your service can listen on any port, this is only used internally between the frontend nginx web server and your service.

### Configuring Shared Secrets

**IMPORTANT** Never include credentials in your docker image, that image is public and those credentials will be found and stolen if you do. Credentials are stored in our `braingeneers` namespace in Kubernetes. See the [administration page on the wiki](https://github.com/braingeneers/wiki/blob/main/shared/administrators.md) for more details.

Mount the shared `secrets` volume in services that need fetched credentials.
`secret-fetcher` reads the Braingeneers namespace at startup and writes keys
under `/secrets/<secret-name>/<key>`. Follow
[read-only secret verification](skills/mission-control-services-management/references/secrets.md#verify-before-handoff)
to confirm an existing key before deployment. The refresh procedure there
covers new or rotated keys and verifies the affected consumer.

```text
/secrets/
  ├── prp-s3-credentials/
  │   └── credentials
  └── other-k8s-secret/
      └── other-files
```

You can add the following to your yaml to add this volume, you will see other services in the yaml that use this structure:

```
    volumes:
      - secrets:/secrets
    depends_on:
      secret-fetcher:
        condition: service_healthy
```

#### Using entrypoint-secrets-setup.sh

This is an advanced option.

The `entrypoint-secrets-setup.sh` script wraps the original entrypoint and allows copying files from the dynamic secrets volume to the correct location, as well as exporting environment variables from a specified file. Include this script in the service definition as shown in the example below if you need credentials files moved to the proper location, or environment variables set before launching your process.

Note the use of one or more `--copy` (or `--env`) commands which are processed 
by `entrypoint-secrets-setup.sh` to copy files to the correct location. 
You may use the `--env` option followed by the path to an 
environment file to export variables defined within that file into the 
environment.

Example of `--env` usage:

```bash
--env /secrets/k8s-secret-name/mysecrets.env
```

The above line will export all key-value pairs 
defined in `/secrets/k8s-secret-name/mysecrets.env` as environment 
variables, excluding lines starting with `#`. See the [wiki permissions page](https://github.com/braingeneers/wiki/blob/main/shared/permissions.md) 
on how to maintain kubernetes namespace secrets.

After processing the --copy and --env options, your original entrypoint command is executed with its arguments.

```yaml
services:
  your-service:
    image: your-image:latest
    entrypoint: /secrets/entrypoint-secrets-setup.sh
    command:
      - "--copy"
      - "/secrets/prp-s3-credentials/credentials:/root/.aws/credentials"
      - "--copy"
      - "/secrets/other-k8s-secret/another-file:/path/to/another-file"
      - "--env"
      - "/secrets/k8s-secret-name/mysecrets.env"
      - "original-entrypoint-command"
      - "arg1"
      - "arg2"
    environment:
      VIRTUAL_HOST: "your-service.braingeneers.gi.ucsc.edu"
      VIRTUAL_PORT: "8000"
      LETSENCRYPT_HOST: "your-service.braingeneers.gi.ucsc.edu"
      LETSENCRYPT_EMAIL: "braingeneers-admins-group@ucsc.edu"

    # This section adds the secrets volume to your service, secrets are stored in-memory so they must depend on the
    # secret-fetcher service which populates that volume at startup.
    volumes:
      - secrets:/secrets
    depends_on:
      secret-fetcher:
        condition: service_healthy
```

Use the `--env` option in combination with the `--copy` option as needed to set up the environment for your containerized application.

For unattended `braingeneerspy` services that rely on the shared JWT, use `/secrets/braingeneers-jwt-service-account-token/config.json` for the startup copy:

```yaml
    command:
      - "--copy"
      - "/secrets/braingeneers-jwt-service-account-token/config.json:/usr/local/lib/python3.10/site-packages/braingeneers/iot/service_account/config.json"
      - "python3"
      - "your_app.py"
```

`service-account-jwt-token-refresh` updates the `braingeneers-jwt-service-account-token` Kubernetes Secret daily. The shared volume is a startup snapshot from `secret-fetcher`, and `--copy` takes a second snapshot when the application starts. Before changing token lifetime or retiring a credential, verify that each running consumer can renew independently or receives and loads the updated credential.

### Commit the Changes

After verifying your service works correctly, commit the changes to the `docker-compose.yaml` file back to the `mission_control` repository.

## An Overview of Our Infrastructure

This section describes the automatic service discovery, automatic SSL certificate management, and automatic authentication provided.

We use a reverse proxy (service-proxy) which terminates SSL, maintains certificates automatically, checks user and service-account authentication, 
and provides a secure front end to all our web-services.
The service-proxy auto discovers docker based web-services in our environment based on a few simple environment variables set by the service.
Ordinary private web services inherit authentication from `service-proxy/default`.
Anyone authenticated by the shared CILogon/Auth0 proxy can use these services,
including callers with a standard service-account JWT the proxy accepts.
Add service-specific authorization only when the service has a separate
access rule. A host-specific file under
[`service-proxy/`](/home/davidparks21/myprojects/Braingeneers/mission_control/service-proxy) can override that behavior for intentionally public services such as
[`spikelab.braingeneers.gi.ucsc.edu`](/home/davidparks21/myprojects/Braingeneers/mission_control/service-proxy/spikelab.braingeneers.gi.ucsc.edu). Because `service-proxy`
bind-mounts each host override explicitly in [`docker-compose.yaml`](/home/davidparks21/myprojects/Braingeneers/mission_control/docker-compose.yaml:124), adding a new host override also requires adding the matching volume mount there.

## MCP Services

MCP services are a special case:

- they stay behind the shared `service-proxy` edge and TLS setup
- they do not use the normal browser-oriented `oauth2-proxy` runtime auth flow on `/mcp`
- the MCP backend validates bearer tokens itself as the OAuth protected resource
- the proxy layer must preserve the original `Authorization` header end to end

Use [`docs/mcp-onboarding.md`](/home/davidparks21/myprojects/Braingeneers/mission_control/docs/mcp-onboarding.md)
when adding or updating an MCP service. It defines the standard compose wiring,
proxy override, IAM mount, issuer environment variables, and end-to-end test
steps.

### MCP Broker Host

MCP now also has a dedicated self-hosted broker path under:

- `https://oauth2.braingeneers.gi.ucsc.edu`

This host is intentionally separate from:

- `https://auth.braingeneers.gi.ucsc.edu`

Use the new host for MCP-only OIDC broker work. Leave the existing
`auth.braingeneers.gi.ucsc.edu` flow attached to `oauth2-proxy` and the current
web Auth0 login stack.

Broker artifacts live in:

- [`oauth2-broker/`](/home/davidparks21/myprojects/Braingeneers/mission_control/oauth2-broker)

```mermaid
%%{init: {'flowchart': {'curve': 'basis'} } }%%
flowchart TD
    A["User (Browser) Request"] --> B{Service Proxy\nnginx}
    B -->|auth_request| C{OAuth2}
    C -->|Return 2XX or 40X\nbased on auth session\nor jwt token| B
    B -->|If OAuth2 = 40X| E[Auth0]
    E -->|University and\nother auth providers\nsupported| F[CILogon]
    F --> E
    E -->|Verify User Roles &\nCreate auth session| B
    B -->|If OAuth2 = 2XX| D["All Web Services [1]"]
    
    G[Service Account Request\n`Authorization: Bearer jwt_token`] --> B
    B -->|If OAuth2 = 2XX| H["Service Accounts App [2]"]
    H --> I[Generate JWT via Auth0]

    B <--->|Create and refresh\nSSL certificates| J[Let's Encrypt\nService]

    classDef default fill:#ffffff,stroke:#333,stroke-width:2px,color:#000000;
    classDef proxy fill:#4a90e2,stroke:#333,stroke-width:2px,color:#000000;
    classDef auth fill:#ffd700,stroke:#333,stroke-width:2px,color:#000000;
    classDef service fill:#87cefa,stroke:#333,stroke-width:2px,color:#000000;
    classDef helper fill:#90EE90,stroke:#333,stroke-width:2px,color:#000000;

    class B,C,J proxy;
    class E,F,I auth;
    class D,H service;
```

[1] Examples: https://whoami.briangeneers.gi.ucsc.edu, https://your-service.braingeneers.gi.ucsc.edu  
[2] https://service-accounts.braingeneers.gi.ucsc.edu/generate_token  

## Nginx Reverse Proxy
The `nginx-proxy` is a Docker container running Nginx and `docker-gen`. `docker-gen` generates reverse proxy configurations for Nginx and reloads Nginx when containers are started and stopped. This setup allows us to route incoming requests to different Docker containers (our services), each possibly running a different application, all on the same host machine.

## Shared Secrets Fetcher
The `secret-fetcher` service is a special Docker container that fetches shared secrets from a Kubernetes secret store. It does this on behalf of the other services running in the same Docker Compose setup. The secrets are retrieved when the services are started and stored in an in-memory volume accessible to all services. This ensures that each service has access to the same secrets without requiring them to retrieve the secrets individually. The only requirement is that the user running the Docker Compose stack has access to the Kubernetes namespace containing the secrets.

## Let's Encrypt for SSL Certificates
The LetsEncrypt container automates the creation and renewal of SSL certificates used by the oauth2-proxy. It communicates with the Let's Encrypt service to generate valid certificates for the domains specified via environment variables. The generated SSL certificates are stored in a shared volume and used by the oauth2-proxy to secure the client communication via HTTPS. This streamlines the management of our SSL certificates and enhances the security of our user-facing services.

## Authentication via Oauth2 Proxy / Auth0 / cilogon.org
All requests are first handled by service-proxy (nginx). Service-proxy performs an internal authentication request
against oauth2-proxy, which will check for a valid session or JWT token. Oauth2 proxy returns a 2XX or 40X response
to indicate if the user is authenticated or not. If the user is not authenticated, the request is redirected to Auth0,
and Auth0 forwards to CILogon for authentication. Once the user is authenticated, the user's roles are verified by
Auth0 and an auth session is created. The user is then redirected back to the service-proxy, which performs another
internal authentication request against oauth2-proxy which will now succeed.

The internal authentication subrequest must use `proxy_pass_request_body off`
and clear `Content-Length`. Nginx does not provide the original body to an
`auth_request` subrequest, so retaining its length causes OAuth2 Proxy to wait
for nonexistent bytes and prevents authenticated POST, PUT, or PATCH requests
from reaching their application.

For virtual hosts that inherit `service-proxy/default`, service-proxy maps fields
from the successful authentication response into these application-facing request
headers:

- `X-User`
- `X-Email`
- `X-Groups`
- `X-Name`
- `X-Given-Name`
- `X-Family-Name`
- `X-Preferred-Username`
- `X-Subject`

This list describes the headers configured in `service-proxy/default`; it does not
guarantee that every header has a value. The oauth2-proxy version, identity-provider
claims, and authentication method determine which source fields are returned. A
header whose source field is unavailable may be empty or omitted, so verify the
deployed route before making an application depend on a particular field.

For the current Workflows production route, that verification found a usable
`X-Email`, an opaque CILogon subject in `X-User`, and no values in the remaining
configured identity headers. This observation is deployment-specific rather
than a general guarantee for every service or identity provider.

On the normal authenticated path, service-proxy overwrites these header names with
values from the authentication subrequest and removes the downstream `Authorization`
header after using it for authentication. Public virtual hosts configured with
`auth_request off` do not provide trusted proxy-derived identity, so their backends
must not treat client-supplied identity headers as authenticated user information.
MCP virtual hosts are a separate case: they explicitly strip these identity headers
and preserve `Authorization` so the backend can validate the bearer token itself.

This remains the current browser-oriented web-service authentication path.
MCP-specific broker work under `oauth2.braingeneers.gi.ucsc.edu` is separate and
should not be treated as a change to the existing web flow.

## Service Accounts
JWT tokens are generated by auth0 for service accounts. The service accounts app is used to generate these tokens initially.
Go to https://service-accounts.braingeneers.gi.ucsc.edu/generate_token to generate a token. All HTTP requests must
include the Authorization header with the Bearer token. `braingeneerspy` will handle this automatically except for
the first time, which requires manual authentication: 

```python
python -m braingeneers.iot.authenticate
``` 

That `braingeneerspy` command will
(auto) bootstrap two credentials:

- the existing broad Auth0-backed service-account token from
  `https://service-accounts.braingeneers.gi.ucsc.edu/generate_token`
- a narrower interactive user token from the self-hosted Keycloak broker at
  `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers`

The interactive bridge token is a normal Keycloak-issued OIDC token with a
refresh token. The remote MCP service continues to trust signed bearer-token
claims, not proxy-injected identity headers.

Once the first token bundle is obtained manually:

- the service-account token keeps the current long-lived refresh behavior
- the interactive user token refreshes itself through the standard Keycloak
  token endpoint
- if either token is revoked or its refresh window expires, the user must rerun
  `python -m braingeneers.iot.authenticate`

Bridge-issuer endpoints:

- issuer:
  - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers`
- JWKS:
  - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers/protocol/openid-connect/certs`
- device authorization:
  - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers/protocol/openid-connect/auth/device`
- token endpoint:
  - `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers/protocol/openid-connect/token`

For unattended `mission_control` services that rely on the shared JWT, use the `braingeneers-jwt-service-account-token` startup path above. The publisher, Secret materialization, and application credential reload are separate steps. Verify a protected request after the consumer has adopted the updated token.

## Security considerations
All services exist on an internal docker network named `braingeneers-net`, this is inaccessible to the outside
world and access to it is restricted by the Service Proxy, which checks authentication on every request. Internally
services can communicate over http safely because the Service Proxy is the only entry point to the network.

Service account JWT tokens provide full access to all web services, they expire after 4 months and auto refresh themselves
in `braingeneerspy`, this is an accepted security risk, trading off some security for convenience. 
If a token is compromised all tokens can be revoked in Auth0, however individual tokens cannot be revoked. 

## Best Practices

To ensure security and maintainability:

1. The services are designed to be stateless except for the `~/.kube/config` requirement to retrieve the secrets.
2. Services can rely on the Kubernetes secrets and can access any state files via our standard S3 service at `s3://braingeneers/` or other buckets.
3. Services that need local files should use service-scoped directories under the shared `local` or `replicated` Docker volumes. Mutable files belong in `local`; completed files that should be backed up belong in `replicated`.

### Data Explorer DANDI environments

Data Explorer exposes independent Sandbox and production publication mappings.
Hosted pages default to production via `DATA_EXPLORER_DANDI_DEFAULT_INSTANCE`;
review URLs can explicitly choose Sandbox. API requests must name their environment.
The application owns fixed environment routing; DANDI keys remain in the NRP
publication worker. Keep both Workflows catalog entries at 0.5.1 with worker
`braingeneers/dandi-publication:0.4.1` before enabling new collection intake.
The existing materialization cache is unchanged; preserve historical asset paths,
source/projection provenance, and immutable requests and receipts.

Shared destinations use a durable database registry and independent collection
metadata workspaces in Uploader. Researchers can create shared drafts or explicitly
inspect and adopt existing Dandisets, then contribute mixed eligible NWBs from
each dataset in turn. Saving collection details in Uploader remains local until
a reviewed revision is applied through Data Explorer.

The combined release requires Alembic `0005_general_dandi_collections` and
preserves legacy publication history and both environments. Back up the existing
schema, drain DANDI and GEO publication gates, and follow the
[combined operator cutover](docs/geo-safety-rollout.md) alongside the owning
repository's [collection rollout procedure](https://github.com/braingeneers/data-explorer/blob/main/docs/dandi-collections-rollout.md).
Deploy the paired Workflows images and companion Uploader before recreating
Data Explorer, coordinating outside active uploads and publication work.
Deployment creates no production Dandiset. A plain Compose restart does not
replace images. Do not downgrade or restore earlier archives over new collection
state.

### GEO publication safety rollout

The GEO safety release requires `geo-publication` workflow and official worker
0.2.0, review-bound confirmation, and durable transfer receipts. Data Explorer's
required migration head is `0005_general_dandi_collections`; the GEO safety changes
add no additional migration. Follow the
[staged operator rollout](docs/geo-safety-rollout.md) to
preserve publication gates and history, deploy with GEO intake disabled, verify
the catalog and Uploader, and then restore intake. A direct NRP preview is not
acceptance of the Data Explorer-to-Workflows path. FTP needs explicit approval of
the exact reviewed package; metadata saves, packaging, website submission, and
GSE recording are separate dataset actions.


Automatic DANDI campaign and combined recovery deployment uses the paired
Workflows/Data Explorer pins and additive Data Explorer migrations documented in
[the campaign rollout](docs/dandi-campaign-rollout.md). Existing approvals remain
manual until researcher opt-in; only the operator recreates production services.
