# AGENTS.md

- Workflows `20261012-817dc2b9c82b` adds durable cleanup after new launcher
  failures and explicit Stop requests, with bounded diagnostics, UID-guarded
  foreground deletion, visible cleanup state and fresh archive checks. Node
  uncertainty retains capacity; recovery remains manual Clone. Recreate only
  the paired Workflows services using `docs/workflows-task-cleanup-rollout.md`.
  No migration is added; source/image publication does not prove hosted recreation.
  After the operator's October 12 restart, authenticated HTTPS checks at 21:40 UTC
  verified readiness, the new cleanup field and an exact published frontend bundle
  match. The Grant recovery clone waited behind shared batches, then succeeded
  at 00:20 UTC on October 13 with all six tasks exiting zero. All 13 published
  files and the shared latest state passed digest checks; existing notification
  deliveries were accepted. Its weekly schedule remained enabled and unchanged.
  Successful report execution does not remove its audit/source-coverage warnings.
- The missing-result DANDI recovery release retains migration 0006 and uses
  worker 0.6.4 / catalog version 0.7.3. Schema five pins original result presence
  or absence and proves complete effects from immutable requests/journals and
  the live draft; historical schema-four reviews still require their result.
  Historical upload and adoption/inspection evidence retains its frozen known
  materializer contract; new executable uploads require the current contract.
  Worker/catalog updates use source reload without a Workflows app restart.
  Enable that worker/catalog before recreating Data Explorer for schema-v5 intake.
  No migration is added. Verify hosted recreation and researcher acceptance
  separately from image/source publication.
  The original October 9 installation procedure is recorded in
  `docs/dandi-recovery-rollout.md`; do not repeat its migration/archive sequence
  for a worker-only update. Agents prepare read-only evidence and
  share its review link; only a signed-in researcher approves in Data Explorer.
  Recovery restores proven ownership, retains the original conflict and never
  resumes uploads. Future uploads need a fresh reviewed plan. Source/image
  publication is separate from hosted recreation and Sandbox acceptance.
  Sandbox 218966 completed researcher approval and verification on October 15:
  two confirmed uploads and one absent attempt, with the original result preserved.
- DANDI target consolidation is retained: one `dandi-publication` entry has an
  explicit Sandbox/production target. Historical run views stay readable and
  retired Clone errors are visible. The October 8 no-migration release is recorded
  in `docs/dandi-target-rollout.md`; its pins are superseded by recovery above.
- The October 7 Workflows patch strips NUL padding only from derived diagnostics
  and console progress, retaining saved redacted logs and the observed byte count.
  A failed Braindance run otherwise repeatedly rolled back terminal backfill at
  notification commit. PostgreSQL regression covers the commit and repeat cycle.
  Recreate only the paired Workflows services; no migration or Data Explorer update.
- Workflows `20261008-597c7dbf3328` uses the same workflow/status title for email
  subjects and Slack's first line, retaining a run link before every artifact.
  Include that context in Slack's 4,000-character budget and fall back to links
  for oversized inline reports. Both Data Lifecycle schedule recipients already
  select the same bundle link; changing their settings is unnecessary. This
  update requires only paired Workflows recreation, with no migration or
  notification-service update; verify hosted recreation separately from publication.

## File Operations

- Use `trash` instead of `rm`.

## Deployment Portability

- Keep new service deployments reproducible from the checked-in Compose stack,
  published images, and existing centrally managed configuration. Prefer
  packaging non-sensitive service defaults in images we maintain. Keep Compose
  focused on deployment wiring and use the existing configuration or secret store
  for private values.
- Declare steady-state networks and service dependencies in Compose. Avoid
  required per-host `.env` edits, local policy files, daemon settings, cron jobs,
  and systemd units. Document one-time migration steps separately from fresh-host
  setup. Explain any new host prerequisite and its portability tradeoff before
  adopting it.

## Service Operations

- Shared CILogon/Auth0 proxy authentication grants access to ordinary private
  Mission Control services, including Service Logs. The same policy covers
  standard service-account JWTs accepted by the proxy. Add a per-service
  allowlist or group check only when the service has an explicit separate
  access requirement. Preserve the shared authentication boundary.

- Data Explorer `20261015-40ceaf2f7e9e` includes the recovery layout fix and
  checks recorded status after an uncertain approval response without replaying
  approval. No migration is added. Recreate only `data-explorer`, then verify
  its health and served recovery script. Published pins alone do not prove hosted
  recreation. After the October 15 operator recreation, authenticated HTTPS
  checks matched the final release's recovery script, HTML and CSS exactly.
  Startup verification at 18:32:13 UTC confirmed migration
  `0006_dandi_recovery` and a healthy publication database.

