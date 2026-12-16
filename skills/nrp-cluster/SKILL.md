---
name: nrp-cluster
description: Local workload optimization before scaling, Braingeneers setup, stricter lab rules, and troubleshooting for Kubernetes Jobs submitted directly to NRP Nautilus. Covers S3, pinned images, W&B, and lab LLM and Brave Search credentials. Use workflow-authoring for hosted Workflows runs.
---

For local code optimization only, go directly to **Before sizing a compute workload**. Skip cluster setup, plugins and submission.

For cluster work, load NRP's `nrp-nautilus` plugin skills first (`nrp`, `nrp-run`, `kubernetes`); this skill adds Braingeneers setup and stricter lab rules.

## NRP's own agent tooling

Ask before installing. As of 2026-11-25, the default marketplace branch has
0.2.0. The reviewed 0.3.0 commit is `98bc617` on `nrp-nautilus-0.3.0`.
[Claude Code v2.1.324+ accepts a full commit SHA as the marketplace ref](https://code.claude.com/docs/en/plugins/marketplace-reference#fields-by-type).

```bash
claude plugin marketplace add 'nrp-nautilus/sdsc-marketplace#98bc6170d1b38b0d7f318b0d4a9cbe589a9d00a9'
claude plugin install nrp-nautilus@sdsc-marketplace
```

For older Claude Code versions, register a local checkout at the same commit:

```bash
marketplace_dir="$HOME/.local/share/nrp-nautilus/sdsc-marketplace"
mkdir -p "$(dirname "$marketplace_dir")" &&
  git clone --branch nrp-nautilus-0.3.0 https://github.com/nrp-nautilus/sdsc-marketplace.git "$marketplace_dir" &&
  git -C "$marketplace_dir" checkout --detach 98bc6170d1b38b0d7f318b0d4a9cbe589a9d00a9 &&
  claude plugin marketplace add "$marketplace_dir" &&
  claude plugin install nrp-nautilus@sdsc-marketplace
```

If `sdsc-marketplace` is already registered from another source, review its
installed plugins before replacing the registration. Removing a marketplace
also uninstalls its plugins.

The Mission Control maintainer owns the pin. Once 0.3.0 is merged into
upstream `main` and verified there, remove the pinned or local registration
and reinstall from `main`:

```bash
claude plugin marketplace remove sdsc-marketplace &&
  claude plugin marketplace add 'nrp-nautilus/sdsc-marketplace#main' &&
  claude plugin install nrp-nautilus@sdsc-marketplace
```

The [NRP coding-agent guide](https://nrp.ai/documentation/userdocs/ai/coding-agents/)
gives these Codex commands for the default marketplace:

```bash
codex plugin marketplace add nrp-nautilus/sdsc-marketplace
codex plugin add nrp-nautilus@sdsc-marketplace
```

Codex and other agents without the plugin, including hosts on 0.2.0 without the
needed skills, read the [2026-11-25 fallback digest](references/nrp_rules_digest.md).
NRP's plugin and [llms.txt](https://nrp.ai/llms.txt) govern cluster rules. Apply
the stricter rule where sources differ and flag discrepancies to the Mission Control maintainer.

Use `nrp` → Hard rules, Access, Usage policies, GPUs, and Storage for cluster
policy and setup. Use `nrp-run` → Check, show, submit for preflight and approval,
and its watch and cleanup sections for routine operations. Use `kubernetes`
for generic manifests and `nrp-llm` for managed inference.

## Braingeneers setup

Use context `nautilus` and namespace `braingeneers` explicitly. Start Job names
with the submitting person’s NRP username, using `<user>-<purpose>` (for example,
`alex-sortbench`). Select an authorized S3 prefix for the workstream.

- [Lab setup](references/nrp_setup.md) gives S3 endpoints, W&B setup, and ConfigMap cleanup.
- [Template layout](references/readme.md) and [agent commands](references/agent-context.md) cover `run_job.sh` and `jobdefinition.yaml`.
- [Build and push](.agent/workflows/build-push.md) publishes a Linux/amd64 image pinned by tag and digest.
- [Deploy](.agent/workflows/deploy-job.md) covers manifest review and namespace-specific checks.
- [Monitor](.agent/workflows/monitor-job.md) covers status, logs, and lab troubleshooting.
- [Hosted LLMs](references/hosted-llms.md) and [Brave Search](references/brave-search.md) cover the lab's Secret contracts and request budgeting.

For hosted Workflows and Recipes, use `workflow-authoring` and its run waiter.
Nextflow owns the submission and retries of its workers. Subagents that touch
NRP load both layers, use Jobs for batch work, and audit their Jobs at handoff.

## Stricter lab rules

- **One attempt per Job.** Use `backoffLimit: 0` and `restartPolicy: Never`. Omit per-index retries when adapting sweep templates. The upstream retries can hide the original failure and duplicate the monitor's bounded recovery.
- **Set ephemeral-storage requests and limits on every container**, including init containers. This accounts for scratch before eviction and follows `llms.txt` even below the plugin's 50 GiB guidance.
- **Use S3 for Job code bundles and bulk data.** Keep runnable code in a pinned image, use a pinned Git revision in an init container, or fetch a versioned, checksum-verified S3 tarball at startup. The S3 tarball is a lab build artifact: provenance lives in git (the monitor pushes and tags the exact commit), and the bundle is only transport. NRP's docs prefer git or an image; the bundle is a lab exception that breaks no NRP rule and avoids per-pod clones and repo tokens. Keep code and data out of ConfigMaps and Secrets because they fill shared etcd. Authenticated lab users are trusted. Store bundles, including those from private repos, in `braingeneerscache`, the S3 bucket Workflows also uses.
- **Transfer bulk data via S3 from inside the cluster.** Above a couple of MB use S3 or `rclone`. The plugin's `kubectl cp` guidance applies only to PVCs. The lab moves data through S3 and does not normally use PVCs.
- **Inject credentials only through `secretKeyRef` to existing lab Secrets.** Job manifests are visible to other users. Keep secret values out of `envsubst` and logs. The plugin's user-created LLM Secret is replaced here by the operator-owned lab Secret.
- **Give per-Job settings a cleanup path.** Use a Job owner reference or explicit cleanup for a few KB of settings, then verify removal after completion, cancellation, or launch failure. Shared etcd filled on 2026-11-14. On 2026-11-24, 590 per-Job or per-fix ConfigMaps blocked pod creation. See [ConfigMaps, Secrets and etcd](references/nrp_setup.md#configmaps-secrets-and-etcd).
- **Use explicit Job TTL and persist required logs.** The cluster defaults to a one-day TTL, which can remove logs before the monitor or coordinator reviews them. Clean up your failed Jobs, test pods, helper pods, scratch PVCs, and per-Job settings when done. Leave other owners’ resources to them.

Run `nrp_preflight.py` explicitly on the rendered manifest in Codex and for
Python submitters. The Claude Bash hook returns quickly and silently for
unrelated commands. It misses variable paths such as `kubectl apply -f "$var"`,
piped manifests, wrapped commands such as `env`, `timeout`, and `bash -c`, and
submissions through `nrp-task`, `nrp-monitor`, or the launchd monitor.
`nrp-monitor task add` runs its own preflight on registered manifests with the
pinned copy of `nrp_preflight.py` bundled in nrp-monitor
(`~/.local/bin/nrp_monitor/vendor/nrp_preflight/`; an installed NRP skill or
`NRP_PREFLIGHT_PATH` takes precedence) and refuses to register without a script.
Leave `NRP_PREFLIGHT_ALLOW` unset.
If the script is unavailable, report the gap and always use server-side dry-run. Follow [Deploy](.agent/workflows/deploy-job.md)
for script setup and the check order.

## Before sizing a compute workload

When implementing an analysis, check for avoidable work even if the user names no
optimization technique. Time the original on a representative batch before scaling. Separate I/O,
computation and output. If the user supplied a fixed worker or only asked for deployment,
preserve it and flag any measured bottleneck separately.

- Look for repeated reads, invariant work inside loops and avoidable pairwise calculations.
  Reuse results and choose a better algorithm first. For CPU-bound Python loops, try
  vectorized reductions, array indexing or batched library calls. For example, compute
  per-row means with `x.mean(axis=1)` when dtype and missing-value semantics agree.
- For pairwise or windowed metrics, estimate how work scales with the input. Reuse
  sorted indices or cumulative sums where valid. Avoid materializing a full pairwise
  matrix when only a reduction is needed. Verify boundaries, ties and empty inputs.
- Estimate temporary array sizes before broadcasting. Chunk along independent items when
  a full intermediate would be large. Bound worker and BLAS threads to the CPU allocation.
  For I/O-bound stages, measure reuse or batched reads before adding parallel workers.
- Compare the original and candidate on identical typical and heavy inputs. Check shape,
  ordering, units, dtype, missing values and edge cases. Require exact discrete results and
  justified numerical tolerances. Record repeated wall times, throughput and peak memory.
  Keep the simpler baseline if the gain is unclear or the memory tradeoff is unacceptable.
- Run the normal measuring Job on the selected implementation before fan-out. Reprofile
  after changing the code, batch size or concurrency. Local timing cannot replace the
  cluster measurement, utilization checks or monitoring.

## Resource sizing and utilization

Sizing comes from one script and one record: see [Sizing](#sizing) below. Do not size by hand.

NRP uses GPU above 40%, CPU 20–200%, and memory 20–150% of the request.

**GPU Jobs are designed for the floor before they are submitted, not fixed after.** Target at least 60% GPU so normal variation
never drops under 40%. A GPU pod only runs GPU work: S3 staging, decoding, preprocessing and writing go to a prior CPU stage or to
parallel prefetch workers that keep the GPU fed; batch many items per GPU call or run several items concurrently per pod. Estimate
the duty cycle (GPU seconds / wall seconds per item) from a profile, and make the smoke stage log both and its GPU %; do not fan out
a GPU Job whose smoke ran under 40%. A Job that drops under the floor is stopped and redesigned, never left to finish.

See `nrp` → `references/policies.md` → Utilization thresholds for RSS, the
small-pod exemption, and the allowance of four pods outside the bands.
The [shared monitor policy](references/utilization-policy.json) supplies the
NRP bands and the other numeric settings used by `nrp-util-check`. Verify
effective settings and any local overrides with `nrp-util-check --policy`
and consult the [monitor utilization reference](../nrp-monitor/references/utilization.md).
The monitor uses ten-minute averages when reporting utilization. For namespace
trends, see the [NRP Accounting MCP](https://nrp.ai/documentation/userdocs/ai/accounting-mcp/).

**If NRP refuses a submit** (admission webhook `job.nrp-nautilus.io`: "Your pods resources utilization is too
low", or a submit, patch or build Job that is denied or BLOCKED), stop and check utilization across the whole
namespace before retrying. Include pods you did not launch (Workflows/Flowforge `workflows-*` drivers, `nf-*`
task pods, other workstreams). Run `kubectl get pods` for every Running pod, then pass all their prefixes to
`nrp-util-check`; the account check only counts pods annotated with your username. Report each pod outside the
bands with its owner and usage. Fix or delete your own pods. Never modify or delete another user’s pods.
Never work around the webhook or retry in a loop. nrp-monitor treats this as an account RED ALERT: it holds every
task's submits until NRP's server-side dry-run accepts again, wakes the owners of the low pods, and alerts the account owner.
If woken, act now: resize from a passing sizing record (see Sizing; never from a hand-computed number) or delete your low pods,
and route pods that are not yours to their owners through the owning coordinator chat; "no change" does not clear the alert.
Running pods cannot be resized in place: delete your low Jobs and resubmit at the sized value after admission clears.

Patterns that have cost runs (2026-11):
- Jobs that stage inputs from S3 or write large scratch caches can sit at 5-30% of a core for 30-60 min before compute
  starts. Low utilization in that phase is expected; shorten it (parallel reads, smaller staged spans) or account for it
  in monitoring rather than resizing the pod.
- Page cache inflates working set and memory peaks. Before raising memory, compare with process RSS and check for an
  actual OOM kill. When a real OOM comes from transient copies (full-length array slices, unflushed memory maps), fixing
  the spike usually beats a larger request, which also lowers measured utilization.
- Pin hardware by node labels (for example `feature.node.kubernetes.io/cpu-model.*`), not `kubernetes.io/hostname`.
  A hostname pin leaves the Job Pending indefinitely if that node is cordoned, faulty or excluded.
- Never relax an exact reproducibility or parity check to get a run through. A deterministic mismatch on several nodes
  points at the code path (read path, dtype, layout), not the hardware; diagnose which step changes the values.

## Unattended Jobs

Use [nrp-monitor](../nrp-monitor/SKILL.md) for registration, the scheduler,
coordinator chat, and an escalation path. Verify that completion can resume
pending review and delivery before handing back. For registered Jobs shipping
code from S3, follow [Shipping code](../nrp-monitor/references/tasks.md#shipping-code).

Escalate out-of-repo access, quotas, persistent scheduling, and registry
permissions to the relevant operator or [NRP Support](https://nrp.ai/contact/).

## Sizing

One script measures, one record carries the result, and the monitor applies it. Agents never compute sizes by hand.

- **Basis.** NRP judges program memory (the RSS column; its `namespace_memory_utilization` rule is `container_memory_rss / requests`),
  not working set or page cache. Size from cgroup v2 `anon + shmem` (tmpfs emptyDir counts as shmem). Do not size from the Thanos
  working set, cgroup `memory.peak`, or whole-life peaks: they include cache.
- **Measuring Job.** For every new stage, and after a change of commit, image digest, input tier or process count, run a measuring
  Job (a Job, not a bare pod; stage key `sizing_canary: true`, at most 3 pods = `smoke_max_jobs`): the two heaviest inputs plus one
  typical input, each pod running a production-sized batch (the same items per pod as production), past startup and cache warm-up
  (at least `--ramp-seconds`, default 600, plus one full 10-minute window). Never loop the same command to fill a window: that
  measures a repeat, not the job. Wrap the workload: `python memory_peak.py --sizing --container C --input I --input-role
  heavy|typical --done-json MARKER --progress-json P -- CMD`. The workload writes `P` as `{"items": N, "phases_seconds":
  {"download": s, "compute": s, "upload": s}}`. Phase keys are optional: a missing key is zero, and a run with no timings counts as
  all compute. A GPU stage still needs both `download` and `upload` (zero when absent), or must be a small GPU stage (below).
  The helper samples every 2.5 s and prints one `NRP_SIZING {...}` line (anon+shmem peak, lowest post-ramp 10-minute mean,
  `memory.peak`, file cache, `workingset_refault_file`, `memory.events`, mean CPU cores, GPU %, items, items/min, phase durations)
  and adds the row to the success marker. Pin images by digest and set `NRP_CODE_SHA256`. Write the canary as an Indexed Job with
  `backoffLimit: 0`; the monitor submits it with `backoffLimitPerIndex: 0` so one failed pod does not delete its siblings' measurements.
  A canary with any failed index never gates a fan-out (all three roles must be measured); it is re-run whole.
- **Short batches.** When a production pod's batch ends before warm-up plus 10 minutes, the canary does the same: if its batch ends
  first, the row carries the whole-run mean after warm-up (`--ramp-seconds` is the warm-up; at least 60 s must remain after it)
  instead of the lowest 10-minute mean, marked `short_run: true` with its `items`. Declare `sizing.items_per_pod` on the production
  stage. The gate accepts a short-run record when production pods run at most the canary's batch (they also end before a full
  window) and refuses with "canary batch shorter than production" when they run longer, or when `items_per_pod` is missing.
  A pod whose items are short (the whole batch ends before the ramp, as in 193-333 s batteries against the default 600 s) needs either more
  items per pod or a `--ramp-seconds` below the item runtime. If a run ends inside the ramp anyway, the helper uses the measured time to NRP's band
  as the ramp (`ramp_source: time_to_band`, post-ramp window from there, at least 60 s must remain); a run that never reaches the band stays
  refused, and the refusal names the run time, the ramp and the time to band. Production must use the same `items_per_pod` as the canary.
- **Record (automatic).** When a measuring Job is done, the monitor builds the record from the Job's own markers (identity: stage or
  shared-record key, code, image digests, input tier, process count), writes it to the production stage's `sizing.record` URI and
  judges it, on the next pass, with no agent step. A pass is one digest row (`sizing-record`). The owner is woken only when the
  verdict is a refusal (redesign, NRP- or lab-infeasible, warm-up over 15 minutes, canary batch shorter than production, ...) or the
  record cannot be built (no `NRP_SIZING` rows, mismatched identity, unreadable markers after three passes). The record is written even
  when refused, so `sizing-gate` shows the same refusal. `nrp-monitor task sizing-record NAME STAGE` stays as the manual re-run
  (`--dry-run` prints it). Never write a record by hand. Production stages declare `sizing: {canary, record, input_tier,
  process_count[, items_per_pod]}` and list a same-task canary in `after`; `fanout: true` is implied by `parallelism`/`completions`
  above 1 or by sharing a record (below).
- **Preview before registering.** `nrp-monitor task sizing-identity NAME --stage-json DRAFT.json...` and `sizing-gate NAME --stage-json
  DRAFT.json...` take the draft production stages (each file one JSON stage object with `id`, `manifest`, `sizing`, ... or `--manifest FILE`,
  a list of stages, or a whole TASK.json, so one call previews a whole task) plus the task name, which may be a task that does not exist
  yet (judged with the account ledger and gates, no task state). A stage that declares `sizing.record` or `sizing.canary` counts as part of
  a fan-out, so a lone draft of a shared-record group gets the same HELD the registered stage will. They print the identity or the verdict
  and register and write nothing. Steps: (1) register the measuring Job, (2) preview
  the production stage with `--stage-json`: `sizing-identity` prints the identity the record will carry (it needs a `sizing` block, so
  it cannot run on the canary itself: the canary is exempt), `sizing-gate` prints what the gate would say once the canary is done
  and its record exists (before that it holds with "a completed measuring Job ..." or "sizing record is missing", as the real gate
  would), (3) register the production stage. On a registered canary, `sizing-identity` says "no sizing block on this stage: run on the
  production stage, or use --stage-json" and `sizing-gate` says "canary: exempt (measuring Job), no record needed".
- **Which pattern.** Prefer a **combined task**: the canary and production stage in one task, production `after: [canary]`. It flows on
  its own: canary done, record written, gate, production submitted; the owner hears only about a refusal. Use a **cross-task canary**
  only when the canary is already registered alone (it finished, or it has to be re-used): set `sizing.canary` to `TASK/STAGE` (same
  namespace; the canary must be done when the production stage is submitted). The canary stage must have declared what it
  measured (`sizing_identity: {input_tier, process_count}` in its registration, or afterwards `nrp-monitor task sizing-declare TASK
  STAGE --input-tier T --process-count N`); commit, image digests, input tier and process count must match production or the gate holds.
- **Many one-pod Jobs, one record.** Several stages may declare the same `sizing.record` (same canary, input tier and process count;
  registration refuses otherwise): they form one fan-out and no `fanout: true` is needed. One record covers all N one-pod Jobs because
  they share the identity (code, images, tier, process count); the gate then treats them as one: the equal-resources threshold counts
  every Job of the group, the account's 400-Job cap needs room for the whole group, at most three non-exempt pods (ten exempt) of the
  group are inside their ramp window at once, and after the first ten pods the rest wait for a clean, measured account. Other waves,
  and the NRP and lab caps, are unchanged.
- **Small GPU stage.** When the predicted total GPU work of the whole stage is 30 GPU-minutes or less (after the data is prestaged on
  CPU), run it as one GPU pod: model loaded once, inputs prestaged, items processed back to back. Declare `small_gpu_stage: true` and
  `gpu_minutes: N` (the estimate, at most 30). No canary and no record are needed; size memory and CPU from a CPU-prep measurement or
  a 1-pod parity run. Plan it so whole-run GPU use is at least 40% (items back to back, no idle model load per
  item); the monitor's GPU floor stop (10-minute reading after the 10-minute ramp-up) and every other utilization rule still apply
  while it runs. The gate refuses a fan-out of a small GPU stage ("merge into one pod") and a `gpu_minutes` over 30.
- **Large GPU stage.** More than 30 GPU-minutes: the normal canary path, with shards sized so each pod runs at least warm-up plus 10
  minutes of real GPU work (otherwise the canary cannot meet the 40% floor without padding).
- **Formula (applied by the monitor).** `limit = max(1.15 x P, P + 300 MiB)`, P = the largest anon+shmem peak in the record;
  `request = limit / 1.2`, rounded so limit/request <= 1.2; from 100 pods/Jobs request = limit. CPU request = measured mean cores
  (minimum 0.1), limit <= 1.2 x request. Every container, init containers included, sets ephemeral-storage request and limit.
  A recorded OOM limit stays a minimum, strictly above the limit that was killed (x 1.3), unless a successful measurement at a lower size on the same
  stage, with a new commit or image, supersedes it. An OOM on a record-sized stage allows one raised retry, then the record is stale and the next
  submit needs a fresh measuring Job.
- **Verdict.** From the record's lowest post-ramp 10-minute mean against the actual request: under 20% is NRP-infeasible (peak/mean
  above about 4.5 to 5), under 40% is lab-infeasible (peak/mean above about 2.6; about 2.2 from 100 pods). Both mean redesign before
  fan-out: remove the transient, stream, put several items in one pod, or tier the inputs. There is no "run anyway"; nobody can waive it.
  **Exemption.** NRP's utilization rules do not apply to a pod whose sized requests total at most 1 CPU and 2,000,000,000 bytes (init
  containers included, never a GPU pod), and the verdict is judged on that sized request, not on the old manifest. A stage that sizes into
  the exemption gets that size (`verdict: exempt`, nothing sent to redesign), including a run too short to have a ten-minute mean; the
  account ledger still counts such pods toward the lab cap and nothing is stopped. Above the exemption the refusal stands.
- **Gate and waves.** The monitor refuses a fan-out without a passing record, and holds submits when the account has two NRP-band
  offenders, too many lab-only offenders (more than max(10% of running pods, 5)), unfinished Jobs at the 400 cap, missing ledger data,
  or three non-exempt pods already ramping (Running pods inside their ramp window: the measured time to NRP's band, 5-15 minutes; over 15 the gate refuses). The first wave is at most 10 pods with at most 3 non-exempt pods ramping account-wide;
  the monitor raises parallelism in staggered sub-waves after the first wave has been measured and the account is clean.
  Exempt pods (at most 1 CPU and 2,000,000,000 bytes) count toward the lab cap but are never stopped for CPU/memory bands.
- **GPU stages.** The record must show download and upload phases of at most 5 minutes or 10% of runtime. Otherwise the gate refuses;
  fix it with a CPU prestage Job (exempt-sized) that writes to S3 or scratch first, or with faster parallel or streamed downloads. There
  is no let-it-finish exception for GPU pods. The same applies to long low-memory phases on CPU stages.
- **Production pods** wrap their workload the same way (`--input-role production`). The record goes stale, and the next submit is
  re-measured, when the fleet's p95 peak exceeds 0.9 x limit or the median mean is under 0.5 x request.
- **Monitor actions.** NRP-band stops after the grace period, the GPU floor and RED ALERT are always active. The lab-floor restart/stop,
  the no-op-restart refusal and the second-window NRP stop are in shadow mode: the monitor logs what it would do beside what it did
  (`nrp-monitor digest`, rows `sizing-shadow`; per-stage `sizing_windows` in `task.json`). Recorded sizes are locked
  (`coordinator_sized`); an OOM raise must keep RSS above 20% of the request or it escalates as spiky.

## Memory LOW review

A utilization flag alone never fails or holds a healthy running task stage. Memory is judged on RSS (20-150% of request); skip
review during ramp-up (25% of measured stage runtime, or 10 minutes without history, at most 15). The fixer or coordinator
changes a size only from a passing sizing record; a low pod that cannot be fixed that way is a redesign (see Sizing). A
max/median peak spread above 3 with completed pods below 20% throughout calls for input size groups. The triage judge receives all
numbers and returns CLOSE or ESCALATE; only the fixer changes anything.

## Smoke/profile sizing

Profile 2-3 of the heaviest inputs at full size with the real configuration and process count (the measuring Job above does this and
writes the record). Measure past startup and cache warm-up. A reduced-process smoke run checks basic operation only; it sizes nothing.
Use [monitor registration guidance](../nrp-monitor/references/tasks.md#smokeprofile-sizing) for smoke and profile stages,
and [utilization review](../nrp-monitor/references/utilization.md) for memory LOW and other flags.

### Reporting memory peaks

Copy `references/memory_peak.py` into the job image/code bundle and wrap the workload:
`python memory_peak.py --container CONTAINER --done-json LOCAL_MARKER -- COMMAND ...`.
Omit `--done-json` when there is no local JSON success marker. It updates an existing marker only
on success; upload that marker after the wrapper returns. Keep the `NRP_MEMORY_PEAK {...}` line
in stdout. `--container` must match the manifest container name; omit it only for single-container Jobs.
The helper reads cgroup v2 `memory.peak`, then v1 `memory.max_usage_in_bytes`, then child-process
`ru_maxrss` (explicitly marked as a fallback, not a true container peak; it excludes page cache).
Never size from the working set (`container_memory_working_set_bytes`) or `memory.peak`: both count reclaimable page cache. Size
only from the `--sizing` record's anon + shmem peak (a tmpfs `emptyDir` counts as shmem), through the one rule in Sizing:
`limit = max(1.15 x P, P + 300 MiB)`, `request = limit / 1.2`.
Run it in a fresh job cgroup so the peak belongs to that run. An OOM can kill the wrapper before
it reports: no line is not evidence of low usage. The monitor reads saved log lines; markers are
for provenance, not an alternative success check. For multi-container Jobs report each container separately.
Add `--sizing` for the measuring Job and production pods (see Sizing): it samples cgroup v2 `anon + shmem` and prints `NRP_SIZING {...}`.
The Tier 0 OOM repair factor is a bounded recovery rule and never replaces a record: on a record-sized stage it must keep RSS above 20% of the request.
