# Registering a task

`nrp-monitor task add TASK.json` validates the file, copies it into the monitor's state, and the next pass starts
it. A task is refused (nothing is registered) with a list of every problem found.

## Fields

Required: `name` (lowercase letters, digits and `-`, at most 40), `goal`, `approved`, `stages`.

- `approved`: the user's approval in their own words with the date. Not a summary of your own judgment.
- `notes` (at most 4 KB): what a fresh agent needs: how the Job works, what a good result looks like, where outputs go.
- `code`: `{repo, subdir?, commit?, dirs?, bundle_prefix?, branch_prefix?}`. Registers a Git clone on
  `monitor/<task>`. Set `subdir` to the working folder and `dirs` to the clone-relative folders to ship.
  Shipping defaults to `subdir`, or the clone root when it is unset. The sparse clone includes `subdir` and the
  declared code directories. Without `subdir` the whole repo is cloned, which is refused above 200 MiB unless
  `full_checkout: true` (say why in `notes`). Set or change the shipping directories with
  `nrp-monitor task code NAME --replace --dir path/to/code --dir path/to/other-code`.
  The clone lives at `~/.cache/nrp-tasks/<task>/repo` and is pruned 3 days after the task ends
  (7 while an `on_done` continuation is still unregistered). The monitor can restore it from the source repo
  and its saved `~/.local/state/nrp-monitor/tasks/<task>/code.bundle`.
- `namespace` (default `braingeneers`), `mode` (`auto`: agents repair and resubmit, `watch`: any failure goes to the
  person), `max_retries` (nonnegative integer; default `max(4, ceil(n_stages/4))`; explicit values win), `label`.
- `origin` (**required** for `task add`): `{title, link, assistant?, collaborator?, harness?, session?, cwd?}` of the chat or ticket the work came from.
  `harness` + `session` + `cwd` make the chat wakeable whatever it runs in: `claude` (Claude Code session id), `codex` (Codex session id) or
  `t3` (thread link; webhook preferred when configured); flags `--origin-harness`, `--origin-session`, `--origin-cwd` (operations.md, "Waking the coordinator chat"). Without it
  the task is refused (v3; an alert would name no chat and wake nobody). Pass it in the file or with `--origin-title/--origin-link`.
  A continuation registered by a continue agent inherits its parent's origin (only a warning if the parent had none).
- Continuation, at least one of (a task with none is a warning, or a refusal with
  `NRP_MONITOR_REQUIRE_CONTINUATION=1`):
  - `on_done`: `{"plan": "path/PLAN.md#plan-id", "from_step": "N"}`. The plan section needs a run header with the
    approved range and stops. A continue agent checks the step's "done when" and may register the next approved step.
    **Several tasks may share one step** (per-cell fan-outs): register each with the same `from_step`. The step is done when all of
    its tasks are (cancelled ones do not count; one that needs the owner holds it), and its continuation runs once, when the last
    one finishes; the others are closed as `COVERED`. A continue agent may register several tasks for the next step in one run.
  - `followup`: text (at most 2 KB) saying what a one-shot read-only agent should report when the task is done.
  - `digest_only`: a reason (8-300 characters) nobody needs to look at the result. It turns off the completion wake of the
    coordinator chat; the task only reaches the digest. Not for a step followed by checks, a report or a named stop: use `on_done`.
