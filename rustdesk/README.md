# RustDesk operation

The ID server and relay validate the published key fingerprint before opening
their listeners. Only the ID server can read the private key. The relay receives
the public key through a separate read-only volume. The state service takes a
consistent SQLite snapshot from the live ID server database and uploads it to
`s3://braingeneers/rustdesk/db_v2.snapshot.sqlite3`. It alone mounts shared
secrets read-only.

The [private lab wiki](https://github.com/braingeneers/wiki/blob/main/shared/rustdesk.md)
holds the client setup and public key. Keep the matching `id_ed25519` and
`id_ed25519.pub` in the operator-managed `rustdesk-credentials` Secret for
future host recovery. Only the public key belongs in the wiki.

## Upgrade from the legacy deployment

Run these steps on the Mission Control host after giving users a chance to
configure and test the wiki key. Arrange console or SSH access for important
unattended machines. New sessions will be interrupted during the cutover and
active relayed sessions can disconnect when the relay is recreated.

1. Pull the source and images. Compare the wiki key with the running legacy
   ID server's public key. If the provisioned copy differs, escrow the live
   pair in the operator-managed RustDesk Secret before retiring the legacy
   container. Keep the prior pair in operator-owned recovery storage.

   ```bash
   git pull --ff-only
   docker compose pull rustdesk-state rustdesk-hbbr rustdesk-hbbs
   docker compose exec -T rustdesk-hbbs cat /root/id_ed25519.pub
   ```

2. At the start of maintenance, stage the legacy state. This command stops
   the old ID server before copying its database and any WAL. It stages a
   consistent snapshot and the verified keypair on the named volume, leaving
   the old container intact. If staging fails it attempts to start that
   container again. Resolve failures before continuing.

   ```bash
   python3 rustdesk/migrate_legacy_state.py
   ```

3. Start the state service and wait for it to validate the staged identity,
   then recreate the two public services.

   ```bash
   docker compose up -d --no-deps --wait rustdesk-state
   docker compose up -d --no-deps --force-recreate rustdesk-hbbr rustdesk-hbbs
   docker compose ps rustdesk-state rustdesk-hbbs rustdesk-hbbr
   docker compose logs --tail=50 rustdesk-state rustdesk-hbbs rustdesk-hbbr
   ```

4. From off campus, verify a session to a test lab machine normally and with
   a forced relay. Verify that blank and incorrect keys are rejected. The
   state service should report its first successful snapshot.

If preflight fails before recreation, the legacy ID server can start again
with `docker start` and the original container ID. After recreation, preserve
the staged volume while diagnosing the new services. Do not initialize an empty
installation or regenerate the key as a recovery step.

## Change the client key policy

The shared `rustdesk-key-policy` value in `docker-compose.yaml` controls both
public services. Use `grace` while clients are updating, and `required` to enforce
the key afterward. The ID server uses the same signing key and peer database in
both modes.

After publishing a policy change, pull the latest Git revision and recreate
the ID and relay together during a short maintenance window.

```bash
git pull --ff-only
docker compose pull rustdesk-hbbs rustdesk-hbbr
docker compose up -d --no-deps --force-recreate rustdesk-hbbs rustdesk-hbbr
docker compose logs --tail=20 rustdesk-hbbs rustdesk-hbbr
```

Check that both startup logs report the chosen policy. Verify a keyed and
blank-key connection during the grace period. In required mode, verify a keyed
connection and rejection of blank and incorrect keys. The same image supports
both policies, and the existing state and backup service stays running.

## Fresh host or state recovery

For a new installation with an unused volume, initialize the database and
identity with `docker compose run --rm --no-deps rustdesk-state seed-empty`
once the secret fetcher has materialized the correct key pair. For a disaster
restore, install the verified SQLite snapshot as `current/db_v2.sqlite3` beside
the matching key pair before starting the services. The old S3 database and
sidecar objects are retained for historical investigation.