- The ndx-cell-culture 1.0.0 integration pins uploader
  `20261013-3a765b1ed3a4` and Data Explorer `20261013-3343733d68e4`.
  It adds explicit variant origin authoring/export gates and coordinates
  `nwb-projection-1.0.0-v2` with the DANDI worker. It retains historical
  frozen-contract reconciliation. Task images and Workflows source definitions
  advance separately; reload the source-synchronized Workflows catalog before
  activating the new application contract. No Workflows app image change or
  production metadata migration is included. Operator recreation remains
  targeted to uploader/data-explorer, with the existing uploader verifier and
  Data Explorer health check. The uploader source's
  `docs/nwb-extension-1.0.0-rollout.md` records versions, preservation checks,
  storage implications and the remaining legacy-inventory gap. Published pins
  alone do not prove that these versions are running on the server.

- Uploader release `20261005-4507b932386a` adds **Upload sequencing data** for
  FASTQ deliveries, count matrices, and provider reports under
  `s3://braingeneers/sequencing/<dataset>/original/{fastq,processed,reports}/`.
  Sequencing uses its explicit source allowlist independently of `PROD`;
  immutable-object preflight precedes presigning, and the completed upload links
  to the existing GEO metadata editor. It retains independent shared-collection
  details, lossless sequencing authoring, and explicit ephys raw/derived NWB
  asset mapping. The versioned image and `latest` are published under
  `braingeneers/braingeneers-data-uploader`. No migration is required.
  Recreate only `uploader` outside active uploads, then run the deployment verifier.
  The authenticated hosted check on October 5, 2026 at 21:17 UTC reported
  `20260930-222ea0c1d0d9`, the previous release and rollback image. Published
  images and committed pins do not prove operator recreation; preserve the
  collection, template, and announcement paths and verify the running version
  after recreation.

- Data Explorer release `20260930-2efbb2ca8955` combines GEO publication safety
  with general shared collections and migration `0005_general_dandi_collections`.
  FTP confirmation is bound to the reviewed package; stale responses cannot
  retarget consent or discard accession drafts. Existing GEO history remains
  readable with GEO intake disabled, and legacy packages need fresh pinned
  provenance before FTP. The image also retains compact hover/focus/touch help
  explaining separate dataset drafts, raw versus sorted shared Dandisets, and
  the scope of collection publication/access actions. It also includes storage help only for
  applicable controls and the policy-documentation link. The image is back
  under `braingeneers/data-explorer`; its Compose contract requires that namespace
  again. Hosted health was verified at `0004_geo_publications` on
  September 30, 2026 at 20:52 UTC. This observation establishes the schema only;
  do not infer a deployed image from source or release handoffs. The combined
  collection/GEO cutover requires `0005_general_dandi_collections`, paired DANDI
  workflows 0.5.1, worker 0.4.1, and the companion Uploader collection workspace;
  preserve the drain/archive gates in `docs/geo-safety-rollout.md`.

- GEO safety release (2026-09-30) selects the official paired Workflows images
  `braingeneers/workflows-{backend,frontend}:20260930-0b97a32126ce`
  and narrows the Compose contract back to the official namespace. GEO workflow
  0.2.0 uses tested `braingeneers/geo-publication:0.2.0`; both DANDI definitions
  are 0.5.1 with `braingeneers/dandi-publication:0.4.1`, preserving Archive-generated
  collection metadata on reviewed updates. Workflows stays at migration
  `0022_cluster_admission`. The GEO worker enforces
  reviewed package/source digests and account/destination-bound transfer evidence;
  unproven files and unknown effects require a new reviewed package/folder.
  Data Explorer's published combined image includes general collections;
  preserve the companion Uploader state/wiring. Follow
  `docs/geo-safety-rollout.md` for the drain, archive and staged cutover.
  The paired service images and required worker tags are published and verified.
  Source/image publication does not recreate hosted services. Real metadata,
  packaging and FTP remain separate reviewed steps; Hunter authorizes FTP.

