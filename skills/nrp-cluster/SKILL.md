---
name: nrp-cluster
description: Build, deploy, and monitor Kubernetes batch jobs submitted directly to NRP Nautilus. Covers cluster setup, S3/W&B, hosted LLM and Brave Search credentials, and job-level troubleshooting. For hosted Workflows runs and Recipes, use workflow-authoring.
---

# NRP Cluster Management

Use this skill for compute pipelines submitted directly as Kubernetes jobs on
NRP Nautilus. For an existing Workflows run or Recipe, use `workflow-authoring`
and its bundled run waiter. Bring in this skill when the run investigation
needs cluster diagnostics. Nextflow owns submission and retries of its workers.

## Start Here

1. Read these required references before making recommendations:
   - `references/agent-context.md`
   - `references/readme.md`
   - `references/nrp_setup.md`
   - For a job that calls an NRP-hosted LLM, also read `references/hosted-llms.md` and verify the current official NRP documentation linked there.
   - For a job that calls Brave Search, also read `references/brave-search.md` and verify the current official API and pricing documentation linked there.
2. Confirm the credentials required by the workload are available without printing them:
   - `kubelogin` plugin and a valid kubeconfig for NRP cluster access (PowerShell/WSL path differs by environment).
   - `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` only when the job uses S3.
   - `WANDB_API_KEY` only when the run uses W&B.
   - The existing `nrp-llm-api-key/nrp_llm_api_key` Kubernetes Secret key only when the job calls the NRP-hosted LLM API.
   - The existing `brave-search-api/brave-search-api` Kubernetes Secret key only when the job calls the Brave Search API.
3. Confirm user intent:
   - Build/push image
   - Update job config
   - Deploy job
   - Monitor job state
   - Troubleshoot and cleanup
4. Choose a workflow before editing commands:
   - `/.agent/workflows/build-push.md` for image publishing.
   - `/.agent/workflows/deploy-job.md` for job creation and initial validation.
   - `/.agent/workflows/monitor-job.md` for pod/job monitoring and cleanup.
5. Treat all credentials as ephemeral environment values. Never request or print raw secret contents.

## What this skill covers

- Container image build and push with Linux/amd64 target for NRP.
- K8s Job submission using `envsubst` and a templated `jobdefinition.yaml`.
- Runtime-aware job policy checks (resource limits, GPU policy, sleep bans).
- Pod/job status checks, log retrieval, and failed-job cleanup.
- Template-level customization guidance (pipeline scripts, S3 prefixes, command entrypoint).
- OpenAI-compatible NRP-hosted LLM calls, model discovery, Kubernetes Secret injection, cache isolation, and retry/resume design.
- Brave Search calls, task-scoped Kubernetes Secret injection, and shared-quota request budgeting.

## Policy Reminders (high priority)