- `handoff`: path to the markdown handoff the registering agent writes from `scripts/templates/handoff.md` (absolute,
  `~`, or relative to the task file's folder); `task add` validates it and copies it into the task's folder, where the
  fix and continue agents read it. Missing, empty or thin (a `## Registrar` of under 200 characters) is a warning, or a
  refusal with `NRP_MONITOR_REQUIRE_HANDOFF=1`. It is usually written after the task is registered, so
  `nrp-monitor task handoff NAME FILE` attaches it later. A handoff named here whose Registrar does not say how failures are handled
  (the monitor's subagents first, this chat as a last resort, then the owner: the words `subagent`, `coordinator`, `escalat` or `last resort`)
  is refused with the wording to add, before anything is cloned, copied or registered; a continuation registered by the plan agent is
  only warned. Format and ownership: [handoff](handoff.md).
- Stage fields read by the previews and `task add` warnings: `ramp_seconds` (0-900, the warm-up the stage's pods skip; also read from
  `--ramp-seconds N` in a container's command or args) and `input_bytes` / `input_gb` (the input each pod reads). Relative `manifest`
  paths resolve beside the task file (then the current directory), in `task add` and in `--stage-json` previews alike.

Util flags: a util fix agent may answer `UTIL_OK: evidence` for a healthy Job flagged only by the lab floor; the script accepts it
a limited number of times per task (utilization.md, "Util waiver"). Task-level settings `util_waiver_max` and
`util_waiver_hours` are in `config.json`, not in the task file.

Per stage: `job` (the Job's DNS name, must equal `metadata.name` in the manifest), `manifest` (path to the Job YAML),
`done_s3` (full `s3://bucket/key` URIs of single objects that exist only when the stage succeeded; checked exactly,
never as a prefix), and optionally `id`, `after` (stage ids), `after_s3` (URIs that must all exist before submitting, a
gate on another task's success marker), `state` (`pending`, `running` to adopt a Job already submitted, `done`),
`gpu_ok_until` (`YYYY-MM-DD`, required when the manifest requests a GPU and no approved plan covers it), and `resumable` (`true` only when
re-running the stage skips items whose outputs already exist; then a deadline timeout is resubmitted once with 2x the deadline without
any agent. Never set it for a stage that restarts from scratch).

A stage registered in `running` state adopts an already submitted Job. `mode: watch` skips automatic repair
and resubmission. The monitor still owns successful-stage cleanup and can enforce utilization limits. For
observation only, keep a yielding Kubernetes wait in the active session.

## Manifest rules checked at registration

`activeDeadlineSeconds` set, `backoffLimit: 0`, `ttlSecondsAfterFinished` of at least 3600, no long sleep, name matches.
Derive the deadline from measured runtime with margin; the queue counts toward it.

## Shipping code

Ship code in the image or as a disposable S3 build artifact. Keep code out of ConfigMaps and Secrets.
The Git source repo is authoritative. Authenticated lab users are trusted.
Use `braingeneerscache`, the bucket Workflows uses, for code bundles including
those from private repos. Lab credentials can read those bundles. The task
branch uses the source repo's existing access settings, including public visibility.

1. Declare the directories in `code.dirs`: each entry must be an existing folder inside the clone, not a file and not a symlink (`task add`
   and `task code` refuse anything else with "code directory X must be a folder inside the clone without symlinks"; to ship one file, list its
   parent folder). The bundle preserves paths from the clone root. The shipper commits
   changes in those directories on the task branch and packs the selected regular files directly from that
   commit. Untracked files require a repeatable `--add PATH`. Credential-like paths
   are refused before a push or upload, even when declared. Symlinks and excluded caches stay out of the archive.
   **Exclusion rules** (applied to every path in the archive, relative to the repo root, so a parent folder counts): any path with a component
   named `.git`, `__pycache__`, `.pytest_cache`, `results`, `node_modules`, `.aws`, `.env`, `.ssh` or `.netrc`; and any file ending `.pt`, `.npz`,
   `.npy`, `.pth`, `.safetensors`, `.h5`, `.nwb`, `.fasta`, `.fa`, `.gz`, `.tgz` or `.zip`. These are left out silently, so `task add` refuses a task whose
   manifest command or args name an existing file (or tracked folder) inside `code.repo` that a rule excludes (e.g. `python results/NUP/pod.py`):
   the message names the path and the rule. Move the file to a path the rules do not exclude, keep it outside the checkout and read it from S3,
   or set `code.subdir` / `code.dirs` to ship from a folder that holds it under an allowed path. Paths that do not exist in the checkout
   (an output the job writes) and S3 URIs are not references.
   `task add` fills the pins itself: for a task with a code clone it runs the reship synchronously for every stage whose manifest declares
   `NRP_CODE_URI` with unfilled pins, before it returns, and prints `reshipped JOB at task add: ...`. If that reship fails, `task add` says
   so (stderr, and a task event), the task stays registered, and the hold below applies until `nrp-task reship JOB` succeeds.
   The hold covers the whole task: its reason (and `task show`) lists every stage whose pins are unfilled, with `NRP_TASK=<task> nrp-task reship --all`,
   which reships each of them.
   A stage whose manifest declares `NRP_CODE_URI` but whose `NRP_CODE_URI`, `NRP_CODE_SHA256` or `NRP_CODE_COMMIT` is not filled (empty, a
   placeholder such as `TBD`, `<sha>`, `${SHA}` or all zeros, or not a hash), or whose other declared `NRP_CODE_*` pins are, is never
   submitted by any path (first submit, retry, resubmit, OOM bump, restart, `nrp-task submit`): the check runs before any Job is deleted or
   created and does not depend on timing. The pass holds the stage as `waiting for reship` (`task show`: "pending because: code pins not
   yet filled (reship pending)"; `task list`, the digest; one `waiting-reship` digest row, no failure, no wake) until the pins are filled,
   then submits it on the next pass. A task with no code clone and unfilled pins is refused as before ("code bundle refused ... no code clone").
2. Use `NRP_TASK=<task> nrp-task ship NAME [--from SUBDIR] [--add PATH ...]` to print the Job container env and a startup command
   that downloads, verifies the SHA-256, extracts and runs from the bundle root. `NAME` starts with the task name.
   `--from` selects one directory for this invocation. The manifest records that selection for recovery.
   To initialize or update the monitor's stored manifest in place, put an `NRP_CODE_URI` entry (an empty value is
   sufficient) in exactly one container or init container; `task add` then reships it (item 1). Run `NRP_TASK=<task> nrp-task reship JOB`
   yourself only after changing the code or when the reship at `task add` failed, and only after the previous Job has finished.
   Reship is for a task with a code clone. A stage whose
   `NRP_CODE_URI`, `NRP_CODE_SHA256` and `NRP_CODE_COMMIT` are already literal (a task that reuses another task's bundle, see "Cross-task
   production stages" below) needs no reship: in a task without a clone `nrp-task reship JOB` says so and names the bundle, and the monitor
   submits the pins as written. The job's startup must consume
   `NRP_CODE_URI` and `NRP_CODE_SHA256`, either through the printed command or its own entrypoint.
3. Shipping pushes to the source checkout's `origin` as `nrp-tasks/<owner>/<task>` before any S3 upload. Set
   `code.branch_prefix` in the task or `code_branch_prefix` in the owner's `config.json` to change that
   directory. The default S3 prefix is `s3://braingeneerscache/nrp-monitor/code/<owner>`, with bundle names
   `<sha256>.tgz`. Objects in that bucket expire after 90 days. Override the directory with
   `code.bundle_prefix` (or `task code --bundle-prefix`) or the owner's `code_bundle_prefix`. Use a prefix
   with a lifecycle rule for build artifacts. Keep `s3://braingeneerscache/braindance/` reserved for its existing use.
4. Submit and resubmit verify the exact S3 object. When it has expired, the monitor rebuilds the recorded SHA-256
   from the recorded Git commit, fetching the commit when needed. It refuses to submit if the digest cannot
   be reproduced. Job env and task state record the bundle SHA-256, repo, commit, remote, branch, directories
   and push status. The monitor preserves the submitted provenance in the stage's completion record
   (`done_code`) after it verifies the success markers.
5. After the task finishes, use `nrp-monitor task code-cleanup NAME --dry-run` to inspect the changes, then
   run without `--dry-run` to push `nrp-run/<owner>/<task>/<stage>` tags for all submitted pushed commits and delete the
   remote task branch. A tag conflict or newer branch tip prevents deletion. Keep these tags for reproducibility.

Shipping refuses missing credentials, a missing remote, or a rejected push. For one-off debugging,
`ship --allow-unpushed` or `reship --allow-unpushed` permits a failed push and records
`NRP_CODE_PUSHED=false` and `NRP_CODE_DIRTY=true` in the Job env and completion record. Such a bundle
still comes from a local commit. Never use unpushed runs for reported results.

**Legacy pv3 adapter.** Existing registrations with the old package paths or job spec continue to use
`pkg_dir` and `extra_pkg_dirs` and update the existing S3 spec and bundle location. `code.adapter: "pv3"`
selects that behavior explicitly. To migrate a stage, first give its job startup support for the generic env,
declare its clone-relative directories with `task code --replace --dir`, then initialize the env and
reship when the previous Job has finished. Jobs already running can finish with the legacy adapter.

New task Jobs and S3 checks carry `nrp-monitor/owner`. Diagnostics also read `pv3/user` on existing pods.
Account utilization and ownership checks still use the NRP-provided `nrp.ai/username` annotation.

## Example

```json
{
  "name": "<user>-extract",
  "goal": "Extract features for dataset X with the approved image",
  "approved": "Alice, 2026-11-09 in chat: go ahead with the extract run",
  "notes": "One Job per dataset. A good result is features.npz plus DONE. Resources were sized from the 2026-11-08 pilot.",
  "origin": {"title": "Dataset X features", "link": "https://example.org/the-chat"},
  "digest_only": "Throwaway probe; nobody reads the result",
  "stages": [
    {"id": "extract", "job": "<user>-extract-a", "manifest": "manifests/<user>-extract-a.yaml",
     "done_s3": ["s3://braingeneersdev/alice/demo/extract/DONE"]}
  ]
}
```

## Commands

`nrp-monitor task list`, `task show NAME`, `task code NAME` (declare reship's code dirs), `task stage NAME STAGE --resumable` (mark a stage of a registered task resumable, as `resumable: true` in TASK.json would; `--done-s3 URI` replaces its success marker; `--exclude-node NODE` persists a node exclusion), `task handoff NAME FILE`, `task watch NAME`, `task resume NAME` (continue after a person or the coordinator chat decided, from
`NEEDS_OWNER` or `WITH_COORDINATOR`; `--gpu-ok-until DATE` after extending a GPU approval), `task needs-owner NAME --reason TEXT` (run by the
coordinator chat only when the owner is truly needed: sets `NEEDS_OWNER`, sends the one DM), `task cancel NAME [--keep-jobs]` (cancels the task and deletes its live Jobs, Failed ones too: logs and pod evidence saved first, owner and UID checked, one task event and one printed line per Job; the cancel stands even when a Job is refused, and then the exit code is 1 with the exact reason, so run it again after fixing the cause; `--keep-jobs` only marks the task cancelled and leaves the Jobs running; while a monitor pass is running the task is cancelled but the Jobs are left, with a message to run it again), `status`, `digest --hours N`,
`origin task NAME --title .. --link .. [--harness claude|codex --session ID --cwd DIR]` (add or fix attribution and the wake target later). Agents use `nrp-task`, a wrapper that validates
every argument; it is their only shell tool for task work.

## Smoke/profile sizing

The script never chooses or launches a full fan-out on its own after profiling. Register a measuring Job (`sizing_canary: true`, or
`purpose: "smoke"`/`"profile"`; at most `smoke_max_jobs` pods) with the two heaviest inputs plus one typical input, each pod a
production-sized batch, wrapped with nrp-cluster's `memory_peak.py --sizing`. The production stage
(`sizing: {canary, record, input_tier, process_count[, items_per_pod]}`, same-task canary in `after`) is gated on the record: sizes come
from it, never by hand. When the canary finishes, the monitor writes and judges the record by itself on the next pass: a pass is a
digest row, a refusal or a record that cannot be built wakes the owner; `nrp-monitor task sizing-record NAME STAGE` re-runs it by hand.
Before registering the production stage, preview it: `nrp-monitor task sizing-identity NAME --stage-json DRAFT.json...` and `sizing-gate NAME
--stage-json DRAFT.json...` (each file is a stage object, a list of stages or a whole TASK.json, so one call previews a whole task; NAME may be
a task that is not registered yet, which is judged with the account ledger and gates but no task state; a stage that declares `sizing.record` or
`sizing.canary` counts as part of a fan-out, as in the registered path; nothing is registered or written; on the canary itself `sizing-identity` reports the missing sizing block and
`sizing-gate` reports the canary as exempt). Patterns: a combined task is preferred; for a canary registered alone use
`sizing.canary: "TASK/STAGE"` (done, same namespace, after `nrp-monitor task sizing-declare TASK STAGE --input-tier T --process-count N`,
or `sizing_identity` at registration); several one-pod stages may declare the same `sizing.record` and are gated, waved and counted
against the 400-Job and ramp caps as one fan-out; a GPU stage of 30 GPU-minutes or less is one pod with `small_gpu_stage: true` and
`gpu_minutes` (no record; a fan-out of it is refused with "merge into one pod"). See [utilization](utilization.md) and the nrp-cluster
"Sizing" section.

### Cross-task production stages (reusing a canary task's record and bundle)

When the measuring Jobs ran in their own task (the canary task, registered and finished or still running), register the production stages as a
second task that borrows its sizing and its code:

- Each production stage declares `sizing: {canary: "CANARY_TASK/CANARY_STAGE", record: "s3://.../sizing/<name>.json", input_tier, process_count}`
  (same namespace). The canary stage must have declared what it measured (`sizing_identity` at registration, or `nrp-monitor task sizing-declare
  CANARY_TASK CANARY_STAGE --input-tier T --process-count N`). The production task has no canary stage of its own, and nothing may fake a
  `done` stage.
- One-pod production Jobs that share one `sizing.record` need no `fanout: true` and no `after` chain: they count together for waves, the ramp
  cap and the 400-Job cap. Put every Job of a variant on that variant's record (`input_tier` per variant).
- Code: the production manifests carry the canary's exact `NRP_CODE_URI`, `NRP_CODE_SHA256`, `NRP_CODE_COMMIT`, container name and image digests
  as literal values (the record's identity includes them; any difference holds the stage). The production task has no `code` block, so there is
  no clone and `nrp-task reship` is not needed: it prints "reship is not needed ... from bundle X". If the bundle expires from S3 the monitor
  cannot rebuild it without a clone; re-register with a `code` block in that case.
- Preview before registering: `nrp-monitor task sizing-gate NEWNAME --stage-json production/TASK.json` (or one file per stage). It answers HELD
  ("a completed measuring Job with a sizing record is required") until the canary is done and its record is written, exactly as the registered
  stages will, then PASS. The record is written automatically when the canary task's Jobs finish; production stages submit in waves after that.

Preview details: a relative `manifest` resolves beside the JSON file (then the current directory), as in `task add`. A missing manifest prints
`ERROR: manifest not found: PATH` and exits 3 (1 means HELD). `sizing-gate` and `task add` also warn (never refuse) when a stage's ramp is too short
for its start phase: its `--ramp-seconds` (or `ramp_seconds` field) is below the sizing record's `time_to_band`, or there is no record yet, the ramp is
under 600 s and the declared `input_bytes` / `input_gb` is 5 GB or more per pod. The ramp window the record derives for the monitor stays clamped to 5-15 minutes.

Short items: when a canary pod's batch ends before the ramp, `memory_peak.py` uses the measured `time_to_band` as the ramp (the row says
`ramp_source: time_to_band`) and, with at least 60 s left after it, reports a short run. A pod that never reaches the band is refused, with the
numbers (run time, ramp, time to band). Pods whose items are short need more items per pod or a `--ramp-seconds` below the item runtime, and production
must use the same `items_per_pod` as the canary (`sizing.items_per_pod`; a longer production batch is refused).

Pods packed by bytes (`sizing.work_unit`): the batch-size rule above assumes work scales with the item count. When pods are packed by bytes
(5-20 items, about the same bytes each), declare `sizing: {..., "work_unit": "bytes"}` on every production stage of the record (default `"items"`,
unchanged) and the unit of work becomes input bytes. Production stages declare the bytes each pod reads with `input_bytes` (or `input_gb`; the
existing fields that also drive the ramp warning); the canary stage declares what its measuring pods read, as one number for every pod or a list
with one entry per index (`"input_gb": [50, 50, 20]`, the list length must equal the canary's pod count). The rule passes when the most bytes any
measuring pod covered is at least 95% of the heaviest production pod's bytes (largest `input_bytes` among the stages sharing the record; the 5%
tolerance is `BYTES_TOLERANCE`); `items_per_pod` is then not needed. If the canary stage declares nothing, the record's rows are used when they carry
`input_bytes`. Bytes declared on one side only hold with a message naming what is missing. All stages sharing a record must use the same
`work_unit`. `sizing-gate --stage-json` applies the same rule. Example production stage and canary stage:

```json
{"id": "prod-s001", "manifest": "prod-s001.yaml", "input_gb": 50,
 "sizing": {"canary": "canary-standard", "record": "s3://bucket/P3/_sizing/standard.json", "input_tier": "standard", "process_count": 20, "work_unit": "bytes"}}
{"id": "canary-standard", "manifest": "canary-standard.yaml", "sizing_canary": true, "input_gb": [50, 50, 20]}
```

Declaring bytes on an already-registered task (no hand edit of task.json): `nrp-monitor task stage NAME STAGE --input-bytes N` (or
`--input-gb X`; one number for every pod, or a comma-separated list, one entry per pod index: `--input-bytes 49970060223,49999919164,49975754068`;
for a measuring Job the list length must equal its pod count, values must be positive numbers, as at registration) and
`task stage NAME STAGE --work-unit items|bytes` (on a production stage's `sizing` block; the measuring Job has none). For many stages at once:
`task stage NAME --from-task TASK.json` copies only `input_bytes`/`input_gb` and `sizing.work_unit` from the stages of that file whose ids match
(it never copies process count, input tier, canary, record, items_per_pod or anything else, which belong to registration and `sizing-declare`);
an id the task does not have, or any invalid value, refuses the whole file and nothing is applied. Stages the file does not mention, or
mentions without these fields, are untouched, and a value equal to the stored one is not a change. Each command is one task_txn with one task event
(a bulk copy logs one event naming the stages). A running or done stage refuses changes to its own fields; the exception is a done measuring
Job (canary), which may take `--input-bytes`/`--input-gb` because that is metadata about what it measured. A changed pending stage drops its
stale `sizing_hold` text, and the gate re-evaluates every pending stage on each pass as before. All stages of a record must still agree on
`work_unit`; the command prints a note (computed after all changes are applied) while siblings still differ. `--resumable`, `--exclude-node` and `--done-s3` are separate commands.

Preview overlay: in `sizing-gate` / `sizing-identity --stage-json`, a draft stage whose id matches a registered stage is that stage with the
draft's sizing fields laid over it: it keeps the registered state, record, `done_s3` and other fields, and only `input_bytes`/`input_gb`
(a draft key replaces both registered keys) and `sizing.work_unit` / `sizing.items_per_pod` come from the draft. The manifest stays the registered
stage's (the monitor's pinned copy) unless the draft's manifest parses to the same content; a one-line note on stderr says how many stages kept theirs, so a draft that
points at an unpinned repo manifest is not held for "pinned images". A draft that names a different `sizing.canary`, `record`, `input_tier` or `process_count` than the registered stage is refused (use another
id to preview different sizing). So a TASK.json with the same stage ids as the registered task previews bytes mode against the completed
canary and its record, and no stage says "a completed measuring Job with a sizing record is required" any more. Drafts with new ids behave as before.

OOMs on record-sized stages (coordinator choice, 2026-12-10; spec C7). The OOM wake, the Tier 0 x1.3 raise, the OOM floor and the pod evidence all use
the memory limit the pod was **submitted** with, not the manifest file (a record-sized stage is resized in the submitted copy; the file keeps the unsized
value): the monitor records each pod's container limits and requests with its other pod evidence, and reads the stage's applied sizing record, then the
file, only when no pod says. One OOM on one stage of a shared record affects only that stage (normal OOM handling; its raised retry goes out once, then the
record is stale for that stage); the digest says once that the record "needs re-measure", the S3 record is never edited, and the task's other stages keep
running and submitting. A second OOM among the stages sharing the record (the same stage again included), or OOMs on more than 10% of them, whichever
comes first, holds the record's not-yet-started stages (`SIZING HOLD: this record is held after OOMs ...`) and wakes the coordinator once with the evidence
(stage, job, input bytes, peak against limit). Running stages are untouched. A re-measured record ends the hold, or `nrp-monitor task resume NAME
--release-record-hold` releases it (a plain `task resume` keeps it); only OOMs after the release count toward a new one.

A recorded `oom@X` limit larger than the limit the pod really ran with (older code read it from the manifest file) is lowered to the true one from the pod
evidence or the stage's applied sizing, every pass, with a task event "corrected OOM limit 4Gi -> 1342Mi (source: ...)"; the coordinator can force it with
`nrp-monitor task oom-limit NAME STAGE --from-applied [--container C]`. A `task resize` with a memory value made after an OOM stands at submit over the record
and the OOM floor when its limit is at least 1.3 x the true killed limit (refused at the command below that, with the numbers); the NRP band and the exemption are
still checked on the resized pod. NRP- and lab-infeasible holds print the sized request and limit, the floor and its source, and the mean used.

Mark profile and smoke stages `purpose: "smoke"` or `"profile"` (boolean `smoke`/`profile` also accepted). Registration refuses Job
`spec.parallelism` or `spec.completions` above `smoke_max_jobs` in nrp-cluster's shared utilization-policy.json (default 3). Select inputs
before registration; the script cannot infer the largest input. Do not register speculative full fan-outs behind profile stages.

`nrp-monitor task stage NAME STAGE --resumable` marks an existing stage via task_txn and logs an event. Use only when rerunning skips finished items.
`nrp-monitor task stage NAME STAGE --done-s3 s3://bucket/key` replaces the stage's success marker (one exact object, checked like `task add`; it may not repeat an `after_s3` gate). Use it when a Job's output prefix changes instead of editing task.json.

## Coordinator use of nrp-task

Outside a monitor-spawned agent, choose a task with `NRP_TASK=<name> nrp-task ...`.
For example `NRP_TASK=my-task nrp-task reship my-job`. Use `nrp-monitor task list`
for names; help needs no environment variable (`nrp-task reship --help`).
`nrp-monitor task stage NAME STAGE --exclude-node NODE` adds a persistent explicit
exclusion to that stage's manifest. Repeat the flag for several nodes. This is separate
from the shared automatic fault list whose entries decay after 24 hours.
Resume/submission saves logs and deletes leftover terminal Jobs before applying;
it refuses running or pending Jobs and refuses an uncertain status check.

## Memory observations and held completion

Running utilization flags are observations, not failures. Add a positive `measured_runtime_seconds` to a stage when measured history exists; without it, memory LOW review ramp-up lasts 30 minutes. NRP-band actions use a shorter ramp-up (at most 15 minutes; 10 without history); see [utilization](utilization.md). Per-pod peaks, OOM limits and review evidence persist with the stage. See [utilization](utilization.md) for the exact sizing rule and worked example.

Each pass also checks NEEDS_OWNER and WITH_COORDINATOR tasks. When the held stage Job is Complete and all exact `done_s3` markers exist, the stage becomes done, an event records recovery, and the hold clears. Normal next stages and plan-step completion wakes then proceed. Complete Jobs with missing or unreadable markers stay held and name the missing evidence.

### Changing the owning chat

`nrp-monitor task origin NAME` shows the current origin. It is an alias for `origin task NAME` and accepts the same flags.
To move ownership, use `task origin NAME --replace --chat '<t3-thread://v2/ENV/THREAD>' --evidence 'how verified'`.
For a Claude or Codex session use `--chat SESSION --harness claude|codex`; title is optional.
A different link or session clears unspecified old chat details while preserving the collaborator.
Previous origins remain in `origin_history` with replacement time, replacement evidence and changer (`--by`, otherwise the current session or `cli`).
`task show NAME` lists them. The task log records old and new origins and the changer.

If the old origin chat is the main chat, `--replace` moves the main chat to the new chat too and prints that it did.

### Main chat and session-start status

`nrp-monitor status --quiet` (the SessionStart hook) shows global notices only in the main chat: excluded nodes, tasks that need the owner, runners out of usage.
Other chats see only tasks that need the owner and have their own origin, the scheduler warning and "NO runner left".
A chat with an unknown id, or any chat while no main chat is set, gets one line pointing to `nrp-monitor digest` when it hid something.
Plain `nrp-monitor status` shows everything. The digest lists blocked runners.

`nrp-monitor main-chat` shows the main chat. `--here` sets it from this chat's id (the T3 link cannot be read from the environment; add `--link` to record it).
`--link t3-thread://v2/ENV/THREAD [--title T]` sets it explicitly. `--clear` removes it. It is stored as `main_chat` in `config.json`, and each change is logged.

### Queue waits

Stages may declare `"queue_wait_ceiling": "6h"` (positive durations in seconds, minutes, hours or days: `s`, `m`, `h`, `d`).
The default is six hours for manifests requesting `nvidia.com/gpu`, with no default ceiling for CPU stages.
The timer starts when a pod is first observed Pending with an Unschedulable scheduler condition, persists across passes,
and resets when scheduled or on a new attempt. Pending log messages repeat only for changed reasons or hourly;
the digest shows the current wait once.
At the ceiling the existing coordinator wake route holds the task and explains the wait and scheduler reason.
The Job remains queued. Choose `nrp-monitor task resume NAME` to keep waiting with a doubled total ceiling, or cancel.
A stage may also declare `"cpu_fallback": "/path/to/cpu-job.yaml"` or a resources override such as
`"cpu_fallback": {"requests": {"cpu": "4", "memory": "8Gi"}, "limits": {"cpu": "4", "memory": "8Gi"}}`.
Only a declared fallback is offered; the coordinator decides how to apply it. The monitor never switches or fans out automatically.
If the pod gets scheduled while held, the queue hold clears automatically.

### Resource groups and retry sizing

An optional stage `resource_group` is a nonempty string identifying sibling stages in this task
whose templates have the same resource needs. Declare it only for compatible containers, images,
commands and arguments, apart from item/shard selectors. The monitor also requires matching ordered
container names and images; it does not guess equivalence from command text. Without a group,
no propagation occurs. When a stage succeeds after a Tier 0 or fixer resource retry, the CPU and
memory requests/limits recorded at retry submission raise (never lower) unfinished siblings' manifest values. Every changed
sibling gets an event. Running Jobs are left alone; the files apply on later submission/retry.
Resource, infra and queue retry budgets are per stage (a lost pod or a stuck queue on one shard says nothing about the others); code, util, outputs and unknown budgets are task-wide; `max_retries` remains the task-wide cap.

Before the first submission of a pending stage, after its dependency and `after_s3` gates pass, the monitor checks
all exact `done_s3` objects. If all exist, it marks the stage done, records reuse in the event log and digest,
and proceeds with dependents and completion actions. Missing or unknown checks submit as usual. Retries keep their
existing handling. There is no force-rerun field: use fresh output keys for a new computation.

`task resume --note TEXT` also saves a dated coordinator decision in the handoff's Fix log (when attached),
without changing the Registrar. Entries use the existing 1500-character sanitization/truncation limit; prompts retain
newest entries and point to the full file for omitted history. Triage and fix agents apply matching standing decisions
within the task approval. Resume without a note adds no handoff entry.

## Reusing coordinator decisions

Failures and retry attempts carry a 16-character SHA-256 fingerprint, shown by `task show`, in wake summaries and in agent prompts. Failure detail is lowercased, the stage's own job name replaced, hexadecimal runs of at least eight characters and digits normalized, and whitespace collapsed. The class and explicit `resource_group` also enter the hash. Without a group, container image plus command/args identify the workload; shard/index selectors are normalized while image versions and scientific arguments remain significant. Missing manifest identity isolates the stage.

Record a decision with:

```sh
nrp-monitor decide TASK FINGERPRINT --action resubmit --scope task --why 'Known transient; retry unchanged'
# Or record the failed stage decision while handing work back:
nrp-monitor task resume TASK --note 'Current manifest incorporates the approved fix' --decide resubmit_with_manifest
```

`decide` defaults to `--scope stage`; `--scope task` covers matching sibling failures inside this task only. `--max-uses N` limits successful applications; omission means unlimited within retry budgets. `task resume --decide` records task scope and keeps the note in the Fix log. Entries in `<state>/tasks/TASK/decisions.json` contain fingerprint, action, scope, stage where applicable, max_uses, uses, who, why and timestamp. A newer decision replaces the same fingerprint/scope/stage entry.

Actions: `resubmit` retries without an automated manifest edit; `resubmit_with_manifest` uses the current manifest file as edited by the coordinator; `escalate` always goes straight to the coordinator (bypassing deputy); `skip_reuse` marks the failed stage done only when every exact `done_s3` object exists. Script decisions run before triage and other Tier 0 repairs, never cross tasks, and consume the same retry/class budgets as other submissions. A refused retry does not consume a decision use. `skip_reuse` consumes a decision use but submits no retry. Watch-only tasks do not apply decisions.

The deputy may use `nrp-task decide FINGERPRINT --action ACTION --why TEXT [--max-uses N]` (always task scope), then `nrp-task apply-decision`. It can use `nrp-task retry-cap N` to raise the task cap to at most the scaled default; it cannot reset class budgets. Existing registered tasks retain their stored cap; the scaled default is applied only when a newly registered task omits `max_retries`.

### Late plan members and backup check-ins

A sibling continuation covers a task only while running, or when it closed CONTINUED/WAITING and started after
that task was registered. Failed, stopped, and NOT-DONE checks never cover siblings. A late registration on an
already checked step gets its own check and wake; group wakes remember the members already announced and
announce again after new members finish. Register a fan-out together to retain one aggregate completion wake.

Run headers accept `fallback_hours: 3` (positive hours, default three) and `fallback: off`. With all tasks terminal,
running/waiting plans receive exactly one backup coordinator wake after that much inactivity. Task registration,
plan sync, wake-review, and delivered ordinary coordinator wakes restart the clock and allow one more check-in
after the next idle period. The backup attaches to the latest finished task with a coordinator route; its own
delivery does not restart the clock. `plan-fallback` is recorded in the ledger and digest. A waiting plan with
a delivered planned owner stop stays in the digest without backup wakes. No additional owner DM is sent.

Close a finished plan with `nrp-monitor plan close ID --why "Results reviewed and delivered"`.
Closed plans show as `[closed]` in `plan list`, receive no idle fallback wakes or new on_done
continuations, and leave the digest’s waiting list. The reason and time remain in plan events.
Closing refuses live bound tasks or running continuations; `--force` lists them and leaves them
running. `plan sync PATH#ID` preserves closure; use `plan sync PATH#ID --reopen` to resume.

When a plan waits on a decision only the owner can make, the coordinator runs
`nrp-monitor plan needs-owner PLAN --reason TEXT` (optional `--by WHO`). This sends
one owner DM and pauses idle coordinator check-ins. The owner continues with
`nrp-monitor plan resume PLAN [--note TEXT]` or `nrp-monitor plan sync PATH#PLAN`
after updating approval. For a finished task linked to a plan, `task needs-owner`
hands the plan to the owner without changing the task.


Use the configured NRP username followed by a hyphen for both task and Job names.
Job manifests require `restartPolicy: Never`, `backoffLimit: 0`, a TTL of at least
3600 seconds and ephemeral-storage requests and limits on every container, including
init containers. End the command when the work finishes. Registration runs NRP
preflight with the copy bundled in nrp-monitor (or an installed NRP skill). Set
`NRP_PREFLIGHT_PATH` to choose a script explicitly; registration refuses if none is found.

Code bundles older than 30 days are refreshed at shipping and before submission,
including retries. The manifest records the uncompressed tar hash for recovery and
the gzip hash for transfer verification. Cleanup preserves conflicting provenance tags
by appending the commit ID.

**2026-11-25 legacy adapter removal note.** Remove the pv3 adapter once no registered
task uses it. From the monitor's `scripts` directory, scan current task state with
the same selector used by `nrp-task reship`:

```sh
python3 - <<'PYSCAN'
from nrp_monitor import code_shipping, state
for name in state.task_names():
    task = state.task_load(name)
    if task and task.get("code"):
        for stage in task["stages"]:
            if code_shipping.shipping_adapter(task["code"], stage.get("manifest")):
                print(name, stage["id"])
PYSCAN
```