- The earlier Data Explorer `20260929-1adbf2bf3065` release introduced approved
  collections at `0003_dandi_collections`, DANDI workflows 0.4.0, and worker
  `braingeneers/dandi-publication:0.3.0`. These are historical versions, not the
  combined release contract. Preserve Sandbox history; do not reset
  the schema. Hosted defaults to production, with explicit Sandbox review links.
  Follow `../data-explorer/docs/dandi-collections-rollout.md` for drain, backup,
  recreation, and Sandbox acceptance. No production Dandiset is created or adopted
  by deployment. Older images must keep publication disabled on the new schema;
  never downgrade after collection state exists.
  Startup verifies the actual schema, migration head, tables, and mapping constraints;
  `/healthz.publication_database` exposes the timestamped verification for HTTPS checks.

- Uploader release `20260929-b582b04704d9` additionally rejects effective NWB
  session IDs over DANDI's 150-character limit before metadata/history writes;
  explicit and fallback identities follow the same rule, without truncation.
  It preserves the `20260926-0ef037362a12` changes that prevent inferred ephys sample assignments,
  preserves drafts through failed/canceled replacements, and reuses verified historical
  projections across warning-only upgrades (including Recipe preflight). It also prevents
  queued dialog-close events from stealing newer keyboard focus. No data migration
  is required. The authenticated hosted API reported this version on September 30;
  it predates the sequencing and general-collection releases.
  Preserve the promoted state paths and Recipe settings.

- Workflows release `20260926-d1dc3bbd8b15` adds the Schedules list/detail
  browser and separate create/edit routes, retaining the earlier menu order,
  test-only Recipe fixtures, and clone notification preservation. Both Compose
  image pins must advance together. These features are retained in the combined
  release; Workflows migrations remain at `0022_cluster_admission`.

- Workflows release `20260926-8d5946299cdf` removes the global workflow-count
  cap, defaults to 60 managed Jobs/minute and retains the 150-pod ceiling.
  DANDI 0.2.4 requests one task slot and two submissions/minute with no separate
  publication-count cap. After backend recreation, use a revision-checked
  Settings update to raise any explicitly stored 30/minute policy to 60 while
  preserving all other settings and any hold. Old `max_runs` fields are ignored. Existing launch
  snapshots stay frozen; never clone an immutable DANDI request to change its
  budget. Alembic remains at `0022_cluster_admission`; no cluster quota, Secret
  or other service changes are needed.
- The September 25 Workflows correction uses Nextflow's native
  `workflows_<run UUID>` ownership labels; `k8s.labels` is ignored by nf-k8s.
  Braindance's eight-task fresh and four-task reuse canaries verified native
  ownership, accounting without double counting and complete reservation
  release. Large-recording resource headroom still needs measurement.

- Keep Workflows on the explicit `flowforge-nextflow-work-west` workspace claim
  (`rook-cephfs`, 1Ti ReadWriteMany). Provision it before backend recreation;
  preserve the old central claim for historical runs and clone queued Jobs after
  the setting changes. S3 bucket location does not determine the workspace region.
- Workflows snapshots a 30-minute launcher mount timeout only into new runs;
  `LAUNCHER_MOUNT_TIMEOUT_SECONDS=0` disables new timeout decisions after backend
  recreation. Existing cleanup intents still finish, and older runs remain exempt.