- **Keep ConfigMaps to a few KB of runtime settings.** ConfigMaps and Secrets use shared etcd. NRP's rule: runnable code
  belongs in a pinned image (or a git init container). The lab's S3 code-bundle delivery is a stopgap awaiting a separate
  migration plan, not an exemption: until then keep bundles versioned and hashed, and never ship code in a ConfigMap. Put models, datasets, archives, and outputs in S3 or on a PVC
  (CephFS when Jobs need shared access). Use Secrets for credentials. Base64, compression, and splitting files do not make
  Kubernetes objects suitable for shipping files. Give legitimate per-Job configuration a cleanup path and verify its
  removal after completion or cancellation. See [ConfigMaps, Secrets and etcd](references/nrp_setup.md#configmaps-secrets-and-etcd).
- No `sleep infinity` in batch jobs (or any command that never ends, such as `tail -f /dev/null`).
- Every container sets CPU, memory and ephemeral-storage requests and limits; resource limits should track requests within policy boundaries.
- GPU utilization should stay above 40% on GPU jobs.
- Max concurrent jobs should not exceed 400. Do not flood the cluster with short pods: pack many small tasks into each pod of one Indexed Job with a `parallelism` cap, never loop `kubectl create job`, and keep pods running at once under the namespace's pod quota (many allow 200).
- `backoffLimit` and `restartPolicy` policy choices should reflect single-attempt jobs.
- Never `kubectl delete --force --grace-period=0`. A pod stuck `Terminating` goes to NRP support (https://nrp.ai/contact/).
- Move more than a couple of MB with S3 or `rclone`, not `kubectl cp` or `kubectl exec ... tar`: both go through the API server, whose link every user shares.
- Tolerations only by key and only for taints NRP approved for you (never `nautilus.io/system` or `nautilus.io/issue`); `priorityClassName` unset or `opportunistic`/`opportunistic2`; never set `CUDA_VISIBLE_DEVICES`. Admission rejects the rest.
- Before every apply, run `kubectl apply --dry-run=server -f <manifest>` and fix denials and `Warning:` lines. Never rephrase, split or change the verb of a rejected command to get past a check.
- Delete what you create for your own use (test pods, helper pods, scratch PVCs) when the work ends; compare `kubectl get pods,jobs,pvc,cm -n braingeneers` with what the task needs.

## NRP's own agent tooling

Use the [official NRP coding-agent guide](https://nrp.ai/documentation/userdocs/ai/coding-agents/)
to find the current `nrp-nautilus` plugin and its `nrp_preflight.py`. Run the preflight on the
rendered manifest before the server-side dry run. Codex does not run the plugin's Claude Code
hook. If the preflight is unavailable, use the setup instructions in the NRP guide. The preflight
warns above 113 KiB and blocks above 256 KiB for ConfigMaps and Secrets. These thresholds are
safeguards. Move bulk content out even when the check accepts its size.

For NRP's machine-readable rules see [llms.txt](https://nrp.ai/llms.txt).
For namespace usage trends see [NRP Accounting MCP](https://nrp.ai/documentation/userdocs/ai/accounting-mcp/).

## Resource sizing and utilization

Sizing comes from one script and one record: see [Sizing](#sizing) below. Do not size by hand.

The rules above, as numbers a monitor can check, are also in [references/utilization-policy.json](references/utilization-policy.json);
the two must agree:

- GPU utilization stays above 40% of the request on GPU jobs.
- Resource limits stay within 20% of requests.
- No more than 400 concurrent jobs.

A monitor (for example `nrp-util-check`, or the `nrp-monitor` skill built on it) reads that file and checks the GPU floor and the
job cap; the 20% limit rule is documented only; the monitor does not check it. Utilization is a
fraction of the pod's **request**, averaged over the last 10 minutes of NRP's own metrics.

A person or lab may add stricter rules in an optional local override that is never part of this repo (see the monitor's
`references/utilization.md`); a local file can add checks or lower these numbers, not loosen them.

**If NRP refuses a submit** (admission webhook `job.nrp-nautilus.io`: "Your pods resources utilization is too
low", or a submit, patch or build Job that is denied or BLOCKED), stop and check utilization across the whole
namespace before retrying. Include pods you did not launch (Workflows/Flowforge `workflows-*` drivers, `nf-*`
task pods, other workstreams). Run `kubectl get pods` for every Running pod, then pass all their prefixes to
`nrp-util-check`; the account check only counts pods annotated with your username. Report each pod outside the
bands with its owner and usage. Fix or delete your own pods. Ask the owner before deleting anyone else's pods.
Never work around the webhook or retry in a loop. nrp-monitor treats this as an account RED ALERT: it holds every
task's submits until NRP's server-side dry-run accepts again, wakes the owners of the low pods, and alerts Hunter.
If woken, act now: resize from a passing sizing record (see Sizing; never from a hand-computed number) or delete your low pods,
and hand pods that are not yours to their real owner (`t3 thread send`); "no change" does not clear the alert.

## Reference Loading

Read only the files needed for your task:

- `references/nrp_setup.md` for platform setup, prerequisites, and troubleshooting; its "ConfigMaps, Secrets and etcd" section before any step that moves code or files into a Job.
- `references/readme.md` for the template architecture and quick start.
- `references/agent-context.md` for agent-specific command patterns.
- `references/hosted-llms.md` for jobs that call NRP-hosted open-weight models.
- `references/brave-search.md` for jobs and workflows that call Brave Search.
- `/.agent/workflows/build-push.md` to build/publish.
- `/.agent/workflows/deploy-job.md` to submit jobs.
- `/.agent/workflows/monitor-job.md` to inspect and clean up jobs/pods.

## Workflow

### 1) Build and push image

If image freshness is unknown, run `turbo` workflow:

- `/.agent/workflows/build-push.md`

### 2) Configure job intent

Before submission, ask for or confirm:

- Job name (`NAME`)
- Job prefix (`JOB_PREFIX`)
- Resource requests and limits
- GPU count/type if required
- Optional run command override
- NRP-hosted LLM model and request policy if the job calls the managed API; discover active model IDs instead of assuming a stale model name.
- An explicit per-run Brave request budget if the job calls Brave Search; include retries and pagination in the shared monthly usage estimate.

### 3) Deploy

- Use `/.agent/workflows/deploy-job.md`.
- Verify image and credentials are available before submission.
- Confirm `kubectl` access and cluster context are valid.
- For hosted LLM use, inject the existing API key with `secretKeyRef`; never retrieve its value into the submission command or request a GPU solely for remote inference.
- For Brave Search use, inject the existing API key only into calling tasks with `secretKeyRef`; never retrieve its value from the secrets repository into a submission command.

### 4) Monitor and debug

- Use `/.agent/workflows/monitor-job.md`.
- For approved direct jobs that will run unattended, register them with the
  `nrp-monitor` skill when installed. Follow that skill's instructions for
  verifying the scheduler, registering the coordinator chat, and recording
  the escalation path in the handoff.
- Capture job/pod status and recent logs after submission.
- Delete finished/failed jobs when requested.

## Escalation

Escalate for issues that are clearly out-of-repo:

- Kubeconfig or OIDC token acquisition failures.
- NRP quota/policy enforcement questions.
- Persistent cluster scheduling failures unrelated to job YAML.
- Registry permission errors preventing image push.

## Sizing

One script measures, one record carries the result, and the monitor applies it. Agents never compute sizes by hand.

- **Basis.** NRP judges program memory (the RSS column; its `namespace_memory_utilization` rule is `container_memory_rss / requests`),
  not working set or page cache. Size from cgroup v2 `anon + shmem` (tmpfs emptyDir counts as shmem). Do not size from the Thanos
  working set, cgroup `memory.peak`, or whole-life peaks: they include cache.
- **Measuring Job.** For every new stage, and after a change of commit, image digest, input tier or process count, run a measuring
  Job (a Job, not a bare pod; stage key `sizing_canary: true`, at most 3 pods = `smoke_max_jobs`): the two heaviest inputs plus one
  typical input, run past startup and cache warm-up (at least `--ramp-seconds`, default 600, plus one full 10-minute window).
  Wrap the workload: `python memory_peak.py --sizing --container C --input I --input-role heavy|typical --done-json MARKER
  --progress-json P -- CMD`. The workload writes `P` as `{"items": N, "phases_seconds": {"download": s, "compute": s, "upload": s}}`
  (zero when a phase is absent). The helper samples every 2.5 s and prints one `NRP_SIZING {...}` line (anon+shmem peak, lowest
  post-ramp 10-minute mean, `memory.peak`, file cache, `workingset_refault_file`, `memory.events`, mean CPU cores, GPU %,
  items/min, phase durations) and adds the row to the success marker. Pin images by digest and set `NRP_CODE_SHA256`.
- **Record.** After the measuring Job finishes, `nrp-monitor task sizing-record NAME STAGE` builds the record from the Job's own markers
  (identity: stage, code, image digests, input tier, process count; see `nrp-monitor task sizing-identity`) and writes it to the stage's
  `sizing.record` S3 URI. Never write one by hand. Production stages declare `sizing: {canary, record, input_tier, process_count}`,
  list the canary in `after`, and set `fanout: true` (implied by `parallelism`/`completions` above 1). Preview the gate without
  changing anything: `nrp-monitor task sizing-gate NAME STAGE`.
- **Formula (applied by the monitor).** `limit = max(1.15 x P, P + 300 MiB)`, P = the largest anon+shmem peak in the record;
  `request = limit / 1.2`, rounded so limit/request <= 1.2; from 100 pods/Jobs request = limit. CPU request = measured mean cores
  (minimum 0.1), limit <= 1.2 x request. Every container, init containers included, sets ephemeral-storage request and limit.
  A recorded OOM limit stays a minimum, strictly above the limit that was killed (x 1.3), unless a successful measurement at a lower size on the same
  stage, with a new commit or image, supersedes it. An OOM on a record-sized stage allows one raised retry, then the record is stale and the next
  submit needs a fresh measuring Job.
- **Verdict.** From the record's lowest post-ramp 10-minute mean against the actual request: under 20% is NRP-infeasible (peak/mean
  above about 4.5 to 5), under 40% is lab-infeasible (peak/mean above about 2.6; about 2.2 from 100 pods). Both mean redesign before
  fan-out: remove the transient, stream, put several items in one pod, or tier the inputs. There is no "run anyway"; nobody can waive it.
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

### Reporting memory peaks

Copy `references/memory_peak.py` into the job image/code bundle and wrap the workload:
`python memory_peak.py --container CONTAINER --done-json LOCAL_MARKER -- COMMAND ...`.
Omit `--done-json` when there is no local JSON success marker. It updates an existing marker only
on success; upload that marker after the wrapper returns. Keep the `NRP_MEMORY_PEAK {...}` line
in stdout. `--container` must match the manifest container name; omit it only for single-container Jobs.
The helper reads cgroup v2 `memory.peak`, then v1 `memory.max_usage_in_bytes`, then child-process
`ru_maxrss` (explicitly marked as a fallback, not a true container peak; it excludes page cache).
Run it in a fresh job cgroup so the peak belongs to that run. An OOM can kill the wrapper before
it reports: no line is not evidence of low usage. The monitor reads saved log lines; markers are
for provenance, not an alternative success check. For multi-container Jobs report each container separately.
Add `--sizing` for the measuring Job and production pods (see Sizing): it samples cgroup v2 `anon + shmem` and prints `NRP_SIZING {...}`.
The Tier 0 OOM repair factor is a bounded recovery rule and never replaces a record: on a record-sized stage it must keep RSS above 20% of the request.
