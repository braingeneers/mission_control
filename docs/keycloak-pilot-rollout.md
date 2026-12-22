# Keycloak web sign-in pilot

Run production steps from the Mission Control checkout on the GI server. The
broker upgrade and pilot activation are separate operator changes. The pilot
uses a static page and has no production application routes. Ordinary Auth0
browser login and API token issuance continue throughout this pilot.

## Existing Auth0 JWTs after migration

Switching browser sign-in or new token issuance to Keycloak must leave
every still-valid Auth0 service-account JWT usable on the same routes
with the same permissions. Callers can keep their current token without
signing in again, exchanging it or upgrading their client for the switch.
Keep Auth0 validation available after the browser rollout, including the
issuer, audience and signing keys needed to verify outstanding tokens.
The usual signature, expiry and access checks still apply.

Keep the existing protected `/generate_token` route and its Auth0
client-credentials grant available to callers that already renew there.
Changing browser sign-in does not change the issuer of the next token.
Move a caller to Keycloak only after verifying its new sign-in or workload
credential and a protected request with the replacement token. Never
silently exchange a shared Auth0 JWT for a personal Keycloak identity.

Before each affected host switches, use an existing JWT without browser
cookies to make a protected request. Repeat it with the same token after
the switch and on rollback. Verify the application response and existing
access restrictions. A rejected bearer must never gain access through a
browser session. Record results without credentials. Pause the rollout
if a valid token loses access or gains privileges.

Retiring Auth0 is a separate operator decision. Keep validation while
Auth0 still issues these tokens and through the last outstanding token's
signed expiry. A longer lifetime for new credentials cannot extend the
`exp` of a JWT already issued.

## Preflight with the existing broker running

1. Confirm the broker serves its existing realm's discovery and JWKS through
   verified HTTPS. Record the running broker image and version, and confirm
   direct administrator access. Preserve the existing `braingeneers` realm,
   identity-provider alias, and CILogon registration. The integrated-system
   MCP application was taken offline by the operator. Its runtime checks are
   deferred until the operator brings it back.
2. Take a protected online PostgreSQL custom-format dump for the rehearsal.
   The broker has a dedicated database volume. The shared `sql-db` dump and
   replicated-volume backup do not cover it. Use an operator-owned backup
   location and retain a protected off-host copy. A realm export alone is
   insufficient for rollback.
3. Use the isolated rehearsal below to prove the restore and boot both
   broker versions. The rehearsal has no public ports or production
   database mounts. It checks readiness, realm discovery, and matching
   signing keys. Check live administrator and institutional login separately.
4. CILogon confirmed the web realm's callback on the existing confidential
   registration and retained the earlier callbacks. The realm import uses that
   client ID and its existing `openid email org.cilogon.userinfo` scopes. Verify
   that the pilot hostname resolves to the GI edge.

