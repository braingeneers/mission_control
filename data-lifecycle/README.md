# Data Lifecycle Workflow Image

This directory owns the image and policy used by the Braingeneers Data
Lifecycle Backup and Data Retention Policy Report workflows. The Nextflow
source and portal definitions remain in the sibling
[`workflows`](https://github.com/braingeneers/workflows/tree/main/workflow-sources)
repository.

The former deletion-review website and standalone scheduler are retired.
Data Explorer now provides the small user-facing storage-protection controls,
and Workflows owns all backup and report execution. Report generation remains
independent from deletion execution.

## Runtime contract

The published image is `braingeneers/data-lifecycle:vN`, where `N` comes from
[`VERSION`](VERSION). Workflows pins an immutable version. Keep these paths
stable because they are workflow parameters:

```text
/data_lifecycle/src
/data_lifecycle/src/data-lifecycle.yaml
```

The active policy is [`src/data-lifecycle.yaml`](src/data-lifecycle.yaml). It
defines backup prefixes, atomic dataset patterns, and scheduled retention
windows. Repository documentation, defaults, tests, and workflow pins must be
updated together when this policy or image behavior changes.

The runtime is built from a digest-pinned Python slim image rather than the
general-purpose Braingeneers/Anaconda image. It installs only the workflow's
Python dependencies plus AWS CLI, `rclone`, `jq`, `yq`, and the small POSIX
toolset used by the stage scripts. Stage 4 configures `smart_open` directly
with the existing NRP boto3 client, so `braingeneerspy` is not a runtime
dependency. The image retains the `jovyan` UID/GID `1000:100` contract used by
the Nextflow driver and shared workspace.

Backup evidence is stored under:

```text
s3://braingeneers/services/data-lifecycle/inventory/
s3://braingeneers/services/data-lifecycle/runs/<workflow-run-id>/
s3://braingeneers/services/data-lifecycle/latest-backup-state.json
```

Reports are stored under:

```text
s3://braingeneers/services/data-lifecycle/cleanup-reports/<workflow-run-id>/
s3://braingeneers/services/data-lifecycle/latest-cleanup-report.json
```

The latest pointers advance only after the corresponding immutable run bundle
is complete.

Each report bundle contains interactive HTML, printable PDF, machine-readable
CSV and JSON, and a bounded Slack announcement for data owners. The
PDF starts with the retention ages from its run configuration, links to the
policy documentation, and starts the compact candidate listing on page one.
The Slack announcement explains why owners and users are being asked to review their data,
links to the report PDF and complete candidate CSV near the top, and groups
candidates by the earliest date cleanup could begin in UTC. It explains how to keep a dataset online
in Data Explorer and how to request restoration from Glacier after the online
S3 copy is removed. Archive-only entries give the separate cleanup date for
the Glacier copy. Workflows owns recipient selection and delivery.

## Backup stages

The image retains standalone stage entrypoints for local diagnosis, while the
production Nextflow workflow launches the stages as separate Kubernetes tasks:

1. `stage0_prep_environment_vars.sh` resolves runtime defaults.
2. `stage1_prep_inventory_files.sh` verifies the AWS inventory manifest, schema, and each compressed shard before combining them.
3. `stage2_generate_nrp_inventory.sh` inventories configured Ceph prefixes and
   requires a complete listing for each prefix. Generation protection records
   the opaque Ceph ETag and legacy CSV values from the same ListObjectsV2
   response. Standalone legacy mode uses parallel `rclone` shards.
   A nonzero object named exactly like a listed prefix keeps its literal
   trailing slash. Zero-byte folder markers stay excluded from coverage.
4. `stage3_generate_puts_deletes.sh` compares canonicalized inventories and
   produces report and pending-upload artifacts.
5. `stage4_process_puts_deletes.py` uploads missing objects to Glacier with a
   destination `HeadObject` precheck and append-only activity log.

Stage 4 disables automatic compression on both object streams: a `.gz`, `.zst`,
or other compressed object is copied byte for byte without codec dependencies.
For a missing scientific key, Stage 4 binds the read to the observed source
generation, checks the full byte count and source identity before completion,
and asks S3 to create the archive key conditionally. If another writer creates
the key first, Stage 4 verifies the existing copy. Retention marker renewal
keeps its existing overwrite behavior.

Endpoint resolution remains `NRP_ENDPOINT`, then `ENDPOINT`, then
`https://s3.braingeneers.gi.ucsc.edu`. Stage 2 and Stage 3 resolve
`DATA_LIFECYCLE_CONFIG_PATH`; their default is the policy beside the scripts.
An explicitly empty `GLACIER_PROFILE` selects the default AWS credential chain. Stage 2 retains
subsecond Ceph timestamps for exact membership checks, and Stage 3 still reads
legacy whole-second inventory rows.

## Archive integrity evidence

The scheduled workflow opts into the worker audit. Stage 3 accepts
`--archive-audit-candidates PATH` and uses raw per-object inventory sizes and
timestamps to select existing archive keys that need a live check. The
comparison excludes lifecycle control files and current `NOBACKUP` prefixes.
Retention renewal and the latest timestamp of an atomic group still apply to
cleanup dates. Keys with unsafe or ambiguous source spellings are reported without guessing
which source object to copy. Folder-named payloads are verified and copied
as backup data. Retention reports and cleanup proposals keep their existing
folder-marker exclusions.

Stage 4 accepts the candidate path together with `--archive-audit-issues PATH`
and `--archive-audit-summary PATH`. It checks selected existing archive
objects, objects encountered by the ordinary upload precheck, and completed
uploads. A matching live length and an archive timestamp at least as recent
as the source at whole-second precision pass the metadata check. Changes
observed during reading, inaccessible metadata, and failed uploads produce
issues. Failed retention marker transfers also appear in the audit.
Legacy archive integrity checks use metadata. For catalog-backed generations,
the archive audit verifies the exact source identity and the archived object's
size, source-generation metadata, and native SHA-256 checksum against the
sealed receipt. Recovery can verify the complete SHA-256 over restored bytes.
Every eligible raw source spelling containing control characters is included
in the audit, including unchanged enrolled keys whose normalized archive
metadata matches. Distinct spellings with one canonical key remain
ambiguous findings. Neither condition permits an inferred successful copy.

The issues CSV records canonical keys, machine-readable reasons, and the live
source and archive measurements available for each finding. The summary
records the metadata method, the numbers of checked candidates and PUTs, and
the number of issue rows. Both stages accept repeatable
`--archive-audit-exclude s3://bucket/key` values for workflow-generated state.
A trailing slash excludes a prefix. An exact key excludes only that object.
The scheduled Backup excludes its mutable pointers and compatibility inventory
outputs and still checks objects under immutable run prefixes. The summary
lists those exclusions. Ordinary upload attempts and errors for excluded keys
still follow the established upload policy. Activity logs and standalone exit codes
retain their existing meaning. Workflows publishes the audit files before
turning confirmed findings or incomplete checks into a terminal workflow
failure.

## Immutable source generations and recovery

The archive generation worker accepts a reviewed, digest-pinned batch under
explicit key and byte limits. It conditionally creates separate archive
objects with source-bound reads and SHA-256 validation. It seals the live
catalog under `braingeneers/services/data-lifecycle/archive-generation-catalog/`
and an AWS mirror under `__data_lifecycle_generations__/`. Receipts pin the
catalog digest. The ordinary workflow compares each source listing against a
digest-pinned enrollment inventory. A new key can use its canonical archive
location, with a create-only write and a receipt. A changed key receives a
separate immutable copy. Archive and Ceph receipt listings are reconciled
before using committed coverage. Raw inventories retain physical storage
records. The internal recovery namespaces are excluded from the logical
comparison and cleanup.

A legacy enrollment observation establishes the starting source identity.
Legacy copies still need metadata audits and explicit repair for unresolved
historical discrepancies. Generation-enabled run artifacts include the
exact source inventory, planned generations, checksum-verified coverage,
and an issue report. A reviewed repair plan pins exact source identity and
an aggregate byte cap. Stage 4 validates it against the configured roots
and current source snapshot before attempting any generation capture.
Generation preflight checks use the configured Stage 4 worker and
pending-task limits and report checked and pending-capture counts. The
preflight completes the entire plan and enforces the combined upload
fraction guard before starting any new data transfers. Capture order
remains deterministic across concurrent metadata checks.

Stage 4 continues after an individual capture fails. A mixed batch gets
one receipt for exactly the verified copies, with a batch ID and plan
digest derived from those versions and their archive destinations.
The worker reuses each completed capture's full SHA-256 and AWS checksum
without rereading its source. An empty batch produces no catalog. A
publication or readback failure leaves every affected copy unverified.
A later source change preserves the historical receipt and keeps the
current version out of coverage. The backup audit fails while issues
remain. The reviewed command-line batch still requires every planned
object to succeed under its original batch ID.

Run `python src/archive_generation_cli.py --help` in the worker image for the
reviewed plan, restore status and verification commands. Cold recovery first
restores the AWS receipt and catalog, then selects and verifies their pinned
archive objects. This recovery path uses only AWS credentials. The Ceph
catalog uses conditional creation and byte-for-byte readback. AWS supplies
cold archive checksums. Publication fails if any expected copy, checksum
or catalog entry disagrees. A missing live receipt can be reconstructed
from a verified live catalog and both AWS checksums. If the live catalog
itself is unavailable, restore the documents from AWS for recovery.

The run's `generation-coverage.csv.gz` gives the batch ID and receipt
SHA-256 for an exact source key. During a Ceph outage, UUID names under
`__data_lifecycle_generations__/v1/receipts/` identify mirrored batches.
Run `restore-status metadata --start` and wait for both documents to be
ready. Then run `restore-status objects --source-key "$source_bucket_and_key"
--start` and wait for the selected object. Run the automated verification
with `verify-restores` or keep the restored object at a new local path:

```bash
python src/archive_generation_cli.py \
  --archive-bucket "$archive_bucket" --catalog-bucket "$catalog_bucket" --batch-id "$batch_id" \
  verify-restores --source-key "$source_bucket_and_key" --output "$new_local_filename"
```

Provide `--receipt-sha256` with the object restore and verification commands
when an independent receipt digest is available. Otherwise the CLI verifies
the restored receipt against the native AWS SHA-256. The output command
checks the full restored SHA-256 before creating the local file.

## Retention controls

The pilot online S3 age is 2,531 days. The monthly report includes policy
eligibility dates from the day after the latest UTC 15th through the 15th two
calendar months later, inclusive. This gives unchanged candidates two scheduled
notices before their eligibility day, including candidates dated on the 15th.
Archive-only items use the same notification window and their own retention age.
The backup comparison still uses its `notification_days` advisory window.

The current Ceph `LastModified` timestamp on a zero-byte marker is the sole
renewal signal:

```text
<atomic-dataset>/DATA_LIFECYCLE_RETENTION
<file>.DATA_LIFECYCLE_RETENTION
```

`<folder>/NOBACKUP` excludes a prefix from future backups and can be removed to
re-include it. Scientific objects are never self-copied to renew retention.
Markers are copied to Glacier for backup completeness, but a stale Glacier
marker does not extend retention after its current Ceph marker is removed.

## Monthly cleanup preview

Workflows runs this job on the 10th. It looks for a completed retention
policy report in S3 and uses publication of the report as evidence of notice.
The preview checks the run-specific completion manifest, candidate JSON and
CSV, and notice text artifact. The production reporting calendar starts
December 15, 2026, so older trial bundles cannot satisfy the check.

An item can be proposed after a qualifying report from two cycles earlier
and its own eligibility timestamp. Items due later than the 10th carry
forward. Preview checks live keys, sizes, timestamps and Ceph retention
controls. It also requires a current same-key and same-size long-term Glacier
copy at least as new as each S3 object, or live Ceph absence for a Glacier-only
candidate. These metadata checks do not compare archive object content hashes.

The independent Workflows parameters `s3_mode` and `glacier_mode` default
to `dry_run`. The preview rejects any other value. The worker has no delete
operation. Every run writes a separate validation report and a CSV of exact
targets. If a required check fails, the workflow publishes the blocked
report and fails with an empty operation list.

## Build, test, and publish

Run image operations from the Mission Control repository root:

```bash
make data-lifecycle-build
make data-lifecycle-test
make data-lifecycle-push
make data-lifecycle-shell
make data-lifecycle-run-local
```

`data-lifecycle-push` publishes both the immutable version from `VERSION` and
`latest`. Bump `VERSION` in the same change as a new release, publish the image,
then update every backup/report workflow image pin and its tests.

The Stage 4 multipart reproduction harness remains available for controlled
development-bucket testing:

```bash
make data-lifecycle-stage4-upload-repro \
  DATA_LIFECYCLE_STAGE4_POC_SOURCE_FILE=/tmp/HET3-6.raw.h5
```

See [`docs/multipart_root_cause_analysis.md`](docs/multipart_root_cause_analysis.md)
before changing upload request shape.

## Operational validation

The backup reprocess-check tooling is under
[`skills/backup-reprocess-check/`](skills/backup-reprocess-check/). It waits for
an AWS inventory, runs the same pinned image twice, and reports duplicate or
steady-state failure patterns. Use the local AWS CLI profile
`aws-braingeneers-backups` when inspecting backup inventory buckets; default
AWS credentials may not be valid for that account.
