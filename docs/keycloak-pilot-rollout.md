# Keycloak web sign-in pilot

Run production steps from the Mission Control checkout on the GI server. The
broker upgrade and pilot activation are separate operator changes. The pilot
uses a static page and has no production application routes. Ordinary Auth0
browser login and API token issuance continue throughout this pilot.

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
4. In parallel, register
   `https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers-web/broker/cilogon/endpoint`
   for the web realm's confidential CILogon client while keeping both existing
   callbacks. Request `openid email org.cilogon.userinfo`, matching the
   scopes documented for the lab's current client. Prefer a separate
   CILogon client if it can receive the required identity claims. Retain
   the existing registration if CILogon requires using it for the added
   callback. The pilot hostname should
   resolve to the GI edge.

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

Wait for the separate broker pin and operator go-ahead. Pull and verify the
target image before stopping the broker. Stop only `oauth2-broker`, leaving
its PostgreSQL service up, and take the final pre-upgrade dump. If the dump or
its archive check fails, restart the still-existing old container and reschedule.

Recreate only `oauth2-broker` with `--no-deps` after the backup passes. Keycloak
migrates the database schema during startup. Check the running image,
readiness, existing realm discovery/JWKS, and admin access. Check that
ordinary Auth0 browser redirects and authenticated API reads still work.
When the operator returns MCP to service, recheck its device-flow sign-in
and a read-only request.

For rollback, stop the new broker before handling the database. Preserve the
failed migrated database for diagnosis and restore the final pre-upgrade
archive into a clean database with the original owner and connection contract.
Use the rehearsed restore procedure. Restore the old broker image and
configuration together with the old database before restarting it. Never
start the previous broker against a migrated database.

## Pilot activation

Create realm `braingeneers-web` and group `/lab-web`. Configure the
`cilogon` OIDC broker alias with approved upstream scopes and validated
signatures. Configure browser login to use CILogon and avoid email-only account
linking. Keep approval independent of account creation. There's no default
`/lab-web` membership. Keep blanket email trust disabled. If the selected institution
does not supply a verified email claim, confirm the pilot user's address
independently before marking it verified in the web realm. Keep OAuth2
Proxy's verified-email check enabled.

Create Keycloak client `mission-control-web` with client authentication and
standard authorization-code flow enabled and PKCE S256 required. Set the exact
redirect URI to
`https://auth-keycloak.braingeneers.gi.ucsc.edu/oauth2/callback`. Leave direct
access grants and service accounts off. On this client add the Group
Membership protocol mapper using claim `groups`, full paths and inclusion in
the ID token. Use an explicitly approved test member and a CILogon account
without the group. Disable anonymous client registration for the web realm.
Test an approved guest as well as a UCSC member before expanding routing.

Create the operator-owned `oauth2-proxy-keycloak` Kubernetes Secret with key
`oauth2.env` from the
[environment template](../oauth2-proxy/keycloak.env.template). Use a new random
cookie secret. Refresh `secret-fetcher` and confirm the key was materialized.
The standard presence-only check is in
[Secrets and Runtime Credentials](../skills/mission-control-services-management/references/secrets.md#verify-before-handoff).

When ready, pull the published pilot revision and only the pilot image. The
new vhost file is a bind mount, so adding it requires one targeted
`service-proxy` recreation. Confirm the currently running edge image is the
local image that Compose would use, to avoid an unrelated edge image upgrade.
Schedule this brief shared-edge interruption with the operator.

```bash
docker compose --profile keycloak-pilot pull oauth2-proxy-keycloak
docker compose up -d --no-deps --force-recreate --wait service-proxy
docker compose --profile keycloak-pilot up -d --no-deps oauth2-proxy-keycloak
```

Verify TLS and that a clean browser gets to Keycloak and then CILogon. An
approved test account should return to the fixed success page. A CILogon user
without the group should get HTTP 403. Verify the old browser and bearer paths
again. Avoid sharing callback URLs, cookies, credentials or decoded tokens
in the rollout record.

To withdraw the canary, stop only `oauth2-proxy-keycloak` and verify the
ordinary routes. The pilot never changes their upstream authorization service.