Read the [Keycloak upgrade
guide](https://www.keycloak.org/docs/26.8.2/upgrading/), the [CILogon OIDC
registration guide](https://www.cilogon.org/oidc), and the [PostgreSQL dump
guide](https://www.postgresql.org/docs/16/app-pgdump.html).

Use the following dump commands for the online rehearsal and repeat them with
a fresh filename after stopping the broker during the upgrade. Set
`broker_backup` to a new file in the protected backup location first.

```bash
umask 077
test -n "${broker_backup:-}" &&
  (set -o noclobber
   docker compose exec -T oauth2-broker-db sh -ec '
    . /secrets/oauth2-broker/oauth2-broker-db.env
    exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc
   ' > "$broker_backup") &&
  test -s "$broker_backup" &&
  docker compose exec -T oauth2-broker-db pg_restore --list < "$broker_backup" > /dev/null &&
  sha256sum "$broker_backup"
```

Before rehearsing, pull the target broker image. The helper also uses the
existing broker and PostgreSQL images already on the host, plus local
`python3` and `openssl`. Run this only against an archive from the lab's
trusted broker. The helper creates an internal Docker network and
disposable scratch containers and storage.

```bash
broker_container=$(docker compose ps --quiet oauth2-broker)
broker_previous_image=$(docker inspect --format '{{.Config.Image}}' "$broker_container")
docker pull quay.io/keycloak/keycloak:26.8.2-3@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3
./oauth2-broker/rehearse-upgrade.sh "$broker_backup" "$broker_previous_image"
```

Share the rehearsal output and whether direct administrator access works.
Keep the archive and its contents in the protected backup location. The
rehearsal restores objects under the scratch owner. Confirm the production
database ownership and grants separately before relying on a production
restore.

## Broker upgrade window

Use a scheduled operator window after the production archive rehearsal
passes and an administrator confirms direct login on 26.4.6. Pull the
published broker pin before running these commands. Keep the broker settings
and realm assignments frozen during the window.

Run in a Bash shell from the GI checkout. The first block prepares the
previous-image override and a private location for the final backup while
the existing broker still runs. Save the printed directory for rollback.

```bash
broker_upgrade_dir=$(umask 077 && mktemp -d "$HOME/.keycloak-upgrade.XXXXXXXX")
broker_backup="$broker_upgrade_dir/keycloak-pre-upgrade.dump"
broker_rollback_override="$broker_upgrade_dir/previous-image.yaml"

(
  set -euo pipefail
  broker_previous_image='quay.io/keycloak/keycloak:26.4.6@sha256:d0d4037f17521a7f06137afd5a0eecb1f977f4ade773ae7755f1ee82cad8a576'
  broker_container=$(docker compose ps --quiet oauth2-broker)
  broker_previous_id=$(docker image inspect "$broker_previous_image" --format '{{.Id}}')
  test "$(docker inspect "$broker_container" --format '{{.Image}}')" = "$broker_previous_id"
  printf 'services:\n  oauth2-broker:\n    image: %s\n' "$broker_previous_image" > "$broker_rollback_override"
  broker_target_image=$(docker compose config --format json oauth2-broker |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["oauth2-broker"]["image"])')
  test "$broker_target_image" = 'quay.io/keycloak/keycloak:26.8.2-3@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3'
  docker compose pull oauth2-broker
  printf 'Upgrade record: %s\n' "$broker_upgrade_dir"
)
```

Proceed only after the first block succeeds. The next block stops only
`oauth2-broker`, validates a final pre-upgrade archive, and recreates
the broker on the published image. A failed backup check starts the old
container again and stops the operation.

```bash
(
  set -euo pipefail
  umask 077
  test -s "$broker_rollback_override"
  test ! -e "$broker_backup"
  docker compose stop oauth2-broker
  if ! (
    set -o noclobber
    docker compose exec -T oauth2-broker-db sh -ec '
      . /secrets/oauth2-broker/oauth2-broker-db.env
      exec pg_dump -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" --lock-wait-timeout=5s -Fc
    ' > "$broker_backup" &&
    test -s "$broker_backup" &&
    docker compose exec -T oauth2-broker-db pg_restore --list < "$broker_backup" >/dev/null &&
    sha256sum "$broker_backup" > "$broker_backup.sha256"
  ); then
    docker compose start oauth2-broker
    exit 1
  fi
  docker compose up -d --no-deps --pull never --force-recreate oauth2-broker
)
```

Keycloak migrates the database on startup. Allow time for startup. Check
the running image ID and readiness, the existing realm's discovery and
JWKS, and direct admin login. Verify the ordinary Auth0 browser redirect
and an authenticated API read. The existing MCP app is offline at operator
direction. Keep its runtime checks deferred.

### Roll back if acceptance fails

Keep the current shell variables or restore `broker_upgrade_dir`,
`broker_backup`, and `broker_rollback_override` from the printed path.
Use the final checksum-verified archive. The procedure restores it to a
clean sibling database and preserves the migrated database under a dated name.
GI preflight verified matching active and template database locale,
encoding and tablespace, with a single owner and default database settings.

```bash
(
  set -euo pipefail
  sha256sum --check "$broker_backup.sha256"
  docker compose stop oauth2-broker
  broker_container=$(docker compose ps --all --quiet oauth2-broker)
  test "$(docker inspect "$broker_container" --format '{{.State.Status}}')" = exited

  broker_restored_db="keycloak_restored_$(date -u +%Y%m%d%H%M%S)"
  broker_retained_db="${broker_restored_db/restored/migrated}"

  broker_psql() {
    docker compose exec -T oauth2-broker-db sh -ec '
      . /secrets/oauth2-broker/oauth2-broker-db.env
      exec psql -X -w -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -v active="$POSTGRES_DB" "$@"
    ' sh "$@"
  }

  docker compose exec -T oauth2-broker-db sh -ec '
    . /secrets/oauth2-broker/oauth2-broker-db.env
    exec createdb -w -U "$POSTGRES_USER" -T template0 -O "$POSTGRES_USER" "$1"
  ' sh "$broker_restored_db"
  docker compose exec -T oauth2-broker-db sh -ec '
    . /secrets/oauth2-broker/oauth2-broker-db.env
    exec pg_restore -w --exit-on-error --single-transaction -U "$POSTGRES_USER" -d "$1"
  ' sh "$broker_restored_db" < "$broker_backup"
  broker_realm_count=$(broker_psql -At -d "$broker_restored_db" \
    -c "SELECT count(*) FROM public.realm WHERE name = 'braingeneers';")
  test "$broker_realm_count" = 1
  broker_psql -d postgres -v restored="$broker_restored_db" -v retained="$broker_retained_db" <<'SQL'
SELECT oid, datname FROM pg_database WHERE datname IN (:'active', :'restored');
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER DATABASE :"active" RENAME TO :"retained";
ALTER DATABASE :"restored" RENAME TO :"active";
COMMIT;
SELECT oid, datname FROM pg_database WHERE datname IN (:'active', :'retained');
SQL
)
```

Before starting the old image, check that the active database has the
restored OID and the retained database has the migrated OID. If the block
disconnects or errors, inspect the names and OIDs before retrying or
starting either broker image. The rename transaction aborts if PostgreSQL
cannot safely rename either database.

```bash
docker compose -f docker-compose.yaml -f "$broker_rollback_override" \
  up -d --no-deps --pull never --force-recreate oauth2-broker
```

Verify the old running image, readiness, discovery, and admin access.
Keep using the protected override for broker operations until the main
pin is reconciled. Preserve the final dump and retained database for
recovery and diagnosis.

## Pilot activation

The original standalone canary ran at revision `d38dc15`. The opt-in profile
now deploys the [accounts console](keycloak-accounts-rollout.md) with the
pilot response retained. Follow that guide when deploying the current profile.

### Create the web realm

In Keycloak Admin Console, choose **Create realm** and upload
[`braingeneers-web-realm.json`](../oauth2-broker/braingeneers-web-realm.json).
Use it to create `braingeneers-web` once. The import creates the empty
`/lab-web` group, the confidential `mission-control-web` client, and a
disabled CILogon provider. It requires PKCE S256, registers the exact pilot
callback, and maps full group paths into the ID token.

In the new realm, open **Identity providers → CILogon**. Verify that
the console shows this redirect URI and that CILogon has enabled it.

```text
https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers-web/broker/cilogon/endpoint
```

Enter the existing CILogon client secret in the provider's **Client secret**
field and enable the provider. Leave **Trust email** disabled and keep the
built-in **First broker login** flow. In **Authentication → Browser**, open
the config for **Identity Provider Redirector** and set the default provider
to `cilogon`. Keep anonymous client registration disabled.

Sign in through CILogon at the [web realm Account Console](https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers-web/account/)
to verify the upstream login before starting the canary. This creates a
Keycloak user without lab access. Add an approved pilot user to `/lab-web`
after reviewing their linked identity.
If the institution does not provide a verified email claim, confirm the
address independently before marking it verified. OAuth2 Proxy checks
both group membership and verified email.

### Prepare the pilot secret and start the canary

Copy the generated secret from **Clients → mission-control-web →
Credentials** into `OAUTH2_PROXY_CLIENT_SECRET`. This is the downstream
client secret for OAuth2 Proxy.

Create the operator-owned `oauth2-proxy-keycloak` Kubernetes Secret with key
`oauth2.env` from the
[environment template](../oauth2-proxy/keycloak.env.template). Use a new random
cookie secret. From GI, recreate `secret-fetcher` and verify the key
without displaying its contents.

```bash
docker compose up -d --no-deps --force-recreate --wait secret-fetcher
docker compose exec -T secret-fetcher test -s /secrets/oauth2-proxy-keycloak/oauth2.env
```

When ready, pull the published pilot revision and only the pilot image. The
new vhost file is a bind mount, so adding it requires one targeted
`service-proxy` recreation. Confirm the currently running edge image is the
local image that Compose would use, to avoid an unrelated edge image upgrade.
Schedule this brief shared-edge interruption with the operator.

```bash
docker compose --profile keycloak-pilot pull oauth2-proxy-keycloak
docker compose up -d --no-deps --pull never --force-recreate --wait service-proxy
docker compose --profile keycloak-pilot up -d --no-deps --pull never oauth2-proxy-keycloak
```

Verify TLS and that a clean browser gets to Keycloak and then CILogon. An
approved test account should return to the fixed success page. In a separate
clean browser session, a CILogon user without the group should get HTTP 403. Verify the old browser and bearer paths
again. Avoid sharing callback URLs, cookies, credentials or decoded tokens
in the rollout record.

To withdraw the canary, stop only `oauth2-proxy-keycloak` and verify the
ordinary routes. The pilot never changes their upstream authorization service.

## Service Logs browser cutover

The Service Logs trial uses a separate Keycloak browser proxy and private,
nonpersistent Redis. The viewer, its offline collector, Accounts and the
legacy bearer validator keep their existing authentication wiring. The operator
reviews the Service Logs reader roster and rollback access before the switch.

In the **Braingeneers Web** realm, add
`https://service-logs.braingeneers.gi.ucsc.edu/oauth2/callback` to the existing
`mission-control-web` client's **Valid redirect URIs**. Retain its existing
callbacks. Confirm that the current `oauth2-proxy-keycloak` client environment
is materialized on GI. The new proxy uses that existing client environment
with its own host-only cookie name and Redis store.

On GI, pull and start only the new backend services with the preparation
configuration. This command leaves the running edge on its existing policy.

```sh
prep() {
  docker compose -f docker-compose.yaml -f docker-compose.keycloak-browser.yaml "$@"
}
trial() {
  prep -f docker-compose.keycloak-service-logs.yaml "$@"
}

docker compose exec -T secret-fetcher test -s /secrets/oauth2-proxy-keycloak/oauth2.env &&
prep pull keycloak-browser-redis oauth2-proxy-keycloak-browser &&
prep up -d --no-deps --pull never --wait keycloak-browser-redis oauth2-proxy-keycloak-browser &&
trial config -q
```

Before recreating the shared edge, compare the existing server's image ID
with the locally tagged image. Stop for review if the IDs differ. Preserve
the running edge version during both the trial and rollback.

```sh
running=$(docker inspect --format '{{.Image}}' service-proxy) &&
tagged=$(docker image inspect --format '{{.Id}}' nginxproxy/nginx-proxy:latest) &&
test "$running" = "$tagged" &&
trial up -d --no-deps --pull never --force-recreate --wait service-proxy &&
trial exec -T service-proxy nginx -t
```

Open Service Logs in a fresh browser and verify CILogon sign-in with an
approved account, loading the catalog and finding a known log message.
Verify that a verified CILogon account without lab access receives a denial.
Repeat the approved browser read after the five-minute refresh window.
Confirm that the existing service-account JWT still reads `/api/services`
and a bounded `/api/logs` response, and confirm Accounts and an unchanged
Auth0 hostname still respond as before. A Redis cold start requires fresh
Service Logs sign-in. Check the Service Logs running image and verify fresh
snapshots separately from the edge switch.

If acceptance fails, restore the explicit Auth0 bind with \`prep\`. The base
Compose file also binds the same Auth0 policy for a routine proxy recreation.
Confirm the old anonymous redirect and service-account reads before removing
the new browser services. Use the trial overlay on future proxy recreations
while keeping the Service Logs trial active.

```sh
prep up -d --no-deps --pull never --force-recreate --wait service-proxy &&
prep exec -T service-proxy nginx -t
```

### Service Logs machine-token pilot

This pilot adds a private Keycloak bearer verifier for Service Logs. The
preparation step keeps the current browser and Auth0 bearer policy. Use the
`prep` and `trial` functions from the browser cutover. Before approving the
module-enabled image or changing the shared edge, record the running image ID
and its registry digest from GI.

```sh
stock_edge_id=$(docker inspect --format '{{.Image}}' service-proxy) &&
docker image inspect "$stock_edge_id" --format '{{json .RepoDigests}}'
```

The rollback overlay pins the stock reference recorded for this trial.
Confirm that it resolves locally to the running stock image ID before
replacing the edge.

```sh
MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE=nginxproxy/nginx-proxy@sha256:5db4ea300c191de258734751d74edbd85de8faf8be0b3d8216ab067b730630ad
printf '%s\n' "$MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE" |
  grep -Eq '@sha256:[0-9a-f]{64}$' &&
stock_ref_id=$(docker image inspect --format '{{.Id}}' "$MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE") &&
test "$stock_ref_id" = "$stock_edge_id"
```

#### Prepare the edge

The preparation overlay pins the published amd64 module-enabled image
built and verified against that stock image. Pull the two artifacts and
start only the private verifier.

```sh
machine_prepared() {
  MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE="$MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE" \
    trial -f docker-compose.keycloak-machine.yaml "$@"
}
machine_active() {
  machine_prepared -f docker-compose.keycloak-service-logs-machine.yaml "$@"
}

MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE=braingeneers/service-proxy:20261217-534f64deda78@sha256:c96ec00d2a7560fa775b7ce48caa8ff4637ee8982e07be83c7a9b288cd10b0b2
printf '%s\n' "$MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE" |
  grep -Eq '@sha256:[0-9a-f]{64}$' &&
machine_prepared config -q &&
machine_prepared pull service-proxy oauth2-proxy-keycloak-machine &&
machine_prepared up -d --no-deps --pull never --wait oauth2-proxy-keycloak-machine
```

Before recreating the edge, confirm that it still runs the recorded stock
image. Then recreate only that service.

```sh
stock_ref_id=$(docker image inspect --format '{{.Id}}' "$MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE") &&
running_edge_id=$(docker inspect --format '{{.Image}}' service-proxy) &&
test "$running_edge_id" = "$stock_ref_id" &&
prepared_edge_id=$(docker image inspect --format '{{.Id}}' "$MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE") &&
machine_prepared up -d --no-deps --pull never --force-recreate --wait service-proxy &&
running_edge_id=$(docker inspect --format '{{.Image}}' service-proxy) &&
test "$running_edge_id" = "$prepared_edge_id" &&
machine_prepared exec -T service-proxy nginx -t
```

Compare Service Logs browser sign-in and legacy catalog and log reads with
the preflight results. Confirm Accounts and the Auth0 control still work.
Proceed to activation after those checks pass.

#### Activate Service Logs machine authentication

Enroll the pilot client and check its issued credential as described in
[the broker runbook](../oauth2-broker/README.md#service-logs-machine-token-pilot).
Then switch the Service Logs vhost using the verified prepared edge image.

```sh
running_edge_id=$(docker inspect --format '{{.Image}}' service-proxy) &&
test "$running_edge_id" = "$prepared_edge_id" &&
machine_active config -q &&
machine_active up -d --no-deps --pull never --force-recreate --wait service-proxy &&
running_edge_id=$(docker inspect --format '{{.Image}}' service-proxy) &&
test "$running_edge_id" = "$prepared_edge_id" &&
machine_active exec -T service-proxy nginx -t
```

Check that both the pilot and Auth0 credentials read the catalog and a
bounded log result. Observe a pilot renewal before the original token
expires, verify that the renewed token still reads both endpoints, and
confirm that the expired token is denied without a redirect. Recheck the browser
search and nonmember denial, Accounts, and the unchanged Auth0 control.

#### Roll back the machine pilot

For a routing-only rollback, recreate the edge with the preparation overlay.
This restores the Keycloak browser and Auth0 bearer policy.

```sh
machine_prepared up -d --no-deps --pull never --force-recreate --wait service-proxy &&
machine_prepared exec -T service-proxy nginx -t
```

For a binary rollback, keep the browser trial overlays, omit both machine
overlays, and apply the stock image override. This recreates only the edge.

```sh
stock_trial() {
  MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE="$MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE" \
    trial -f docker-compose.keycloak-edge-rollback.yaml "$@"
}

printf '%s\n' "$MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE" |
  grep -Eq '@sha256:[0-9a-f]{64}$' &&
stock_trial config -q &&
stock_ref_id=$(docker image inspect --format '{{.Id}}' "$MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE") &&
stock_trial up -d --no-deps --pull never --force-recreate --wait service-proxy &&
restored_edge_id=$(docker inspect --format '{{.Image}}' service-proxy) &&
test "$restored_edge_id" = "$stock_ref_id" &&
stock_trial exec -T service-proxy nginx -t
```

Verify the Service Logs browser route, legacy bearer reads, Accounts, and the
unchanged Auth0 control. Keep the stock image override on any further edge
recreation during rollback. Remove the private machine verifier separately
after verifying the restored edge.

### Personal access tokens on Service Logs

This pilot enables the confidential token portal client and public CLI device
client in Braingeneers Web using the definitions under
`oauth2-broker/clients/personal-*.json`. The portal returns the existing
`access_token` and `expires_at` JSON format at
`https://service-accounts.braingeneers.gi.ucsc.edu/generate_token/keycloak`.
The existing `/generate_token` URL continues to issue Auth0 tokens under
the [JWT compatibility requirement](#existing-auth0-jwts-after-migration).
The workstation verifier requires a verified email and membership of
`/lab-web`. Only Service Logs accepts the new audience during this pilot.
Use a separate SDK configuration directory to keep the pilot credentials
away from existing applications until those applications have migrated.

The operator provisions the new client secret in Kubernetes namespace
`braingeneers`, Secret `service-accounts-keycloak`, key `client-secret`,
then refreshes the existing secret-fetcher. The legacy Auth0 environment
stays in its existing Secret. On GI, from the Mission Control checkout,
use the existing machine-active configuration and both personal overlays.

```sh
machine_active() {
  docker compose -f docker-compose.yaml -f docker-compose.keycloak-browser.yaml \
    -f docker-compose.keycloak-service-logs.yaml -f docker-compose.keycloak-machine.yaml \
    -f docker-compose.keycloak-service-logs-machine.yaml "$@"
}
personal() {
  machine_active -f docker-compose.keycloak-workstation.yaml \
    -f docker-compose.keycloak-service-logs-workstation.yaml \
    -f docker-compose.keycloak-token-portal.yaml "$@"
}
portal_rollback() {
  machine_active -f docker-compose.keycloak-token-portal-rollback.yaml "$@"
}
service_accounts_image() {
  "$1" config --format json service-accounts |
    python3 -c 'import json, sys
print(json.load(sys.stdin)["services"]["service-accounts"]["image"])'
}
```

Before replacing the only container that uses a local build, keep a private
`docker image save` archive of its verified image ID outside Docker's cache.
GI's [image cleanup](../docker-maintenance/README.md#policy) can prune
unused images older than fourteen days even when tagged. Keep the archive
and recorded ID through pilot acceptance. If cleanup removes the image,
restore the archive with `docker image load` and confirm the ID before
reapplying the rollback tag.

The preparation below saves the running service-account image under the
rollback overlay's local tag. Stop if any block fails. If the pilot already
runs and the tag is missing, recover it from the verified pre-pilot image ID
before retrying.

```sh
docker compose exec -T secret-fetcher test -s /secrets/service-accounts-keycloak/client-secret &&
  personal config -q &&
  personal pull service-accounts oauth2-proxy-keycloak-workstation &&
  personal up -d --no-deps --pull never --wait oauth2-proxy-keycloak-workstation
```

```sh
(
  set -eu
  portal_image=$(service_accounts_image personal)
  rollback_image=$(service_accounts_image portal_rollback)
  portal_id=$(docker image inspect --format '{{.Id}}' "$portal_image")
  running_id=$(docker inspect --format '{{.Image}}' service-accounts)
  saved=$(docker image ls --quiet --no-trunc "$rollback_image")
  if [ "$running_id" != "$portal_id" ] && [ -z "$saved" ]; then
    docker image tag "$running_id" "$rollback_image"
  fi
  saved_id=$(docker image inspect --format '{{.Id}}' "$rollback_image")
  test "$saved_id" != "$portal_id"
  if [ "$running_id" != "$portal_id" ]; then
    test "$saved_id" = "$running_id"
    personal up -d --no-deps --pull never --no-build \
      --force-recreate --wait service-accounts
  fi
  test "$(docker inspect --format '{{.Image}}' service-accounts)" = "$portal_id"
  test "$(docker inspect --format '{{.State.Health.Status}}' service-accounts)" = healthy
)
```

The portal overlay probes the local application health endpoint. Compare the
running service-account image ID with the configured published image. Before
the shared edge recreation, confirm the incumbent machine and Auth0 routes
continue to respond. Keep the running njs edge image and all previous
overlays.

```sh
rollback_image=$(service_accounts_image portal_rollback) &&
  saved_id=$(docker image inspect --format '{{.Id}}' "$rollback_image") &&
  running_id=$(docker inspect --format '{{.Image}}' service-accounts) &&
  test "$saved_id" != "$running_id" &&
  edge_image=$(personal config --images service-proxy) &&
  edge_id=$(docker image inspect --format '{{.Id}}' "$edge_image") &&
  test "$(docker inspect --format '{{.Image}}' service-proxy)" = "$edge_id" &&
  personal up -d --no-deps --pull never --force-recreate --wait service-proxy &&
  test "$(docker inspect --format '{{.Image}}' service-proxy)" = "$edge_id" &&
  personal exec -T service-proxy nginx -t
```

Verify the existing Service Logs browser and Auth0/workload API paths,
plus protected legacy token-portal health. Sign in to the personal portal
through CILogon and compare the signed access-token expiry with its JSON
wrapper. Use the issued token for the bounded Service Logs catalog and log
reads. Exercise the SDK device sign-in and same-person refresh, observe
the original token expire, and confirm acceptance of the renewed token.
Continue using private local files for tokens and omit them from logs.

For rollback, resolve the retained application image before changing the
edge. Restore the machine policy, then the application with its legacy
configuration.

```sh
rollback_image=$(service_accounts_image portal_rollback) &&
  saved_id=$(docker image inspect --format '{{.Id}}' "$rollback_image") &&
  machine_active up -d --no-deps --pull never --force-recreate --wait service-proxy &&
  machine_active exec -T service-proxy nginx -t &&
  portal_rollback up -d --no-deps --pull never --no-build \
    --force-recreate --wait service-accounts &&
  test "$(docker inspect --format '{{.Image}}' service-accounts)" = "$saved_id"
```

Recheck the legacy portal health and both incumbent Service Logs API lanes.
Disable the two pilot clients after successful rollback and remove the private
workstation verifier when it is no longer routed.