- Kubernetes Secret mutations are operator-owned. For existing Secrets, agents
  can verify key presence, Compose wiring, and consumer status using
  [read-only secret verification](skills/mission-control-services-management/references/secrets.md#verify-before-handoff).
- Do not run production-style `mission_control` services locally unless the user explicitly asks for a local test.
- Services such as `mqtt-job-listener`, `maxwell-dashboard`, and other Docker Compose managed lab services are intended to run on `braingeneers.gi.ucsc.edu`.
- When service restart, pull, recreate, or deployment operations are needed, instruct the user to handle them on the `braingeneers` server instead of running them from a local workstation.
- Agents may reload the Workflows catalog through **Reload definitions** at `/ops/workflows`
  whenever useful, without confirmation or operator handoff. This authorized UI action is
  distinct from a backend service restart or host operation. If the browser is unavailable,
  use the equivalent authenticated `POST /api/admin/workflows/reload`, then verify the expected
  definitions and versions. Reload published workflow changes before handing off app restarts.
- Unless the user explicitly says otherwise, finish restart-required application changes by
  validating and publishing the affected images, updating and pushing their applicable Compose
  pins, and briefly requesting the operator update the affected services. Do not hand off a
  restart with only source-code changes pushed; server-side restarts remain operator-owned.
- For routine updates, name the services to restart/update and confirm images and pins are ready.
  Use the existing targeted pull/recreate and verification procedure; give commands inline when
  needed or requested. `docker compose restart` does not adopt a newly published image.
- Do not create a rollout document for routine updates. Add extra steps only for concrete
  deployment dependencies or manual migrations and explain the reason in chat. A separate
  document is appropriate only when requested or when the required exceptional procedure is
  too complex for a short handoff. Do not assume uninterrupted launch availability.
- Diagnose protected Braingeneers web-service APIs from the local workstation with the standard
  service-account JWT. Prefer the operator-managed
  `~/.ssh/braingeneers_jwt_token.json` when present; it contains `access_token` and
  `expires_at`, must have owner-only permissions, and must never be printed. Otherwise use the
  dynamic token-discovery workflow in
  `skills/mission-control-services-management/references/access-and-auth.md`. In either case,
  treat the embedded JWT `exp` as authoritative. Automatically renew a still-valid
  legacy Auth0 token within seven days of expiry, replace the selected file, and
  notify the user afterward without asking for confirmation. For another issuer,
  use its configured renewal path. For interactive legacy renewal,
  offer `https://service-accounts.braingeneers.gi.ucsc.edu/generate_token`
  directly as well as `python -m braingeneers.iot.authenticate`. The command
  writes the package credential, so it does not by itself update a selected
  `~/.ssh` file. Follow the reference for validation and atomic replacement.
- For semantic Data Explorer checks such as finding paths, confirming recent
  objects, searching, or downloading, use the `data-explorer-cli-access` skill
  and the authenticated HTTPS API. Force a fresh listing when new objects may
  be cached. Use browser control only when the requested evidence is visual or
  interactive, and report API and UI verification separately when both matter.
- Keep uploader `proxy_set_header` directives at vhost scope. Defining any in a
  generated `_location` prevents inheritance of the trusted identity-header
  overrides and downstream `Authorization` stripping from `service-proxy/default`.
- Uploader `_location` files select `@uploader_auth_required` for 401 responses. The
  uploader-only handler returns JSON for `/api/` paths while page navigation retains
  the normal login redirect; do not change the shared policy for other services.
  `service-proxy/test-uploader-auth.sh` exercises both actual uploader overrides with
  an isolated auth/backend stub, including POST bodies and trusted-header inheritance.
  Recreate `service-proxy` after these bind-mounted files change so it reads the new
  files rather than old inodes. Proxy logs include their request ID and the backend
  response's request ID to correlate copied uploader diagnostics.
- Keep `proxy_pass_request_body off` and an empty `Content-Length` header inside
  the `/_oauth2_proxy_auth` location in `service-proxy/default`. Authentication
  subrequests do not receive the original request body; forwarding its length
  makes authenticated POST, PUT, and PATCH requests wait indefinitely.
- Run `make test` after changing Compose or proxy configuration. It validates Compose, authenticated
  uploader proxy inheritance, promoted uploader bucket, image and persistent-state contracts, and the
  stale-container deployment verifier.
- Keep Data Explorer's storage-protection index on `local:/local`, pin its
  immutable date/SHA image, and derive backup status only from the completed
  backup-state pointer plus current Ceph control markers. It must not depend on
  the retired lifecycle website. Do not restore the `data-lifecycle` Compose
  service; its user controls now live in Data Explorer.
- Keep Data Explorer DANDI publication state in its owned `data_explorer`
  PostgreSQL schema, run Alembic before startup, and keep hosted table
  auto-create disabled. Its MQTT and Workflows links are optional integrations,
  not Compose startup dependencies; the DANDI API key belongs only in the
  operator-owned NRP Secret consumed by the publication workflow.
- Pin Data Explorer's NWB materialization namespace to
  `s3://braingeneerscache/data-explorer/dandi/materialized/v1/`; canonical NWBs
  remain untouched and the bucket's 90-day lifecycle owns temporary-copy expiry.
  The combined DANDI workflow selects Secret `dandi-api-key` data key
  `dandi-sandbox-api-key` or `dandi-api-key` from its Sandbox/production target.
  Local-source workflow revisions require a definition
  refresh after the workflows checkout updates, not a service restart.
- Data Explorer metadata-repair links target the promoted `uploader`, using
  `source`, `uuid`, and optional `field` parameters. Preserve the promoted
  `DATA_EXPLORER_UPLOADER_URL` when updating the Data Explorer image.
- Independent Uploader collection details persist under
  `/replicated/uploader/collection-metadata`. Preserve existing templates and
  announcements separately. Data Explorer reads revisions through fixed
  `DATA_EXPLORER_UPLOADER_API_URL=http://uploader:8000`; Uploader reads verified
  seeds through `DATA_EXPLORER_INTERNAL_URL=http://data-explorer:8000`. Do not add
  reciprocal Compose startup dependencies. General collection rollout requires
  worker 0.4.1 and paired workflows 0.5.1 before Data Explorer migration 0005;
  drain publication gates and archive the schema before recreating the app.
- Mission Control owns the Data Lifecycle task image source under
  `data-lifecycle/`, while the catalog and Nextflow source remain in the
  sibling `workflows` repository. Keep the image's `/data_lifecycle/src`
  layout stable and keep workflow image pins synchronized with
  `data-lifecycle/VERSION`.
- Keep `notification-service` as the shared boundary for Slack conversation access and outbound Slack/email integrations. Compose peers call it directly; external clients use the standard authenticated proxy and existing service-account JWTs. The application has no producer tokens, database, or MQTT adapter.
- Slack conversation reads use bot membership for all authenticated callers. Keep
  discovery/history/replies paginated, use the existing posting endpoint for thread
  replies, and keep agent Slack messages concise. Scope/token changes remain operator-owned.
  Slack scope grants take effect after app reauthorization without API recreation
  when the token is unchanged; replacement tokens require recreation because the
  API caches its Slack client. Check the authenticated API before requesting a restart.
- Treat `/secrets/slack-token-braingeneersbot-gi` and `/secrets/notification-service` as operator-owned. Only the notification components read the `ucsc-gi` `braingeneersbot` token and DKIM private key; consumers never receive either credential.
- Keep `notification-mail-relay` outbound-only, unexposed, on the trusted `braingeneers-net`, and fixed to the aligned `notifications@braingeneers.gi.ucsc.edu` sender. Internal services are trusted, but callers should use `notification-service` rather than connect to Postfix directly. Email durability belongs to the persisted Postfix queue.
- Keep report workflows notification-neutral: publish channel-agnostic artifacts, including bounded Slack-ready text when useful, and leave recipient selection and delivery to the Workflows website. Do not add workflow-owned channel ids or completion-notification manifests.
- Keep Workflows independently startable when the optional MQTT launch broker is unavailable. More generally, use Compose `depends_on` only for genuine startup prerequisites, not to document optional integrations; add dependencies later when the runtime contract actually requires them.
- The September 25 cutover replaces the older `uploader` with the former `uploader-dev`
  image and configuration at `uploader.braingeneers.gi.ucsc.edu`; only `uploader`
  remains in Compose. Leave it without `container_name` so Compose manages naming,
  and keep `PROD=true` for the production `braingeneers` bucket. See
  `docs/uploader-cutover.md` for the operator handoff and stopped-container cleanup.
  Existing main-host proxy overrides are unchanged; retained legacy dev overrides
  do not advertise the retired hostname or require a proxy restart.
- After an operator updates uploader, run
  `make verify-uploader-deployment SERVICE=uploader` on the server. A pull plus restart does not
  replace an existing container; the verifier compares the configured and running image IDs.
  It also requires anonymous public `/api/version` to return HTTP 401 JSON with
  `authentication_required`, `X-Request-ID`, and no `Location`. Keep redirect,
  malformed-response, missing-request-ID, and HTTPS failure coverage: matching app
  images alone do not prove the bind-mounted proxy configuration was refreshed.
- Keep `replicated-volume-backup` additive: it copies new and changed files to
  `s3://braingeneersdev/services/replicated/` and must not delete remote
  objects. Keep its `replicated` mount read-only and exclude dot-prefixed and
  `*.tmp` incomplete files.
- The legacy Data Lifecycle web and scheduler containers are retired. Backup
  and advisory-report execution is owned exclusively by Workflows.
- Uploader Recipes use Workflows over `http://workflows-backend:8000`, with the
  default Recipe stored in Workflows and managed through uploader `/admin`.
  Promotion preserves the existing Recipe visibility/default settings and needs
  no Workflows or notification-service restart. Recreate uploader only outside
  active uploads. Missing Slack `users:read.email` scope leaves email notifications
  working; scope/token updates are operator-owned.
- Promoted uploader retains `/replicated/uploader-dev/metadata-templates` and
  `/replicated/uploader-dev/whats-new` through `METADATA_TEMPLATE_DIR` and
  `WHATS_NEW_DIR`. The historical directory names deliberately preserve presets,
  announcement content and dismissal receipts; do not rename them during cutover.
  Deployment must not enable, reset, or reseed the existing announcement state.
